import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from agents.facebook_publisher import (
    FACEBOOK_PAGE_ID, ApprovalRecord, ContentType, FacebookPublisher, MediaAsset,
    PublicationMode, PublicationRequest, PublicationStatus, PublisherPolicy,
    main, prepare_publication, publication_key,
)
from config.facebook import FacebookConfig
from database.publication_registry import InMemoryPublicationRegistry, PublicationRegistry, RegistryState

NOW = datetime(2026, 12, 4, tzinfo=UTC)
CONFIG = FacebookConfig.from_env({
    "FACEBOOK_APP_ID": "111",
    "FACEBOOK_APP_SECRET": "fake-app-secret",
    "FACEBOOK_PAGE_ID": FACEBOOK_PAGE_ID,
    "FACEBOOK_PAGE_TOKEN": "fake-page-token",
    "FACEBOOK_GRAPH_API_VERSION": "v28.1",
})
TOKEN = {
    "is_valid": True, "type": "PAGE", "app_id": "111", "expires_at": int(NOW.timestamp()) + 3600,
    "scopes": ["pages_read_engagement", "pages_manage_posts", "pages_show_list"],
}
LIVE_POLICY = PublisherPolicy(auto_publish_enabled=True, dry_run=False, timeout=8)


def request_for(mode=PublicationMode.LIVE, **changes):
    fields = {
        "content_id": "match-001", "edition": "1", "target_platform": "facebook",
        "destination_page_id": FACEBOOK_PAGE_ID, "content_type": ContentType.TEXT,
        "message": "Résultat ⚽", "scheduled_at": NOW, "mode": mode, "approval_reference": "approval-1",
    }
    fields.update(changes)
    fields.setdefault("idempotency_key", publication_key(
        fields["content_id"], fields["edition"], fields["target_platform"], fields["destination_page_id"],
    ))
    return PublicationRequest(**fields)


class SimulatedDurableRegistry(PublicationRegistry):
    """Simulates a durable adapter contract without a database or network."""

    durable = True

    def __init__(self):
        self.test_storage = InMemoryPublicationRegistry()

    def lookup(self, key):
        return self.test_storage.lookup(key)

    def claim(self, key, fingerprint):
        return self.test_storage.claim(key, fingerprint)

    def record_attempt(self, key, claim_id):
        self.test_storage.record_attempt(key, claim_id)

    def record_outcome(self, key, claim_id, state, **outcome):
        self.test_storage.record_outcome(key, claim_id, state, **outcome)

    def reconcile(self, key, claim_id, evidence_ref, *, post_id):
        self.test_storage.reconcile(key, claim_id, evidence_ref, post_id=post_id)


class MetaTransport:
    def __init__(self, *, token=None, page_id=FACEBOOK_PAGE_ID, response=None):
        self.token = TOKEN if token is None else token
        self.page_id = page_id
        self.response = {"id": f"{FACEBOOK_PAGE_ID}_1234"} if response is None else response
        self.writes = []
        self.read_count = 0

    def __call__(self, request, timeout):
        parts = urlsplit(request.full_url)
        assert parts.scheme == "https"
        assert parts.netloc == "graph.facebook.com"
        if request.get_method() == "POST":
            self.writes.append((request, timeout))
            payload = self.response
        else:
            self.read_count += 1
            if parts.path.endswith("/debug_token"):
                payload = {"data": self.token}
            else:
                assert parts.path.endswith("/me")
                payload = {"id": self.page_id, "name": "Vision Sport"}
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, bytes):
            return io.BytesIO(payload)
        return io.BytesIO(json.dumps(payload).encode())


def publisher_for(request, **overrides):
    transport = MetaTransport()
    registry = SimulatedDurableRegistry()
    approval = ApprovalRecord(
        "approval-1", prepare_publication(request, LIVE_POLICY).fingerprint,
        "editor-123", NOW - timedelta(minutes=5), NOW + timedelta(hours=1),
    )
    kwargs = {
        "policy": LIVE_POLICY, "config": CONFIG, "registry": registry,
        "approval_lookup": lambda _: approval, "transport": transport, "clock": lambda: NOW,
    }
    kwargs.update(overrides)
    return FacebookPublisher(**kwargs), kwargs["transport"], kwargs["registry"]


