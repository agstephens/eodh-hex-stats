#!/usr/bin/env python
"""
Run and benchmark the EODH `hex-stats` workflow from the command line (e.g. on JASMIN).

Commands
--------
  deploy   Publish the workflow's CWL to your workspace on the Hub, or update it to WORKFLOW_VERSION.
  run      Run one job per month, keeping up to --max-parallel jobs running, then summarise and plot.
  resume   Carry on an interrupted `run` from its jobs.json: re-attach to its jobs, submit the months
           not yet submitted, wait, then summarise.
  collect  Re-summarise the jobs of an earlier run from its jobs.json, without submitting anything.
  show     Map the outputs (mean-NDVI raster and quality per hexagon) of one job.

Examples
--------
  python hex_stats_benchmark.py run --months 2020-01:2026-11
  python hex_stats_benchmark.py run --months 2020-01:2026-11 --max-parallel 5
  python hex_stats_benchmark.py run --months 2025-04 2025-07 2025-10 --max-parallel 1
  python hex_stats_benchmark.py resume --jobs-file benchmark_20261216T120000Z/jobs.json
  python hex_stats_benchmark.py collect --jobs-file benchmark_20261216T120000Z/jobs.json
  python hex_stats_benchmark.py show --job-id 2cb8f732-f3f0-11f1-962e-26592a8af9d1

`run` and `resume` first make sure the Hub has hex-stats at WORKFLOW_VERSION, deploying or updating it
if needed (skip with --no-deploy). Long runs: start them inside `screen` or `tmux`, or with `nohup`, so
they survive a dropped connection; if they stop anyway, `resume` picks up where they left off.

Credentials (environment variables, or a .env file in the working directory)
--------------------------------------------------------------------------------
  EODH_TOKEN        Token for the Hub API (deploying, submitting and checking jobs).
  EODH_API_KEY      DataHub API key for downloading results over HTTPS
                    (Workspaces > Credentials > DataHub API Key). Defaults to EODH_TOKEN.
  EODH_WORKSPACE    Workspace name (default: ag-ncas-ws1).
  For --fetch s3: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN from
                    Workspaces > Credentials > S3 Token (temporary keys).

Requirements: pip install -r requirements.txt  (pyeodh, python-dotenv, pandas, geopandas, pyarrow,
matplotlib, rasterio, requests; boto3 for --fetch s3)
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # no display on JASMIN: figures are saved as PNG files

import geopandas as gpd  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import requests  # noqa: E402

log = logging.getLogger("hex-stats")

# ---------------------------------------------------------------------------------------------- settings
HUB_URL = "https://eodatahub.org.uk"
PROCESS_ID = "hex-stats"
WORKFLOW_VERSION = "0.2.0"
CWL_URL = f"https://raw.githubusercontent.com/agstephens/eodh-hex-stats/v{WORKFLOW_VERSION}/cwl/workflow.cwl"
BUCKET = "workspaces-eodhp"
DEFAULT_WORKSPACE = "ag-ncas-ws1"
DEFAULT_GRID = "public/hex-stats/T2AT_CROME2020_WGS84.gpkg"
DEFAULT_MAX_PARALLEL = 10  # ADES jobs running at once
DONE = ("successful", "failed", "dismissed")
MAX_SUBMIT_ATTEMPTS = 3  # a month whose submission keeps failing is recorded as not submitted
QUALITY_COLOURS = {"good": "#257de0", "partial": "#f47230", "no_data": "#c8c8c8"}


def workspace_url(workspace: str, path: str) -> str:
    """HTTPS URL of a file in the workspace object store."""
    return f"https://{workspace}.eodatahub-workspaces.org.uk/files/{BUCKET}/{path.lstrip('/')}"


# ---------------------------------------------------------------------------------------------- the Hub
def connect(workspace: str, token: str):
    """Return the Hub's workflow runner (ADES) client for a workspace."""
    import pyeodh

    client = pyeodh.Client(base_url=HUB_URL, username=workspace, token=token)
    return client.get_ades()


