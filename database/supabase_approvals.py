"""Read-only approval lookup for a trusted backend."""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlencode

from agents.facebook_publisher import ApprovalRecord
from database.supabase_client import SupabaseClient, SupabaseError


class SupabaseApprovalRepository:
    def __init__(self, client: SupabaseClient, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._client = client
        self._clock = clock

    def lookup(self, reference: str) -> ApprovalRecord | None:
        query = urlencode({
            "reference": f"eq.{reference}", "limit": 1,
            "select": "reference,fingerprint,approved_by,approved_at,expires_at,revoked",
        })
        rows = self._client.json("GET", f"/rest/v1/editorial_approvals?{query}")
        if rows == []:
            return None
        try:
            if not isinstance(rows, list) or len(rows) != 1:
                raise ValueError
            row = rows[0]
            approved = datetime.fromisoformat(row["approved_at"])
            expires = datetime.fromisoformat(row["expires_at"])
            if approved.utcoffset() is None or expires.utcoffset() is None:
                raise ValueError
            approved, expires = approved.astimezone(UTC), expires.astimezone(UTC)
            if row["reference"] != reference or row["revoked"] is not False or not approved <= self._clock() < expires:
                return None
            fingerprint, approver = row["fingerprint"], row["approved_by"]
            if not re.fullmatch(r"[a-f0-9]{64}", fingerprint) or not approver.strip():
                raise ValueError
            return ApprovalRecord(reference, fingerprint, approver, approved, expires)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise SupabaseError("invalid_approval_response") from None
