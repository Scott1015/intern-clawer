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
    def __init__(self, timeout: int = 30, impersonate: str = "chrome131"):
        self.timeout = timeout
        self.impersonate = impersonate
        self._session = None

    def _get_session(self):
        if self._session is not None:
            return self._session
        try:
            import cloudscraper
            self._session = cloudscraper.create_scraper()
        except ImportError:
            try:
                from curl_cffi import requests
                self._session = requests.Session()
                self._session.impersonate = self.impersonate
            except ImportError:
                import requests
                self._session = requests.Session()
        self._session.headers.update({
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "en-US,en;q=0.9",
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        })
        return self._session

    def get(self, url: str, headers: Optional[Dict[str, str]] = None, **kwargs) -> SimpleResponse:
        session = self._get_session()
        req_headers = session.headers.copy()
        if headers:
            req_headers.update(headers)

        try:
            response = session.get(
                url,
                headers=req_headers,
                timeout=kwargs.get("timeout", self.timeout),
                verify=kwargs.get("verify", False),
                allow_redirects=True,
            )
        except Exception:
            import requests as std_requests
            response = std_requests.get(
                url,
                headers=req_headers,
                timeout=kwargs.get("timeout", self.timeout),
                verify=kwargs.get("verify", False),
                allow_redirects=True,
            )

        return SimpleResponse(
            status_code=response.status_code,
            url=str(response.url),
            text=response.text,
            headers=dict(response.headers),
        )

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
