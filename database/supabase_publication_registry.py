"""Publication registry backed by transactional PostgreSQL RPCs."""

from urllib.parse import urlencode
from uuid import UUID

from database.publication_registry import PublicationEntry, PublicationRegistry, RegistryState
from database.supabase_client import SupabaseClient, SupabaseError


class SupabasePublicationRegistry(PublicationRegistry):
    durable = True

    def __init__(self, client: SupabaseClient) -> None:
        self._client = client

    def lookup(self, key: str) -> PublicationEntry | None:
        query = urlencode({
            "publication_key": f"eq.{key}", "limit": 1,
            "select": "claim_id,state,fingerprint,post_id,photo_id,reason",
        })
        rows = self._client.json("GET", f"/rest/v1/publication_registry?{query}")
        if rows == []:
            return None
        try:
            if not isinstance(rows, list) or len(rows) != 1:
                raise ValueError
            row = rows[0]
            return PublicationEntry(
                claim_id=str(UUID(row["claim_id"])), state=RegistryState(row["state"]),
                fingerprint=row["fingerprint"], post_id=row["post_id"], photo_id=row["photo_id"],
                reason=row["reason"],
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            raise SupabaseError("invalid_registry_response") from None

    def claim(self, key: str, fingerprint: str) -> str | None:
        result = self._client.rpc("vs_claim", {"p_key": key, "p_fingerprint": fingerprint})
        if result is None:
            return None
        try:
            return str(UUID(result))
        except (ValueError, TypeError, AttributeError):
            raise SupabaseError("invalid_registry_response") from None

    def record_attempt(self, key: str, claim_id: str) -> None:
        self._transition("vs_record_attempt", key, claim_id)

    def record_outcome(
        self, key: str, claim_id: str, state: RegistryState, *,
        post_id: str | None = None, photo_id: str | None = None, reason: str | None = None,
    ) -> None:
        self._transition("vs_record_outcome", key, claim_id, p_state=state,
                         p_post_id=post_id, p_photo_id=photo_id, p_reason=reason)

    def reconcile(self, key: str, claim_id: str, evidence_ref: str, *, post_id: str | None) -> None:
        self._transition("vs_reconcile", key, claim_id, p_evidence=evidence_ref, p_post_id=post_id)

    def _transition(self, function: str, key: str, claim_id: str, **fields: object) -> None:
        if self._client.rpc(function, {"p_key": key, "p_claim": claim_id, **fields}) is not True:
            raise SupabaseError("invalid_registry_response")
