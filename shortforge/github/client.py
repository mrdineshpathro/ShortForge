"""GitHub REST API client with rate limiting and exponential backoff.

Uses only the official endpoints:
  * https://api.github.com/search/repositories  (discovery)
  * https://api.github.com/repos/<owner>/<repo>  (details)
  * https://api.github.com/repos/.../readme       (documentation)
  * https://api.github.com/repos/.../releases/latest

Auth: optional GITHUB_TOKEN env var (5000 req/h vs 60).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import requests

from ..config import Config

log = logging.getLogger("shortforge.github")

SEARCH_ENDPOINT = "https://api.github.com/search/repositories"
REPO_ENDPOINT = "https://api.github.com/repos"
README_ENDPOINT = "{base}/{full_name}/readme"
RELEASE_ENDPOINT = "{base}/{full_name}/releases/latest"


class GitHubError(RuntimeError):
    """Raised when GitHub cannot be reached after all retries."""


class GitHubRateLimited(GitHubError):
    def __init__(self, reset_at: int):
        self.reset_at = reset_at
        wait = max(0, reset_at - int(time.time()))
        super().__init__(f"GitHub rate limit exhausted; resets in {wait}s")


class GitHubClient:
    def __init__(self, cfg: Config,
                 sleep: Callable[[float], None] = time.sleep,
                 max_retries: int = 5):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update(cfg.github_headers)
        self._sleep = sleep
        self.max_retries = max_retries
        self._last_remaining: int | None = None

    # ------------------------------------------------------------------
    def _backoff(self, attempt: int, *, retry_after: str | None = None) -> None:
        if retry_after:
            try:
                delay = min(float(retry_after), 120.0)
            except ValueError:
                delay = min(2.0 ** attempt, 60.0)
        else:
            delay = min(2.0 ** attempt, 60.0)
        self._sleep(delay)

    def _request(self, method: str, url: str, *,
                 params: dict[str, Any] | None = None,
                 accept: str | None = None) -> requests.Response:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                headers = {"Accept": accept} if accept else None
                resp = self.session.request(
                    method, url, params=params, headers=headers, timeout=30
                )
            except requests.RequestException as exc:
                last_exc = exc
                log.warning("GitHub request error (%s/%s): %s",
                            attempt + 1, self.max_retries, exc)
                self._backoff(attempt)
                continue

            remaining = resp.headers.get("X-RateLimit-Remaining")
            if remaining is not None:
                self._last_remaining = int(remaining)

            if resp.status_code == 200:
                return resp

            if resp.status_code == 403 and (
                remaining == "0"
                or "rate limit" in resp.text.lower()
                or resp.headers.get("X-RateLimit-Remaining") == "0"
            ):
                reset = int(resp.headers.get("X-RateLimit-Reset",
                                             int(time.time()) + 60))
                if attempt < self.max_retries - 1:
                    wait = min(max(reset - time.time(), 1.0), 90.0)
                    log.warning("GitHub rate limited; sleeping %.0fs", wait)
                    self._sleep(wait)
                    continue
                raise GitHubRateLimited(reset)

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt < self.max_retries - 1:
                    self._backoff(attempt,
                                  retry_after=resp.headers.get("Retry-After"))
                    continue

            if resp.status_code == 404:
                raise GitHubError(f"Not found: {url}")
            if resp.status_code == 401:
                raise GitHubError(
                    "GitHub authentication failed — check GITHUB_TOKEN."
                )
            raise GitHubError(
                f"GitHub API {resp.status_code} for {url}: {resp.text[:200]}"
            )

        raise GitHubError(f"GitHub request failed after retries: {last_exc}")

    # ------------------------------------------------------------------
    def search_repositories(self, query: str, *, sort: str = "stars",
                            order: str = "desc", per_page: int = 30,
                            page: int = 1) -> dict[str, Any]:
        resp = self._request(
            "GET", SEARCH_ENDPOINT,
            params={
                "q": query, "sort": sort, "order": order,
                "per_page": per_page, "page": page,
            },
        )
        return resp.json()

    def get_repo(self, full_name: str) -> dict[str, Any]:
        resp = self._request("GET", f"{REPO_ENDPOINT}/{full_name}")
        return resp.json()

    def get_readme(self, full_name: str, *, max_bytes: int = 200_000) -> str:
        """Fetch README as markdown. Returns '' when missing."""
        url = README_ENDPOINT.format(base=REPO_ENDPOINT, full_name=full_name)
        try:
            resp = self._request(
                "GET", url,
                accept="application/vnd.github.raw+json",
            )
        except GitHubError as exc:
            if "Not found" in str(exc):
                return ""
            raise
        return resp.text[:max_bytes]

    def get_latest_release(self, full_name: str) -> dict[str, Any] | None:
        url = RELEASE_ENDPOINT.format(base=REPO_ENDPOINT, full_name=full_name)
        try:
            resp = self._request("GET", url)
        except GitHubError as exc:
            if "Not found" in str(exc):
                return None
            raise
        data = resp.json()
        if data.get("draft") or data.get("prerelease"):
            return None
        return data

    @property
    def rate_remaining(self) -> int | None:
        return self._last_remaining
