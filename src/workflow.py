"""
hex-stats: per-hexagon Sentinel-2 statistics from the EODH `sentinel2_ard` collection.

Fetch mode. The job gives a URL to a hexagon grid and a date range. The workflow:

1. downloads the grid (any format GDAL reads: GeoPackage, GeoParquet, GeoJSON, ...);
2. searches the EODH STAC API for `sentinel2_ard` items over the grid, groups the tiles of each
   satellite pass, and ranks the passes that cover the grid by cloud over the hexagons
   (measured from each item's `cloud` mask asset);
3. computes coverage-weighted statistics (mean, std, min, max, median) for every hexagon with exactextract
   from the clearest pass, for all ten ARD bands plus NDVI (B08, B04) and NDII (B8A, B11);
4. recomputes hexagons that are not `good` from the next-clearest passes within FILL_MAX_DAYS,
   keeping a new result only when it covers more of the hexagon (one date per hexagon, recorded);
5. writes one GeoParquet file (one row per hexagon), run metadata, and a mean-NDVI COG with
   each hexagon filled with its value, which the Hub's map viewer renders.
"""

import json
import logging
import math
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import rasterio.features
import requests
from affine import Affine
from exactextract import exact_extract
from exactextract.raster import NumPyRasterSource
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from shapely.geometry import shape

from eodh_workflow import CollectionSpec, FileAsset, ItemSpec, OutputSpec, RasterAsset, WorkflowInputs, write_cog

logger = logging.getLogger("workflow")

# ---------------------------------------------------------------- fixed settings
STAC_URL = "https://eodatahub.org.uk/api/catalogue/stac/catalogs/public/catalogs/ceda-stac-catalogue"
COLLECTION = "sentinel2_ard"
DEFAULT_START_DATE = "2025-05-01"
DEFAULT_END_DATE = "2025-08-31"
DEFAULT_HEX_ID_COL = "identifier"

MIN_COVERAGE = 0.98  # a pass (all its tiles together) must cover this share of the grid
MAX_CLOUD_CHECKS = 25  # covering passes to measure cloud for (most recent first)
CHECK_THREADS = 4  # parallel cloud-mask reads (network-bound)

# Every band in the ARD `cog` asset (all resampled to 10 m in the ARD product)
BANDS = ["B02", "B03", "B04", "B05", "B06", "B07", "B08", "B08A", "B11", "B12"]
# Normalised-difference indices: name -> (first band, second band) for (a - b) / (a + b)
INDICES = {
    "NDVI": ("B08", "B04"),  # vegetation: NIR (broad, native 10 m) and red (native 10 m)
    "NDII": ("B08A", "B11"),  # vegetation water: NIR narrow and SWIR 1.6 um, both native 20 m
}
ALL_BANDS = BANDS + list(INDICES)
STATS = ["mean", "std", "min", "max", "median"]
DEFAULT_BAND_ORDER = ["B02", "B03", "B04", "B05", "B06", "B07", "B08", "B08a", "B11", "B12"]

MAX_PASSES = 3  # clearest pass + up to (MAX_PASSES - 1) fill passes
FILL_MAX_DAYS = 30  # fill passes must be within this many days of the main pass
MIN_VALID_FRAC = 0.8  # share of hexagon area with valid pixels to count as "good"
MIN_VALID_PIXELS = 10  # ...and at least this many valid pixels

RESOLUTION = 10.0
GDAL_ENV = dict(
    GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
    CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff",
    GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
    GDAL_HTTP_MULTIPLEX="YES",
    GDAL_HTTP_MAX_RETRY="3",
    GDAL_HTTP_RETRY_DELAY="2",
    VSI_CACHE="TRUE",
)

RENDERS = {
    "ndvi_mean": {
        "title": "Mean NDVI per hexagon",
        "assets": ["data"],
        "rescale": [[0, 1]],
        "colormap_name": "rdylgn",
        "resampling": "nearest",
    }
}


