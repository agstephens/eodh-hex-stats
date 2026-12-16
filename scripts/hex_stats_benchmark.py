#!/usr/bin/env python
"""
Run and benchmark the EODH `hex-stats` workflow from the command line (e.g. on JASMIN).

Commands
--------
  deploy   Publish the workflow's CWL to your workspace on the Hub, or update it to WORKFLOW_VERSION.
  run      Run one job per month, keeping up to --max-parallel jobs running, then report.
  resume   Carry on an interrupted `run` from its jobs.json: re-attach to its jobs, submit the months
           not yet submitted, wait, then report.
  collect  Report on an earlier run from its jobs.json, without submitting anything (e.g. to add --combine).
  show     Map the outputs (mean-NDVI raster and quality per hexagon) of one job.

Start small
-----------
  python hex_stats_benchmark.py run --months 2025-06:2025-07 --sample --dry-run   # what would be submitted
  python hex_stats_benchmark.py run --months 2025-06:2025-07 --sample             # 2 jobs, 95 hexagons
  python hex_stats_benchmark.py run --months 2025-06:2025-08 --max-parallel 2     # 3 months, full grid

The full benchmark
------------------
  python hex_stats_benchmark.py run --months 2020-01:2026-11
  python hex_stats_benchmark.py run --months 2020-01:2026-11 --combine --data-dir /gws/<your-gws>/hex-stats
  python hex_stats_benchmark.py resume --jobs-file benchmark_20261216T120000Z/jobs.json
  python hex_stats_benchmark.py collect --jobs-file benchmark_20261216T120000Z/jobs.json --combine \
      --data-dir /work/scratch-pw3/$USER/hex-stats

What a run writes (in benchmark_<UTC time>/, or --out-dir)
------------------------------------------------------------
  jobs.json      every planned month, each job id, when it was submitted and seen to finish, and problems
  benchmark.csv  one row per month: status, timings, pass used, quality, median NDVI and NDII, output URLs
  outputs.csv    the URLs of every successful job's outputs (GeoParquet table, mean-NDVI COG, metadata)
  benchmark.png  run time, hexagon quality and median indices per month
  report.pdf     the benchmark report: totals and duration statistics, failures and problems, charts,
                 a job timeline, and every job
  With --combine: one Parquet file of all months' statistics (a `month` column, no geometry) and
  hexagons.parquet (GeoParquet, one row per hexagon) to join on hex_id. A combined file estimated at
  up to 500 MB is written to --data-dir if given, else the current directory; above 500 MB it is only
  written to a --data-dir outside your home directory.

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

Requirements: pip install -r requirements.txt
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

matplotlib.use("Agg")  # no display on JASMIN: figures are saved as PNG and PDF files

import geopandas as gpd  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
import requests  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402

log = logging.getLogger("hex-stats")

# ---------------------------------------------------------------------------------------------- settings
HUB_URL = "https://eodatahub.org.uk"
PROCESS_ID = "hex-stats"
WORKFLOW_VERSION = "0.2.0"
CWL_URL = f"https://raw.githubusercontent.com/agstephens/eodh-hex-stats/v{WORKFLOW_VERSION}/cwl/workflow.cwl"
BUCKET = "workspaces-eodhp"
DEFAULT_WORKSPACE = "ag-ncas-ws1"
DEFAULT_GRID = "public/hex-stats/T2AT_CROME2020_WGS84.gpkg"
SAMPLE_GRID = "public/hex-stats/check_hexagons.gpkg"  # 95 hexagons near Staines, for quick test runs
DEFAULT_MAX_PARALLEL = 10  # ADES jobs running at once
LOCAL_LIMIT_MB = 500  # a combined file estimated above this needs a --data-dir outside the home directory
DONE = ("successful", "failed", "dismissed")
MAX_SUBMIT_ATTEMPTS = 3  # a month whose submission keeps failing is recorded as not submitted
QUALITY_COLOURS = {"good": "#257de0", "partial": "#f47230", "no_data": "#c8c8c8"}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime | None) -> str | None:
    return t.isoformat() if t is not None else None


def from_iso(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s) if s else None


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
    """jobs.json: the run's settings, every month planned, each job submitted so far, and any problems.

    It is rewritten after every change, so `resume` and `collect` can carry on from it.
    """

    def __init__(
        self,
        path: Path,
        hex_url: str,
        windows: list[Window],
        max_parallel: int = DEFAULT_MAX_PARALLEL,
        jobs: dict | None = None,
        problems: list | None = None,
        sample: bool = False,
    ):
        self.path, self.hex_url, self.windows = path, hex_url, windows
        self.max_parallel, self.sample = max_parallel, sample
        self.jobs = jobs or {}  # month label -> {job_id, submitted_at, seen_finished_at, status}
        self.problems = problems or []  # [{time, month, problem}], kept in jobs.json
        self.notes: list[str] = []  # about this report only (e.g. a combined file not written), not kept
        self.combined: str | None = None

    @classmethod
    def load(cls, path: Path) -> JobRecord:
        data = json.loads(path.read_text())
        # older files hold only "jobs": {label: {job_id, start, end}}
        months = data.get("months") or [
            {"label": label, "start": info["start"], "end": info["end"]} for label, info in data["jobs"].items()
        ]
        windows = [Window(m["label"], m["start"], m["end"]) for m in months]
        jobs = {
            label: {k: v for k, v in info.items() if k not in ("start", "end")}
            for label, info in data.get("jobs", {}).items()
        }
        return cls(
            path,
            data["hex_url"],
            windows,
            data.get("max_parallel", DEFAULT_MAX_PARALLEL),
            jobs,
            data.get("problems", []),
            data.get("sample", False),
        )

    def save(self) -> None:
        by_label = {w.label: w for w in self.windows}
        data = {
            "hex_url": self.hex_url,
            "sample": self.sample,
            "workflow_version": WORKFLOW_VERSION,
            "max_parallel": self.max_parallel,
            "months": [{"label": w.label, "start": w.start, "end": w.end} for w in self.windows],
            "jobs": {
                label: {**info, "start": by_label[label].start, "end": by_label[label].end}
                for label, info in self.jobs.items()
            },
            "problems": self.problems,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)  # never leave a half-written file behind

    def pending(self) -> list[Window]:
        return [w for w in self.windows if w.label not in self.jobs]

    def problem(self, month: str | None, text: str) -> None:
        """Record a problem once: re-running `collect` must not list the same problem again."""
        if any(p["month"] == month and p["problem"] == text for p in self.problems):
            return
        self.problems.append({"time": iso(utc_now()), "month": month, "problem": text})
        self.save()


# ---------------------------------------------------------------------------------------------- running jobs
def safe_refresh(job, record: JobRecord, month: str) -> None:
    """Refresh a job's status; a failed request is logged and retried at the next poll."""
    try:
        job.refresh()
    except Exception as e:  # network blips must not stop a long benchmark
        log.warning(f"Could not refresh job {job.id} ({e}); will retry")
        record.problem(month, f"status check failed once and was retried: {e}")