def ensure_deployed(ades, cwl_url: str = CWL_URL, version: str = WORKFLOW_VERSION, force: bool = False) -> None:
    """Deploy the workflow if it is missing; update it if the Hub has another version (or `force`)."""
    if PROCESS_ID not in [p.id for p in ades.get_processes()]:
        ades.deploy_process(cwl_url=cwl_url)
        log.info(f"Deployed '{PROCESS_ID}' {version} from {cwl_url}")
        return
    process = ades.get_process(PROCESS_ID)
    deployed = getattr(process, "version", None)
    if deployed == version and not force:
        log.info(f"'{PROCESS_ID}' {version} is already deployed")
        return
    process.update(cwl_url=cwl_url)
    log.info(f"Updated '{PROCESS_ID}' from {deployed or 'an unknown version'} to {version}")


def submit(ades, hex_url: str, start: str, end: str):
    return ades.get_process(PROCESS_ID).execute({"hex_url": hex_url, "start_date": start, "end_date": end})


# ---------------------------------------------------------------------------------------------- months
@dataclass(frozen=True)
class Window:
    label: str  # e.g. 2025-04
    start: str  # YYYY-MM-DD
    end: str  # YYYY-MM-DD


def parse_months(specs: list[str]) -> list[Window]:
    """'2025-04', or a range '2025-04:2025-09' -> one Window per calendar month, in order, no repeats."""
    periods: list[pd.Period] = []
    for spec in specs:
        first, _, last = spec.partition(":")
        periods += list(pd.period_range(first, last or first, freq="M"))
    unique = sorted(set(periods))
    return [Window(str(p), p.start_time.strftime("%Y-%m-%d"), p.end_time.strftime("%Y-%m-%d")) for p in unique]


# ---------------------------------------------------------------------------------------------- the job record
class JobRecord:
    """jobs.json: the run's grid, every month planned, and the job id of each month submitted so far.

    It is rewritten after every submission, so `resume` and `collect` can carry on from it.
    """

    def __init__(self, path: Path, hex_url: str, windows: list[Window], submitted: dict | None = None):
        self.path, self.hex_url, self.windows = path, hex_url, windows
        self.submitted = submitted or {}  # month label -> job id

    @classmethod
    def load(cls, path: Path) -> JobRecord:
        data = json.loads(path.read_text())
        # older files hold only "jobs": {label: {job_id, start, end}}
        months = data.get("months") or [
            {"label": label, "start": info["start"], "end": info["end"]} for label, info in data["jobs"].items()
        ]
        windows = [Window(m["label"], m["start"], m["end"]) for m in months]
        submitted = {label: info["job_id"] for label, info in data.get("jobs", {}).items()}
        return cls(path, data["hex_url"], windows, submitted)

    def save(self) -> None:
        by_label = {w.label: w for w in self.windows}
        data = {
            "hex_url": self.hex_url,
            "workflow_version": WORKFLOW_VERSION,
            "months": [{"label": w.label, "start": w.start, "end": w.end} for w in self.windows],
            "jobs": {
                label: {"job_id": jid, "start": by_label[label].start, "end": by_label[label].end}
                for label, jid in self.submitted.items()
            },
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)  # never leave a half-written file behind

    def pending(self) -> list[Window]:
        return [w for w in self.windows if w.label not in self.submitted]


# ---------------------------------------------------------------------------------------------- running jobs
def safe_refresh(job) -> None:
    """Refresh a job's status; a failed request is logged and retried at the next poll."""
    try:
        job.refresh()
    except Exception as e:  # network blips must not stop a long benchmark
        log.warning(f"Could not refresh job {job.id} ({e}); will retry")


