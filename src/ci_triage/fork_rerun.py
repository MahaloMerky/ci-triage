"""Replay a project's CI on your own fork, rerunning each commit several times.

This gives flakiness ground truth that doesn't depend on which failures developers
chose to rerun: every selected commit runs N times on the same SHA, so each job
gets a measured pass/fail rate (for example, "test (3.12) failed 2 of 5").

How it works, per commit:
  1. Create branch ci-triage/<sha12> on the fork pointing at the commit.
     The commit must already exist in the fork. Commits on the upstream default
     branch do once the fork is synced (--sync-upstream), so pick those.
  2. Wait for the workflow's push run on that branch. If none starts (the push
     trigger filters branches), try workflow_dispatch once.
  3. When the run finishes, rerun all its jobs until it has N attempts.
  4. Save the run, attempts, jobs and failed-job logs in the collector's layout,
     plus replays/<sha>.json with per-job outcome counts. Delete the branch.

State lives on GitHub (branch, run, run_attempt), so an interrupted replay picks up
where it stopped when started again with the same commits.

Without --yes it only prints the plan. Keep volumes modest: Actions minutes are
free on public repos, but GitHub's terms are against using Actions as general
compute, and hundreds of reruns could look like that.

Token: FORK_GITHUB_TOKEN (or GITHUB_TOKEN) with Contents and Actions write access
to the fork. Workflows that need repository secrets will fail on the fork.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .collect import FAILED_CONCLUSIONS, save_run_detail, utc_iso
from .github import GitHub, GitHubError, response_message
from .store import RepoStore, read_json, read_jsonl, write_json

log = logging.getLogger("ci_triage.fork_rerun")

MAX_ATTEMPTS = 10
BIG_PLAN_RUNS = 100
BRANCH_PREFIX = "ci-triage/"
SHA_RE = re.compile(r"[0-9a-f]{40}")


def branch_for(sha: str) -> str:
    return f"{BRANCH_PREFIX}{sha[:12]}"


def workflow_file(path: str | None) -> str:
    """'.github/workflows/ci.yml@refs/heads/main' -> 'ci.yml'"""
    return (path or "").split("@", 1)[0].rsplit("/", 1)[-1]


@dataclass
class Replay:
    sha: str
    state: str = "create_ref"  # create_ref -> find_run -> running -> collect -> done | failed
    run_id: int | None = None
    since: float = 0.0  # when the current state was entered
    dispatched: bool = False
    awaiting_attempt: int = 1
    error: str | None = None

    @property
    def branch(self) -> str:
        return branch_for(self.sha)


class ForkReplayer:
    def __init__(
        self,
        gh,
        fork: str,
        upstream: str,
        workflow: str,
        attempts: int,
        out_root: Path,
        *,
        clock: Callable[[], float] = time.time,
        dispatch_after: float = 90.0,
        trigger_timeout: float = 600.0,
        attempt_timeout: float = 7200.0,
        keep_branches: bool = False,
        fetch_logs: bool = True,
    ):
        if not 1 <= attempts <= MAX_ATTEMPTS:
            raise ValueError(f"attempts must be between 1 and {MAX_ATTEMPTS}")
        self.gh = gh
        self.fork = fork
        self.fork_owner, self.fork_name = fork.split("/")
        self.upstream = upstream
        self.workflow = workflow
        self.attempts = attempts
        self.store = RepoStore(out_root, self.fork_owner, self.fork_name)
        self.clock = clock
        self.dispatch_after = dispatch_after
        self.trigger_timeout = trigger_timeout
        self.attempt_timeout = attempt_timeout
        self.keep_branches = keep_branches
        self.fetch_logs = fetch_logs

    def run_all(
        self,
        shas: list[str],
        *,
        parallel: int = 2,
        poll_interval: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> list[Replay]:
        queue = deque(Replay(sha) for sha in shas)
        active: list[Replay] = []
        finished: list[Replay] = []
        while queue or active:
            while queue and len(active) < max(parallel, 1):
                rp = queue.popleft()
                rp.since = self.clock()
                active.append(rp)
            for rp in list(active):
                self.step(rp)
                if rp.state in ("done", "failed"):
                    active.remove(rp)
                    finished.append(rp)
                    log.info("%s %s (%d/%d)", rp.sha[:12], rp.state, len(finished), len(shas))
            if queue or active:
                sleep(poll_interval)
        return finished

    def step(self, rp: Replay) -> None:
        try:
            getattr(self, f"_step_{rp.state}")(rp)
        except GitHubError as exc:
            self._fail(rp, str(exc))

    def _enter(self, rp: Replay, state: str) -> None:
        rp.state = state
        rp.since = self.clock()

    def _fail(self, rp: Replay, message: str, *, cleanup: bool = True) -> None:
        rp.state = "failed"
        rp.error = message
        log.error("%s: %s", rp.sha[:12], message)
        if cleanup:
            try:
                self._cleanup(rp)
            except GitHubError as exc:
                log.warning("%s: could not delete branch: %s", rp.sha[:12], exc)

    def _cleanup(self, rp: Replay) -> None:
        if self.keep_branches:
            return
        resp = self.gh.request("DELETE", f"/repos/{self.fork}/git/refs/heads/{rp.branch}")
        if resp.status_code not in (204, 404, 422):
            log.warning("%s: deleting %s returned HTTP %s", rp.sha[:12], rp.branch, resp.status_code)

    def _step_create_ref(self, rp: Replay) -> None:
        resp = self.gh.request(
            "POST", f"/repos/{self.fork}/git/refs", json={"ref": f"refs/heads/{rp.branch}", "sha": rp.sha}
        )
        msg = response_message(resp) if resp.status_code != 201 else ""
        if resp.status_code == 422 and "already exists" in msg.lower():
            log.info("%s: branch exists, resuming", rp.sha[:12])
        elif resp.status_code == 422:
            return self._fail(
                rp,
                f"commit is not in the fork ({msg}). Sync the fork with --sync-upstream, "
                "or pick commits from the upstream default branch.",
                cleanup=False,
            )
        elif resp.status_code != 201:
            return self._fail(rp, f"creating branch failed: HTTP {resp.status_code} {msg}", cleanup=False)
        self._enter(rp, "find_run")

    def _step_find_run(self, rp: Replay) -> None:
        data = self.gh.get_json(
            f"/repos/{self.fork}/actions/workflows/{self.workflow}/runs", {"head_sha": rp.sha, "per_page": 30}
        )
        runs = [r for r in data.get("workflow_runs", []) if r.get("head_branch") == rp.branch]
        if runs:
            rp.run_id = max(r["id"] for r in runs)
            rp.awaiting_attempt = 1
            return self._enter(rp, "running")
        waited = self.clock() - rp.since
        if not rp.dispatched and waited >= self.dispatch_after:
            rp.dispatched = True
            resp = self.gh.request(
                "POST", f"/repos/{self.fork}/actions/workflows/{self.workflow}/dispatches", json={"ref": rp.branch}
            )
            if resp.status_code == 204:
                log.info("%s: no push run appeared; started it with workflow_dispatch", rp.sha[:12])
            else:
                log.info("%s: workflow_dispatch not available (%s)", rp.sha[:12], response_message(resp))
        elif waited >= self.trigger_timeout:
            self._fail(
                rp,
                f"{self.workflow} never started on {rp.branch}: its push trigger probably filters "
                "branches and it has no workflow_dispatch trigger. Pick a workflow that runs on any branch.",
            )

    def _step_running(self, rp: Replay) -> None:
        run = self.gh.get_json(f"/repos/{self.fork}/actions/runs/{rp.run_id}")
        attempt = run.get("run_attempt") or 1
        if run.get("status") != "completed" or attempt < rp.awaiting_attempt:
            if self.clock() - rp.since > self.attempt_timeout:
                self._fail(rp, f"attempt {rp.awaiting_attempt} did not finish within {self.attempt_timeout / 60:.0f} minutes")
            return
        if run.get("conclusion") == "startup_failure":
            log.warning("%s: workflow could not start (startup_failure); not rerunning", rp.sha[:12])
            return self._enter(rp, "collect")
        if attempt >= self.attempts:
            return self._enter(rp, "collect")
        resp = self.gh.request("POST", f"/repos/{self.fork}/actions/runs/{rp.run_id}/rerun")
        if resp.status_code != 201:
            return self._fail(rp, f"rerun refused: HTTP {resp.status_code} {response_message(resp)}")
        log.info("%s: attempt %d finished (%s); starting attempt %d", rp.sha[:12], attempt, run.get("conclusion"), attempt + 1)
        rp.awaiting_attempt = attempt + 1
        self._enter(rp, "running")

    def _step_collect(self, rp: Replay) -> None:
        run = self.gh.get_json(f"/repos/{self.fork}/actions/runs/{rp.run_id}")
        save_run_detail(self.gh, self.store, self.fork_owner, self.fork_name, run, fetch_logs=self.fetch_logs)
        summary = summarize_replay(
            self.store, run, upstream=self.upstream, fork=self.fork, workflow=self.workflow, sha=rp.sha
        )
        write_json(self.store.replay_path(rp.sha), summary)
        self._cleanup(rp)
        rp.state = "done"


def summarize_replay(store: RepoStore, run: dict, **meta) -> dict:
    attempts = []
    outcomes: dict[str, Counter] = {}
    for n in range(1, (run.get("run_attempt") or 1) + 1):
        path = store.attempt_path(run["id"], n)
        if not path.exists():
            continue
        a = read_json(path)
        jobs = {j["name"]: j.get("conclusion") for j in a.get("jobs", [])}
        attempts.append({"attempt": n, "conclusion": a["run"].get("conclusion"), "jobs": jobs})
        for name, conclusion in jobs.items():
            outcomes.setdefault(name, Counter())[conclusion or "none"] += 1

    def failed(c: Counter) -> bool:
        return any(c.get(x) for x in FAILED_CONCLUSIONS)

    return {
        **meta,
        "run_id": run["id"],
        "html_url": run.get("html_url"),
        "attempts": attempts,
        "job_outcomes": {name: dict(c) for name, c in sorted(outcomes.items())},
        "flaky_jobs": sorted(n for n, c in outcomes.items() if c.get("success") and failed(c)),
        "always_failed_jobs": sorted(n for n, c in outcomes.items() if not c.get("success") and failed(c)),
        "collected_at": utc_iso(datetime.now(timezone.utc)),
    }


def pick_shas_from_collected(collected_dir: Path, workflow: str, branch: str, limit: int) -> list[str]:
    """Most recent commits on `branch` where `workflow` failed or was rerun upstream."""
    picked: list[str] = []
    for path in sorted((collected_dir / "index").glob("*.jsonl"), reverse=True):
        for row in sorted(read_jsonl(path), key=lambda r: r["id"], reverse=True):
            if row.get("event") != "push" or row.get("head_branch") != branch:
                continue
            if workflow_file(row.get("path")) != workflow:
                continue
            if row.get("conclusion") not in FAILED_CONCLUSIONS and (row.get("run_attempt") or 1) <= 1:
                continue
            sha = row.get("head_sha")
            if sha and sha not in picked:
                picked.append(sha)
                if len(picked) >= limit:
                    return picked
    return picked


def preflight(gh, fork: str, upstream: str, workflow: str, *, enable_workflow: bool) -> dict:
    repo = gh.get_json(f"/repos/{fork}")
    parent = (repo.get("parent") or {}).get("full_name", "")
    if not repo.get("fork") or parent.lower() != upstream.lower():
        raise SystemExit(f"{fork} is not a fork of {upstream} (its parent: {parent or 'none'})")
    if not (repo.get("permissions") or {}).get("push"):
        raise SystemExit(f"the token cannot push to {fork}: it needs Contents and Actions write access")
    try:
        wf = gh.get_json(f"/repos/{fork}/actions/workflows/{workflow}")
    except GitHubError as exc:
        if exc.status == 404:
            raise SystemExit(f"workflow {workflow} not found in {fork}. Is Actions enabled on the fork?")
        raise
    if wf.get("state") != "active":
        if not enable_workflow:
            raise SystemExit(f"workflow {workflow} is '{wf.get('state')}' on the fork; pass --enable-workflow to turn it on")
        resp = gh.request("PUT", f"/repos/{fork}/actions/workflows/{wf['id']}/enable")
        if resp.status_code != 204:
            raise SystemExit(f"could not enable {workflow}: HTTP {resp.status_code} {response_message(resp)}")
        log.info("enabled %s on %s", workflow, fork)
    return repo


def sync_fork(gh, fork: str, branch: str) -> None:
    resp = gh.request("POST", f"/repos/{fork}/merge-upstream", json={"branch": branch})
    if resp.status_code != 200:
        raise SystemExit(f"syncing {fork}:{branch} with upstream failed: HTTP {resp.status_code} {response_message(resp)}")
    log.info("synced %s:%s: %s", fork, branch, response_message(resp))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m ci_triage.fork_rerun",
        description="Rerun a project's CI several times per commit on your fork to measure flakiness.",
    )
    p.add_argument("--fork", required=True, metavar="OWNER/REPO", help="your fork")
    p.add_argument("--upstream", required=True, metavar="OWNER/REPO")
    p.add_argument("--workflow", required=True, help="workflow file name, e.g. ci.yml")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--shas", type=Path, help="file with one commit SHA per line")
    src.add_argument("--from-collected", type=Path, metavar="DIR", help="a repo folder from ci_triage.collect, e.g. data/raw/pytest-dev__pytest")
    p.add_argument("--attempts", type=int, default=5, help=f"runs per commit, 2-{MAX_ATTEMPTS} (default 5)")
    p.add_argument("--max-shas", type=int, default=10)
    p.add_argument("--parallel", type=int, default=2, help="commits in flight at once")
    p.add_argument("--poll-seconds", type=float, default=30.0)
    p.add_argument("--attempt-timeout-minutes", type=float, default=120.0)
    p.add_argument("--sync-upstream", action="store_true", help="sync the fork's default branch first (this pushes to it, which may start a run)")
    p.add_argument("--enable-workflow", action="store_true", help="enable the workflow on the fork if it is disabled")
    p.add_argument("--keep-branches", action="store_true")
    p.add_argument("--no-logs", action="store_true")
    p.add_argument("--out", type=Path, default=Path("data/raw/forks"))
    p.add_argument("--yes", action="store_true", help="actually start runs (otherwise only print the plan)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not 2 <= args.attempts <= MAX_ATTEMPTS:
        p.error(f"--attempts must be between 2 and {MAX_ATTEMPTS}")
    workflow = workflow_file(args.workflow)
    token = os.environ.get("FORK_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        p.error("set FORK_GITHUB_TOKEN (or GITHUB_TOKEN) to a token with Contents and Actions write access to the fork")
    gh = GitHub(token)

    if args.shas:
        lines = args.shas.read_text(encoding="utf-8").splitlines()
        shas = [s.strip().lower() for s in lines if s.strip() and not s.lstrip().startswith("#")]
    else:
        default_branch = gh.get_json(f"/repos/{args.upstream}")["default_branch"]
        shas = pick_shas_from_collected(args.from_collected, workflow, default_branch, args.max_shas)
    bad = [s for s in shas if not SHA_RE.fullmatch(s)]
    if bad:
        p.error(f"not full 40-character SHAs: {', '.join(bad[:5])}")
    shas = list(dict.fromkeys(shas))[: args.max_shas]
    if not shas:
        print("No commits to replay.")
        return 1

    total = len(shas) * args.attempts
    print(f"Plan: run {workflow} from {args.upstream} on {args.fork}: {len(shas)} commits x {args.attempts} attempts "
          f"= up to {total} workflow runs, {args.parallel} commits at a time.")
    for sha in shas:
        print(f"  {sha}  -> branch {branch_for(sha)}")
    if total > BIG_PLAN_RUNS:
        print(f"Warning: over {BIG_PLAN_RUNS} runs. Consider fewer commits or attempts to stay within fair use of Actions.")
    if not args.yes:
        print("Dry run: nothing started. Add --yes to start.")
        return 0

    repo = preflight(gh, args.fork, args.upstream, workflow, enable_workflow=args.enable_workflow)
    if args.sync_upstream:
        sync_fork(gh, args.fork, repo["default_branch"])
    replayer = ForkReplayer(
        gh, args.fork, args.upstream, workflow, args.attempts, args.out,
        attempt_timeout=args.attempt_timeout_minutes * 60,
        keep_branches=args.keep_branches, fetch_logs=not args.no_logs,
    )
    results = replayer.run_all(shas, parallel=args.parallel, poll_interval=args.poll_seconds)
    for rp in results:
        print(f"{rp.sha[:12]}  {rp.state}" + (f": {rp.error}" if rp.error else ""))
    print(f"Summaries: {replayer.store.dir / 'replays'}")
    return 0 if all(rp.state == "done" for rp in results) else 1


if __name__ == "__main__":
    sys.exit(main())
