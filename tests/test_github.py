import pytest

from ci_triage.github import GitHub


class Resp:
    def __init__(self, status, headers=None, body=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body or {}
        self.text = str(self._body)
        self.url = "https://api.github.com/x"
        self.links = {}

    def json(self):
        return self._body

    def close(self):
        pass


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.headers = {}

    def request(self, *a, **k):
        return self.responses.pop(0)


@pytest.mark.parametrize(
    "first, expected_wait",
    [
        (Resp(429), 60.0),  # bare 429, as GitHub sends for unauthenticated throttling
        (Resp(429, {"Retry-After": "5"}), 5.0),
        (Resp(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1030"}), 31.0),
        (Resp(403, body={"message": "You have exceeded a secondary rate limit"}), 60.0),
    ],
)
def test_rate_limits_wait_then_retry(first, expected_wait):
    waits = []
    gh = GitHub("t", session=Session([first, Resp(200, body={"ok": True})]), sleep=waits.append, clock=lambda: 1000.0)
    assert gh.get_json("/x") == {"ok": True}
    assert waits == [expected_wait]


def test_permission_403_is_not_retried():
    waits = []
    gh = GitHub("t", session=Session([Resp(403, body={"message": "Must have admin rights"})]), sleep=waits.append)
    assert gh.request("GET", "/x").status_code == 403
    assert waits == []