def run_jobs(ades, record: JobRecord, max_parallel: int, poll_s: int, jobs: dict | None = None) -> dict:
    """Keep up to `max_parallel` jobs running until every month in `record` has been submitted and finished.

    `jobs` holds jobs already submitted (for `resume`). A new job is submitted as soon as one finishes.
    Returns {month label: job}.
    """
    jobs = dict(jobs or {})
    queue = record.pending()
    attempts: dict[str, int] = {}
    started = time.monotonic()
    log.info(
        f"{len(record.windows)} months: {len(jobs)} already submitted, {len(queue)} to submit; "
        f"up to {max_parallel} at once"
    )
    while True:
        running = [m for m, j in jobs.items() if j.status not in DONE]
        while queue and len(running) < max_parallel:
            w = queue.pop(0)
            try:
                job = submit(ades, record.hex_url, w.start, w.end)
            except Exception as e:
                attempts[w.label] = attempts.get(w.label, 0) + 1
                if attempts[w.label] < MAX_SUBMIT_ATTEMPTS:
                    log.warning(f"{w.label}: submission failed ({e}); will retry")
                    queue.append(w)
                else:
                    log.error(f"{w.label}: submission failed {MAX_SUBMIT_ATTEMPTS} times ({e}); skipping")
                break  # try again after the next poll
            jobs[w.label] = job
            record.submitted[w.label] = job.id
            record.save()
            running.append(w.label)
            log.info(f"{w.label}: submitted job {job.id} ({w.start} to {w.end})")
        if not queue and not running:
            break
        time.sleep(poll_s)
        for m in running:
            safe_refresh(jobs[m])
            if jobs[m].status in DONE:
                log.info(f"{m}: {jobs[m].status}")
        statuses = [j.status for j in jobs.values()]
        log.info(
            f"Progress after {(time.monotonic() - started) / 60:.0f} min: "
            f"{sum(s not in DONE for s in statuses)} running, {statuses.count('successful')} successful, "
            f"{sum(s in ('failed', 'dismissed') for s in statuses)} failed, {len(queue)} waiting"
        )
    return jobs


def attach_jobs(ades, record: JobRecord) -> dict:
    """Re-attach to the jobs a record has submitted."""
    jobs = {}
    for label, job_id in record.submitted.items():
        try:
            jobs[label] = ades.get_job(job_id)
        except Exception as e:
            log.error(f"{label}: could not find job {job_id} ({e})")
    return jobs


# ---------------------------------------------------------------------------------------------- reading results
class WorkspaceFiles:
    """Read files from the workspace object store, over HTTPS with an API key, or from S3 with S3 keys."""

    def __init__(self, workspace: str, api_key: str | None, mode: str = "https"):
        self.workspace, self.api_key, self.mode = workspace, api_key, mode
        if mode == "s3":
            import boto3

            self.s3 = boto3.client("s3")

    def read(self, href: str) -> bytes:
        if self.mode == "s3":
            key = f"{self.workspace}/" + href.split(f"/files/{BUCKET}/", 1)[1]
            return self.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        r = requests.get(href, headers={"Authorization": f"Bearer {self.api_key}"}, timeout=300)
        if r.status_code in (401, 403):
            raise PermissionError(
                f"HTTP {r.status_code} for {href}: the key was not accepted for workspace "
                f"'{self.workspace}'. Set EODH_API_KEY to a DataHub API key (Workspaces > Credentials), "
                "or use --fetch s3 with S3 token credentials."
            )
        r.raise_for_status()
        return r.content

    def table(self, item) -> gpd.GeoDataFrame:
        return gpd.read_parquet(io.BytesIO(self.read(item.assets["table"].href)))

    def metadata(self, item) -> dict:
        return json.loads(self.read(item.assets["metadata"].href))


def seconds_between(a, b) -> float:
    return (b - a).total_seconds() if a is not None and b is not None else np.nan


def summarise_job(window: Window, job, files: WorkspaceFiles, tables_dir: Path | None) -> dict:
    """One benchmark row: timing, status, and (for successful jobs) quality and indices from the outputs."""
    started, finished = getattr(job, "started", None), getattr(job, "finished", None)
    row = dict(
        month=window.label,
        start=window.start,
        end=window.end,
        job_id=job.id,
        status=job.status,
        run_s=seconds_between(started, finished),
        message=job.message,
    )
    if job.status != "successful":
        return row
    item = job.get_result_items()[0]
    meta, table = files.metadata(item), files.table(item)
    if tables_dir:
        table.to_parquet(tables_dir / f"hex_stats_{window.label}.parquet", index=False)
    counts = meta["quality_counts"]
    n = sum(counts.values())
    row.update(
        main_pass=meta["passes"][0]["acquisition"],
        main_cloud_pct=meta["passes"][0]["cloud_pct"],
        passes_used=len(meta["passes"]),
        hexagons=n,
        good_pct=100 * counts.get("good", 0) / n,
        partial_pct=100 * counts.get("partial", 0) / n,
        no_data_pct=100 * counts.get("no_data", 0) / n,
        ndvi_median=float(table.NDVI_mean.median()),
        ndii_median=float(table.NDII_mean.median()) if "NDII_mean" in table.columns else np.nan,
        dates_used=", ".join(sorted(table.acq_date.dt.strftime("%m-%d").dropna().unique())),
        results=item.assets["table"].href.rsplit("/", 1)[0],
    )
    return row


