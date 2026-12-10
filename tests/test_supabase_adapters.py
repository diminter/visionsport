import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from PIL import Image

from agents.facebook_publisher import ContentType, FACEBOOK_PAGE_ID, PublicationRequest, PublisherPolicy, prepare_publication, publication_key
from agents.supabase_connection import check_connection
from config.supabase import SupabaseConfig, SupabaseConfigurationError
from database.publication_registry import RegistryState
from database.supabase_approvals import SupabaseApprovalRepository
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_publication_registry import SupabasePublicationRegistry
from database.supabase_storage import BUCKETS, StoragePolicy, SupabaseStorage

CONFIG = SupabaseConfig("https://example.supabase.co", "sb_secret_synthetic")
NOW = datetime(2026, 12, 6, tzinfo=UTC)


def mock_client(*payloads):
    calls = []
    replies = iter(payloads)

    def transport(request, timeout):
        calls.append(request)
        assert timeout == 10
        assert request.get_header("Apikey") == CONFIG.secret_key
        assert request.get_header("Authorization") is None
        payload = next(replies)
        if isinstance(payload, Exception):
            raise payload
        return io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

    return SupabaseClient(CONFIG, transport=transport), calls


@pytest.mark.parametrize("environment", [
    {},
    {"SUPABASE_URL": "http://example.supabase.co", "SUPABASE_SECRET_KEY": "sb_secret_dummy"},
    {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SECRET_KEY": "eyJ.legacy.jwt"},
    {"SUPABASE_URL": "https://example.supabase.co@invalid.test", "SUPABASE_SECRET_KEY": "sb_secret_dummy"},
])
def test_config_fails_closed(environment):
    with pytest.raises(SupabaseConfigurationError) as error:
        SupabaseConfig.from_env(environment)
    assert "dummy" not in str(error.value)
    assert CONFIG.secret_key not in repr(CONFIG)


def test_diagnostics_use_get_only_and_private_bucket_metadata():
    client, calls = mock_client(
        {"version": "20261210000100", "tables_ready": True, "registry_ready": True, "lifecycle_ready": True, "marketing_ready": True, "hub_ready": True},
        *({"id": bucket, "public": False} for bucket in BUCKETS),
    )
    check_connection(client)
    assert [request.get_method() for request in calls] == ["GET"] * 4
    assert [urlsplit(request.full_url).path for request in calls] == [
        "/rest/v1/rpc/vs_schema_status", *(f"/storage/v1/bucket/{bucket}" for bucket in BUCKETS),
    ]


def test_diagnostics_reject_public_bucket():
    client, _ = mock_client(
        {"version": "20261210000100", "tables_ready": True, "registry_ready": True, "lifecycle_ready": True, "marketing_ready": True, "hub_ready": True},
        {"id": BUCKETS[0], "public": True},
    )
    with pytest.raises(SupabaseError, match="bucket_mismatch"):
        check_connection(client)


@pytest.mark.parametrize(("failure", "code"), [
    (HTTPError("https://example.invalid/sb_secret_synthetic", 401, "sb_secret_synthetic", {}, None), "authentication_failed"),
    (HTTPError("https://example.invalid/sb_secret_synthetic", 403, "sb_secret_synthetic", {}, None), "access_denied"),
    (URLError(TimeoutError("sb_secret_synthetic")), "timeout"),
])
def test_transport_errors_redact_credentials(failure, code, caplog):
    client, _ = mock_client(failure)
    with pytest.raises(SupabaseError, match=code) as error:
        check_connection(client)
    assert CONFIG.secret_key not in repr(error.value) + caplog.text
    assert error.value.__suppress_context__


def test_cli_summary_uses_fixed_messages(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_URL", CONFIG.url)
    monkeypatch.setenv("SUPABASE_SECRET_KEY", CONFIG.secret_key)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    client, _ = mock_client(TimeoutError(CONFIG.secret_key))
    monkeypatch.setattr("agents.supabase_connection.SupabaseClient", lambda _: client)
    from agents.supabase_connection import main
    assert main() == 1
    output = capsys.readouterr()
    assert "timed out" in output.out
    assert CONFIG.secret_key not in output.out + output.err


def test_registry_calls_atomic_functions():
    claim_id = str(uuid4())
    key, fingerprint = "a" * 64, "b" * 64
    row = {
        "claim_id": claim_id, "state": "unknown", "fingerprint": fingerprint,
        "post_id": None, "photo_id": "123", "reason": "timeout",
    }
    client, calls = mock_client(claim_id, True, True, [row], None, True)
    registry = SupabasePublicationRegistry(client)
    assert registry.durable is True
    assert registry.claim(key, fingerprint) == claim_id
    registry.record_attempt(key, claim_id)
    registry.record_outcome(key, claim_id, RegistryState.UNKNOWN, photo_id="123", reason="timeout")
    assert registry.lookup(key).state is RegistryState.UNKNOWN
    assert registry.claim(key, fingerprint) is None
    registry.reconcile(key, claim_id, "incident-1", post_id="123_456")
    assert [urlsplit(call.full_url).path.split("/")[-1] for call in calls] == [
        "vs_claim", "vs_record_attempt", "vs_record_outcome", "publication_registry", "vs_claim", "vs_reconcile",
    ]
    assert json.loads(calls[0].data) == {"p_key": key, "p_fingerprint": fingerprint}
    assert json.loads(calls[-1].data)["p_claim"] == claim_id


def publication():
    return PublicationRequest(
        content_id="match-a", edition="1", content_type=ContentType.TEXT, message="Full time",
        scheduled_at=NOW, idempotency_key=publication_key("match-a", "1", "facebook", FACEBOOK_PAGE_ID),
    )


def approval_row():
    return {
        "reference": "review-1",
        "fingerprint": prepare_publication(publication(), PublisherPolicy()).fingerprint,
        "approved_by": "editor-1", "approved_at": (NOW - timedelta(hours=1)).isoformat(),
        "expires_at": (NOW + timedelta(hours=1)).isoformat(), "revoked": False,
    }


@pytest.mark.parametrize("changes", [{"revoked": True}, {"expires_at": NOW.isoformat()}])
def test_expired_or_revoked_approval_is_unavailable(changes):
    client, _ = mock_client([{**approval_row(), **changes}])
    repository = SupabaseApprovalRepository(client, clock=lambda: NOW)
    assert repository.lookup("review-1") is None


def test_approval_is_bound_to_exact_content_and_schedule():
    client, calls = mock_client([approval_row()])
    approval = SupabaseApprovalRepository(client, clock=lambda: NOW).lookup("review-1")
    assert approval.fingerprint == prepare_publication(publication(), PublisherPolicy()).fingerprint
    assert approval.fingerprint != prepare_publication(replace(publication(), message="Score corrected"), PublisherPolicy()).fingerprint
    assert approval.fingerprint != prepare_publication(
        replace(publication(), scheduled_at=NOW + timedelta(seconds=1)), PublisherPolicy(),
    ).fingerprint
    assert parse_qs(urlsplit(calls[0].full_url).query)["reference"] == ["eq.review-1"]


def png():
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return buffer.getvalue()


def test_storage_upload_download_integrity_and_no_overwrite():
    data = png()
    client, calls = mock_client({}, data, b"tampered")
    storage = SupabaseStorage(client)
    asset = storage.upload("social-banners", "match-a", data, "image/png")
    assert storage.download(asset) == data
    assert calls[0].get_method() == "POST"
    assert calls[0].get_header("X-upsert") == "false"
    assert calls[1].full_url.endswith(f"/object/authenticated/social-banners/{asset.object_path}")
    with pytest.raises(SupabaseError, match="integrity_mismatch"):
        storage.download(asset)


def test_storage_blocks_invalid_media_paths_and_default_delete():
    client, calls = mock_client({})
    storage = SupabaseStorage(client)
    with pytest.raises(SupabaseError, match="invalid_media"):
        storage.upload("social-banners", "match-a", b"fake", "image/png")
    with pytest.raises(SupabaseError, match="invalid_object_path"):
        storage.upload("social-banners", "../unsafe", png(), "image/png")
    asset = storage.upload("social-banners", "match-a", png(), "image/png")
    with pytest.raises(SupabaseError, match="deletion_disabled"):
        storage.delete(asset, created_at=NOW, approved=True)
    assert len(calls) == 1


def test_storage_deletes_only_after_retention_and_explicit_approval():
    client, calls = mock_client({}, [])
    storage = SupabaseStorage(client, policy=StoragePolicy(allow_delete=True))
    asset = storage.upload("social-banners", "match-a", png(), "image/png")
    with pytest.raises(SupabaseError, match="retention_active"):
        storage.delete(asset, created_at=datetime.now(UTC), approved=True)
    storage.delete(asset, created_at=datetime.now(UTC) - timedelta(days=31), approved=True)
    assert calls[-1].get_method() == "DELETE"
    assert json.loads(calls[-1].data) == {"prefixes": [asset.object_path]}