def run_jobs(ades, record: JobRecord, poll_s: int, jobs: dict | None = None) -> dict:
    """Keep up to `record.max_parallel` jobs running until every month has been submitted and finished.

    `jobs` holds jobs already submitted (for `resume`). A new job is submitted as soon as one finishes.
    Returns {month label: job}.
    """
    jobs = dict(jobs or {})
    queue = record.pending()
    attempts: dict[str, int] = {}
    started = time.monotonic()
    log.info(
        f"{len(record.windows)} months: {len(jobs)} already submitted, {len(queue)} to submit; "
        f"up to {record.max_parallel} at once"
    )
    while True:
        running = [m for m, j in jobs.items() if j.status not in DONE]
        while queue and len(running) < record.max_parallel:
            w = queue.pop(0)
            try:
                job = submit(ades, record.hex_url, w.start, w.end)
            except Exception as e:
                attempts[w.label] = attempts.get(w.label, 0) + 1
                if attempts[w.label] < MAX_SUBMIT_ATTEMPTS:
                    log.warning(f"{w.label}: submission failed ({e}); will retry")
                    record.problem(w.label, f"submission failed and was retried: {e}")
                    queue.append(w)
                else:
                    log.error(f"{w.label}: submission failed {MAX_SUBMIT_ATTEMPTS} times ({e}); skipping")
                    record.problem(w.label, f"not submitted: submission failed {MAX_SUBMIT_ATTEMPTS} times: {e}")
                break  # try again after the next poll
            jobs[w.label] = job
            record.jobs[w.label] = {"job_id": job.id, "submitted_at": iso(utc_now())}
            record.save()
            running.append(w.label)
            log.info(f"{w.label}: submitted job {job.id} ({w.start} to {w.end})")
        if not queue and not running:
            break
        time.sleep(poll_s)
        for m in running:
            safe_refresh(jobs[m], record, m)
            if jobs[m].status in DONE:
                record.jobs[m].update(seen_finished_at=iso(utc_now()), status=jobs[m].status)
                record.save()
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
    for label, info in record.jobs.items():
        try:
            jobs[label] = ades.get_job(info["job_id"])
        except Exception as e:
            log.error(f"{label}: could not find job {info['job_id']} ({e})")
            record.problem(label, f"could not find job {info['job_id']} on the Hub: {e}")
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


