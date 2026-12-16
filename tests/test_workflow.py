"""Level 2: unit tests for run() and the functions it calls, with the catalogue faked by staged synthetic tiles."""

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.features import geometry_mask

import workflow
from conftest import make_pass
from eodh_workflow import WorkflowInputs


def _run(tmp_path, hex_file, **params):
    out = tmp_path / "out"
    out.mkdir()
    spec = workflow.run(WorkflowInputs(params={"hex_url": str(hex_file), **params}), out)
    item = spec.items[0]
    table = gpd.read_parquet(item.assets["table"].path)
    return spec, item, table


def _expected(hex_file, staged, input_item):
    """Pixel-centre means of every synthetic band, NDVI and NDII per hexagon, computed independently of exactextract."""
    with rasterio.open(staged / input_item["id"] / "cog.tif") as src:
        bands = {name: src.read(i + 1).astype("float64") / 10000 for i, name in enumerate(workflow.BANDS)}
        hexes = gpd.read_file(hex_file).to_crs(src.crs)
        tr, shape = src.transform, (src.height, src.width)
    with np.errstate(divide="ignore", invalid="ignore"):  # 0/0 in the synthetic nodata columns
        bands["NDVI"] = (bands["B08"] - bands["B04"]) / (bands["B08"] + bands["B04"])
        bands["NDII"] = (bands["B08A"] - bands["B11"]) / (bands["B08A"] + bands["B11"])
    rows = []
    for ident, geom in zip(hexes.identifier, hexes.geometry):
        inside = ~geometry_mask([geom], shape, tr)
        rows.append(dict(hex_id=ident, **{name: arr[inside].mean() for name, arr in bands.items()}))
    return pd.DataFrame(rows).set_index("hex_id")


# ---------------------------------------------------------------- small functions
def test_ndii_uses_nir_narrow_and_swir16():
    nir08 = np.array([0.30, 0.10], dtype="float32")
    swir16 = np.array([0.10, 0.30], dtype="float32")
    assert workflow.ndii(nir08, swir16) == pytest.approx([0.5, -0.5])
    assert workflow.INDICES["NDII"] == ("B08A", "B11")


def test_all_ten_ard_bands_are_read(input_item):
    assert workflow.band_indexes(input_item, workflow.BANDS) == list(range(1, 11))


def test_ndvi_values_and_invalid():
    red = np.array([0.1, 0.0, np.nan], dtype="float32")
    nir = np.array([0.3, 0.0, 0.2], dtype="float32")
    out = workflow.ndvi(red, nir)
    assert out[0] == pytest.approx(0.5)
    assert np.isnan(out[1]) and np.isnan(out[2])


def test_acquisition_key_groups_tiles_of_one_pass(input_item):
    other_tile = {**input_item, "id": input_item["id"].replace("T30UXC", "T30UXB")}
    assert workflow.acquisition_key(input_item) == "S2C_20250619_ORB137"
    assert workflow.acquisition_key(other_tile) == workflow.acquisition_key(input_item)


def test_target_grid_snaps_outwards_to_10m():
    tr, w, h = workflow.target_grid((101.0, 205.0, 149.0, 251.0))
    assert (tr.c, tr.f, w, h) == (100.0, 260.0, 5, 6)


def test_band_indexes_follow_eo_bands(input_item):
    assert workflow.band_indexes(input_item, ["B02", "B04", "B08"]) == [1, 3, 7]


# ---------------------------------------------------------------- run()
def test_clear_pass_statistics_match_pixels(tmp_path, hex_file, staged, input_item, clear_catalogue):
    spec, item, table = _run(tmp_path, hex_file)
    expected = _expected(hex_file, staged, input_item)
    t = table.set_index("hex_id")

    assert len(table) == len(expected) and set(t.index) == set(expected.index)
    assert (t.quality == "good").all()
    assert t.acq_date.dt.strftime("%Y-%m-%d").eq("2025-06-19").all()
    # Coverage-weighted vs pixel-centre means differ only slightly on these smooth gradients
    assert np.allclose(t.B04_mean, expected.loc[t.index, "B04"], atol=2e-4)
    assert np.allclose(t.NDVI_mean, expected.loc[t.index, "NDVI"], atol=2e-3)
    assert t.NDVI_mean.between(0.6, 0.75).all()  # red ~500, nir ~3000 (x 10000) -> NDVI ~0.7
    assert np.allclose(t.NDII_mean, expected.loc[t.index, "NDII"], atol=2e-3)
    assert t.NDII_mean.between(0.4, 0.55).all()  # nir08 ~3000, swir16 ~1000 (x 10000) -> NDII ~0.5
    # Every band and both indices have all five statistics
    stat_cols = [f"{b}_{s}" for b in workflow.ALL_BANDS for s in workflow.STATS]
    assert len(stat_cols) == 60 and set(stat_cols) <= set(table.columns)
    assert table[stat_cols].notna().all().all()
    for band in workflow.BANDS:
        assert np.allclose(t[f"{band}_mean"], expected.loc[t.index, band], atol=2e-4), band
    # A 50 m hexagon is ~65 pixels
    assert t.n_valid.between(55, 75).all()
    assert t.valid_frac.between(0.95, 1.0).all()
    assert item.id == "hex-stats_S2C_20250619_ORB137"
    assert item.source_item["id"] == clear_catalogue[0]["id"]


