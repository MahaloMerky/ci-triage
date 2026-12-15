"""In-memory stand-ins for the GitHub client used by the tests."""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path

from ci_triage.github import GitHubError


class FakeResp:
    def __init__(self, status: int, body: dict | None = None):
        self.status_code = status
        self._body = body or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class FakeGH:
    """Serves fixed JSON by path; logs by job id -> HTTP status."""

    def __init__(self, routes: dict | None = None, logs: dict | None = None):
        self.routes = routes or {}
        self.logs = logs or {}
        self.calls: list[tuple[str, str]] = []

    def get_json(self, path, params=None):
        self.calls.append(("GET", path))
        if path not in self.routes:
            raise GitHubError(404, path, "Not Found")
        return self.routes[path]

    def pages(self, path, params=None):
        yield self.get_json(path, params)

    def items(self, path, params=None, *, key):
        for page in self.pages(path, params):
            yield from page.get(key, [])

    def download(self, path, dest: Path):
        self.calls.append(("DOWNLOAD", path))
        job_id = int(path.rstrip("/").split("/")[-2])
        status = self.logs.get(job_id, 404)
        if status == 200:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(dest, "wb") as f:
                f.write(f"log for job {job_id}".encode())
        return status


class FakeFork(FakeGH):
    """One fork whose workflow has a 'test' job that fails on odd attempts."""

    def __init__(self, fork="me/proj", workflow="ci.yml", start_run=True):
        super().__init__()
        self.fork = fork
        self.workflow = workflow
        self.start_run = start_run
        self.refs: set[str] = set()
        self.sha = None
        self.run: dict | None = None
        self.find_calls = 0
        self.busy_polls = 0
        self.deleted: list[str] = []

    @staticmethod
    def conclusion(n: int) -> str:
        return "failure" if n % 2 else "success"

    def request(self, method, path, *, params=None, json=None, stream=False):
        self.calls.append((method, path))
        f = f"/repos/{self.fork}"
        if method == "POST" and path == f"{f}/git/refs":
            branch = json["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                return FakeResp(422, {"message": "Reference already exists"})
            self.refs.add(branch)
            self.sha = json["sha"]
            return FakeResp(201)
        if method == "POST" and path == f"{f}/actions/runs/99/rerun":
            self.run.update(run_attempt=self.run["run_attempt"] + 1, status="queued", conclusion=None)
            self.busy_polls = 1
            return FakeResp(201)
        if method == "POST" and path.endswith("/dispatches"):
            return FakeResp(422, {"message": "Workflow does not have 'workflow_dispatch' trigger"})
        if method == "DELETE" and "/git/refs/heads/" in path:
            self.deleted.append(path.split("/git/refs/heads/", 1)[1])
            return FakeResp(204)
        raise AssertionError(f"unexpected {method} {path}")

    def get_json(self, path, params=None):
        self.calls.append(("GET", path))
        f = f"/repos/{self.fork}"
        if path == f"{f}/actions/workflows/{self.workflow}/runs":
            self.find_calls += 1
            if not self.start_run or self.find_calls == 1:
                return {"workflow_runs": []}  # the push run has not appeared yet
            if self.run is None:
                self.run = {"id": 99, "run_attempt": 1, "status": "in_progress", "conclusion": None,
                            "head_branch": next(iter(self.refs)), "head_sha": self.sha, "html_url": "https://x/99"}
                self.busy_polls = 1
            return {"workflow_runs": [dict(self.run)]}
        if path == f"{f}/actions/runs/99":
            if self.run["status"] != "completed":
                if self.busy_polls > 0:
                    self.busy_polls -= 1
                else:
                    self.run.update(status="completed", conclusion=self.conclusion(self.run["run_attempt"]))
            return dict(self.run)
        if m := re.fullmatch(rf"{f}/actions/runs/99/attempts/(\d+)", path):
            n = int(m[1])
            return {"id": 99, "run_attempt": n, "conclusion": self.conclusion(n)}
        if m := re.fullmatch(rf"{f}/actions/runs/99/attempts/(\d+)/jobs", path):
            n = int(m[1])
            return {"jobs": [{"id": 1000 + n, "name": "test", "conclusion": self.conclusion(n)},
                             {"id": 2000 + n, "name": "lint", "conclusion": "success"}]}
        if path.startswith(f"{f}/commits/"):
            return {"sha": self.sha, "parents": [], "commit": {"message": "m"}, "files": []}
        raise GitHubError(404, path, "Not Found")

    def download(self, path, dest):
        self.logs.setdefault(int(path.split("/")[-2]), 200)
        return super().download(path, dest)


class FakeClock:
    def __init__(self, step: float = 1.0):
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now