@pytest.fixture
def image_asset():
    # Keep the fixture in memory and mock the local file boundary.
    data = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(data, format="PNG")
    with patch.object(Path, "is_file", return_value=True), patch.object(
        Path, "open", side_effect=lambda *args: io.BytesIO(data.getvalue()),
    ):
        yield MediaAsset(Path("synthetic.png")), data.getvalue()


def test_text_post_is_utf8_and_registry_saves_post_id():
    request = request_for()
    publisher, transport, registry = publisher_for(request)
    result = publisher.execute(request)
    assert result.status is PublicationStatus.PUBLISHED
    assert result.post_id == f"{FACEBOOK_PAGE_ID}_1234"
    assert transport.read_count == 2
    write, timeout = transport.writes[0]
    assert timeout == 8
    assert write.full_url == f"https://graph.facebook.com/v28.1/{FACEBOOK_PAGE_ID}/feed"
    assert parse_qs(write.data.decode()) == {"message": [request.message]}
    assert write.get_header("Authorization") == "Bearer fake-page-token"
    entry = registry.lookup(request.idempotency_key)
    assert entry.state is RegistryState.PUBLISHED
    assert entry.post_id == result.post_id


def test_photo_post_uses_secure_multipart_and_saves_ids(image_asset):
    asset, data = image_asset
    request = request_for(content_type=ContentType.IMAGE, image=asset)
    transport = MetaTransport(response={"id": "456", "post_id": f"{FACEBOOK_PAGE_ID}_1234"})
    publisher, _, registry = publisher_for(request, transport=transport)
    result = publisher.execute(request)
    assert result.status is PublicationStatus.PUBLISHED
    assert result.photo_id == "456"
    write, _ = transport.writes[0]
    assert write.full_url.endswith(f"/{FACEBOOK_PAGE_ID}/photos")
    content_type = write.get_header("Content-type")
    multipart = BytesParser(policy=email_policy.default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + write.data,
    )
    caption, image = multipart.iter_parts()
    assert caption.get_param("name", header="content-disposition") == "caption"
    assert caption.get_content() == request.message
    assert image.get_param("name", header="content-disposition") == "source"
    assert image.get_filename() == "image.png"
    assert image.get_content_type() == "image/png"
    assert image.get_content() == data
    assert b"fake-page-token" not in write.data
    assert registry.lookup(request.idempotency_key).photo_id == "456"


def test_photo_without_post_id_requires_reconciliation(image_asset):
    request = request_for(content_type=ContentType.IMAGE, image=image_asset[0])
    publisher, transport, registry = publisher_for(request, transport=MetaTransport(response={"id": "456"}))
    assert publisher.execute(request).status is PublicationStatus.PUBLISH_UNKNOWN
    assert registry.lookup(request.idempotency_key).photo_id == "456"
    assert publisher.execute(request).reason == "reconciliation_required"
    assert len(transport.writes) == 1


def test_dry_run_uses_no_network_or_credentials_even_when_enabled(image_asset):
    transport = MetaTransport()
    publisher = FacebookPublisher(policy=LIVE_POLICY, transport=transport)
    text = publisher.execute(request_for(PublicationMode.DRY_RUN))
    image = publisher.execute(request_for(PublicationMode.DRY_RUN, content_type=ContentType.IMAGE, image=image_asset[0]))
    assert text.status is image.status is PublicationStatus.DRY_RUN
    assert text.fingerprint != image.fingerprint
    assert transport.read_count == 0
    assert transport.writes == []


@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (PublisherPolicy.from_env({}), "publishing_disabled"),
        (PublisherPolicy.from_env({"AUTO_PUBLISH_ENABLED": "true", "DRY_RUN": "typo"}), "dry_run_required"),
    ],
)
def test_live_requires_both_flags(policy, reason):
    transport = MetaTransport()
    result = FacebookPublisher(policy=policy, transport=transport).execute(request_for())
    assert result.reason == reason
    assert transport.writes == []