def test_ndvi_raster_carries_each_hexagons_mean(tmp_path, hex_file, clear_catalogue):
    spec, item, table = _run(tmp_path, hex_file)
    with rasterio.open(item.assets["data"].path) as src:
        assert src.count == 1 and src.dtypes[0] == "float32" and np.isnan(src.nodata)
        assert src.overviews(1), "COG must have overviews"
        sample = table.to_crs(src.crs).sample(20, random_state=0)
        points = [(g.centroid.x, g.centroid.y) for g in sample.geometry]
        values = np.array([v[0] for v in src.sample(points)])
    assert np.allclose(values, sample.NDVI_mean.values, atol=1e-6)


def test_cloudy_hexagons_are_filled_from_the_next_pass(
    tmp_path, hex_file, staged, input_item, fake_catalogue, raster_centre
):
    cx, cy = raster_centre
    main = make_pass(staged, input_item, "2025-06-19", "ORB137", blob=(cx, cy, 600))  # small cloud in the centre
    fill = make_pass(staged, input_item, "2025-07-04", "ORB094", blob=(cx + 2400, cy + 2400, 1500))  # cloud elsewhere
    fake_catalogue([main, fill])
    spec, item, table = _run(tmp_path, hex_file)
    t = table.set_index("hex_id")

    centres = table.to_crs(27700).geometry.centroid
    under_cloud = ((centres.x - cx) ** 2 + (centres.y - cy) ** 2 < 450**2).values
    assert under_cloud.sum() > 10
    assert (table.acq_date[under_cloud].dt.strftime("%Y-%m-%d") == "2025-07-04").all()
    assert (table.acquisition[~under_cloud] == "S2C_20250619_ORB137").mean() > 0.9
    assert (t.quality == "good").mean() > 0.97
    assert item.extra_properties["hexstats:acquisitions"] == ["S2C_20250619_ORB137", "S2C_20250704_ORB094"]


def test_passes_too_far_apart_are_not_used_for_filling(
    tmp_path, hex_file, staged, input_item, fake_catalogue, raster_centre
):
    cx, cy = raster_centre
    main = make_pass(staged, input_item, "2025-06-19", "ORB137", blob=(cx, cy, 600))
    late = make_pass(staged, input_item, "2025-08-30", "ORB094", blob=(cx + 2400, cy + 2400, 1500))
    fake_catalogue([main, late])
    spec, item, table = _run(tmp_path, hex_file)
    assert set(table.acquisition) == {"S2C_20250619_ORB137"}
    assert (table.quality != "good").sum() > 10  # left as partial / no_data, not filled from 72 days later


def test_hex_id_column_parameter(tmp_path, hex_file, clear_catalogue):
    gdf = gpd.read_file(hex_file).rename(columns={"identifier": "cell"})
    renamed = tmp_path / "renamed.gpkg"
    gdf.to_file(renamed, driver="GPKG")
    _, _, table = _run(tmp_path, renamed, hex_id_col="cell")
    assert set(table.hex_id) == set(gdf.cell)


def test_no_covering_pass_is_an_error(tmp_path, hex_file, fake_catalogue):
    fake_catalogue([])
    with pytest.raises(RuntimeError, match="No sentinel2_ard pass"):
        _run(tmp_path, hex_file)


def test_hex_url_is_required(tmp_path):
    with pytest.raises(ValueError, match="hex_url"):
        workflow.run(WorkflowInputs(params={}), tmp_path)
