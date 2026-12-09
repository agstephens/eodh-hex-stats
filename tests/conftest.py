import copy
import json
import math
from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from shapely.geometry import Polygon, box

import workflow
from eodh_workflow.testing import NODATA_COLUMNS, stage_item

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def input_item(request) -> dict:
    """
    One real item from the input collection. Its assets are replaced by synthetic rasters when staged.

    The template's helper tests (tests/helpers/, not edited) are written against the template's
    example item, and so is the template's fetch-mode pattern (test_fetch_mode.py), so they get
    that item; every other test gets this workflow's real item.
    """
    template_tests = "helpers" in request.path.parts or request.path.name == "test_fetch_mode.py"
    name = "template_example_item.json" if template_tests else "input_item.json"
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def staged(tmp_path, input_item) -> Path:
    """A directory laid out the way ADES stage-in writes it, for `input_item`."""
    return stage_item(input_item, tmp_path / "staged")


# ---------------------------------------------------------------- fetch-mode fakes
def _set_cloud(path: Path, blob=None):
    """Rewrite a staged cloud mask: 0 everywhere, 1 inside `blob` = (x, y, radius) in map units."""
    with rasterio.open(path, "r+") as dst:
        h, w = dst.height, dst.width
        arr = np.zeros((h, w), dst.dtypes[0])
        if blob:
            cx, cy, r = blob
            rows, cols = np.mgrid[0:h, 0:w]
            tr = dst.transform
            xs, ys = tr.c + (cols + 0.5) * tr.a, tr.f + (rows + 0.5) * tr.e  # pixel centres
            arr[(xs - cx) ** 2 + (ys - cy) ** 2 < r**2] = 1
        dst.nodata = None
        dst.write(arr, 1)


def make_pass(staged_dir: Path, input_item: dict, date: str, orbit: str, blob=None) -> dict:
    """A catalogue item for one fake pass: the staged synthetic tile with absolute hrefs and its own cloud mask."""
    src_dir = staged_dir / input_item["id"]
    item = copy.deepcopy(input_item)
    item["id"] = item["id"].replace("20250619", date.replace("-", "")).replace("ORB137", orbit)
    item["properties"]["datetime"] = f"{date}T11:06:41Z"
    pass_dir = staged_dir.parent / f"pass_{date}"
    pass_dir.mkdir(exist_ok=True)
    for key in ("cog", "cloud"):
        target = pass_dir / f"{key}.tif"
        target.write_bytes((src_dir / f"{key}.tif").read_bytes())
        item["assets"][key]["href"] = str(target)
    _set_cloud(pass_dir / "cloud.tif", blob)
    with rasterio.open(pass_dir / "cog.tif") as src:
        foot = gpd.GeoSeries([box(*src.bounds)], crs=src.crs).to_crs(4326).iloc[0]
    item["geometry"] = foot.__geo_interface__
    item["bbox"] = list(foot.bounds)
    item["assets"] = {k: item["assets"][k] for k in ("cog", "cloud")}
    return item


def make_hexagons(path: Path, staged_dir: Path, input_item: dict, radius=50.0, margin=400.0) -> gpd.GeoDataFrame:
    """Flat-topped hexagons inside the synthetic raster (clear of its nodata columns), saved in EPSG:4326."""
    with rasterio.open(staged_dir / input_item["id"] / "cog.tif") as src:
        crs, (x0, y0, x1, y1) = src.crs, src.bounds
    x0 += NODATA_COLUMNS * 10 + margin
    y0, x1, y1 = y0 + margin, x1 - margin, y1 - margin
    ang = np.deg2rad(np.arange(0, 360, 60))
    polys = []
    dy = math.sqrt(3) * radius
    for i, cx in enumerate(np.arange(x0 + radius, x1 - radius, 1.5 * radius)):
        for cy in np.arange(y0 + radius + (dy / 2 if i % 2 else 0), y1 - radius, dy):
            polys.append(Polygon(zip(cx + radius * np.cos(ang), cy + radius * np.sin(ang))))
    gdf = gpd.GeoDataFrame({"identifier": [f"RPA{i:06d}" for i in range(len(polys))]}, geometry=polys, crs=crs)
    gdf.to_crs(4326).to_file(path, driver="GPKG")
    return gdf


@pytest.fixture
def raster_centre(staged, input_item):
    with rasterio.open(staged / input_item["id"] / "cog.tif") as src:
        b = src.bounds
    return (b.left + b.right) / 2, (b.bottom + b.top) / 2


@pytest.fixture
def hex_file(tmp_path, staged, input_item) -> Path:
    path = tmp_path / "hexagons.gpkg"
    make_hexagons(path, staged, input_item)
    return path


@pytest.fixture
def fake_catalogue(monkeypatch, staged, input_item):
    """Replace the STAC search with a list of fake passes. Call it with the items to return."""

    def install(items):
        monkeypatch.setattr(workflow, "stac_search", lambda *args, **kwargs: items)
        return items

    return install


@pytest.fixture
def clear_catalogue(fake_catalogue, staged, input_item):
    """One fully clear pass."""
    return fake_catalogue([make_pass(staged, input_item, "2025-06-19", "ORB137")])