def summarise(jobs: dict, windows: list[Window], files: WorkspaceFiles, out_dir: Path, keep_tables: bool):
    tables_dir = out_dir / "tables" if keep_tables else None
    if tables_dir:
        tables_dir.mkdir(exist_ok=True)
    rows = []
    for w in windows:
        if w.label not in jobs:
            rows.append(dict(month=w.label, start=w.start, end=w.end, status="not submitted"))
            continue
        try:
            rows.append(summarise_job(w, jobs[w.label], files, tables_dir))
        except PermissionError:
            raise
        except Exception as e:  # one unreadable result should not lose the others
            log.exception(f"{w.label}: could not read the results")
            rows.append(dict(month=w.label, job_id=jobs[w.label].id, status="unreadable", message=str(e)))
    return pd.DataFrame(rows).set_index("month")


# ---------------------------------------------------------------------------------------------- plots
def style(axes, labels):
    """Month labels on every axis; with many months, label only January and July so they stay readable."""
    x = np.arange(len(labels))
    keep = [i for i, lab in enumerate(labels) if len(labels) <= 18 or lab[-2:] in ("01", "07")]
    for a in axes:
        a.set_xticks([x[i] for i in keep])
        a.set_xticklabels([labels[i] for i in keep], fontsize=8, rotation=0 if len(labels) <= 18 else 45)
        a.spines[["top", "right"]].set_visible(False)
    return x


def plot_benchmark(bench: pd.DataFrame, path: Path) -> None:
    """Run time, hexagon quality (with the main pass's cloud) and median NDVI and NDII per month."""
    cols = ["run_s", "main_cloud_pct", "good_pct", "partial_pct", "no_data_pct", "ndvi_median", "ndii_median"]
    b = bench.reindex(columns=cols)
    many = len(b) > 18
    width = 17 if not many else min(30, 8 + 0.3 * len(b))
    fig, (a1, a2, a3) = plt.subplots(3, 1, figsize=(width, 12)) if many else plt.subplots(1, 3, figsize=(17, 4.5))
    x = style((a1, a2, a3), list(b.index.astype(str)))

    a1.bar(x, b.run_s.fillna(0) / 60, color="#257de0")
    a1.set_ylabel("minutes")
    a1.set_title("Job run time", fontsize=10)

    bottom = np.zeros(len(b))
    for col, (label, colour) in zip(["good_pct", "partial_pct", "no_data_pct"], QUALITY_COLOURS.items()):
        vals = b[col].fillna(0).to_numpy(float)
        a2.bar(x, vals, bottom=bottom, color=colour, label=label.replace("_", " "))
        bottom += vals
    if not many:  # cloud labels only fit above a few bars
        for xi, cloud, status in zip(x, b.main_cloud_pct, bench.status):
            a2.text(
                xi,
                101,
                f"{cloud:.0f}% cloud" if np.isfinite(cloud) else status,
                ha="center",
                va="bottom",
                fontsize=7,
                color="#555",
            )
    failed = [i for i, s in enumerate(bench.status) if s != "successful"]
    for i in failed:  # an empty bar would look like zero quality: say what happened instead
        a2.text(x[i], 50, bench.status.iloc[i], ha="center", va="center", rotation=90, fontsize=7, color="#555")
    a2.set_ylim(0, 125)  # headroom above 100% for the legend and cloud labels
    a2.set_yticks([0, 20, 40, 60, 80, 100])
    a2.set_ylabel("% of hexagons")
    a2.set_title("Hexagon quality", fontsize=10)
    a2.legend(frameon=False, fontsize=8, loc="upper left", ncol=3)

    for col, colour, label in [("ndvi_median", "#00b894", "NDVI"), ("ndii_median", "#7a5cc4", "NDII")]:
        vals = b[col].to_numpy(float)
        a3.plot(x, vals, "o-", color=colour, label=label, markersize=4 if many else 6)
        if not many:
            for xi, v in zip(x, vals):
                if np.isfinite(v):
                    a3.text(xi, v + 0.02, f"{v:.2f}", ha="center", fontsize=8)
    a3.set_ylim(-0.2, 1)
    a3.axhline(0, color="#bbb", linewidth=0.8)
    a3.set_title("Median of hexagon mean NDVI and NDII", fontsize=10)
    a3.legend(frameon=False, fontsize=8, loc="upper right")

    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def plot_result(job, files: WorkspaceFiles, path: Path) -> str:
    """Map one job's mean-NDVI raster next to the quality of each hexagon. Returns a one-line summary."""
    from rasterio.io import MemoryFile
    from rasterio.plot import plotting_extent

    item = job.get_result_items()[0]
    with MemoryFile(files.read(item.assets["data"].href)) as mem, mem.open() as src:
        ndvi, extent, crs = src.read(1, masked=True), plotting_extent(src), src.crs
    table = files.table(item).to_crs(crs)

    fig, (a1, a2) = plt.subplots(1, 2, figsize=(15, 7), sharex=True, sharey=True)
    im = a1.imshow(ndvi, extent=extent, cmap="RdYlGn", vmin=0, vmax=1, interpolation="nearest")
    a1.set_title(f"Mean NDVI raster\n{item.id}", fontsize=10)
    fig.colorbar(im, ax=a1, shrink=0.6, label="Mean NDVI")
    for q, colour in QUALITY_COLOURS.items():
        sub = table[table.quality == q]
        if len(sub):
            sub.plot(ax=a2, color=colour, edgecolor="white", linewidth=0.2)
    a2.legend(
        handles=[plt.Rectangle((0, 0), 1, 1, color=c) for c in QUALITY_COLOURS.values()],
        labels=[f"{q} ({(table.quality == q).sum():,})" for q in QUALITY_COLOURS],
        frameon=False,
        loc="lower left",
    )
    a2.set_title("Quality per hexagon", fontsize=10)
    for a in (a1, a2):
        a.set_aspect("equal")
        a.tick_params(labelsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)
    dates = sorted(table.acq_date.dt.strftime("%Y-%m-%d").dropna().unique())
    return (
        f"{len(table):,} hexagons | NDVI mean {np.nanmean(table.NDVI_mean):.3f} "
        f"({table.NDVI_mean.min():.3f} to {table.NDVI_mean.max():.3f}) | dates {dates}"
    )


