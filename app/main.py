from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.hub import render, router
from database.supabase_client import SupabaseError

app = FastAPI(title="Vision Sport", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(router)
app.mount("/admin-assets", StaticFiles(directory=Path(__file__).parent / "hub_static"), name="hub-assets")


class AdminBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].startswith("/admin"):
            return await self.app(scope, receive, send)
        limit = 10_000_000 + 192 * 1024 if scope["path"] == "/admin/content" else 32 * 1024
        headers = dict(scope["headers"])
        length = headers.get(b"content-length")
        if length is not None and (not length.isdigit() or len(length) > 10 or int(length) > limit):
            return await PlainTextResponse("Request is too large.", status_code=413)(scope, receive, send)
        total = 0

        async def bounded_receive():
            nonlocal total
            message = await receive()
            total += len(message.get("body", b""))
            if total > limit:
                raise HTTPException(413, "Request is too large.")
            return message

        await self.app(scope, bounded_receive, send)


app.add_middleware(AdminBodyLimit)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        response = render(request, "error", status=500, error="The request could not be completed.")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    if request.url.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 401 and request.method == "GET" and request.url.path.startswith("/admin"):
        return RedirectResponse("/admin/login", status_code=303)
    if request.url.path.startswith("/admin"):
        fallback = {400: "The submitted form is invalid.", 403: "Access is denied.", 404: "This page is unavailable.",
                    409: "The record has changed.", 413: "Request is too large.", 422: "The submitted fields are invalid.",
                    503: "Dashboard configuration is unavailable."}
        return render(request, "error", status=exc.status_code, error=fallback.get(exc.status_code, "Request failed."))
    return PlainTextResponse("Request failed.", status_code=exc.status_code)


@app.exception_handler(SupabaseError)
async def upstream_error(request: Request, exc: SupabaseError):
    if exc.code in ("login_rate_limited", "rate_limited"):
        response = render(request, "error", status=429, error="Too many requests. Wait five minutes and try again.")
        response.headers["Retry-After"] = "300"
        return response
    return render(request, "error", status=503, error="The data service is unavailable. Try again later.")


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    return render(request, "error", status=500, error="The request could not be completed.")


@app.get("/")
def root():
    return RedirectResponse("/admin", status_code=303)


@app.get("/health")
def health() -> dict[str, Literal["ok"]]:
    return {"status": "ok"}