class CombinedWriter:
    """Streams each month's table into one Parquet file (no geometry, plus a `month` column), one month at
    a time so memory stays low, and writes the hexagon geometry once to hexagons.parquet beside it."""

    def __init__(self, path: Path):
        self.path, self.writer, self.schema, self.rows = path, None, None, 0

    def add(self, month: str, table: gpd.GeoDataFrame) -> None:
        if self.writer is None:
            table[["hex_id", "geometry"]].to_parquet(self.path.parent / "hexagons.parquet", index=False)
        df = pd.DataFrame(table.drop(columns="geometry"))
        df.insert(0, "month", month)
        t = pa.Table.from_pandas(df, schema=self.schema, preserve_index=False)
        if self.writer is None:
            self.schema = t.schema
            self.writer = pq.ParquetWriter(self.path, self.schema, compression="zstd")
        self.writer.write_table(t)
        self.rows += len(df)

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()


def output_location(data_dir: Path | None, estimate_mb: float) -> tuple[Path | None, str]:
    """Where downloaded tables may go: anywhere up to LOCAL_LIMIT_MB, above that only a --data-dir outside home.

    Returns (directory, "") or (None, reason).
    """
    if estimate_mb <= LOCAL_LIMIT_MB:
        return (data_dir or Path.cwd()), ""
    if data_dir is None:
        return None, (
            f"estimated {estimate_mb:,.0f} MB, over {LOCAL_LIMIT_MB} MB: give --data-dir on a group "
            "workspace or scratch disk (not your home directory) and re-run `collect` with it"
        )
    home, target = Path.home().resolve(), data_dir.resolve()
    if target == home or home in target.parents:
        return None, (
            f"estimated {estimate_mb:,.0f} MB, over {LOCAL_LIMIT_MB} MB: --data-dir {data_dir} is in "
            "your home directory; use a group workspace or scratch disk instead"
        )
    return data_dir, ""


def seconds_between(a, b) -> float:
    return (b - a).total_seconds() if a is not None and b is not None else np.nan


def job_row(window: Window, job, info: dict) -> dict:
    """Status and timings of one job: the Hub's times where it reports them, the script's own otherwise."""
    created, started, finished = (getattr(job, k, None) for k in ("created", "started", "finished"))
    submitted = from_iso(info.get("submitted_at")) or created
    finished = finished or from_iso(info.get("seen_finished_at"))
    return dict(
        month=window.label,
        start=window.start,
        end=window.end,
        job_id=job.id,
        status=job.status,
        submitted=iso(submitted),
        started=iso(started),
        finished=iso(finished),
        run_s=seconds_between(started, finished),
        total_s=seconds_between(submitted, finished),
        message=job.message or "",
    )


def result_row(item, meta: dict, table: gpd.GeoDataFrame | None) -> dict:
    counts = meta["quality_counts"]
    n = sum(counts.values())
    row = dict(
        main_pass=meta["passes"][0]["acquisition"],
        main_cloud_pct=meta["passes"][0]["cloud_pct"],
        passes_used=len(meta["passes"]),
        hexagons=n,
        good_pct=100 * counts.get("good", 0) / n,
        partial_pct=100 * counts.get("partial", 0) / n,
        no_data_pct=100 * counts.get("no_data", 0) / n,
        table_url=item.assets["table"].href,
        data_url=item.assets["data"].href,
        metadata_url=item.assets["metadata"].href,
    )
    if table is not None:
        row.update(
            ndvi_median=float(table.NDVI_mean.median()),
            ndii_median=float(table.NDII_mean.median()) if "NDII_mean" in table.columns else np.nan,
            dates_used=", ".join(sorted(table.acq_date.dt.strftime("%m-%d").dropna().unique())),
        )
    return row


