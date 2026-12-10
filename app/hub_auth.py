"""Server-side authentication, role checks and session helpers."""

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from urllib.parse import urlencode
from uuid import UUID

from config.supabase import SupabaseConfig
from database.supabase_client import SupabaseClient, SupabaseError


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "administrator"
    EDITOR = "editor"
    RECRUITER = "recruitment-manager"
    VIEWER = "viewer"


MANAGE_MARKETS = frozenset({Role.OWNER, Role.ADMIN, Role.RECRUITER})
CREATE_DRAFTS = frozenset({Role.OWNER, Role.ADMIN, Role.EDITOR, Role.RECRUITER})
MANAGE_SETTINGS = frozenset({Role.OWNER, Role.ADMIN})
SESSION_SECONDS = 8 * 60 * 60
SESSION_COOKIE = "__Host-vs-session"
LOGIN_COOKIE = "__Host-vs-login"


@dataclass(frozen=True)
class Member:
    user_id: str
    role: Role


@dataclass(frozen=True)
class HubConfig:
    supabase: SupabaseConfig
    publishable_key: str = field(repr=False)
    session_secret: str = field(repr=False)

    @classmethod
    def from_env(cls):
        config = SupabaseConfig.from_env()
        publishable = os.getenv("SUPABASE_PUBLISHABLE_KEY", "")
        secret = os.getenv("SESSION_SECRET", "")
        if not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", publishable) or len(secret) < 32:
            raise ValueError("Dashboard authentication is unavailable.")
        return cls(config, publishable, secret)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class HubAuth:
    def __init__(self, client: SupabaseClient, config: HubConfig):
        self.client = client
        self.config = config

    def _find(self, table, **filters):
        return self.client.json("GET", f"/rest/v1/{table}?{urlencode({**filters, 'limit': 1})}")

    def sign(self, value: str, purpose: str) -> str:
        return hmac.digest(self.config.session_secret.encode(), f"{purpose}:{value}".encode(), "sha256").hex()

    def login_challenge(self) -> tuple[str, str]:
        nonce = f"{secrets.token_urlsafe(24)}.{int(datetime.now(UTC).timestamp())}"
        return nonce, self.sign(nonce, "login")

    def valid_login_challenge(self, nonce: str, signature: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_-]{32}\.[0-9]{1,12}", nonce):
            return False
        age = datetime.now(UTC).timestamp() - int(nonce.rsplit(".", 1)[1])
        return 0 <= age < 600 and check_signature(signature, self.sign(nonce, "login"))

    def login(self, email: str, password: str) -> str | None:
        if self.client.rpc("vs_hub_login_attempt", {"p_key": "global"}) is not True:
            raise SupabaseError("login_rate_limited")
        email = email.strip().lower()
        if not re.fullmatch(r"[^\s@]{1,100}@[^\s@]{1,150}", email) or not 1 <= len(password) <= 1024:
            return None
        rows = self._find("hub_members", email=f"eq.{email}", active="is.true", select="user_id")
        if not rows:
            return None
        user_id = str(UUID(rows[0]["user_id"]))
        if self.client.rpc("vs_hub_login_attempt", {"p_key": user_id}) is not True:
            raise SupabaseError("login_rate_limited")
        try:
            auth_user = self.client.auth_password(self.config.publishable_key, email, password)
        except SupabaseError as exc:
            if exc.status in (400, 401, 403):
                return None
            raise
        if auth_user != user_id:
            return None
        token = secrets.token_urlsafe(32)
        self.client.request(
            "POST", "/rest/v1/hub_sessions",
            headers={"Content-Type": "application/json"},
            data=_session_record(token, user_id),
        )
        return token

    def member(self, token: str) -> Member | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return None
        rows = self._find("hub_sessions", token_hash=f"eq.{digest(token)}",
                          expires_at=f"gt.{datetime.now(UTC).isoformat()}", select="user_id,expires_at")
        if not rows or datetime.fromisoformat(rows[0]["expires_at"]) <= datetime.now(UTC):
            return None
        user_id = str(UUID(rows[0]["user_id"]))
        members = self._find("hub_members", user_id=f"eq.{user_id}", active="is.true", select="role")
        return Member(user_id, Role(members[0]["role"])) if members else None

    def logout(self, token: str) -> None:
        self.client.request("DELETE", f"/rest/v1/hub_sessions?token_hash=eq.{digest(token)}")


def _session_record(token: str, user_id: str) -> bytes:
    import json
    expires = datetime.now(UTC) + timedelta(seconds=SESSION_SECONDS)
    return json.dumps({"token_hash": digest(token), "user_id": user_id, "expires_at": expires.isoformat()}).encode()


def check_signature(value: str, expected: str) -> bool:
    return bool(re.fullmatch(r"[a-f0-9]{64}", value)) and hmac.compare_digest(value, expected)
