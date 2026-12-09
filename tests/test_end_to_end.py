"""
Level 3: run the real entrypoint (src/main.py) with the job's params, on a faked catalogue,
then check the output directory against every rule the Hub depends on.
"""

import pystac

import main
from eodh_workflow import output_problems


def _run(hex_file, output_dir):
    main.main(
        [
            f"--output_dir={output_dir}",
            f"--hex_url={hex_file}",
            "--start_date=2025-06-01",
            "--end_date=2025-07-31",
            "--hex_id_col=identifier",
        ]
    )
    assert output_problems(output_dir) == []
    catalog = pystac.Catalog.from_file(str(output_dir / "catalog.json"))
    return catalog, next(catalog.get_children())


def test_output_is_valid_and_renderable(hex_file, tmp_path, clear_catalogue):
    _, collection = _run(hex_file, tmp_path / "out")
    item = next(collection.get_items())
    assert item.properties["eodh:source_item_id"] == clear_catalogue[0]["id"]
    assert item.properties["renders"] == collection.extra_fields["renders"]
    assert set(item.assets) == {"data", "table", "metadata"}
    assert item.assets["table"].media_type == "application/vnd.apache.parquet"


def test_each_run_gets_its_own_collection(hex_file, tmp_path, clear_catalogue):
    first_catalog, first = _run(hex_file, tmp_path / "first")
    second_catalog, second = _run(hex_file, tmp_path / "second")
    assert first_catalog.id == second_catalog.id
    assert first.id != second.id
