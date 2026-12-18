# hex-stats: hexagon statistics from Sentinel-2 ARD on the EO DataHub

An EO DataHub Workflow Runner (ADES) workflow that computes per-hexagon Sentinel-2 statistics from the EODH
`sentinel2_ard` collection. Built from the [eodh-workflow-starter](https://github.com/EO-DataHub/eodh-workflow-starter)
template; [AGENTS.md](AGENTS.md) describes the conversion rules and checks.

## What a job does

1. Downloads the hexagon grid from `hex_url` (GeoPackage, GeoParquet or GeoJSON, any CRS).
2. Searches `sentinel2_ard` between `start_date` and `end_date`, groups the tiles of each satellite pass, keeps passes
   that cover at least 98 % of the grid, and ranks them by cloud **over the hexagons** (from each item's `cloud` mask).
3. Computes coverage-weighted statistics for every hexagon with [exactextract](https://isciences.github.io/exactextract/)
   from the clearest pass.
4. Recomputes hexagons that are not `good` from up to two more passes within 30 days, keeping a new result only when it
   covers more of the hexagon. Each hexagon's statistics come from one date, which is recorded.
5. Writes the outputs below as one STAC item in a new collection for each run.

## Inputs

| Input | Required | Default | Meaning |
|---|---|---|---|
| `hex_url` | yes | — | HTTPS URL of the hexagon grid, e.g. a file under your workspace's `public/` folder |
| `start_date` | no | `2025-05-01` | First date to search (YYYY-MM-DD) |
| `end_date` | no | `2025-08-31` | Last date to search (YYYY-MM-DD) |
| `hex_id_col` | no | `identifier` | Column holding a unique id for each hexagon (row number if missing) |

Fixed in `src/workflow.py`: all ten ARD bands (B02, B03, B04, B05, B06, B07, B08, B8A, B11, B12), NDVI = (B08 − B04) / (B08 + B04)
and NDII = (B8A − B11) / (B8A + B11); statistics mean, std, min, max, median for each; quality `good` =
at least 80 % of the hexagon's area valid and at least 10 valid pixels; up to 3 passes within 30 days.

## Outputs (one item, id `hex-stats_<pass>`, e.g. `hex-stats_S2C_20250619_ORB137`)

| Asset | File | Contents |
|---|---|---|
| `table` | `<item>.parquet` | GeoParquet, one row per hexagon: `hex_id`, geometry (input CRS), `acquisition`, `acq_date`, `quality` (`good` / `partial` / `no_data`), `valid_frac`, `n_valid`, and `<band>_<stat>` (60 columns) for the ten bands (reflectance 0–1), NDVI and NDII, e.g. `B11_median`, `NDII_mean` |
| `data` | `<item>_ndvi_mean.tif` | COG, float32, NaN nodata: each hexagon filled with its mean NDVI. The map viewer shows it stretched 0–1 with the `rdylgn` colour map |
| `metadata` | `<item>_metadata.json` | Parameters, passes used (item ids, cloud %), quality rule and counts, per-pass log |

The item's properties also list the passes and source items used (`hexstats:*`). The map viewer cannot display the
GeoParquet table itself; download it from the job results.

## Run a job from a notebook

```python
import pyeodh

client = pyeodh.Client(base_url="https://eodatahub.org.uk", username="<workspace>", token="<api key>")
ades = client.get_ades()
ades.deploy_process(cwl_url="https://raw.githubusercontent.com/agstephens/eodh-hex-stats/main/cwl/workflow.cwl")
job = ades.get_process("hex-stats").execute(
    {
        "hex_url": "https://<workspace>.eodatahub-workspaces.org.uk/files/workspaces-eodhp/public/<path>/hexagons.gpkg",
        "start_date": "2025-05-01",
        "end_date": "2025-08-31",
    }
)
```

To put a grid at a public URL from the Notebook Service:

```python
import os, boto3

ws = os.environ["WORKSPACE"]
boto3.client("s3").upload_file("hexagons.gpkg", "workspaces-eodhp", f"{ws}/public/hex-stats/hexagons.gpkg")
print(f"https://{ws}.eodatahub-workspaces.org.uk/files/workspaces-eodhp/public/hex-stats/hexagons.gpkg")
```

## Benchmark many months from anywhere (e.g. JASMIN)

`scripts/hex_stats_benchmark.py` runs one job per month on the Hub, keeps up to `--max-parallel` (default 10)
running, and writes a report. See `python scripts/hex_stats_benchmark.py --help` for everything.

```bash
pip install -r scripts/requirements.txt          # in a virtual environment; credentials in .env (EODH_TOKEN, EODH_API_KEY)
python scripts/hex_stats_benchmark.py run --months 2025-06:2025-07 --sample --dry-run   # what would run
python scripts/hex_stats_benchmark.py run --months 2025-06:2025-07 --sample             # 2 jobs, 95 hexagons
python scripts/hex_stats_benchmark.py run --months 2020-01:2026-11 --combine --data-dir /gws/<gws>/hex-stats
python scripts/hex_stats_benchmark.py resume --jobs-file benchmark_<time>/jobs.json      # after an interruption
python scripts/hex_stats_benchmark.py balance                                           # credits now, usage today
```

**Load test.** `--max-parallel all` submits every month at once. The report gains a page showing how many jobs
were running and waiting through the run, and the wait from submission to start. Failed jobs' logs are
downloaded to `failed_logs/`, and the report gives each failure's cause (no pass in the catalogue, a network
error reading from CEDA, a failure before the workflow code ran, ...).

**Grids.** `--grid crome` (default, 23,890 hexagons, Windsor–Heathrow–Staines), `--grid chilterns` (24,990
hexagons, Wendover and the Vale of Aylesbury) or `--sample`. `scripts/make_hex_grid.py` makes others: 50 m
hexagons in British National Grid, saved in WGS84 with an `identifier` column. The Chilterns grid:

```bash
python scripts/make_hex_grid.py --origin 481000 200000 --cols 170 --rows 147 --prefix CHIL \
    --out chilterns_hexagons.gpkg
```

Each run folder holds `report.pdf` (what ran, total elapsed time, min/mean/median/max job run time, charts, a
job timeline, every job, and every failure or problem), `benchmark.csv`, `outputs.csv` (every job's output
URLs) and `jobs.json`. `--combine` streams all months' tables into one Parquet file (with a `month` column)
plus `hexagons.parquet` for the geometry; above 500 MB it is only written to a `--data-dir` outside your home
directory.

**Credits.** `run` reads the workspace's credit balance and its usage per SKU before it submits anything.
When the jobs have finished, it waits until 15 minutes after the last one (`--ledger-wait`), because the
Hub's ledger takes about 10 minutes to catch up. It then reads both again. The report gives the credits
used (the fall in balance), per job, per 1,000 hexagon-months and per SKU (compute, storage, data transfer).
`accounting.csv` holds the same per-SKU figures. The readings cover the whole workspace, so anything else
running in it during the benchmark is counted too. If the wait is interrupted, `collect` takes the second
reading.

## Development

Prerequisites: [uv](https://docs.astral.sh/uv/), and Docker with `buildx` for `make check-docker`.

```bash
make install        # dependencies and pre-commit hooks
make check          # levels 1-4: lint, unit and end-to-end tests on a faked catalogue, CWL validation
make check-docker   # level 5: the image through cwltool against the real catalogue
```

`make check-docker` runs a real (small) job, so it needs network access and a small grid at a public URL. Upload
`tests/fixtures/check_hexagons.gpkg` (95 hexagons near Staines) with the snippet above to
`public/hex-stats/check_hexagons.gpkg` in the `ag-ncas-ws1` workspace, or pass another URL:
`make check-docker HEX_URL=https://...`.

Tests fake the catalogue: `tests/conftest.py` turns the staged fixture item (a real `sentinel2_ard` item with synthetic
rasters) into fake passes with chosen cloud masks, and replaces `workflow.stac_search`. The template's own helper tests
and its fetch-mode pattern test use `tests/fixtures/template_example_item.json`, the item they were written for.

## Release

See [AGENTS.md § Release](AGENTS.md#7-release): `make bump VERSION=x.y.z`, merge, tag `vx.y.z`, push the tag; then make
the `ghcr.io/agstephens/eodh-hex-stats` package public. Push the image before deploying the CWL.