@pytest.mark.parametrize("registry", [None, InMemoryPublicationRegistry()])
def test_missing_durable_registry_blocks_live(registry):
    publisher, transport, _ = publisher_for(request_for(), registry=registry)
    assert publisher.execute(request_for()).reason == "durable_registry_required"
    assert transport.read_count == 0


def test_missing_approval_and_edited_content_block_live():
    publisher, transport, _ = publisher_for(request_for())
    assert publisher.execute(request_for(approval_reference=None)).reason == "approval_required"
    assert publisher.execute(request_for(message="Edited score")).reason == "invalid_approval"
    assert transport.read_count == 0


def test_revoked_approval_after_preflight_blocks_live():
    request = request_for()
    approval = ApprovalRecord(
        "approval-1", prepare_publication(request, LIVE_POLICY).fingerprint,
        "editor", NOW, NOW + timedelta(hours=1),
    )
    approvals = iter([approval, replace(approval, revoked=True)])
    publisher, transport, _ = publisher_for(request, approval_lookup=lambda _: next(approvals))
    assert publisher.execute(request).reason == "invalid_approval"
    assert transport.writes == []


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"destination_page_id": "999"}, "invalid_destination"),
        ({"message": "  "}, "invalid_message"),
        ({"mode": "live"}, "invalid_mode"),
        ({"scheduled_at": NOW.replace(tzinfo=None)}, "invalid_schedule"),
        ({"idempotency_key": "caller-supplied"}, "invalid_idempotency_key"),
        ({"content_type": "video"}, "invalid_content_type"),
    ],
)
def test_request_validation(changes, reason):
    transport = MetaTransport()
    result = FacebookPublisher(policy=LIVE_POLICY, transport=transport).execute(request_for(**changes))
    assert result.status is PublicationStatus.INVALID
    assert result.reason == reason
    assert transport.read_count == 0


def test_future_schedule_never_bypasses_local_gate():
    request = request_for(scheduled_at=NOW + timedelta(seconds=1))
    publisher, transport, _ = publisher_for(request)
    assert publisher.execute(request).reason == "publication_not_due"
    assert transport.writes == []


def test_invalid_image_and_size_limit(image_asset):
    asset, _ = image_asset
    request = request_for(PublicationMode.DRY_RUN, content_type=ContentType.IMAGE, image=asset)
    assert FacebookPublisher(policy=PublisherPolicy(max_image_bytes=1)).execute(request).reason == "image_too_large"
    with patch.object(Path, "open", return_value=io.BytesIO(b"not an image")):
        assert FacebookPublisher().execute(request).reason == "invalid_image"
    with patch.object(Path, "is_file", return_value=False):
        assert FacebookPublisher().execute(request).reason == "invalid_image"


@pytest.mark.parametrize(
    ("transport", "reason"),
    [
        (MetaTransport(page_id="999"), "page_mismatch"),
        (MetaTransport(token={**TOKEN, "expires_at": int(NOW.timestamp())}), "expired_token"),
        (MetaTransport(token={**TOKEN, "scopes": ["pages_read_engagement"]}), "missing_permissions"),
        (MetaTransport(token={**TOKEN, "scopes": ["pages_read_engagement", "pages_manage_posts"]}), "missing_permissions"),
    ],
)
def test_preflight_never_writes_if_page_or_credentials_fail(transport, reason):
    publisher, _, registry = publisher_for(request_for(), transport=transport)
    assert publisher.execute(request_for()).reason == reason
    assert transport.writes == []
    assert registry.lookup(request_for().idempotency_key) is None


def test_duplicate_is_blocked_after_success():
    publisher, transport, _ = publisher_for(request_for())
    assert publisher.execute(request_for()).status is PublicationStatus.PUBLISHED
    assert publisher.execute(request_for()).status is PublicationStatus.DUPLICATE
    assert len(transport.writes) == 1
    assert request_for(edition="2").idempotency_key != request_for().idempotency_key


