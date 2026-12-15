from fakes import FakeClock, FakeFork

from ci_triage import fork_rerun
from ci_triage.store import read_json, write_jsonl

SHA = "a" * 40


def make(fake, tmp_path, attempts=3, **kw):
    return fork_rerun.ForkReplayer(
        fake, "me/proj", "up/proj", "ci.yml", attempts, tmp_path, clock=FakeClock(), **kw
    )


def test_replay_reruns_to_n_attempts_and_summarizes(tmp_path):
    fake = FakeFork()
    replayer = make(fake, tmp_path, dispatch_after=1e9)

    [rp] = replayer.run_all([SHA], parallel=1, poll_interval=0, sleep=lambda s: None)

    assert rp.state == "done", rp.error
    summary = read_json(replayer.store.replay_path(SHA))
    assert [a["conclusion"] for a in summary["attempts"]] == ["failure", "success", "failure"]
    assert summary["job_outcomes"] == {"lint": {"success": 3}, "test": {"failure": 2, "success": 1}}
    assert summary["flaky_jobs"] == ["test"]
    assert summary["always_failed_jobs"] == []
    assert replayer.store.log_path(1001).exists() and replayer.store.log_path(1003).exists()
    assert not replayer.store.log_path(1002).exists()
    assert fake.deleted == [fork_rerun.branch_for(SHA)]
    assert sum(1 for m, p in fake.calls if p.endswith("/rerun")) == 2


def test_replay_resumes_when_branch_exists(tmp_path):
    fake = FakeFork()
    fake.refs.add(fork_rerun.branch_for(SHA))
    fake.sha = SHA
    [rp] = make(fake, tmp_path, attempts=2).run_all([SHA], poll_interval=0, sleep=lambda s: None)
    assert rp.state == "done", rp.error


def test_replay_fails_cleanly_when_workflow_never_starts(tmp_path):
    fake = FakeFork(start_run=False)
    replayer = make(fake, tmp_path, dispatch_after=5, trigger_timeout=50)

    [rp] = replayer.run_all([SHA], poll_interval=0, sleep=lambda s: None)

    assert rp.state == "failed" and "never started" in rp.error
    assert any(p.endswith("/dispatches") for _, p in fake.calls)  # tried workflow_dispatch once
    assert fake.deleted == [fork_rerun.branch_for(SHA)]


def test_pick_shas_prefers_recent_failed_or_rerun_pushes_to_default_branch(tmp_path):
    def row(i, sha, **kw):
        base = {"id": i, "event": "push", "head_branch": "main", "head_sha": sha,
                "path": ".github/workflows/ci.yml", "conclusion": "failure", "run_attempt": 1}
        return {**base, **kw}

    write_jsonl(tmp_path / "index" / "2026-12-01.jsonl", [
        row(1, "1" * 40),
        row(2, "2" * 40, conclusion="success"),                 # passed first time: skip
        row(3, "3" * 40, conclusion="success", run_attempt=2),  # rerun: keep
        row(4, "4" * 40, event="pull_request"),                 # not on main: skip
        row(5, "5" * 40, path=".github/workflows/docs.yml"),    # other workflow: skip
    ])
    write_jsonl(tmp_path / "index" / "2026-12-02.jsonl", [row(6, "6" * 40), row(7, "6" * 40)])

    shas = fork_rerun.pick_shas_from_collected(tmp_path, "ci.yml", "main", limit=10)
    assert shas == ["6" * 40, "3" * 40, "1" * 40]
    assert fork_rerun.pick_shas_from_collected(tmp_path, "ci.yml", "main", limit=1) == ["6" * 40]


def test_workflow_file_strips_dirs_and_ref():
    assert fork_rerun.workflow_file(".github/workflows/ci.yml@refs/heads/main") == "ci.yml"
    assert fork_rerun.workflow_file("ci.yml") == "ci.yml"


def test_dry_run_starts_nothing(tmp_path, monkeypatch, capsys):
    shas = tmp_path / "shas.txt"
    shas.write_text(f"# picked by hand\n{SHA}\n", encoding="utf-8")
    monkeypatch.setenv("FORK_GITHUB_TOKEN", "x")
    monkeypatch.setattr(fork_rerun, "preflight", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))

    code = fork_rerun.main(["--fork", "me/proj", "--upstream", "up/proj", "--workflow", "ci.yml", "--shas", str(shas)])

    assert code == 0
    out = capsys.readouterr().out
    assert "1 commits x 5 attempts" in out and "Dry run" in out
