import os

from ci_triage.store import read_json, write_json


def test_identical_write_keeps_mtime(tmp_path):
    path = tmp_path / "a" / "run.json"
    write_json(path, {"x": 1})
    os.utime(path, (1_000_000, 1_000_000))

    write_json(path, {"x": 1})
    assert path.stat().st_mtime == 1_000_000

    write_json(path, {"x": 2})
    assert path.stat().st_mtime > 1_000_000
    assert read_json(path) == {"x": 2}