def summarise(
    jobs: dict,
    record: JobRecord,
    files: WorkspaceFiles,
    *,
    read_tables: bool,
    keep_tables: bool,
    combine: bool,
    data_dir: Path | None,
) -> pd.DataFrame:
    """One row per month. Each successful month's table is downloaded once (if needed) and streamed to the
    per-month files and/or the combined file, so only one table is held in memory at a time."""
    ok = [w for w in record.windows if w.label in jobs and jobs[w.label].status == "successful"]
    need_tables = (read_tables or keep_tables or combine) and bool(ok)
    combined = tables_dir = None
    decided = False
    rows = []
    for w in record.windows:
        if w.label not in jobs:
            rows.append(dict(month=w.label, start=w.start, end=w.end, status="not submitted"))
            continue
        job = jobs[w.label]
        row = job_row(w, job, record.jobs.get(w.label, {}))
        if job.status == "successful":
            try:
                item = job.get_result_items()[0]
                meta = json.loads(files.read(item.assets["metadata"].href))
                raw = files.read(item.assets["table"].href) if need_tables else None
                table = gpd.read_parquet(io.BytesIO(raw)) if raw is not None else None
                row.update(result_row(item, meta, table))
                if raw is not None and not decided and (combine or keep_tables):
                    decided = True
                    estimate_mb = len(raw) * len(ok) * (2 if (combine and keep_tables) else 1) / 1e6
                    where, why = output_location(data_dir, estimate_mb)
                    if where is None:
                        log.error(f"Not writing the combined/per-month tables: {why}")
                        record.notes.append(f"Combined/per-month tables not written: {why}")
                    else:
                        where.mkdir(parents=True, exist_ok=True)
                        log.info(f"Writing tables to {where.resolve()} (estimated {estimate_mb:,.0f} MB)")
                        if combine:
                            combined = CombinedWriter(where / f"hex_stats_{ok[0].label}_to_{ok[-1].label}.parquet")
                        if keep_tables:
                            tables_dir = where / "tables"
                            tables_dir.mkdir(exist_ok=True)
                if table is not None:
                    if combined is not None:
                        combined.add(w.label, table)
                    if tables_dir is not None:
                        (tables_dir / f"hex_stats_{w.label}.parquet").write_bytes(raw)
            except PermissionError:
                raise
            except Exception as e:  # one unreadable result should not lose the others
                log.error(f"{w.label}: could not read the results ({e})")
                log.debug("Traceback:", exc_info=True)
                row.update(status="unreadable", message=f"job succeeded but its results could not be read: {e}")
        rows.append(row)
    if combined is not None:
        combined.close()
        size = combined.path.stat().st_size / 1e6
        record.combined = str(combined.path.resolve())
        log.info(
            f"Combined file: {record.combined} ({combined.rows:,} rows, {size:,.0f} MB), "
            f"geometry in {combined.path.parent.resolve() / 'hexagons.parquet'}"
        )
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


def benchmark_figure(bench: pd.DataFrame):
    """Run time, hexagon quality (with the main pass's cloud) and median NDVI and NDII per month."""
    cols = ["run_s", "main_cloud_pct", "good_pct", "partial_pct", "no_data_pct", "ndvi_median", "ndii_median"]
    b = bench.reindex(columns=cols)
    many = len(b) > 18
    fig, (a1, a2, a3) = plt.subplots(3, 1, figsize=(11.7, 8.3)) if many else plt.subplots(1, 3, figsize=(17, 4.5))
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
        for xi, cloud in zip(x, b.main_cloud_pct):
            if np.isfinite(cloud):
                a2.text(xi, 101, f"{cloud:.0f}% cloud", ha="center", va="bottom", fontsize=7, color="#555")
    for i, s in enumerate(bench.status):  # an empty bar would look like zero quality: say what happened
        if s != "successful":
            a2.text(x[i], 50, s, ha="center", va="center", rotation=90, fontsize=7, color="#555")
    a2.set_ylim(0, 125)  # headroom above 100% for the legend and cloud labels
    a2.set_yticks([0, 20, 40, 60, 80, 100])
    a2.set_ylabel("% of hexagons")
    a2.set_title("Hexagon quality", fontsize=10)
    a2.legend(frameon=False, fontsize=8, loc="upper left", ncol=3)

    for col, colour, label in [("ndvi_median", "#00b894", "NDVI"), ("ndii_median", "#7a5cc4", "NDII")]:
        vals = b[col].to_numpy(float)
        if np.isfinite(vals).any():
            a3.plot(x, vals, "o-", color=colour, label=label, markersize=4 if many else 6)
            if not many:
                for xi, v in zip(x, vals):
                    if np.isfinite(v):
                        a3.text(xi, v + 0.02, f"{v:.2f}", ha="center", fontsize=8)
    a3.set_ylim(-0.2, 1)
    a3.axhline(0, color="#bbb", linewidth=0.8)
    a3.set_title("Median of hexagon mean NDVI and NDII", fontsize=10)
    if a3.get_legend_handles_labels()[0]:
        a3.legend(frameon=False, fontsize=8, loc="upper right")
    fig.tight_layout()
    return fig