# ---------------------------------------------------------------- inputs
def load_hexagons(url: str, id_col: str) -> gpd.GeoDataFrame:
    """Download the grid and return it with a unique string `hex_id` column and its geometry."""
    with tempfile.TemporaryDirectory() as tmp:  # outside output_dir: stage-out uploads all of output_dir
        if re.match(r"^https?://", url):
            path = Path(tmp) / (Path(url.split("?")[0]).name or "hexagons")
            with requests.get(url, stream=True, timeout=300) as r:
                r.raise_for_status()
                with open(path, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
        else:
            path = Path(url)
        hexes = gpd.read_parquet(path) if path.suffix == ".parquet" else gpd.read_file(path)

    if hexes.crs is None:
        raise ValueError("The hexagon grid has no CRS")
    if id_col in hexes.columns:
        hexes = hexes.rename(columns={id_col: "hex_id"})
    elif "hex_id" not in hexes.columns:
        logger.warning(f"No column {id_col!r} in the grid; using the row number as hex_id")
        hexes["hex_id"] = hexes.index
    hexes = hexes[["hex_id", "geometry"]].copy()
    hexes["hex_id"] = hexes["hex_id"].astype(str)
    if not hexes["hex_id"].is_unique:
        raise ValueError(f"The hexagon id column {id_col!r} is not unique")
    return hexes.reset_index(drop=True)


# ---------------------------------------------------------------- catalogue
def stac_search(url, collection, bbox, start_date, end_date, max_pages=20, limit=100):
    params = {
        "collections": collection,
        "bbox": ",".join(map(str, bbox)),
        "limit": limit,
        "datetime": f"{start_date}T00:00:00Z/{end_date}T23:59:59Z",
    }
    feats, next_url = [], f"{url}/search"
    for _ in range(max_pages):
        r = requests.get(next_url, params=params, timeout=60)
        r.raise_for_status()
        page = r.json()
        feats += page.get("features", [])
        nxt = [link for link in page.get("links", []) if link.get("rel") == "next"]
        if not nxt:
            break
        next_url, params = nxt[0]["href"], None  # the next link carries the query
    return feats


def item_datetime(f) -> pd.Timestamp:
    p = f["properties"]
    return pd.Timestamp(p.get("datetime") or p.get("start_datetime"))


def acquisition_key(f) -> str:
    """Tiles from one satellite pass share satellite, date and relative orbit, e.g. S2C_20250619_ORB137."""
    m = re.search(r"(S2[A-D])_(\d{8})_.*?_(ORB\d{3})_", f["id"])
    return "_".join(m.groups()) if m else item_datetime(f).strftime("%Y%m%dT%H%M")


def group_passes(items, aoi_ll) -> pd.DataFrame:
    groups = {}
    for f in items:
        groups.setdefault(acquisition_key(f), []).append(f)
    rows = []
    for key, its in groups.items():
        foot = shape(its[0]["geometry"])
        for f in its[1:]:
            foot = foot.union(shape(f["geometry"]))
        rows.append(
            dict(
                acquisition=key,
                datetime=item_datetime(its[0]),
                n_tiles=len(its),
                coverage=foot.intersection(aoi_ll).area / aoi_ll.area,
                items=its,
            )
        )
    return pd.DataFrame(rows, columns=["acquisition", "datetime", "n_tiles", "coverage", "items"])


# ---------------------------------------------------------------- reading
def target_grid(bounds, res=RESOLUTION):
    """North-up grid snapped to multiples of `res` covering `bounds` -> (transform, width, height)."""
    x0, y0 = math.floor(bounds[0] / res) * res, math.floor(bounds[1] / res) * res
    x1, y1 = math.ceil(bounds[2] / res) * res, math.ceil(bounds[3] / res) * res
    return Affine(res, 0, x0, 0, -res, y1), int(round((x1 - x0) / res)), int(round((y1 - y0) / res))


def read_mosaic(hrefs, indexes, crs, transform, width, height) -> np.ndarray:
    """Bands from one or more COGs on one grid (nearest neighbour); no data -> NaN; first valid item wins."""
    out = None
    for href in hrefs:
        with rasterio.open(href) as src:
            nod = src.nodata if src.nodata is not None else 0
            with WarpedVRT(
                src,
                crs=crs,
                transform=transform,
                width=width,
                height=height,
                resampling=Resampling.nearest,
                src_nodata=nod,
                nodata=nod,
            ) as vrt:
                a = vrt.read(indexes).astype("float32")
        a[a == nod] = np.nan
        out = a if out is None else np.where(np.isnan(out), a, out)
    return out


def read_cloud_mosaic(hrefs, crs, transform, width, height) -> np.ndarray:
    """Union of the ARD cloud masks (value > 0 = cloud) on the grid."""
    cloud = np.zeros((height, width), bool)
    for href in hrefs:
        with rasterio.open(href) as src:
            with WarpedVRT(
                src, crs=crs, transform=transform, width=width, height=height, resampling=Resampling.nearest
            ) as vrt:
                c, nod = vrt.read(1), vrt.nodata
        cloud |= (c > 0) & ((c != nod) if nod not in (None, 0) else True)
    return cloud


def aoi_cloud_fraction(items, aoi_r, crs, res=100.0) -> float:
    hrefs = [f["assets"]["cloud"]["href"] for f in items if "cloud" in f["assets"]]
    if not hrefs:
        return float("nan")
    tr, w, h = target_grid(aoi_r.total_bounds, res)
    inside = ~rasterio.features.geometry_mask(list(aoi_r.geometry), (h, w), tr, all_touched=True)
    with rasterio.Env(**GDAL_ENV):
        return float(read_cloud_mosaic(hrefs, crs, tr, w, h)[inside].mean())


def band_indexes(item, bands):
    assets_bands = item["assets"]["cog"].get("eo:bands") or item["assets"]["cog"].get("bands") or []
    names = [b.get("name") for b in assets_bands] or DEFAULT_BAND_ORDER
    lookup = {n.upper(): i + 1 for i, n in enumerate(names)}
    return [lookup[b.upper()] for b in bands]


def normalised_difference(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """(a - b) / (a + b), with NaN wherever it is undefined."""
    with np.errstate(divide="ignore", invalid="ignore"):
        v = (a - b) / (a + b)
    v[~np.isfinite(v)] = np.nan
    return v


def ndvi(red: np.ndarray, nir: np.ndarray) -> np.ndarray:
    return normalised_difference(nir, red)


def ndii(nir08: np.ndarray, swir16: np.ndarray) -> np.ndarray:
    return normalised_difference(nir08, swir16)


def load_layers(items, gdf_r, crs):
    """Bands + cloud mask over `gdf_r`'s extent -> reflectance and index layers (NaN = invalid) and the grid."""
    tr, w, h = target_grid(gdf_r.total_bounds)
    cogs = [f["assets"]["cog"]["href"] for f in items]
    clouds = [f["assets"]["cloud"]["href"] for f in items if "cloud" in f["assets"]]
    with rasterio.Env(**GDAL_ENV):
        raw = read_mosaic(cogs, band_indexes(items[0], BANDS), crs, tr, w, h)
        cloud = read_cloud_mosaic(clouds, crs, tr, w, h) if clouds else np.zeros((h, w), bool)
    refl = raw / (10000.0 if np.nanmax(raw) > 1.5 else 1.0)  # ARD reflectance is stored x 10000
    refl[:, cloud] = np.nan
    layers = {b: np.ascontiguousarray(refl[i]) for i, b in enumerate(BANDS)}
    for name, (a, b) in INDICES.items():
        layers[name] = normalised_difference(layers[a], layers[b])
    return layers, tr


# ---------------------------------------------------------------- statistics
def hex_stats(gdf_r, layers, tr, crs) -> pd.DataFrame:
    """Coverage-weighted statistics per hexagon: hex_id, n_valid, <band>_<stat>."""
    h, w = next(iter(layers.values())).shape
    xmin, ymax = tr.c, tr.f
    srcs = [
        NumPyRasterSource(a, xmin, ymax + h * tr.e, xmin + w * tr.a, ymax, name=b, srs_wkt=crs.to_wkt())
        for b, a in layers.items()
    ]
    ops = ["count"] + [{"std": "stdev"}.get(s, s) for s in STATS]
    df = exact_extract(srcs, gdf_r[["hex_id", "geometry"]], ops, include_cols=["hex_id"], output="pandas")
    df.columns = [c.replace("_stdev", "_std") for c in df.columns]
    df = df.rename(columns={"NDVI_count": "n_valid"}).drop(columns=[f"{b}_count" for b in ALL_BANDS if b != "NDVI"])
    stat_cols = [c for c in df.columns if c not in ("hex_id", "n_valid")]
    df.loc[df.n_valid == 0, stat_cols] = np.nan
    return df


def quality(df: pd.DataFrame) -> np.ndarray:
    return np.select(
        [(df.valid_frac >= MIN_VALID_FRAC) & (df.n_valid >= MIN_VALID_PIXELS), df.n_valid > 0],
        ["good", "partial"],
        "no_data",
    )


def compute_with_fill(hex_r, passes: pd.DataFrame, crs):
    """Statistics from the clearest pass, then gap-filling from the next passes. Returns (result, log)."""
    area_px = pd.Series((hex_r.geometry.area / RESOLUTION**2).values, index=hex_r.hex_id)
    result, log = None, []
    for p in passes.itertuples():
        todo = hex_r if result is None else hex_r[hex_r.hex_id.isin(result.loc[result.quality != "good", "hex_id"])]
        if todo.empty:
            break
        layers, tr = load_layers(p.items, todo, crs)
        st = hex_stats(todo, layers, tr, crs)
        del layers
        st["valid_frac"] = np.clip(st.n_valid / area_px.loc[st.hex_id].values, 0, 1)
        st["quality"] = quality(st)
        st.insert(1, "acquisition", p.acquisition)
        st.insert(2, "acq_date", p.datetime.date().isoformat())
        if result is None:
            result = st
        else:
            cur, new = result.set_index("hex_id"), st.set_index("hex_id")
            better = new.index[new.valid_frac.values > cur.loc[new.index, "valid_frac"].values]
            cur.loc[better, new.columns] = new.loc[better]
            result = cur.reset_index()
        counts = result.quality.value_counts()
        log.append(
            dict(
                acquisition=p.acquisition,
                cloud_pct=None if pd.isna(p.aoi_cloud_pct) else round(float(p.aoi_cloud_pct), 2),
                hexagons_processed=int(len(todo)),
                **{q: int(counts.get(q, 0)) for q in ("good", "partial", "no_data")},
            )
        )
        logger.info(f"Pass {p.acquisition}: {len(todo)} hexagons processed -> {log[-1]}")
    cols = ["hex_id", "acquisition", "acq_date", "quality", "valid_frac", "n_valid"] + [
        f"{b}_{s}" for b in ALL_BANDS for s in STATS
    ]
    return result[cols], log


def ndvi_raster(hex_r, result, crs):
    """Mean NDVI burned into each hexagon (float32, NaN outside hexagons and where there is no value)."""
    tr, w, h = target_grid(hex_r.total_bounds)
    values = hex_r[["hex_id", "geometry"]].merge(result[["hex_id", "NDVI_mean"]], on="hex_id")
    values = values[values.NDVI_mean.notna()]
    arr = np.full((h, w), np.nan, dtype="float32")
    if len(values):
        arr = rasterio.features.rasterize(
            zip(values.geometry, values.NDVI_mean.astype("float32")),
            out_shape=(h, w),
            transform=tr,
            fill=np.nan,
            all_touched=False,
            dtype="float32",
        )
    return arr, tr


# ---------------------------------------------------------------- run
def run(inputs: WorkflowInputs, output_dir: Path) -> OutputSpec:
    params = inputs.params
    if not params.get("hex_url"):
        raise ValueError("The hex_url input is required: a URL to the hexagon grid")
    start_date = params.get("start_date") or DEFAULT_START_DATE
    end_date = params.get("end_date") or DEFAULT_END_DATE
    id_col = params.get("hex_id_col") or DEFAULT_HEX_ID_COL

    hexes = load_hexagons(params["hex_url"], id_col)
    hex_ll = hexes.to_crs(4326)
    aoi_ll = hex_ll.union_all()
    logger.info(f"{len(hexes)} hexagons, extent {np.round(aoi_ll.bounds, 4)}")

    # Rank passes by cloud over the hexagons
    items = stac_search(STAC_URL, COLLECTION, aoi_ll.bounds, start_date, end_date)
    passes = group_passes(items, aoi_ll)
    passes = passes[passes.coverage >= MIN_COVERAGE].sort_values("datetime", ascending=False)
    passes = passes.head(MAX_CLOUD_CHECKS).copy()
    if passes.empty:
        raise RuntimeError(
            f"No {COLLECTION} pass between {start_date} and {end_date} covers {MIN_COVERAGE:.0%} of the hexagons"
        )
    with rasterio.Env(**GDAL_ENV), rasterio.open(passes.iloc[0]["items"][0]["assets"]["cog"]["href"]) as src:
        crs = src.crs
    aoi_r = gpd.GeoDataFrame(geometry=[aoi_ll], crs=4326).to_crs(crs)
    with ThreadPoolExecutor(CHECK_THREADS) as pool:
        fracs = list(pool.map(lambda its: aoi_cloud_fraction(its, aoi_r, crs), passes["items"]))
    passes["aoi_cloud_pct"] = 100 * np.array(fracs, dtype=float)
    passes = passes.sort_values("aoi_cloud_pct", na_position="last").reset_index(drop=True)
    logger.info(f"Cloud over hexagons per pass:\n{passes.drop(columns='items').to_string()}")

    main_dt = passes.datetime.iloc[0]
    near = passes.iloc[1:]
    near = near[(near.datetime - main_dt).abs() <= pd.Timedelta(days=FILL_MAX_DAYS)]
    use = pd.concat([passes.iloc[[0]], near.head(MAX_PASSES - 1)])

    # Statistics
    hex_r = hexes.to_crs(crs)
    result, log = compute_with_fill(hex_r, use, crs)

    # Outputs
    main_pass = use.iloc[0]
    item_id = f"hex-stats_{main_pass.acquisition}"
    parquet = output_dir / f"{item_id}.parquet"
    out = hexes.merge(result, on="hex_id", how="left")
    out["acq_date"] = pd.to_datetime(out["acq_date"])
    out.to_parquet(parquet, index=False)

    arr, tr = ndvi_raster(hex_r, result, crs)
    cog = write_cog(output_dir / f"{item_id}_ndvi_mean.tif", arr, crs, tr, nodata=float("nan"))

    quality_counts = {q: int(n) for q, n in result.quality.value_counts().items()}
    meta = dict(
        workflow="hex-stats",
        params=dict(hex_url=params["hex_url"], start_date=start_date, end_date=end_date, hex_id_col=id_col),
        collection=COLLECTION,
        engine="exactextract (coverage-weighted)",
        hexagons=len(hexes),
        bands=ALL_BANDS,
        indices={name: f"({a} - {b}) / ({a} + {b})" for name, (a, b) in INDICES.items()},
        stats=STATS,
        passes=[
            dict(
                acquisition=r.acquisition,
                datetime=r.datetime.isoformat(),
                cloud_pct=None if pd.isna(r.aoi_cloud_pct) else round(float(r.aoi_cloud_pct), 2),
                items=[f["id"] for f in r.items],
            )
            for r in use.itertuples()
        ],
        quality_rule=dict(min_valid_frac=MIN_VALID_FRAC, min_valid_pixels=MIN_VALID_PIXELS),
        quality_counts=quality_counts,
        pass_log=log,
        units="reflectance 0-1; NDVI and NDII -1..1; n_valid = valid pixels (coverage-weighted)",
    )
    meta_path = output_dir / f"{item_id}_metadata.json"
    meta_path.write_text(json.dumps(meta, indent=2, default=str))

    return OutputSpec(
        collection=CollectionSpec(
            id="hex-stats",
            title="Hexagon statistics (Sentinel-2 ARD)",
            description=(
                "Per-hexagon statistics (mean, std, min, max, median) of all ten Sentinel-2 ARD bands, NDVI "
                "(B08, B04) and NDII (B8A, B11) from the clearest pass over the grid, with cloudy hexagons filled "
                "from nearby passes. "
                "The table is a GeoParquet asset; the map shows mean NDVI per hexagon."
            ),
            keywords=["sentinel-2", "ndvi", "ndii", "zonal statistics", "hexagons"],
            renders=RENDERS,
        ),
        items=[
            ItemSpec(
                id=item_id,
                source_item=main_pass["items"][0],
                assets={
                    "data": RasterAsset(
                        cog,
                        bands=[{"name": "ndvi_mean", "description": "Mean NDVI of the hexagon"}],
                        title="Mean NDVI per hexagon",
                    ),
                    "table": FileAsset(
                        parquet,
                        "application/vnd.apache.parquet",
                        title="Statistics per hexagon (GeoParquet)",
                    ),
                    "metadata": FileAsset(meta_path, "application/json", title="Run metadata", roles=("metadata",)),
                },
                extra_properties={
                    "hexstats:hexagons": len(hexes),
                    "hexstats:quality_counts": quality_counts,
                    "hexstats:acquisitions": [r.acquisition for r in use.itertuples()],
                    "hexstats:source_items": [f["id"] for r in use.itertuples() for f in r.items],
                    "hexstats:hex_url": params["hex_url"],
                },
            )
        ],
    )