def test_concurrent_claim_allows_one_write():
    import threading

    contender_barrier = threading.Barrier(2)

    class RacingRegistry(SimulatedDurableRegistry):
        def claim(self, key, fingerprint):
            contender_barrier.wait(timeout=5)
            return super().claim(key, fingerprint)

    publisher, transport, _ = publisher_for(request_for(), registry=RacingRegistry())
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publisher.execute, (request_for(), request_for())))
    statuses = {result.status for result in results}
    assert PublicationStatus.PUBLISHED in statuses
    assert statuses & {PublicationStatus.DUPLICATE, PublicationStatus.PUBLISH_UNKNOWN}
    assert len(transport.writes) == 1


@pytest.mark.parametrize(
    ("response", "status", "reason"),
    [
        (HTTPError("https://example.invalid", 429, "fake-page-token", {}, None), PublicationStatus.FAILED, "rate_limited"),
        (TimeoutError("fake-page-token"), PublicationStatus.PUBLISH_UNKNOWN, "timeout"),
        (b"not-json", PublicationStatus.PUBLISH_UNKNOWN, "invalid_response"),
        ({"id": "fake-page-token"}, PublicationStatus.PUBLISH_UNKNOWN, "invalid_response"),
        (HTTPError("https://example.invalid", 503, "fake-app-secret", {}, None), PublicationStatus.PUBLISH_UNKNOWN, "api_error"),
    ],
)
def test_remote_errors_are_classified_safely_without_retry(response, status, reason, capsys, caplog):
    publisher, transport, registry = publisher_for(request_for(), transport=MetaTransport(response=response))
    result = publisher.execute(request_for())
    assert result.status is status
    assert result.reason == reason
    second = publisher.execute(request_for())
    if status is PublicationStatus.PUBLISH_UNKNOWN:
        assert second.reason == "reconciliation_required"
        assert registry.lookup(request_for().idempotency_key).state is RegistryState.UNKNOWN
    assert len(transport.writes) == 1
    output = capsys.readouterr()
    assert "fake-" not in repr(result) + output.out + output.err + caplog.text


def test_outcome_persistence_failure_preserves_claim():
    class FailingRegistry(SimulatedDurableRegistry):
        def record_outcome(self, *args, **kwargs):
            raise RuntimeError("fake-app-secret")

    publisher, transport, registry = publisher_for(request_for(), registry=FailingRegistry())
    assert publisher.execute(request_for()).reason == "outcome_persistence_failed"
    assert registry.lookup(request_for().idempotency_key).state is RegistryState.ATTEMPTED
    assert publisher.execute(request_for()).reason == "reconciliation_required"
    assert len(transport.writes) == 1


def test_registry_reconciliation_requires_current_unknown_claim():
    registry = InMemoryPublicationRegistry()
    claim = registry.claim("key", "fingerprint")
    registry.record_attempt("key", claim)
    registry.record_outcome("key", claim, RegistryState.UNKNOWN)
    assert registry.claim("key", "fingerprint") is None
    with pytest.raises(RuntimeError):
        registry.reconcile("key", "stale", "evidence-1", post_id=None)
    registry.reconcile("key", claim, "evidence-1", post_id=None)
    new_claim = registry.claim("key", "fingerprint")
    assert new_claim and new_claim != claim
    with pytest.raises(RuntimeError):
        registry.record_attempt("key", claim)


def test_cli_summary_is_offline(monkeypatch, capsys):
    monkeypatch.setenv("AUTO_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert main() == 0
    assert "Meta write requests: 0" in capsys.readouterr().out


def test_attempt_must_be_recorded_before_write():
    class FailingRegistry(SimulatedDurableRegistry):
        def record_attempt(self, *args, **kwargs):
            raise RuntimeError("fake-app-secret")

    publisher, transport, registry = publisher_for(request_for(), registry=FailingRegistry())
    assert publisher.execute(request_for()).reason == "registry_unavailable"
    assert registry.lookup(request_for().idempotency_key).state is RegistryState.CLAIMED
    assert transport.writes == []
