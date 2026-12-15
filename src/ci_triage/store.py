"""On-disk layout for collected data. All writes are atomic, so a crash never leaves
a half-written file that a later pass would mistake for a finished one."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any, Iterable


class RepoStore:
    """Files for one repository under root/{owner}__{repo}/."""

    def __init__(self, root: Path, owner: str, repo: str):
        self.dir = Path(root) / f"{owner}__{repo}"

    def index_path(self, day: date) -> Path:
        return self.dir / "index" / f"{day.isoformat()}.jsonl"

    def run_path(self, run_id: int) -> Path:
        return self.dir / "runs" / str(run_id) / "run.json"

    def attempt_path(self, run_id: int, attempt: int) -> Path:
        return self.dir / "runs" / str(run_id) / f"attempt_{attempt}.json"

    def log_path(self, job_id: int) -> Path:
        return self.dir / "logs" / f"{job_id}.log.gz"

    def missing_log_path(self, job_id: int) -> Path:
        return self.dir / "logs" / f"{job_id}.missing.json"

    def commit_path(self, sha: str) -> Path:
        return self.dir / "commits" / f"{sha}.json"

    def replay_path(self, sha: str) -> Path:
        return self.dir / "replays" / f"{sha}.json"


def write_text_atomic(path: Path, text: str) -> None:
    """Write atomically. An identical existing file is left alone, so its mtime
    still says when the content last changed (the daily archive relies on that)."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_json(path: Path, obj: Any) -> None:
    write_text_atomic(path, json.dumps(obj, sort_keys=True, ensure_ascii=False))


def write_jsonl(path: Path, rows: Iterable[Any]) -> None:
    write_text_atomic(
        path, "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows)
    )


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path: Path) -> list[Any]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
