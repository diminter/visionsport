import hashlib
import io
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from PIL import Image

from agents.facebook_publisher import FACEBOOK_PAGE_ID, PublicationStatus, PublisherPolicy
from agents.live_publication import LIVE_CONFIRMATION, execute_publication
from agents.publication_preparation import prepare_draft, write_preview
from agents.supabase_connection import SCHEMA_VERSION
from brand.launch_banner import SIZE, render_banner
from config.facebook import FacebookConfig
from config.supabase import SupabaseConfig
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_drafts import SupabaseDraftRepository
from database.supabase_storage import SupabaseStorage

DUE = datetime(2026, 12, 1, tzinfo=UTC)
SUPABASE = SupabaseConfig("https://example.supabase.co", "sb_secret_synthetic")
FACEBOOK = FacebookConfig.from_env({
    "FACEBOOK_APP_ID": "111", "FACEBOOK_APP_SECRET": "fake-secret",
    "FACEBOOK_PAGE_ID": FACEBOOK_PAGE_ID, "FACEBOOK_PAGE_TOKEN": "fake-token",
})
POST_ID = f"{FACEBOOK_PAGE_ID}_1234"


def pack(data):
    return io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())


class HostedFixture:
    def __init__(self):
        self.row = None
        self.media = None
        self.image = None
        self.saved = 0
        self.approval = None
        self.claim_id = str(uuid4())
        self.state = None
        self.lock = Lock()
        self.outcome = None
        self.fail_outcome = False
        self.revoke_at_dispatch = False
        self.offline = False
        self.client = SupabaseClient(SUPABASE, transport=self.transport)

    def transport(self, request, _timeout):
        assert request.get_header("Apikey") == SUPABASE.secret_key
        if self.offline:
            raise TimeoutError(SUPABASE.secret_key)
        path = urlsplit(request.full_url).path
        method = request.get_method()
        if path.endswith("/vs_schema_status"):
            return pack({"version": SCHEMA_VERSION, "tables_ready": True, "registry_ready": True, "lifecycle_ready": True, "marketing_ready": True, "hub_ready": True})
        if "/bucket/" in path:
            return pack({"id": path.split("/")[-1], "public": False})
        if path.endswith("/content_items"):
            return pack([self.row] if self.row is not None else [])
        if path.endswith("/media_assets"):
            return pack([self.media])
        if path.endswith("/editorial_approvals"):
            return pack([self.approval] if self.approval is not None else [])
        if "/object/" in path:
            if method == "POST":
                assert request.get_header("X-upsert") == "false"
                self.image = request.data
                return pack({})
            return pack(self.image)
        data = json.loads(request.data) if request.data else None
        if path.endswith(("/vs_save_publication_draft", "/vs_save_marketing_draft")):
            self.saved += 1
            self.row = {
                "content_id": data["p_content_id"], "edition": data["p_edition"],
                "title": data["p_title"], "message": data["p_message"], "scheduled_at": data["p_scheduled_at"],
                "campaign_category": data.get("p_category"), "platform": data["p_platform"], "destination_page_id": data["p_page_id"],
                "publication_key": data["p_key"], "fingerprint": data["p_fingerprint"], "image_sha256": data["p_image_sha256"],
            }
            if self.image is not None:
                self.media = {
                    "bucket": "social-banners", "object_path": data["p_object_path"], "sha256": data["p_image_sha256"],
                    "content_type": data["p_content_type"], "size_bytes": data["p_size_bytes"],
                }
            return pack(True)
        if path.endswith("/vs_authorize_dispatch"):
            with self.lock:
                if self.revoke_at_dispatch:
                    self.approval["revoked"] = True
                    raise OSError("fake-token")
                if self.state is not None:
                    return pack(None)
                assert data["p_fingerprint"] == self.approval["fingerprint"]
                assert data["p_approval"] == self.approval["reference"]
                self.state = "attempted"
                return pack(self.claim_id)
        if path.endswith("/publication_registry"):
            return pack([{
                "claim_id": self.claim_id, "state": self.state, "fingerprint": self.row["fingerprint"],
                "post_id": None, "photo_id": None, "reason": None,
            }])
        if path.endswith("/vs_record_outcome"):
            if self.fail_outcome:
                raise TimeoutError(SUPABASE.secret_key)
            self.outcome = data
            self.state = data["p_state"]
            return pack(True)
        pytest.fail("Unexpected mocked Supabase route.")

    def prepare(self, **changes):
        values = {
            "content_id": "launch", "edition": "1", "title": "Vision Sport", "message": "Score ⚽",
            "scheduled_at": DUE,
        } | changes
        return prepare_draft(SupabaseDraftRepository(self.client), SupabaseStorage(self.client), **values)

    def approve(self, **changes):
        now = datetime.now(UTC)
        self.approval = {
            "reference": "review-1", "fingerprint": self.row["fingerprint"], "approved_by": "editor",
            "approved_at": (now - timedelta(hours=1)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "revoked": False,
        } | changes


class MetaFixture:
    def __init__(self, hosted, *, response=None, token_valid=True, verify=True):
        self.hosted = hosted
        self.writes = []
        self.reads = []
        self.token_valid = token_valid
        self.verify = verify
        self.response = {"id": POST_ID} if response is None else response

    def __call__(self, request, _timeout):
        path = urlsplit(request.full_url).path
        if request.get_method() == "POST":
            assert self.hosted.state == "attempted"
            self.writes.append(path)
            if isinstance(self.response, Exception):
                raise self.response
            return pack(self.response)
        self.reads.append(path)
        if path.endswith("/debug_token"):
            return pack({"data": {
                "is_valid": self.token_valid, "app_id": "111", "type": "PAGE", "expires_at": 0,
                "scopes": ["pages_read_engagement", "pages_manage_posts", "pages_show_list"],
            }})
        if path.endswith("/me"):
            return pack({"id": FACEBOOK_PAGE_ID, "name": "Vision Sport"})
        assert self.hosted.state == "published"
        return pack({"id": POST_ID if self.verify else "123"})


def run(hosted, meta, **changes):
    kwargs = {
        "content_id": "launch", "edition": "1", "approval_reference": "review-1", "live": True,
        "policy": PublisherPolicy(auto_publish_enabled=True, dry_run=False), "confirmation": LIVE_CONFIRMATION,
        "owner_gate": True, "facebook": FACEBOOK, "transport": meta,
    } | changes
    return execute_publication(hosted.client, **kwargs)


def test_banner_is_deterministic_png_and_preview_contains_exact_bytes(monkeypatch):
    image = render_banner()
    assert image == render_banner()
    with Image.open(io.BytesIO(image)) as banner:
        assert banner.format == "PNG" and banner.size == SIZE
    hosted = HostedFixture()
    draft = hosted.prepare(image=image)
    preview_files = {}
    monkeypatch.setattr(Path, "mkdir", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(Path, "write_bytes", lambda path, data: preview_files.update({path.name: data}))
    monkeypatch.setattr(Path, "write_text", lambda path, data, **_kwargs: preview_files.update({path.name: data}))
    write_preview(draft, image, Path("preview"))
    assert preview_files["banner.png"] == hosted.image
    assert preview_files["message.txt"] == draft.message.encode()
    preview = json.loads(preview_files["preview.json"])
    assert preview["fingerprint"] == draft.fingerprint
    assert preview["image_sha256"] == hashlib.sha256(image).hexdigest()


def test_prepare_repeats_identical_edition_and_blocks_edits():
    hosted = HostedFixture()
    original = hosted.prepare()
    assert hosted.prepare() == original
    assert hosted.saved == 2 and hosted.approval is None
    with pytest.raises(SupabaseError, match="edition_is_immutable"):
        hosted.prepare(message="Different")
    assert hosted.saved == 2


@pytest.mark.parametrize("changes", [
    {"approval_reference": ""},
    {"policy": PublisherPolicy()},
    {"confirmation": "wrong"},
    {"owner_gate": False},
])
def test_missing_required_flags_or_reference_block_before_network(changes):
    hosted = HostedFixture()
    hosted.offline = True
    meta = MetaFixture(hosted)
    assert run(hosted, meta, **changes).status is PublicationStatus.BLOCKED
    assert meta.reads == meta.writes == []


@pytest.mark.parametrize("condition", ["missing", "expired", "revoked", "dispatch_revoked", "wrong_fingerprint", "token"])
def test_preflight_safety_blocks_invalid_approval_or_token(condition):
    hosted = HostedFixture()
    hosted.prepare()
    if condition != "missing":
        approval = {}
        if condition == "expired":
            approval["expires_at"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        if condition == "revoked":
            approval["revoked"] = True
        if condition == "wrong_fingerprint":
            approval["fingerprint"] = "b" * 64
        hosted.approve(**approval)
    hosted.revoke_at_dispatch = condition == "dispatch_revoked"
    meta = MetaFixture(hosted, token_valid=condition != "token")
    assert run(hosted, meta).status is PublicationStatus.BLOCKED
    assert hosted.state is None
    assert meta.writes == []


@pytest.mark.parametrize("condition", ["text", "page", "image", "supabase"])
def test_invalid_or_unavailable_draft_never_calls_meta(condition):
    hosted = HostedFixture()
    hosted.prepare(image=render_banner() if condition == "image" else None)
    hosted.approve()
    if condition == "text":
        hosted.row["message"] = "Edited text"
    elif condition == "page":
        hosted.row["destination_page_id"] = "999"
    elif condition == "image":
        hosted.image = b"changed bytes"
    else:
        hosted.offline = True
    meta = MetaFixture(hosted)
    assert run(hosted, meta).status is PublicationStatus.BLOCKED
    assert meta.writes == meta.reads == []


def test_default_dry_run_ignores_facebook_and_does_not_authorize():
    hosted = HostedFixture()
    hosted.prepare()
    meta = MetaFixture(hosted)
    result = execute_publication(
        hosted.client, content_id="launch", edition="1", approval_reference="", policy=PublisherPolicy(), transport=meta,
    )
    assert result.status is PublicationStatus.DRY_RUN
    assert hosted.state is None and meta.reads == meta.writes == []


@pytest.mark.parametrize("photo", [False, True])
def test_success_persists_ids_before_readback_and_blocks_duplicate(photo):
    hosted = HostedFixture()
    hosted.prepare(image=render_banner() if photo else None)
    hosted.approve()
    meta = MetaFixture(hosted, response={"id": "456", "post_id": POST_ID} if photo else None)
    result = run(hosted, meta)
    assert result.status is PublicationStatus.PUBLISHED
    assert result.verification == "verified"
    assert hosted.outcome["p_post_id"] == POST_ID
    assert hosted.outcome["p_photo_id"] == ("456" if photo else None)
    assert meta.writes[0].endswith("/photos" if photo else "/feed")
    assert run(hosted, meta).status is PublicationStatus.DUPLICATE
    assert len(meta.writes) == 1


def test_read_back_failure_never_retries_post():
    hosted = HostedFixture()
    hosted.prepare()
    hosted.approve()
    meta = MetaFixture(hosted, verify=False)
    assert run(hosted, meta).verification == "operator_review_required"
    assert len(meta.writes) == 1 and hosted.state == "published"


@pytest.mark.parametrize("condition", ["lost_response", "missing_post_id", "outcome_unavailable"])
def test_uncertain_publication_persists_safe_state_and_never_retries(condition, capsys, caplog):
    hosted = HostedFixture()
    hosted.prepare(image=render_banner() if condition == "missing_post_id" else None)
    hosted.approve()
    hosted.fail_outcome = condition == "outcome_unavailable"
    meta = MetaFixture(hosted, response={
        "lost_response": TimeoutError("fake-token"), "missing_post_id": {"id": "456"}, "outcome_unavailable": None,
    }[condition])
    result = run(hosted, meta)
    assert result.status is PublicationStatus.PUBLISH_UNKNOWN
    assert hosted.state == ("attempted" if hosted.fail_outcome else "unknown")
    assert run(hosted, meta).reason == "reconciliation_required"
    assert len(meta.writes) == 1
    assert "secret" not in repr(result) + capsys.readouterr().out + caplog.text


def test_concurrent_requests_make_one_facebook_write():
    hosted = HostedFixture()
    hosted.prepare()
    hosted.approve()
    meta = MetaFixture(hosted)
    with ThreadPoolExecutor(max_workers=2) as pool:
        status = list(pool.map(lambda _: run(hosted, meta).status, range(2)))
    assert status.count(PublicationStatus.PUBLISHED) == 1
    assert len(meta.writes) == 1


def test_custom_media_uses_exact_normalized_bytes_and_preserves_edition():
    from agents.publication_preparation import build_draft, persist_draft
    from providers.publication_media import ManualUpload

    hosted = HostedFixture()
    repository = SupabaseDraftRepository(hosted.client)
    storage = SupabaseStorage(hosted.client)
    raw = io.BytesIO()
    Image.new("RGB", (32, 24), "yellow").save(raw, format="JPEG")
    prepared = build_draft(
        content_id="launch", edition="2", title="Comic", message="Matchday", scheduled_at=DUE,
        media_source=ManualUpload(raw.getvalue(), ".jpg"),
    )
    draft = persist_draft(prepared, repository, storage)
    assert storage.download(draft.media) == prepared.image == hosted.image
    assert draft.media.object_path.endswith(".jpg")
    assert persist_draft(prepared, repository, storage) == draft

    edited = build_draft(
        content_id="launch", edition="2", title="Comic", message="Edited", scheduled_at=DUE,
        media_source=ManualUpload(raw.getvalue(), ".jpg"),
    )
    with pytest.raises(SupabaseError, match="edition_is_immutable"):
        persist_draft(edited, repository, storage)
    assert hosted.row["fingerprint"] == draft.fingerprint


def test_cross_edition_dispatch_conflict_is_reported_without_posting():
    from urllib.error import HTTPError

    hosted = HostedFixture()
    hosted.prepare()
    hosted.approve()

    def transport(request, timeout):
        if request.full_url.endswith("/vs_authorize_dispatch"):
            raise HTTPError(request.full_url, 409, "fake-token", {}, None)
        return hosted.transport(request, timeout)

    hosted.client = SupabaseClient(SUPABASE, transport=transport)
    meta = MetaFixture(hosted)
    result = run(hosted, meta)
    assert result.status is PublicationStatus.BLOCKED
    assert result.reason == "reconciliation_required"
    assert meta.writes == []


def test_categorized_draft_round_trips_and_authorizes_with_exact_fingerprint():
    from agents.publication_preparation import build_draft, persist_draft
    from config.marketing import CampaignCategory

    hosted = HostedFixture()
    repository = SupabaseDraftRepository(hosted.client)
    storage = SupabaseStorage(hosted.client)
    inputs = dict(content_id="launch", edition="1", title="Coverage", message="Coverage update", scheduled_at=DUE)
    original = build_draft(**inputs, campaign_category=CampaignCategory.LIVE_SPORTS_DATA)
    persist_draft(original, repository, storage)
    assert repository.load("launch", "1") == original.draft
    with pytest.raises(SupabaseError, match="edition_is_immutable"):
        persist_draft(build_draft(**inputs, campaign_category=CampaignCategory.SPORTS_NEWS), repository, storage)
    hosted.approve()
    meta = MetaFixture(hosted)
    assert run(hosted, meta).status is PublicationStatus.PUBLISHED
    assert len(meta.writes) == 1
