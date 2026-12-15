"""Small GitHub REST client: retries, rate-limit waits, pagination, log downloads."""

from __future__ import annotations

import gzip
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

API_ROOT = "https://api.github.com"
log = logging.getLogger(__name__)


class GitHubError(RuntimeError):
    def __init__(self, status: int, url: str, message: str):
        super().__init__(f"GitHub API {status} for {url}: {message}")
        self.status = status
        self.url = url
        self.message = message


def response_message(resp: Any) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("message"):
            return str(body["message"])
    except ValueError:
        pass
    return (resp.text or "")[:300]


class GitHub:
    def __init__(
        self,
        token: str | None = None,
        *,
        session: requests.Session | None = None,
        max_retries: int = 6,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ):
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ci-triage",
            }
        )
        token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        self.authenticated = bool(token)
        self.max_retries = max_retries
        self.sleep = sleep
        self.clock = clock

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: Any = None,
        stream: bool = False,
    ) -> requests.Response:
        """Send a request, waiting out rate limits and retrying 5xx and network errors.

        Returns the final response whatever its status; callers decide what is an error.
        Redirects are followed, and requests drops the Authorization header when a
        redirect leaves api.github.com (log downloads redirect to blob storage).
        """
        url = path if path.startswith("http") else f"{API_ROOT}{path}"
        backoff = 2.0
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = self.session.request(
                    method, url, params=params, json=json, stream=stream, timeout=(10, 120)
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                if last:
                    raise
                log.warning("%s %s failed (%s); retrying in %.0fs", method, url, exc, backoff)
                self.sleep(backoff)
                backoff = min(backoff * 2, 120)
                continue
            wait = self._rate_limit_wait(resp)
            if wait is not None and not last:
                log.warning("rate limited on %s; sleeping %.0fs", url, wait)
                resp.close()
                self.sleep(wait)
                continue
            if resp.status_code >= 500 and not last:
                log.warning("%s %s returned %s; retrying in %.0fs", method, url, resp.status_code, backoff)
                resp.close()
                self.sleep(backoff)
                backoff = min(backoff * 2, 120)
                continue
            return resp
        raise AssertionError("unreachable")

    def _rate_limit_wait(self, resp: requests.Response) -> float | None:
        if resp.status_code not in (403, 429):
            return None
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                return 60.0
        if resp.headers.get("X-RateLimit-Remaining") == "0":
            reset = float(resp.headers.get("X-RateLimit-Reset", self.clock() + 60))
            return max(reset - self.clock(), 0) + 1
        if resp.status_code == 429:
            return 60.0  # throttled without saying for how long
        message = response_message(resp).lower()
        if "secondary rate limit" in message or "throttled" in message:
            return 60.0
        return None  # a real permission error

    def get_json(self, path: str, params: dict | None = None) -> Any:
        resp = self.request("GET", path, params=params)
        if resp.status_code != 200:
            raise GitHubError(resp.status_code, resp.url, response_message(resp))
        return resp.json()

    def pages(self, path: str, params: dict | None = None) -> Iterator[Any]:
        """Yield each page's JSON, following Link: rel=next."""
        url: str | None = path
        params = {"per_page": 100, **(params or {})}
        while url:
            resp = self.request("GET", url, params=params)
            if resp.status_code != 200:
                raise GitHubError(resp.status_code, resp.url, response_message(resp))
            yield resp.json()
            url = resp.links.get("next", {}).get("url")
            params = None  # the next URL already carries the query

    def items(self, path: str, params: dict | None = None, *, key: str) -> Iterator[Any]:
        for page in self.pages(path, params):
            yield from page.get(key, [])

    def download(self, path: str, dest: Path) -> int:
        """Stream a response body to dest, gzip-compressed. Returns the HTTP status.

        Only a 200 writes a file; the write is atomic.
        """
        resp = self.request("GET", path, stream=True)
        try:
            if resp.status_code != 200:
                return resp.status_code
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            with gzip.open(tmp, "wb") as out:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    out.write(chunk)
            os.replace(tmp, dest)
            return 200
        finally:
            resp.close()
