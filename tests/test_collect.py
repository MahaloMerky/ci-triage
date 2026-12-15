import gzip
from datetime import date, datetime, timedelta, timezone

import pytest
from fakes import FakeGH

from ci_triage import collect
from ci_triage.store import RepoStore, read_json, read_jsonl

UTC = timezone.utc


def parse_created(value):
    a, b = value.split("..")
    parse = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return parse(a), parse(b)


class FakeRunsList:
    """Mimics the runs list: reports the true total but returns at most 1,000 runs."""

    def __init__(self, runs):
        self.runs = runs
        self.queries = []

    def pages(self, path, params=None):
        self.queries.append(params["created"])
        start, end = parse_created(params["created"])
        hits = [r for r in self.runs if start <= r["_created"] <= end]
        visible = hits[: collect.SEARCH_RESULT_CAP]
        for i in range(0, max(len(visible), 1), 100):
            yield {"total_count": len(hits), "workflow_runs": visible[i : i + 100]}


def test_list_splits_busy_windows_without_losing_runs():
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    runs = [{"id": i, "_created": start + timedelta(seconds=57 * i)} for i in range(1500)]
    api = FakeRunsList(runs)

    got = [r["id"] for r in collect.list_completed_runs(api, "o", "r", start, end)]

    assert sorted(set(got)) == list(range(1500))
    assert len(got) == 1500  # second-granular windows: no boundary duplicates here
    assert len(api.queries) > 1


def test_parse_repos_skips_comments_and_rejects_bad_lines():
    assert collect.parse_repos(["# hi", "", "a/b  # note", " c/d "]) == [("a", "b"), ("c", "d")]
    with pytest.raises(ValueError):
        collect.parse_repos(["just-a-name"])


@pytest.mark.parametrize(
    "conclusion, attempt, cancelled, expected",
    [
        ("failure", 1, False, True),
        ("timed_out", 1, False, True),
        ("success", 2, False, True),  # failed, then passed on rerun: the flaky case
        ("success", 1, False, False),
        ("cancelled", 1, False, False),
        ("cancelled", 1, True, True),
    ],
)
def test_is_interesting(conclusion, attempt, cancelled, expected):
    run = {"conclusion": conclusion, "run_attempt": attempt}
    assert collect.is_interesting(run, collect.failed_conclusions(cancelled)) is expected


def rerun_routes():
    base = "/repos/o/r/actions/runs/7/attempts"
    return {
        f"{base}/1": {"id": 7, "run_attempt": 1, "conclusion": "failure"},
        f"{base}/1/jobs": {"jobs": [{"id": 11, "name": "test", "conclusion": "failure"},
                                    {"id": 12, "name": "lint", "conclusion": "success"}]},
        f"{base}/2": {"id": 7, "run_attempt": 2, "conclusion": "success"},
        f"{base}/2/jobs": {"jobs": [{"id": 21, "name": "test", "conclusion": "success"}]},
        "/repos/o/r/commits/abc": {"sha": "abc", "parents": [{"sha": "p0"}],
                                   "commit": {"message": "fix", "author": {"date": "2026-12-01T00:00:00Z"}},
                                   "files": [{"filename": "a.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "..."}]},
    }


RUN = {"id": 7, "run_attempt": 2, "head_sha": "abc", "conclusion": "success"}


def test_save_run_detail_saves_attempts_failed_logs_and_commit(tmp_path):
    gh = FakeGH(rerun_routes(), logs={11: 200})
    store = RepoStore(tmp_path, "o", "r")

    stats = collect.save_run_detail(gh, store, "o", "r", RUN)

    assert stats == {"attempts_saved": 2, "logs_saved": 1, "commits_saved": 1}
    assert gzip.decompress(store.log_path(11).read_bytes()) == b"log for job 11"
    assert not store.log_path(12).exists() and not store.log_path(21).exists()
    commit = read_json(store.commit_path("abc"))
    assert commit["files"][0]["filename"] == "a.py" and "patch" not in commit["files"][0]
    assert read_json(store.attempt_path(7, 2))["run"]["conclusion"] == "success"

    gh.calls.clear()
    collect.save_run_detail(gh, store, "o", "r", RUN)
    assert gh.calls == []  # second pass fetches nothing


def test_expired_log_is_recorded_and_not_retried(tmp_path):
    gh = FakeGH(rerun_routes(), logs={11: 410})
    store = RepoStore(tmp_path, "o", "r")

    assert collect.save_run_detail(gh, store, "o", "r", RUN)["logs_missing"] == 1
    assert read_json(store.missing_log_path(11))["status"] == 410

    gh.calls.clear()
    collect.save_run_detail(gh, store, "o", "r", RUN)
    assert ("DOWNLOAD", "/repos/o/r/actions/jobs/11/logs") not in gh.calls


def test_transient_log_error_is_retried(tmp_path):
    gh = FakeGH(rerun_routes(), logs={11: 403})
    store = RepoStore(tmp_path, "o", "r")
    assert collect.save_run_detail(gh, store, "o", "r", RUN)["logs_error"] == 1
    assert not store.missing_log_path(11).exists()


def test_collect_repo_indexes_all_runs_and_details_interesting_ones(tmp_path):
    day = datetime(2026, 12, 1, tzinfo=UTC)
    runs = [
        dict(RUN, _created=day + timedelta(hours=1)),
        {"id": 8, "run_attempt": 1, "conclusion": "success", "head_sha": "zzz", "_created": day + timedelta(hours=2)},
    ]

    class GH(FakeGH, FakeRunsList):
        def __init__(self):
            FakeGH.__init__(self, rerun_routes(), logs={11: 200})
            FakeRunsList.__init__(self, runs)

        def pages(self, path, params=None):
            if path.endswith("/actions/runs"):
                for page in FakeRunsList.pages(self, path, params):
                    yield {**page, "workflow_runs": [{k: v for k, v in r.items() if k != "_created"} for r in page["workflow_runs"]]}
            else:
                yield from FakeGH.pages(self, path, params)

    stats = collect.collect_repo(GH(), tmp_path, "o", "r", date(2026, 12, 1), day + timedelta(hours=23))

    store = RepoStore(tmp_path, "o", "r")
    assert [r["id"] for r in read_jsonl(store.index_path(date(2026, 12, 1)))] == [7, 8]
    assert stats["runs_listed"] == 2 and stats["runs_detailed"] == 1
    assert store.run_path(7).exists() and not store.run_path(8).exists()


def test_day_windows_clip_to_until():
    until = datetime(2026, 12, 2, 6, 30, tzinfo=UTC)
    windows = list(collect.day_windows(date(2026, 12, 1), until))
    assert [d for d, _, _ in windows] == [date(2026, 12, 1), date(2026, 12, 2)]
    assert windows[0][2] == datetime(2026, 12, 1, 23, 59, 59, tzinfo=UTC)
    assert windows[1][2] == until
