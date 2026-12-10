"""Minimal authenticated transport for Supabase PostgREST and Storage."""

import json
import math
from collections.abc import Callable
from typing import ContextManager, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from config.supabase import SupabaseConfig


class Response(Protocol):
    def read(self, size: int) -> bytes: ...


Transport = Callable[[Request, float], ContextManager[Response]]


class SupabaseError(RuntimeError):
    def __init__(self, code: str, *, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class NoRedirects(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _http_error(status: int) -> SupabaseError:
    code = {
        401: "authentication_failed", 403: "access_denied", 404: "not_found",
        409: "conflict", 429: "rate_limited",
    }.get(status, "http_error")
    return SupabaseError(code, status=status)


class SupabaseClient:
    def __init__(self, config: SupabaseConfig, *, transport: Transport | None = None, timeout: float = 10) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid Supabase timeout.")
        self._config = config
        self._timeout = timeout
        if transport is None:
            opener = build_opener(ProxyHandler({}), NoRedirects())

            def transport(request: Request, timeout: float) -> ContextManager[Response]:
                return opener.open(request, timeout=timeout)

        self._transport = transport

    def request(
        self, method: str, path: str, *, data: bytes | None = None,
        headers: dict[str, str] | None = None, limit: int = 1024 * 1024, api_key: str | None = None,
    ) -> bytes:
        if not path.startswith(("/rest/v1/", "/storage/v1/")) and not (
            path == "/auth/v1/token?grant_type=password" and api_key is not None
        ):
            raise SupabaseError("invalid_path")
        request = Request(self._config.url + path, data=data, method=method, headers=headers or {})
        # The gateway accepts current server keys in apikey. They are opaque strings.
        request.add_unredirected_header("apikey", api_key if api_key is not None else self._config.secret_key)
        try:
            with self._transport(request, self._timeout) as response:
                status = getattr(response, "status", 200)
                if not 200 <= status < 300:
                    raise _http_error(status)
                body = response.read(limit + 1)
        except HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            raise _http_error(exc.code) from None
        except SupabaseError:
            raise
        except TimeoutError:
            raise SupabaseError("timeout") from None
        except URLError as exc:
            code = "timeout" if isinstance(exc.reason, TimeoutError) else "network_error"
            raise SupabaseError(code) from None
        except OSError:
            raise SupabaseError("network_error") from None
        except Exception:
            raise SupabaseError("transport_error") from None

        if not isinstance(body, bytes) or len(body) > limit:
            raise SupabaseError("invalid_response")
        return body

    def json(self, method: str, path: str, *, payload: dict | None = None) -> object:
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        raw = self.request(method, path, headers=headers, data=data)
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise SupabaseError("invalid_response") from None

    def rpc(self, name: str, arguments: dict) -> object:
        return self.json("POST", f"/rest/v1/rpc/{name}", payload=arguments)

    def auth_password(self, publishable_key: str, email: str, password: str) -> str:
        raw = self.request(
            "POST", "/auth/v1/token?grant_type=password",
            api_key=publishable_key, headers={"Content-Type": "application/json"},
            data=json.dumps({"email": email, "password": password}).encode("utf-8"),
        )
        try:
            identifier = json.loads(raw)["user"]["id"]
            if not isinstance(identifier, str):
                raise ValueError
            return identifier
        except (ValueError, KeyError, TypeError):
            raise SupabaseError("invalid_auth_response") from None