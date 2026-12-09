"""Durable publication registry contract and a test-only implementation."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from enum import StrEnum
from threading import Lock
from uuid import uuid4


class PublicationReconciliationRequired(RuntimeError):
    """An unresolved attempt prevents authorization of another edition."""


class RegistryState(StrEnum):
    CLAIMED = "claimed"
    ATTEMPTED = "attempted"
    PUBLISHED = "published"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CLEARED = "cleared"


@dataclass(frozen=True)
class PublicationEntry:
    claim_id: str
    state: RegistryState
    fingerprint: str
    post_id: str | None = None
    photo_id: str | None = None
    reason: str | None = None


class PublicationRegistry(ABC):
    durable: bool = False

    @abstractmethod
    def lookup(self, key: str) -> PublicationEntry | None:
        """Read the latest entry for a publication key."""

    @abstractmethod
    def claim(self, key: str, fingerprint: str) -> str | None:
        """Atomically claim a new or reconciled key and return its unique claim ID."""

    @abstractmethod
    def record_attempt(self, key: str, claim_id: str) -> None:
        """Durably transition the matching claim to ATTEMPTED before any POST."""

    @abstractmethod
    def record_outcome(
        self, key: str, claim_id: str, state: RegistryState, *,
        post_id: str | None = None, photo_id: str | None = None, reason: str | None = None,
    ) -> None:
        """Compare and set ATTEMPTED to PUBLISHED, FAILED, or UNKNOWN."""

    @abstractmethod
    def reconcile(
        self, key: str, claim_id: str, evidence_ref: str, *, post_id: str | None,
    ) -> None:
        """After operator review, resolve UNKNOWN to PUBLISHED or CLEARED."""


class InMemoryPublicationRegistry(PublicationRegistry):
    """Thread-safe test double. Entries disappear when the process exits."""

    def __init__(self) -> None:
        self._entries: dict[str, PublicationEntry] = {}
        self._lock = Lock()

    def lookup(self, key: str) -> PublicationEntry | None:
        with self._lock:
            return self._entries.get(key)

    def claim(self, key: str, fingerprint: str) -> str | None:
        with self._lock:
            current = self._entries.get(key)
            if current is not None and current.state is not RegistryState.CLEARED:
                return None
            claim_id = uuid4().hex
            self._entries[key] = PublicationEntry(claim_id, RegistryState.CLAIMED, fingerprint)
            return claim_id

    def _transition(self, key: str, claim_id: str, expected: RegistryState, **changes) -> None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.claim_id != claim_id or entry.state is not expected:
                raise RuntimeError("Publication state changed.")
            self._entries[key] = replace(entry, **changes)

    def record_attempt(self, key: str, claim_id: str) -> None:
        self._transition(key, claim_id, RegistryState.CLAIMED, state=RegistryState.ATTEMPTED)

    def record_outcome(
        self, key: str, claim_id: str, state: RegistryState, *,
        post_id: str | None = None, photo_id: str | None = None, reason: str | None = None,
    ) -> None:
        if state not in (RegistryState.PUBLISHED, RegistryState.FAILED, RegistryState.UNKNOWN):
            raise ValueError("Invalid publication outcome.")
        if state is RegistryState.PUBLISHED and not post_id:
            raise ValueError("A published entry requires a post ID.")
        self._transition(
            key, claim_id, RegistryState.ATTEMPTED,
            state=state, post_id=post_id, photo_id=photo_id, reason=reason,
        )

    def reconcile(
        self, key: str, claim_id: str, evidence_ref: str, *, post_id: str | None,
    ) -> None:
        if not evidence_ref.strip():
            raise ValueError("Reconciliation requires an evidence reference.")
        state = RegistryState.PUBLISHED if post_id else RegistryState.CLEARED
        self._transition(key, claim_id, RegistryState.UNKNOWN, state=state, post_id=post_id, reason=evidence_ref)
