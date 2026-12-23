from __future__ import annotations

import threading
import time
from typing import Any

import httpx

GATEWAY_ERRORS = (0, 502, 503, 504)
MIN_PAGE = 5


def split_userinfo(url: str) -> tuple[str, tuple[str, str] | None]:
    """Separate the password from the URL, which ends up in logs and errors."""
    parsed = httpx.URL(url)
    auth = (parsed.username, parsed.password) if parsed.userinfo else None
    return str(parsed.copy_with(userinfo=b"")), auth


class PatchworkError(RuntimeError):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"Patchwork API {status} for {url}: {body[:200]}")
        self.status = status
        self.url = url
        self.body = body


class PatchworkClient:
    """Thin synchronous wrapper around the Patchwork REST API.

    Defaults to https://patchwork.kernel.org with API v1.2.
    """

    def __init__(
        self,
        base_url: str = "https://patchwork.kernel.org",
        token: str | None = None,
        api_version: str = "1.2",
        timeout: float = 30.0,
        page_size: int = 20,
        retries: int = 3,
        concurrency: int = 1,
    ) -> None:
        base_url, auth = split_userinfo(base_url)
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.api_root = f"{self.base_url}/api/{api_version}"
        self.page_size = page_size
        self.retries = retries
        self._slots = threading.Semaphore(concurrency)
        self._projects: list[dict] | None = None
        headers = {
            "User-Agent": "patchwork-mcp",
            "Accept": "application/json",
        }
        if token:
            headers["Authorization"] = f"Token {token}"
        self._client = httpx.Client(
            timeout=timeout, headers=headers, auth=auth, follow_redirects=True
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PatchworkClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        if path_or_url.startswith("/api/"):
            return f"{self.base_url}{path_or_url}"
        return f"{self.api_root}{path_or_url}"

    def request(self, path_or_url: str, **params: Any) -> Any:
        url = self._url(path_or_url)
        clean = {k: v for k, v in params.items() if v is not None}
        for attempt in range(self.retries + 1):
            try:
                return self._get(url, clean)
            except PatchworkError as e:
                if e.status not in GATEWAY_ERRORS or attempt == self.retries:
                    raise
                time.sleep(1 + attempt)
        raise AssertionError("unreachable")

    def _get(self, url: str, params: dict) -> Any:
        try:
            with self._slots:
                resp = self._client.get(url, params=params)
        except httpx.TransportError as e:
            raise PatchworkError(0, url, f"{type(e).__name__}: {e}") from e
        if resp.status_code >= 400:
            raise PatchworkError(resp.status_code, str(resp.request.url), resp.text)
        return resp.json()

    def collect(self, path: str, limit: int, **params: Any) -> list[dict]:
        """Collect up to ``limit`` items across pages.

        Some proxies cut slow responses off, so a gateway error halves the page.
        """
        url = self._url(path)
        clean = {k: v for k, v in params.items() if v is not None}
        size = MIN_PAGE
        while size < min(limit, self.page_size):
            size *= 2
        items: list[dict] = []
        while len(items) < limit:
            query = {**clean, "per_page": size, "page": len(items) // size + 1}
            try:
                page = self._get(url, query)
            except PatchworkError as e:
                if e.status in GATEWAY_ERRORS and size > MIN_PAGE:
                    size //= 2
                    continue
                if e.status in GATEWAY_ERRORS:
                    page = self.request(path, **query)
                elif e.status == 404 and items:
                    break  # the page after the last one
                else:
                    raise
            items += page
            if len(page) < size:
                break
        return items[:limit]

    def projects(self) -> list[dict]:
        if self._projects is None:
            self._projects = self.collect("/projects/", 1000)
        return self._projects

    def has_project(self, project: str) -> bool:
        try:
            self.project(project)
        except PatchworkError as e:
            if e.status == 404:
                return False
            raise
        return True

    def project(self, link_name_or_id: str | int) -> dict:
        return self.request(f"/projects/{link_name_or_id}/")

    def patches(self, **params: Any) -> list[dict]:
        return self.request("/patches/", **params)

    def patch(self, patch_id: int) -> dict:
        return self.request(f"/patches/{patch_id}/")

    def covers(self, **params: Any) -> list[dict]:
        return self.request("/covers/", **params)

    def cover(self, cover_id: int) -> dict:
        return self.request(f"/covers/{cover_id}/")

    def series(self, series_id: int) -> dict:
        return self.request(f"/series/{series_id}/")

    def checks(self, patch_id: int) -> list[dict]:
        return self.collect(f"/api/patches/{patch_id}/checks/", 1000)

    def comments(self, kind: str, item_id: int) -> list[dict]:
        if kind not in ("patch", "cover"):
            raise ValueError("kind must be 'patch' or 'cover'")
        resource = {"patch": "patches", "cover": "covers"}[kind]
        return self.collect(f"/api/{resource}/{item_id}/comments/", 1000)
