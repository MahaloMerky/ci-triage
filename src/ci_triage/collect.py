"""Collect GitHub Actions runs, their attempts, failed-job logs and commit file lists.

Meant to run daily (cron or Task Scheduler). Every step is idempotent: anything
already on disk is not fetched again, so overlapping windows are cheap and a
crashed pass can simply be restarted.

Why daily: GitHub deletes run logs after the repository's retention period (90
days by default, and public repos cannot raise it). Logs are saved the first time
a failed job is seen. The default 14-day lookback re-lists recent runs so that
reruns happening days after the first failure are still picked up.

Which runs get full detail: every completed run is recorded in the day index, and
runs whose latest conclusion is a failure, or that were rerun at all
(run_attempt > 1), are fetched in full. Listing only status=failure would miss
runs that failed and then passed on a rerun: exactly the flaky examples.

Layout under --out (default data/raw/):

    {owner}__{repo}/
        index/YYYY-MM-DD.jsonl            every completed run created that day (compact)
        runs/{run_id}/run.json            latest run object
        runs/{run_id}/attempt_{n}.json    that attempt's run object and its jobs
        logs/{job_id}.log.gz              log of a failed job
        logs/{job_id}.missing.json        the log was already gone (404/410)
        commits/{sha}.json                commit message, parents, changed files
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .github import GitHub, GitHubError
from .store import RepoStore, read_json, write_json, write_jsonl

log = logging.getLogger("ci_triage.collect")

FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
LOG_RETENTION_DAYS = 90
SEARCH_RESULT_CAP = 1000  # the runs list returns at most 1,000 results per query
MIN_WINDOW = timedelta(minutes=10)
COMMIT_FILES_PAGE_CAP = 300
JOBS_PAGE_SIZE = 30
INDEX_FIELDS = (
    "id", "run_number", "run_attempt", "workflow_id", "name", "path", "event",
    "head_branch", "head_sha", "status", "conclusion", "created_at", "updated_at",
    "run_started_at",
)


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_repos(lines: Iterable[str]) -> list[tuple[str, str]]:
    repos = []
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        owner, sep, name = line.partition("/")
        if not (sep and owner and name) or "/" in name:
            raise ValueError(f"bad repo line {raw!r}: expected owner/repo")
        repos.append((owner, name))
    return repos


def failed_conclusions(include_cancelled: bool) -> frozenset[str]:
    return FAILED_CONCLUSIONS | {"cancelled"} if include_cancelled else FAILED_CONCLUSIONS


def is_interesting(run: dict, failed: frozenset[str] = FAILED_CONCLUSIONS) -> bool:
    return run.get("conclusion") in failed or (run.get("run_attempt") or 1) > 1


def list_completed_runs(
    gh, owner: str, repo: str, start: datetime, end: datetime, min_window: timedelta = MIN_WINDOW
) -> Iterator[dict]:
    """Yield completed runs created in [start, end], splitting the window in half
    whenever it holds more than the API will return for one query.
    May yield a run twice at a split boundary; callers dedupe by id."""
    params = {"status": "completed", "created": f"{utc_iso(start)}..{utc_iso(end)}"}
    pages = gh.pages(f"/repos/{owner}/{repo}/actions/runs", params)
    first = next(pages, None)
    if first is None:
        return
    total = first.get("total_count", 0)
    if total > SEARCH_RESULT_CAP and end - start > min_window:
        pages.close()
        half = timedelta(seconds=int((end - start).total_seconds()) // 2)
        mid = start + half
        yield from list_completed_runs(gh, owner, repo, start, mid, min_window)
        yield from list_completed_runs(gh, owner, repo, mid + timedelta(seconds=1), end, min_window)
        return
    if total > SEARCH_RESULT_CAP:
        log.warning(
            "%s/%s: %d runs between %s and %s; only the first %d are visible",
            owner, repo, total, utc_iso(start), utc_iso(end), SEARCH_RESULT_CAP,
        )
    yield from first.get("workflow_runs", [])
    for page in pages:
        yield from page.get("workflow_runs", [])


def compact_run(run: dict) -> dict:
    row = {k: run.get(k) for k in INDEX_FIELDS}
    row["pull_requests"] = [pr.get("number") for pr in run.get("pull_requests") or []]
    return row


def fetch_job_log(gh, store: RepoStore, owner: str, repo: str, job_id: int) -> Counter:
    if store.log_path(job_id).exists() or store.missing_log_path(job_id).exists():
        return Counter()
    status = gh.download(f"/repos/{owner}/{repo}/actions/jobs/{job_id}/logs", store.log_path(job_id))
    if status == 200:
        return Counter(logs_saved=1)
    if status in (404, 410):
        # Gone for good (expired or deleted): remember that so we stop asking.
        write_json(store.missing_log_path(job_id), {"status": status, "checked_at": utc_iso(datetime.now(timezone.utc))})
        return Counter(logs_missing=1)
    log.warning("%s/%s job %s: log download returned HTTP %s; will retry next pass", owner, repo, job_id, status)
    return Counter(logs_error=1)


def fetch_commit(gh, store: RepoStore, owner: str, repo: str, sha: str | None) -> Counter:
    """Save the commit's changed-file list (for touches_changed_files).

    This is the diff against the first parent. For a pull request or a multi-commit
    push, the full change set is wider; label.py can widen it with the compare API."""
    if not sha or store.commit_path(sha).exists():
        return Counter()
    try:
        c = gh.get_json(f"/repos/{owner}/{repo}/commits/{sha}")
    except GitHubError as exc:
        if exc.status in (404, 422):
            write_json(store.commit_path(sha), {"sha": sha, "missing": True, "status": exc.status})
            return Counter(commits_missing=1)
        # Don't lose the run over its commit; the next pass tries again.
        log.warning("%s/%s commit %s: %s", owner, repo, sha[:12], exc)
        return Counter(commits_error=1)
    files = c.get("files") or []
    write_json(
        store.commit_path(sha),
        {
            "sha": sha,
            "parents": [p.get("sha") for p in c.get("parents") or []],
            "message": (c.get("commit") or {}).get("message"),
            "authored_at": ((c.get("commit") or {}).get("author") or {}).get("date"),
            "files": [
                {k: f.get(k) for k in ("filename", "previous_filename", "status", "additions", "deletions")}
                for f in files
            ],
            "files_truncated": len(files) >= COMMIT_FILES_PAGE_CAP,
        },
    )
    return Counter(commits_saved=1)


def save_run_detail(
    gh,
    store: RepoStore,
    owner: str,
    repo: str,
    run: dict,
    *,
    fetch_logs: bool = True,
    failed: frozenset[str] = FAILED_CONCLUSIONS,
) -> Counter:
    """Save a run, each of its attempts with jobs, failed-job logs, and its commit."""
    stats: Counter = Counter()
    run_id = run["id"]
    write_json(store.run_path(run_id), run)
    for n in range(1, (run.get("run_attempt") or 1) + 1):
        path = store.attempt_path(run_id, n)
        if path.exists():
            attempt = read_json(path)
        else:
            base = f"/repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{n}"
            try:
                attempt_run = gh.get_json(base)
            except GitHubError as exc:
                if exc.status == 404:
                    stats["attempts_missing"] += 1
                    continue
                raise
            # Smaller pages: listing 100 jobs of a big matrix run times out with 502s.
            jobs = list(gh.items(f"{base}/jobs", {"per_page": JOBS_PAGE_SIZE}, key="jobs"))
            attempt = {"attempt": n, "run": attempt_run, "jobs": jobs}
            write_json(path, attempt)
            stats["attempts_saved"] += 1
        if fetch_logs:
            for job in attempt["jobs"]:
                if job.get("conclusion") in failed:
                    stats.update(fetch_job_log(gh, store, owner, repo, job["id"]))
    stats.update(fetch_commit(gh, store, owner, repo, run.get("head_sha")))
    return stats


def day_windows(since: date, until: datetime) -> Iterator[tuple[date, datetime, datetime]]:
    day = since
    while day <= until.date():
        start = datetime.combine(day, dtime.min, tzinfo=timezone.utc)
        end = min(start + timedelta(days=1) - timedelta(seconds=1), until)
        yield day, start, end
        day += timedelta(days=1)


def collect_repo(
    gh,
    root: Path,
    owner: str,
    repo: str,
    since: date,
    until: datetime,
    *,
    fetch_logs: bool = True,
    include_cancelled: bool = False,
    max_runs: int | None = None,
) -> Counter:
    store = RepoStore(root, owner, repo)
    failed = failed_conclusions(include_cancelled)
    stats: Counter = Counter()
    for day, start, end in day_windows(since, until):
        runs = {r["id"]: r for r in list_completed_runs(gh, owner, repo, start, end)}
        write_jsonl(store.index_path(day), [compact_run(r) for _, r in sorted(runs.items())])
        stats["runs_listed"] += len(runs)
        for _, run in sorted(runs.items()):
            if not is_interesting(run, failed):
                continue
            if max_runs is not None and stats["runs_detailed"] >= max_runs:
                return stats
            try:
                stats.update(save_run_detail(gh, store, owner, repo, run, fetch_logs=fetch_logs, failed=failed))
            except GitHubError as exc:
                log.warning("%s/%s run %s: %s", owner, repo, run["id"], exc)
                stats["errors"] += 1
                continue
            stats["runs_detailed"] += 1
    return stats


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m ci_triage.collect",
        description="Save failed and rerun GitHub Actions runs, with logs, before GitHub expires them.",
    )
    p.add_argument("--repos", type=Path, default=Path("data/repos.txt"), help="file with one owner/repo per line")
    p.add_argument("--repo", action="append", default=[], metavar="OWNER/REPO", help="collect this repo instead of --repos (repeatable)")
    p.add_argument("--since", type=date.fromisoformat, help="first day to collect (YYYY-MM-DD); default: --lookback-days ago")
    p.add_argument("--lookback-days", type=int, default=14)
    p.add_argument("--out", type=Path, default=Path("data/raw"))
    p.add_argument("--no-logs", action="store_true", help="metadata only")
    p.add_argument("--include-cancelled", action="store_true", help="treat cancelled runs as failures (noisy: includes superseded runs)")
    p.add_argument("--max-runs", type=int, help="stop each repo after detailing this many runs (for smoke tests)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = datetime.now(timezone.utc)
    since = args.since or (now.date() - timedelta(days=args.lookback_days))
    if (now.date() - since).days > LOG_RETENTION_DAYS:
        log.warning("--since %s is over %d days ago: logs before %s have probably expired", since, LOG_RETENTION_DAYS, now.date() - timedelta(days=LOG_RETENTION_DAYS))
    try:
        repos = parse_repos(args.repo) if args.repo else parse_repos(args.repos.read_text(encoding="utf-8").splitlines())
    except (OSError, ValueError) as exc:
        p.error(str(exc))

    gh = GitHub()
    if not gh.authenticated:
        if not args.no_logs:
            p.error("GITHUB_TOKEN is not set. Log downloads need a token (read-only access to public repos is enough). Use --no-logs for metadata only.")
        log.warning("no GITHUB_TOKEN: limited to 60 requests per hour")

    exit_code = 0
    for owner, name in repos:
        log.info("collecting %s/%s from %s", owner, name, since)
        try:
            stats = collect_repo(gh, args.out, owner, name, since, now, fetch_logs=not args.no_logs, include_cancelled=args.include_cancelled, max_runs=args.max_runs)
        except GitHubError as exc:
            log.error("%s/%s: %s", owner, name, exc)
            exit_code = 1
            continue
        print(f"{owner}/{name}: " + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
