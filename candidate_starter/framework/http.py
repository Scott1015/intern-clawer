import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


@dataclass
class SimpleResponse:
    status_code: int
    url: str
    text: str
    headers: Dict[str, str]


class HttpClient:
    def __init__(self, timeout: int = 30, impersonate: str = "chrome131",
                 max_retries: int = 3, retry_backoff: float = 1.0):
        self.timeout = timeout
        self.impersonate = impersonate
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff

    def _request_curl_cffi(self, url, headers, timeout, impersonate):
        """Make request via curl_cffi (TLS-fingerprint-aware)."""
        from curl_cffi import requests as curl_requests
        return curl_requests.get(
            url, headers=headers, timeout=timeout,
            impersonate=impersonate, verify=False,
            allow_redirects=True,
        )

    def _request_standard(self, url, headers, timeout):
        """Fallback to standard requests when curl_cffi is unavailable."""
        import requests as std_requests
        return std_requests.get(
            url, headers=headers, timeout=timeout,
            verify=False, allow_redirects=True,
        )

    def get(self, url: str, headers: Optional[Dict[str, str]] = None, **kwargs) -> SimpleResponse:
        headers = headers or {}
        timeout = kwargs.get("timeout", self.timeout)
        impersonate = kwargs.get("impersonate", self.impersonate)
        last_exc = None

        for attempt in range(self.max_retries + 1):
            try:
                try:
                    response = self._request_curl_cffi(url, headers, timeout, impersonate)
                except ImportError:
                    response = self._request_standard(url, headers, timeout)

                if response.status_code < 500:
                    return SimpleResponse(
                        status_code=response.status_code,
                        url=str(response.url),
                        text=response.text,
                        headers=dict(response.headers),
                    )
                # 5xx — retry
                last_exc = RuntimeError(
                    f"Server error {response.status_code} for {url}"
                )
            except Exception as exc:
                # Transient network errors (DNS, connection, timeout) — retry
                last_exc = exc

            if attempt < self.max_retries:
                wait = self.retry_backoff * (2 ** attempt)
                time.sleep(wait)

        raise last_exc

    def from_fixture(self, fixture_path: str, base_dir: Path) -> SimpleResponse:
        path = Path(fixture_path)
        if not path.is_absolute():
            path = base_dir / path
        return SimpleResponse(
            status_code=200,
            url=path.as_uri(),
            text=path.read_text(encoding="utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
        )
