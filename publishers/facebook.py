"""Read-only Facebook Graph API adapter."""

import json
from collections.abc import Callable
from http.client import HTTPException, IncompleteRead
from typing import BinaryIO, ContextManager
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from config.facebook import FacebookConfig

GRAPH_ORIGIN = "https://graph.facebook.com"
MAX_RESPONSE_BYTES = 64 * 1024
Transport = Callable[[Request, float], ContextManager[BinaryIO]]

RECOMMENDATIONS = {
    "redirect": "Meta returned a redirect. Verify the Graph API version and retry.",
    "rate_limited": "Meta rate limited the request. Retry later.",
    "authentication": "Meta rejected a credential. Verify and rotate the relevant token or app secret.",
    "access_denied": "Meta denied access. Check app permissions and Page access.",
    "api_error": "Meta rejected the request. Check the Graph API version and app configuration.",
    "invalid_response": "Meta returned an invalid response. Verify the Graph API version and response schema.",
    "invalid_token": "Meta reported the Page token is invalid. Rotate the Page token.",
    "empty_response": "Meta returned an empty response. Retry and check Meta service status.",
    "oversized_response": "Meta returned an oversized response. Check whether the endpoint schema changed.",
    "timeout": "Meta request timed out. Retry later.",
    "network_error": "The HTTPS connection to Meta failed. Check connectivity and retry.",
    "response_read_error": "The Meta response could not be read completely. Retry and check Meta service status.",
}


def safe_exception_type(exc: Exception) -> str:
    # Render only fixed names. Even a custom exception class name can contain sensitive data.
    for kind in (HTTPError, URLError, TimeoutError, IncompleteRead, HTTPException, EOFError, TypeError,
                 ValueError, AttributeError, RuntimeError, OSError):
        if type(exc) is kind:
            return kind.__name__
    return "Exception"


def _bounded_int(value: object, lower: int, upper: int) -> int | None:
    return value if type(value) is int and lower <= value <= upper else None


class FacebookAPIError(RuntimeError):
    """Structured failure whose display fields come from a fixed catalog."""

    def __init__(
        self,
        code: str,
        *,
        status: object = None,
        meta_code: object = None,
        meta_subcode: object = None,
        cause: Exception | None = None,
    ) -> None:
        self.code = code if code in RECOMMENDATIONS else "api_error"
        super().__init__(RECOMMENDATIONS[self.code])
        self.status = _bounded_int(status, 100, 599)
        self.meta_code = _bounded_int(meta_code, 0, 2**31 - 1)
        self.meta_subcode = _bounded_int(meta_subcode, 0, 2**31 - 1)
        self.exception_type = safe_exception_type(cause) if cause is not None else "FacebookAPIError"


class NoRedirects(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Let urllib's default handler raise HTTPError without parsing Location.
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _api_error(status: int, payload: object, *, cause: Exception | None = None) -> FacebookAPIError:
    error = payload.get("error") if isinstance(payload, dict) else None
    meta_code = _bounded_int(error.get("code"), 0, 2**31 - 1) if isinstance(error, dict) else None
    meta_subcode = error.get("error_subcode") if isinstance(error, dict) else None
    if 300 <= status < 400:
        code = "redirect"
    elif status == 429 or meta_code in (4, 17, 32, 613):
        code = "rate_limited"
    elif status == 401 or meta_code == 190:
        code = "authentication"
    elif status == 403 or meta_code in (10, 200):
        code = "access_denied"
    else:
        code = "api_error"
    return FacebookAPIError(code, status=status, meta_code=meta_code, meta_subcode=meta_subcode, cause=cause)


def _read_json(response: BinaryIO, status: int | None) -> object:
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if not isinstance(raw, bytes):
        raise FacebookAPIError("invalid_response", status=status)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise FacebookAPIError("oversized_response", status=status)
    if not raw.strip():
        raise FacebookAPIError("empty_response", status=status)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise FacebookAPIError("invalid_response", status=status, cause=exc) from None


def _http_error(exc: HTTPError) -> FacebookAPIError:
    payload = None
    body_error = None
    try:
        with exc:
            if not 300 <= exc.code < 400:
                payload = _read_json(exc, exc.code)
    except Exception as read_error:
        # The HTTP status still describes the failure if reading or closing its body fails.
        body_error = read_error
    return _api_error(exc.code, payload, cause=body_error or exc)


class FacebookClient:
    def __init__(
        self,
        config: FacebookConfig,
        *,
        transport: Transport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._config = config
        self._timeout = timeout
        if transport is None:
            opener = build_opener(ProxyHandler({}), NoRedirects())

            def transport(request: Request, timeout: float) -> ContextManager[BinaryIO]:
                return opener.open(request, timeout=timeout)

        self._transport = transport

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
        status = None
        try:
            with self._transport(request, self._timeout) as response:
                status = _bounded_int(getattr(response, "status", None), 100, 599)
                if status is not None and 300 <= status < 400:
                    raise _api_error(status, None)
                payload = _read_json(response, status)
        except HTTPError as exc:
            raise _http_error(exc) from None
        except TimeoutError as exc:
            raise FacebookAPIError("timeout", status=status, cause=exc) from None
        except URLError as exc:
            code = "timeout" if isinstance(exc.reason, TimeoutError) else "network_error"
            raise FacebookAPIError(code, cause=exc) from None
        except (HTTPException, EOFError) as exc:
            raise FacebookAPIError("response_read_error", status=status, cause=exc) from None
        except OSError as exc:
            code = "response_read_error" if status is not None else "network_error"
            raise FacebookAPIError(code, status=status, cause=exc) from None
        except Exception as exc:
            if status is not None and not isinstance(exc, FacebookAPIError):
                raise FacebookAPIError("response_read_error", status=status, cause=exc) from None
            raise

        if status is not None and status >= 400:
            raise _api_error(status, payload)
        if not isinstance(payload, dict):
            raise FacebookAPIError("invalid_response", status=status)
        if "error" in payload:
            raise _api_error(status or 200, payload)
        return payload
