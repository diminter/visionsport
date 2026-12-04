"""Environment settings for the read-only Facebook connection check."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

DEFAULT_GRAPH_API_VERSION = "v27.0"


class FacebookConfigurationError(ValueError):
    """Configuration failure with a message safe to display."""


@dataclass(frozen=True)
class FacebookConfig:
    app_id: str = field(repr=False)
    app_secret: str = field(repr=False)
    page_id: str = field(repr=False)
    page_token: str = field(repr=False)
    api_version: str = DEFAULT_GRAPH_API_VERSION

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "FacebookConfig":
        source = os.environ if env is None else env
        keys = ("FACEBOOK_APP_ID", "FACEBOOK_APP_SECRET", "FACEBOOK_PAGE_ID", "FACEBOOK_PAGE_TOKEN")
        values = [source.get(key, "").strip() for key in keys]
        missing = [key for key, value in zip(keys, values, strict=True) if not value]
        if missing:
            raise FacebookConfigurationError(f"Missing GitHub Secrets: {', '.join(missing)}.")

        app_id, app_secret, page_id, page_token = values
        for key, value in (("FACEBOOK_APP_ID", app_id), ("FACEBOOK_PAGE_ID", page_id)):
            if not re.fullmatch(r"[0-9]+", value):
                raise FacebookConfigurationError(f"{key} must contain only ASCII digits.")
        for key, value in (("FACEBOOK_APP_SECRET", app_secret), ("FACEBOOK_PAGE_TOKEN", page_token)):
            if not re.fullmatch(r"[!-~]+", value) or "|" in value:
                raise FacebookConfigurationError(f"{key} contains invalid characters.")

        version = source.get("FACEBOOK_GRAPH_API_VERSION", DEFAULT_GRAPH_API_VERSION).strip()
        if not re.fullmatch(r"v[0-9]+\.[0-9]+", version):
            raise FacebookConfigurationError("FACEBOOK_GRAPH_API_VERSION must have the form v27.0.")
        return cls(app_id, app_secret, page_id, page_token, version)