# ---------------------------------------------------------------------------------------------- reporting
SUMMARY_ROUNDING = {
    "run_s": 0,
    "main_cloud_pct": 1,
    "good_pct": 1,
    "partial_pct": 1,
    "no_data_pct": 1,
    "ndvi_median": 3,
    "ndii_median": 3,
}


def report(bench: pd.DataFrame, out_dir: Path) -> None:
    bench.to_csv(out_dir / "benchmark.csv")
    plot_benchmark(bench, out_dir / "benchmark.png")
    cols = [
        c
        for c in [
            "status",
            "run_s",
            "main_pass",
            "main_cloud_pct",
            "passes_used",
            "good_pct",
            "partial_pct",
            "no_data_pct",
            "ndvi_median",
            "ndii_median",
            "dates_used",
        ]
        if c in bench.columns
    ]
    with pd.option_context("display.width", 220, "display.max_columns", None, "display.max_rows", None):
        print(bench[cols].round(SUMMARY_ROUNDING).to_string())
    ok = bench.status == "successful"
    print(
        f"\n{ok.sum()} of {len(bench)} months succeeded"
        + (f"; median run time {bench.run_s[ok].median() / 60:.1f} min per job" if ok.any() else "")
        + f". Results in {out_dir}/: benchmark.csv, benchmark.png"
        + (", tables/" if (out_dir / "tables").exists() else "")
    )


