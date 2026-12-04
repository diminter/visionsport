"""Read-only Facebook Graph API adapter."""

import json
from collections.abc import Callable
from typing import BinaryIO, ContextManager
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from config.facebook import FacebookConfig

GRAPH_ORIGIN = "https://graph.facebook.com"
MAX_RESPONSE_BYTES = 64 * 1024
Transport = Callable[[Request, float], ContextManager[BinaryIO]]


class FacebookAPIError(RuntimeError):
    """An API failure with a fixed, log-safe message."""

    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a bearer header or a token-bearing query to another URL.
        return None


def _api_error(status: int, graph_code: object = None) -> FacebookAPIError:
    if status == 429 or graph_code in (4, 17, 32, 613):
        return FacebookAPIError("rate_limited", "Meta rate limited the request. Retry later.", status=status)
    if status == 401 or graph_code == 190:
        return FacebookAPIError("authentication", "Meta rejected a credential. Verify and rotate the relevant token or app secret.", status=status)
    if status == 403 or graph_code in (10, 200):
        return FacebookAPIError("access_denied", "Meta denied access. Check app permissions and Page access.", status=status)
    return FacebookAPIError("api_error", "Meta rejected the request. Check the Graph API version and app configuration.", status=status)


def _read_json(response: BinaryIO) -> object:
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise FacebookAPIError("invalid_response", "Meta returned an oversized response.")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise FacebookAPIError("invalid_response", "Meta returned invalid JSON.") from None


def _graph_error(payload: object) -> object:
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return payload["error"].get("code")
    return None


class FacebookClient:
    def __init__(
        self,
        config: FacebookConfig,
        *,
        transport: Transport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._config = config
        self._transport = transport if transport is not None else build_opener(ProxyHandler({}), NoRedirects()).open
        self._timeout = timeout

    def inspect_page_token(self) -> dict:
        return self._get(
            "debug_token",
            {"input_token": self._config.page_token},
            f"{self._config.app_id}|{self._config.app_secret}",
        )

    def get_page_identity(self) -> dict:
        return self._get("me", {"fields": "id,name"}, self._config.page_token)

    def _get(self, endpoint: str, params: dict[str, str], bearer: str) -> dict:
        url = f"{GRAPH_ORIGIN}/{self._config.api_version}/{endpoint}?{urlencode(params)}"
        request = Request(url, headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json"}, method="GET")
        try:
            with self._transport(request, self._timeout) as response:
                payload = _read_json(response)
        except HTTPError as exc:
            with exc:
                try:
                    code = _graph_error(_read_json(exc))
                except (FacebookAPIError, OSError):
                    code = None
                raise _api_error(exc.code, code) from None
        except TimeoutError:
            raise FacebookAPIError("timeout", "Meta request timed out. Retry later.") from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise FacebookAPIError("timeout", "Meta request timed out. Retry later.") from None
            raise FacebookAPIError("network_error", "Could not reach Meta over HTTPS. Check connectivity and retry.") from None
        except OSError:
            raise FacebookAPIError("network_error", "The HTTPS connection to Meta failed. Retry later.") from None

        if not isinstance(payload, dict):
            raise FacebookAPIError("invalid_response", "Meta returned an unexpected response structure.")
        if "error" in payload:
            raise _api_error(200, _graph_error(payload))
        return payload
