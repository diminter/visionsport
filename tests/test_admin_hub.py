import io
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.hub import Hub, get_hub
from app.hub_auth import HubAuth, HubConfig, SESSION_COOKIE, digest
from app.main import app
from config.supabase import SupabaseConfig
from database.supabase_client import SupabaseClient

USER = "391d64d5-787f-4490-bb05-1c74cef775f4"
MARKET = "8e41c962-e23b-4b6e-91e4-423eb243555e"
TOKEN = "S" * 43
CONFIG = HubConfig(SupabaseConfig("https://example.supabase.co", "sb_secret_synthetic"),
                   "sb_publishable_synthetic", "synthetic-session-signing-value-only")
NOW = datetime.now(UTC)
MARKET_FIELDS = {
    "country": "Poland", "country_code": "PL", "region": "Warsaw", "sport": "football",
    "competition": "Synthetic League", "reporters_needed": "4", "priority": "high", "status": "active",
}
DRAFT_FIELDS = {"content_id": "test-story", "edition": "1", "title": "Synthetic story",
                "message": "Coverage update", "category": "sports-news", "scheduled_at": "2026-12-10T12:00:00Z",
                "mode": "text", "action": "save"}


class FakeBackend:
    def __init__(self):
        self.role = "owner"
        self.session = {"user_id": USER, "expires_at": (NOW + timedelta(hours=2)).isoformat()}
        self.tokens = {digest(TOKEN)}
        self.locked = False
        self.backend_down = False
        self.calls = []
        self.market = None
        self.draft = None
        self.asset = None
        self.media = None
        self.review = None
        self.history = [{
            "content_id": "test-story", "edition": "1", "campaign_category": "sports-news", "platform": "facebook",
            "publication_key": "a" * 64, "state": "unknown", "post_id": None, "photo_id": None,
            "updated_at": "2026-12-10T12:00:00Z", "attempted_at": "2026-12-10T11:00:00Z",
            "reason": "timeout", "reconciliation": "operator review required",
        }]
        self.hub_client = SupabaseClient(CONFIG.supabase, transport=self.transport)

    def transport(self, request, timeout):
        parts = urlsplit(request.full_url)
        query = parse_qs(parts.query)
        method = request.get_method()
        name = parts.path.rsplit("/", 1)[-1]
        self.calls.append((method, name, query))
        if self.backend_down:
            raise TimeoutError("sb_secret_synthetic")
        data = json.loads(request.data) if request.data and "/object/" not in parts.path else {}
        if "/auth/" in parts.path:
            assert request.get_header("Apikey") == CONFIG.publishable_key
            result = {"user": {"id": USER}, "access_token": "must-not-appear"}
        else:
            assert request.get_header("Apikey") == CONFIG.supabase.secret_key
            if name == "vs_hub_login_attempt":
                result = not self.locked
            elif name == "hub_members":
                result = [{"user_id": USER, "role": self.role}]
            elif name == "hub_sessions":
                token_hash = query.get("token_hash", ["eq."])[0][3:]
                if method == "POST":
                    self.tokens.add(data["token_hash"])
                    result = None
                elif method == "DELETE":
                    self.tokens.remove(token_hash)
                    result = None
                else:
                    result = [self.session] if token_hash in self.tokens else []
            elif name == "recruitment_markets":
                if method == "GET":
                    result = [self.market] if self.market else []
                else:
                    self.market = {"id": MARKET, **data}
                    result = [self.market]
            elif name == "content_items":
                result = [self.draft] if self.draft else []
            elif name == "media_assets":
                result = [self.asset] if self.asset else []
            elif name in ("vs_save_marketing_draft", "vs_save_market_draft"):
                data = data.get("p_draft", data)
                self.draft = {key: data[f"p_{source}"] for key, source in (
                    ("content_id", "content_id"), ("edition", "edition"), ("title", "title"), ("message", "message"),
                    ("scheduled_at", "scheduled_at"), ("platform", "platform"), ("destination_page_id", "page_id"),
                    ("publication_key", "key"), ("fingerprint", "fingerprint"), ("image_sha256", "image_sha256"),
                    ("campaign_category", "category"),
                )}
                if data["p_object_path"]:
                    self.asset = {"bucket": "social-banners", "object_path": data["p_object_path"],
                                  "content_type": data["p_content_type"], "sha256": data["p_image_sha256"],
                                  "size_bytes": data["p_size_bytes"]}
                result = True
            elif "/object/" in parts.path:
                if method == "POST":
                    assert request.get_header("X-upsert") == "false"
                    self.media = request.data
                    result = {}
                else:
                    return io.BytesIO(self.media)
            elif name == "hub_drafts":
                result = [{**self.draft, "approval_state": "review requested" if self.review else "awaiting review",
                           "publication_state": "draft", "market_id": None}] if self.draft else []
            elif name == "hub_review_requests":
                self.review = data
                result = None
            elif name == "hub_publication_history":
                result = self.history
            elif name == "hub_metrics":
                result = [{"drafts": 0, "unknown": 1}]
            elif name == "agent_runs":
                result = []
            else:
                raise AssertionError("Unexpected test route.")
        return io.BytesIO(json.dumps(result).encode())