def timeline_figure(bench: pd.DataFrame):
    """When each job waited and ran, and the spread of job run times."""
    has = "submitted" in bench.columns
    t = bench.dropna(subset=["submitted"]).copy() if has else bench.iloc[0:0]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(11.7, 8.3), gridspec_kw={"width_ratios": [2.3, 1]})
    if t.empty:
        a1.text(0.5, 0.5, "No submitted jobs", ha="center")
        return fig
    for c in ("submitted", "started", "finished"):
        t[c] = pd.to_datetime(t[c], utc=True)
    t0 = t.submitted.min()
    rel = {c: (t[c] - t0).dt.total_seconds() / 60 for c in ("submitted", "started", "finished")}
    y = np.arange(len(t))[::-1]
    for yi, (m, s) in zip(y, t.status.items()):
        sub, sta, fin = rel["submitted"][m], rel["started"][m], rel["finished"][m]
        sta = sta if np.isfinite(sta) else sub
        if sta > sub:
            a1.barh(yi, sta - sub, left=sub, color="#c8c8c8", height=0.7)
        if np.isfinite(fin):
            a1.barh(yi, fin - sta, left=sta, color="#257de0" if s == "successful" else "#f47230", height=0.7)
    a1.set_yticks(y)
    a1.set_yticklabels(t.index, fontsize=6 if len(t) > 30 else 8)
    a1.set_xlabel("minutes since the first submission")
    a1.set_title("Job timeline (grey: waiting, blue: running, orange: failed)", fontsize=10)
    a1.spines[["top", "right"]].set_visible(False)

    d = t.run_s[t.status == "successful"].dropna() / 60
    if len(d):
        a2.hist(d, bins=min(20, max(5, len(d) // 3)), color="#257de0", edgecolor="white")
        top = a2.get_ylim()[1]
        for v, lab, ls, yf in [(d.mean(), "mean", "--", 0.95), (d.median(), "median", ":", 0.85)]:
            a2.axvline(v, color="#0E2433", linestyle=ls, linewidth=1.2)
            a2.text(v, top * yf, f" {lab} {v:.1f}", fontsize=8)
    a2.set_xlabel("minutes")
    a2.set_ylabel("jobs")
    a2.set_title("Run time of successful jobs", fontsize=10)
    a2.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    return fig


def peak_concurrency(bench: pd.DataFrame) -> int:
    """Most jobs running at the same time, from their start and finish times."""
    if "started" not in bench.columns:
        return 0
    events = []
    for s, f in zip(pd.to_datetime(bench.started, utc=True), pd.to_datetime(bench.finished, utc=True)):
        if pd.notna(s) and pd.notna(f):
            events += [(s, 1), (f, -1)]
    peak = cur = 0
    for _, step in sorted(events, key=lambda e: (e[0], e[1])):  # a finish before a start at the same moment
        cur += step
        peak = max(peak, cur)
    return peak


def plot_result(job, files: WorkspaceFiles, path: Path) -> str:
    """Map one job's mean-NDVI raster next to the quality of each hexagon. Returns a one-line summary."""
    from rasterio.io import MemoryFile
    from rasterio.plot import plotting_extent

    item = job.get_result_items()[0]
    with MemoryFile(files.read(item.assets["data"].href)) as mem, mem.open() as src:
        ndvi, extent, crs = src.read(1, masked=True), plotting_extent(src), src.crs
    table = gpd.read_parquet(io.BytesIO(files.read(item.assets["table"].href))).to_crs(crs)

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


# ---------------------------------------------------------------------------------------------- the report
def fmt_duration(s: float) -> str:
    if not np.isfinite(s):
        return "n/a"
    return f"{s / 60:.1f} min" if s < 5400 else f"{s / 3600:.2f} h ({s / 60:.0f} min)"


def headline(bench: pd.DataFrame) -> dict:
    """The numbers the report and the console summary share."""
    ok = bench.status == "successful"
    sub = pd.to_datetime(bench["submitted"], utc=True) if "submitted" in bench else pd.Series(dtype="datetime64[ns]")
    fin = pd.to_datetime(bench["finished"], utc=True) if "finished" in bench else pd.Series(dtype="datetime64[ns]")
    have_times = sub.notna().any() and fin.notna().any()
    d = bench.run_s[ok].dropna() if "run_s" in bench else pd.Series(dtype=float)
    return dict(
        months=len(bench),
        successful=int(ok.sum()),
        failed=int(bench.status.isin(["failed", "dismissed"]).sum()),
        unreadable=int((bench.status == "unreadable").sum()),
        not_submitted=int((bench.status == "not submitted").sum()),
        running=int((~bench.status.isin(list(DONE) + ["unreadable", "not submitted"])).sum()),
        first_submitted=sub.min() if have_times else None,
        last_finished=fin.max() if have_times else None,
        elapsed_s=(fin.max() - sub.min()).total_seconds() if have_times else np.nan,
        dur_min=d.min() if len(d) else np.nan,
        dur_mean=d.mean() if len(d) else np.nan,
        dur_median=d.median() if len(d) else np.nan,
        dur_max=d.max() if len(d) else np.nan,
        dur_sum=d.sum() if len(d) else np.nan,
        hexagon_months=int(bench.hexagons[ok].sum()) if "hexagons" in bench else 0,
        peak=peak_concurrency(bench),
    )


def text_pages(pdf: PdfPages, title: str, blocks: list[tuple[str, list[str]]], foot: str) -> None:
    """Text pages: a title, then (heading, lines) blocks; long content carries on over further pages."""
    lines = []
    for heading, body in blocks:
        lines += [("h", heading)] + [("t", b) for b in body] + [("s", "")]
    per_page, page = 42, 0
    while lines or page == 0:
        chunk, lines = lines[:per_page], lines[per_page:]
        fig = plt.figure(figsize=(8.3, 11.7))
        fig.text(0.07, 0.95, title + (" (continued)" if page else ""), fontsize=16, weight="bold", color="#0E2433")
        y = 0.91
        for kind, text in chunk:
            if kind == "h":
                fig.text(0.07, y, text, fontsize=11.5, weight="bold", color="#17785F")
            elif kind == "t":
                fig.text(0.09, y, text, fontsize=9, color="#10222E", wrap=True)
            y -= 0.02 if kind != "s" else 0.008
        fig.text(0.07, 0.03, foot, fontsize=7.5, color="#666")
        pdf.savefig(fig)
        plt.close(fig)
        page += 1


def wrap(text: str, width: int = 105) -> list[str]:
    import textwrap

    return textwrap.wrap(text, width, subsequent_indent="    ") or [""]


def table_pages(pdf: PdfPages, bench: pd.DataFrame, foot: str) -> None:
    """Every job, 30 rows per page."""
    cols = {
        "status": "Status",
        "run_s": "Run (min)",
        "main_pass": "Main pass",
        "main_cloud_pct": "Cloud %",
        "passes_used": "Passes",
        "good_pct": "Good %",
        "partial_pct": "Partial %",
        "no_data_pct": "No data %",
        "ndvi_median": "NDVI",
        "ndii_median": "NDII",
        "job_id": "Job id",
    }
    t = bench.reindex(columns=list(cols)).copy()
    t["run_s"] = (t.run_s / 60).round(1)
    for c in ("main_cloud_pct", "good_pct", "partial_pct", "no_data_pct"):
        t[c] = t[c].round(1)
    for c in ("ndvi_median", "ndii_median"):
        t[c] = t[c].round(3)
    t["passes_used"] = t.passes_used.astype("Int64")
    t["job_id"] = t.job_id.where(t.job_id.notna(), "").astype(str).str[:8]
    t = t.astype(object).where(t.notna(), "")
    per = 30
    for p in range(0, len(t), per):
        chunk = t.iloc[p : p + per]
        fig, ax = plt.subplots(figsize=(11.7, 8.3))
        ax.axis("off")
        ax.set_title(
            f"Every job ({p + 1}–{p + len(chunk)} of {len(t)})",
            fontsize=13,
            loc="left",
            color="#0E2433",
            weight="bold",
        )
        tab = ax.table(
            cellText=chunk.values,
            colLabels=list(cols.values()),
            rowLabels=list(chunk.index),
            colWidths=[0.09, 0.065, 0.17, 0.065, 0.055, 0.065, 0.07, 0.075, 0.06, 0.06, 0.085],
            loc="upper center",
            cellLoc="center",
        )
        tab.auto_set_font_size(False)
        tab.set_fontsize(7.5)
        tab.scale(1, 1.25)
        for (r, c), cell in tab.get_celld().items():
            cell.set_edgecolor("#DDE2DC")
            if r == 0:
                cell.set_facecolor("#E3F4EE")
                cell.set_text_props(weight="bold")
            elif c == 0 and chunk.iloc[r - 1, 0] != "successful":
                cell.set_text_props(color="#B3541E", weight="bold")
        fig.text(0.05, 0.03, foot, fontsize=7.5, color="#666")
        pdf.savefig(fig)
        plt.close(fig)


def build_report(bench: pd.DataFrame, record: JobRecord, out_dir: Path) -> Path:
    """report.pdf: what ran, outcome, timing, results, failures and problems; charts; timeline; every job."""
    h = headline(bench)
    path = out_dir / "report.pdf"
    foot = f"hex-stats {WORKFLOW_VERSION} benchmark · {out_dir.name} · generated {utc_now():%Y-%m-%d %H:%M} UTC"
    months = f"{record.windows[0].label} to {record.windows[-1].label}" if record.windows else "none"

    overview = (
        [f"Workflow: hex-stats {WORKFLOW_VERSION} on the EODH workflow runner (ADES)"]
        + wrap(f"Grid: {record.hex_url}" + (" (95-hexagon sample)" if record.sample else ""))
        + [f"Months: {months} ({h['months']} monthly jobs), up to {record.max_parallel} running at once"]
        + wrap(f"Run folder: {out_dir.resolve()}")
    )
    outcome = [
        f"Successful: {h['successful']} of {h['months']}",
        f"Failed on the Hub: {h['failed']}",
        f"Succeeded but results unreadable: {h['unreadable']}",
        f"Not submitted: {h['not_submitted']}",
    ] + ([f"Still running when this report was made: {h['running']}"] if h["running"] else [])
    first = f"{h['first_submitted']:%Y-%m-%d %H:%M:%S} UTC" if h["first_submitted"] is not None else "n/a"
    last = f"{h['last_finished']:%Y-%m-%d %H:%M:%S} UTC" if h["last_finished"] is not None else "n/a"
    timing = [
        f"Total elapsed time, first submission to last finish: {fmt_duration(h['elapsed_s'])}",
        f"First submitted {first}; last finished {last}",
        f"Job run time (successful jobs): min {fmt_duration(h['dur_min'])}, mean {fmt_duration(h['dur_mean'])}, "
        f"median {fmt_duration(h['dur_median'])}, max {fmt_duration(h['dur_max'])}",
        f"Sum of job run times: {fmt_duration(h['dur_sum'])}; most jobs running at once: {h['peak']}",
    ]
    if h["hexagon_months"] and np.isfinite(h["elapsed_s"]) and h["elapsed_s"] > 0:
        timing.append(
            f"Throughput: {h['hexagon_months']:,} hexagon-months in {fmt_duration(h['elapsed_s'])} "
            f"({h['hexagon_months'] / (h['elapsed_s'] / 60):,.0f} per minute)"
        )
    ok = bench[bench.status == "successful"]
    results = []
    if len(ok) and "good_pct" in ok:
        results.append(
            f"Hexagons rated good: mean {ok.good_pct.mean():.1f}% per month (lowest {ok.good_pct.min():.1f}% "
            f"in {ok.good_pct.idxmin()}, highest {ok.good_pct.max():.1f}% in {ok.good_pct.idxmax()})"
        )
        results.append(
            f"Cloud over the hexagons on each month's main pass: mean {ok.main_cloud_pct.mean():.1f}%, "
            f"max {ok.main_cloud_pct.max():.1f}% ({ok.main_cloud_pct.idxmax()})"
        )
        for col, name in [("ndvi_median", "NDVI"), ("ndii_median", "NDII")]:
            if col in ok and ok[col].notna().any():
                results.append(
                    f"Median {name}: {ok[col].min():.2f} ({ok[col].idxmin()}) to {ok[col].max():.2f} "
                    f"({ok[col].idxmax()})"
                )
    if record.combined:
        results += wrap(f"Combined table (all months): {record.combined}, with hexagons.parquet beside it")
    results.append("Output URLs for every job: outputs.csv; one row per month: benchmark.csv")

    problems = []
    for m, r in bench[bench.status != "successful"].iterrows():
        msg = str(r.get("message") or "").strip()
        problems += wrap(f"{m}: {r.status}" + (f" ({msg[:200]})" if msg and msg != "nan" else ""))
    for p in record.problems:
        when = (p.get("time") or "")[:19].replace("T", " ")
        problems += wrap(f"{when}  {p.get('month') or 'run'}: {p['problem'][:200]}")
    for note in record.notes:
        problems += wrap(f"This report: {note}")
    n_problems = len(problems)
    if not problems:
        problems = ["None: every job was submitted, succeeded, and its results were read."]

    with PdfPages(path) as pdf:
        text_pages(
            pdf,
            "hex-stats benchmark report",
            [
                ("What ran", overview),
                ("Outcome", outcome),
                ("Timing", timing),
                ("Results", results),
                (f"Failures and problems ({n_problems})", problems),
            ],
            foot,
        )
        for fig in (benchmark_figure(bench), timeline_figure(bench)):
            fig.text(0.01, 0.005, foot, fontsize=7.5, color="#666")
            pdf.savefig(fig)
            plt.close(fig)
        table_pages(pdf, bench, foot)
        pdf.infodict()["Title"] = f"hex-stats benchmark report {out_dir.name}"
    return path


SUMMARY_ROUNDING = {
    "run_s": 0,
    "main_cloud_pct": 1,
    "good_pct": 1,
    "partial_pct": 1,
    "no_data_pct": 1,
    "ndvi_median": 3,
    "ndii_median": 3,
}


def report(bench: pd.DataFrame, record: JobRecord, out_dir: Path) -> None:
    bench.to_csv(out_dir / "benchmark.csv")
    urls = bench.reindex(columns=["status", "job_id", "table_url", "data_url", "metadata_url"])
    urls[urls.status == "successful"].drop(columns="status").to_csv(out_dir / "outputs.csv")
    fig = benchmark_figure(bench)
    fig.savefig(out_dir / "benchmark.png", dpi=120)
    plt.close(fig)
    pdf = build_report(bench, record, out_dir)
    record.save()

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
    h = headline(bench)
    print(
        f"\n{h['successful']} of {h['months']} months succeeded; total elapsed {fmt_duration(h['elapsed_s'])}; "
        f"job run time min {fmt_duration(h['dur_min'])}, mean {fmt_duration(h['dur_mean'])}, "
        f"max {fmt_duration(h['dur_max'])}."
    )
    print(f"Report: {pdf}. Also in {out_dir}/: benchmark.csv, outputs.csv, benchmark.png, jobs.json")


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

    def output_options(parser):
        parser.add_argument(
            "--combine", action="store_true", help="download every month's table and write them as one Parquet file"
        )
        parser.add_argument("--keep-tables", action="store_true", help="also save each month's GeoParquet table")
        parser.add_argument(
            "--data-dir",
            type=Path,
            help=f"where --combine/--keep-tables write (required above {LOCAL_LIMIT_MB} MB, and then not in "
            "your home directory: use a group workspace or scratch disk)",
        )
        parser.add_argument(
            "--skip-tables",
            action="store_true",
            help="don't download the tables: faster, but no NDVI/NDII medians or dates in the report",
        )

    def running_options(parser):
        parser.add_argument(
            "--max-parallel",
            "--max-in-flight",
            dest="max_parallel",
            type=int,
            help=f"ADES jobs running at once (default {DEFAULT_MAX_PARALLEL}; 1 = one after another)",
        )
        parser.add_argument("--poll", type=int, default=30, help="seconds between status checks")
        parser.add_argument(
            "--no-deploy", action="store_true", help=f"don't check that the Hub has hex-stats {WORKFLOW_VERSION} first"
        )
        output_options(parser)

    r = sub.add_parser("run", help="run one job per month, then report")
    r.add_argument(
        "--months",
        nargs="+",
        required=True,
        metavar="YYYY-MM[:YYYY-MM]",
        help="months or ranges, e.g. 2020-01:2026-11 or 2025-04 2025-07",
    )
    grid = r.add_mutually_exclusive_group()
    grid.add_argument("--hex-url", help=f"grid URL (default: the workspace's {DEFAULT_GRID})")
    grid.add_argument(
        "--sample", action="store_true", help=f"use the 95-hexagon test grid ({SAMPLE_GRID}) for a quick, cheap run"
    )
    r.add_argument("--dry-run", action="store_true", help="show what would be submitted, then stop")
    r.add_argument("--out-dir", type=Path, help="default: benchmark_<UTC time>")
    running_options(r)

    rs = sub.add_parser("resume", help="carry on an interrupted run from its jobs.json")
    rs.add_argument("--jobs-file", type=Path, required=True)
    running_options(rs)

    c = sub.add_parser("collect", help="report on an earlier run from its jobs.json")
    c.add_argument("--jobs-file", type=Path, required=True)
    output_options(c)

    s = sub.add_parser("show", help="map the outputs of one job")
    s.add_argument("--job-id", required=True)
    s.add_argument("--out", type=Path, help="PNG path (default: hex_stats_<job id>.png)")
    return p.parse_args(argv)


def dry_run(windows: list[Window], hex_url: str, max_parallel: int) -> int:
    print(f"Would run hex-stats {WORKFLOW_VERSION} on {hex_url}")
    print(f"{len(windows)} monthly jobs, up to {max_parallel} at once:")
    for w in windows:
        print(f"  {w.label}  start_date={w.start}  end_date={w.end}")
    print("Nothing was deployed or submitted (--dry-run).")
    return 0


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

    if args.command == "run":
        hex_url = args.hex_url or workspace_url(args.workspace, SAMPLE_GRID if args.sample else DEFAULT_GRID)
        windows = parse_months(args.months)
        max_parallel = args.max_parallel or DEFAULT_MAX_PARALLEL
        if args.dry_run:
            return dry_run(windows, hex_url, max_parallel)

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
        if args.command == "run":
            out_dir = args.out_dir or Path(f"benchmark_{utc_now():%Y%m%dT%H%M%SZ}")
            out_dir.mkdir(parents=True, exist_ok=True)
            record = JobRecord(out_dir / "jobs.json", hex_url, windows, max_parallel, sample=args.sample)
        else:
            record = JobRecord.load(args.jobs_file)
            out_dir = args.jobs_file.parent
            if args.max_parallel:
                record.max_parallel = args.max_parallel
        if record.max_parallel < 1:
            log.error("--max-parallel must be at least 1")
            return 2
        record.save()
        if not args.no_deploy:
            ensure_deployed(ades)
        jobs = attach_jobs(ades, record) if args.command == "resume" else {}
        log.info(f"Grid {record.hex_url}; output {out_dir}")
        jobs = run_jobs(ades, record, args.poll, jobs)

    bench = summarise(
        jobs,
        record,
        files,
        read_tables=not args.skip_tables,
        keep_tables=args.keep_tables,
        combine=args.combine,
        data_dir=args.data_dir,
    )
    report(bench, record, out_dir)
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
