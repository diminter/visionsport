"""Backend-only Supabase configuration."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field


class SupabaseConfigurationError(ValueError):
    """Fixed diagnostic independent of the supplied values."""


@dataclass(frozen=True)
class SupabaseConfig:
    url: str = field(repr=False)
    secret_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"https://[a-z0-9](?:[a-z0-9-]{0,62})\.supabase\.co", self.url):
            raise SupabaseConfigurationError("SUPABASE_URL must be an HTTPS hosted Supabase project URL.")
        if not re.fullmatch(r"sb_secret_[A-Za-z0-9_-]+", self.secret_key):
            raise SupabaseConfigurationError("SUPABASE_SECRET_KEY must use the current secret API key format.")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SupabaseConfig":
        source = os.environ if env is None else env
        url = source.get("SUPABASE_URL", "").strip().rstrip("/")
        key = source.get("SUPABASE_SECRET_KEY", "").strip()
        if not url or not key:
            raise SupabaseConfigurationError("Set SUPABASE_URL and SUPABASE_SECRET_KEY in the backend environment.")
        return cls(url, key)