# ---------------------------------------------------------------------------------------------- command line
def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workspace", default=os.getenv("EODH_WORKSPACE", DEFAULT_WORKSPACE))
    p.add_argument("--fetch", choices=["https", "s3"], default="https", help="how to read job outputs")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("deploy", help=f"deploy the workflow, or update it to {WORKFLOW_VERSION}")
    d.add_argument("--cwl-url", default=CWL_URL)
    d.add_argument("--force", action="store_true", help="update even if the Hub reports the same version")

    def running_options(parser):
        parser.add_argument(
            "--max-parallel",
            "--max-in-flight",
            dest="max_parallel",
            type=int,
            default=DEFAULT_MAX_PARALLEL,
            help=f"ADES jobs running at once (default {DEFAULT_MAX_PARALLEL}; 1 = one after another)",
        )
        parser.add_argument("--poll", type=int, default=30, help="seconds between status checks")
        parser.add_argument("--keep-tables", action="store_true", help="also save each month's GeoParquet table")
        parser.add_argument(
            "--no-deploy", action="store_true", help=f"don't check that the Hub has hex-stats {WORKFLOW_VERSION} first"
        )

    r = sub.add_parser("run", help="run one job per month and summarise them")
    r.add_argument(
        "--months",
        nargs="+",
        required=True,
        metavar="YYYY-MM[:YYYY-MM]",
        help="months or ranges, e.g. 2020-01:2026-11 or 2025-04 2025-07",
    )
    r.add_argument("--hex-url", help=f"grid URL (default: the workspace's {DEFAULT_GRID})")
    r.add_argument("--out-dir", type=Path, help="default: benchmark_<UTC time>")
    running_options(r)

    rs = sub.add_parser("resume", help="carry on an interrupted run from its jobs.json")
    rs.add_argument("--jobs-file", type=Path, required=True)
    running_options(rs)

    c = sub.add_parser("collect", help="summarise the jobs of an earlier run from its jobs.json")
    c.add_argument("--jobs-file", type=Path, required=True)
    c.add_argument("--keep-tables", action="store_true")

    s = sub.add_parser("show", help="map the outputs of one job")
    s.add_argument("--job-id", required=True)
    s.add_argument("--out", type=Path, help="PNG path (default: hex_stats_<job id>.png)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    token = os.getenv("EODH_TOKEN")
    if not token:
        log.error("Set EODH_TOKEN (environment variable or .env file)")
        return 2
    ades = connect(args.workspace, token)
    files = WorkspaceFiles(args.workspace, os.getenv("EODH_API_KEY") or token, args.fetch)

    if args.command == "deploy":
        ensure_deployed(ades, args.cwl_url, force=args.force)
        return 0

    if args.command == "show":
        job = ades.get_job(args.job_id)
        if job.status != "successful":
            log.error(f"Job {job.id} is {job.status}")
            return 1
        out = args.out or Path(f"hex_stats_{job.id}.png")
        print(plot_result(job, files, out))
        print(f"Map saved to {out}")
        return 0

    if args.command == "collect":
        record = JobRecord.load(args.jobs_file)
        out_dir = args.jobs_file.parent
        jobs = attach_jobs(ades, record)
        unfinished = [m for m, j in jobs.items() if j.status not in DONE]
        if unfinished:
            log.warning(f"Still running: {', '.join(unfinished)}. Their rows will show the current status.")
    else:  # run or resume
        if args.max_parallel < 1:
            log.error("--max-parallel must be at least 1")
            return 2
        if not args.no_deploy:
            ensure_deployed(ades)
        if args.command == "run":
            out_dir = args.out_dir or Path(f"benchmark_{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}")
            out_dir.mkdir(parents=True, exist_ok=True)
            hex_url = args.hex_url or workspace_url(args.workspace, DEFAULT_GRID)
            record = JobRecord(out_dir / "jobs.json", hex_url, parse_months(args.months))
            record.save()
            jobs = {}
        else:
            record = JobRecord.load(args.jobs_file)
            out_dir = args.jobs_file.parent
            jobs = attach_jobs(ades, record)
        log.info(f"Grid {record.hex_url}; output {out_dir}")
        jobs = run_jobs(ades, record, args.max_parallel, args.poll, jobs)

    bench = summarise(jobs, record.windows, files, out_dir, args.keep_tables)
    report(bench, out_dir)
    return 0 if (bench.status == "successful").all() else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PermissionError as e:  # a rejected download key: say what to do, without a traceback
        log.error(e)
        sys.exit(2)
    except KeyboardInterrupt:
        log.warning("Interrupted. Jobs already submitted keep running on the Hub; carry on with `resume`.")
        sys.exit(130)