@pytest.fixture
def hub():
    backend = FakeBackend()
    auth = HubAuth(backend.hub_client, CONFIG)
    app.dependency_overrides[get_hub] = lambda: Hub(backend.hub_client, auth)
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=False) as client:
        yield backend, auth, client
    app.dependency_overrides.clear()


def setup(hub, role="owner"):
    backend, auth, client = hub
    backend.role = role
    client.cookies.set(SESSION_COOKIE, TOKEN)
    return backend, client, {"X-CSRF-Token": auth.sign(TOKEN, "csrf")}


def test_health_missing_dashboard_configuration(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/admin").status_code == 503


def test_unauthorized_expired_and_csrf(hub):
    backend, _, client = hub
    assert client.get("/admin/recruitment", follow_redirects=False).headers["location"] == "/admin/login"
    backend, client, headers = setup(hub)
    assert client.post("/admin/recruitment", data=MARKET_FIELDS).status_code == 403
    assert client.get("/admin").status_code == 200
    backend.session["expires_at"] = (NOW - timedelta(seconds=1)).isoformat()
    assert client.get("/admin/media/story/1", follow_redirects=False).status_code == 303
    assert client.post("/admin/recruitment", headers=headers, data=MARKET_FIELDS).status_code == 401


def test_login_logout_and_cookie_security(hub):
    backend, auth, client = hub
    challenge = client.get("/admin/login")
    csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', challenge.text).group(1)
    response = client.post("/admin/login", data={"email": "operator@example.invalid", "password": "synthetic-password", "csrf": csrf},
                           follow_redirects=False)
    assert response.status_code == 303
    cookie = response.headers["set-cookie"]
    assert SESSION_COOKIE in cookie and "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie
    token = client.cookies.get(SESSION_COOKIE)
    assert digest(token) in backend.tokens
    assert client.post("/admin/logout", headers={"X-CSRF-Token": auth.sign(token, "csrf")}, follow_redirects=False).status_code == 303
    assert digest(token) not in backend.tokens


def test_login_rate_limit_and_error_redaction(hub):
    backend, _, client = hub
    challenge = client.get("/admin/login")
    csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', challenge.text).group(1)
    backend.locked = True
    response = client.post("/admin/login", data={"email": "operator@example.invalid", "password": "synthetic-password", "csrf": csrf})
    assert response.status_code == 429
    assert "synthetic-password" not in response.text
    backend.backend_down = True
    assert "sb_secret" not in client.post("/admin/login", data={"email": "operator@example.invalid", "password": "p", "csrf": csrf}).text


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_market_write_is_forbidden_to_other_roles(hub, role):
    backend, client, headers = setup(hub, role)
    assert client.post("/admin/recruitment", data=MARKET_FIELDS, headers=headers).status_code == 403
    assert backend.market is None


def test_recruitment_manager_filters_creates_and_validates(hub):
    backend, client, headers = setup(hub, "recruitment-manager")
    assert client.post("/admin/recruitment", data={**MARKET_FIELDS, "country_code": "ZZ"}, headers=headers).status_code == 422
    assert client.post("/admin/recruitment", data=MARKET_FIELDS, headers=headers, follow_redirects=False).status_code == 303
    assert client.get("/admin/recruitment?country_code=PL&sport=football&q=Warsaw").status_code == 200
    assert backend.calls[-1][2]["country_code"] == ["eq.PL"]
    assert "Warsaw" in client.get("/admin/recruitment").text
    assert client.get(f"/admin/content/new?market_id={MARKET}").status_code == 200
    assert client.post("/admin/content", data=DRAFT_FIELDS, headers=headers).status_code == 403


def test_draft_creation_preview_review_and_immutability(hub):
    backend, client, headers = setup(hub, "editor")
    assert client.post("/admin/content", data=DRAFT_FIELDS, headers=headers, follow_redirects=False).status_code == 303
    url = "/admin/content/test-story/1"
    assert backend.draft["fingerprint"] in client.get(url).text
    assert "Awaiting review" in client.get(url).text
    assert client.post(url + "/review", headers=headers, follow_redirects=False).status_code == 303
    assert backend.review["fingerprint"] == backend.draft["fingerprint"]
    assert not any(name == "editorial_approvals" for _, name, _ in backend.calls)
    assert "Review requested" in client.get(url).text
    result = client.post("/admin/content", data={**DRAFT_FIELDS, "message": "changed"}, headers=headers)
    assert result.status_code == 422 and "already exists" in result.text


@pytest.mark.parametrize("image_format", ["PNG", "JPEG"])
def test_image_upload_final_bytes_and_integrity(hub, image_format):
    backend, client, headers = setup(hub, "editor")
    file = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(file, format=image_format)
    filename = "cover.png" if image_format == "PNG" else "cover.jpg"
    fields = {**DRAFT_FIELDS, "mode": "manual"}
    preview = client.post("/admin/content", data={**fields, "action": "preview"}, headers=headers,
                          files={"artwork": (filename, file.getvalue())})
    assert preview.status_code == 200 and "Preview only" in preview.text and backend.media is None
    response = client.post("/admin/content", data=fields, headers=headers,
                           files={"artwork": (filename, file.getvalue())}, follow_redirects=False)
    assert response.status_code == 303
    assert client.get("/admin/media/test-story/1").content == backend.media
    backend.media = b"corrupted"
    assert client.get("/admin/media/test-story/1").status_code == 503


def test_invalid_and_oversized_upload(hub):
    _, client, headers = setup(hub, "editor")
    response = client.post("/admin/content", data={**DRAFT_FIELDS, "mode": "manual"}, headers=headers,
                           files={"artwork": ("bad.png", b"invalid")})
    assert response.status_code == 422
    large = b"x" * (10_000_000 + 1)
    response = client.post("/admin/content", data={**DRAFT_FIELDS, "mode": "manual"}, headers=headers,
                           files={"artwork": ("large.png", large)})
    assert response.status_code == 413


def test_history_calendar_xss_and_safe_backend_failure(hub):
    backend, client, headers = setup(hub)
    result = client.get("/admin/history?state=unknown&platform=facebook&from=2026-12-10")
    assert result.status_code == 200 and "operator review required" in result.text
    assert backend.calls[-1][2]["state"] == ["eq.unknown"]
    client.post("/admin/content", data={**DRAFT_FIELDS, "message": "<script>alert(1)</script>"}, headers=headers)
    assert "&lt;script&gt;" in client.get("/admin/content/test-story/1").text
    assert "CSP" not in client.get("/admin").text
    calendar = client.get("/admin/calendar?date=2026-12-10&view=week&timezone=Europe/Warsaw")
    assert calendar.status_code == 200 and "13:00 CET" in calendar.text
    backend.backend_down = True
    failure = client.get("/admin/history")
    assert failure.status_code == 503 and "sb_secret" not in failure.text
