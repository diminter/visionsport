"""Validate a Page connection and emit only sanitized diagnostics."""

import os
import time
from dataclasses import dataclass, field, replace
from enum import StrEnum

from config.facebook import FacebookConfig, FacebookConfigurationError
from publishers.facebook import FacebookAPIError, FacebookClient, safe_exception_type

REQUIRED_SCOPES = frozenset({"pages_manage_posts", "pages_read_engagement"})


class Stage(StrEnum):
    CONFIG_VALIDATION = "CONFIG_VALIDATION"
    CLIENT_INITIALIZATION = "CLIENT_INITIALIZATION"
    TOKEN_INSPECTION = "TOKEN_INSPECTION"
    TOKEN_VALIDATION = "TOKEN_VALIDATION"
    PERMISSION_VALIDATION = "PERMISSION_VALIDATION"
    PAGE_LOOKUP = "PAGE_LOOKUP"
    PAGE_VALIDATION = "PAGE_VALIDATION"
    CONNECTION_COMPLETE = "CONNECTION_COMPLETE"


UNEXPECTED_RECOMMENDATIONS = {
    Stage.CONFIG_VALIDATION: "Check the Actions environment and configuration loader.",
    Stage.CLIENT_INITIALIZATION: "Check runner Python and TLS support. Reproduce client initialization with mocked credentials.",
    Stage.TOKEN_INSPECTION: "Check the urllib request path and token inspection fixture.",
    Stage.TOKEN_VALIDATION: "Review the token metadata schema using a sanitized fixture.",
    Stage.PERMISSION_VALIDATION: "Review permission metadata handling with mocked data.",
    Stage.PAGE_LOOKUP: "Check the urllib request path and Page lookup fixture.",
    Stage.PAGE_VALIDATION: "Review the Page identity schema using a sanitized fixture.",
}


class ConnectionValidationError(ValueError):
    """Validation failure with a locally authored, fixed message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Diagnostic:
    classification: str
    exception_type: str
    recommendation: str
    status: int | None = None
    meta_code: int | None = None
    meta_subcode: int | None = None

    @classmethod
    def from_error(cls, stage: Stage, exc: Exception) -> "Diagnostic":
        if isinstance(exc, FacebookAPIError):
            return cls(exc.code, exc.exception_type, str(exc), exc.status, exc.meta_code, exc.meta_subcode)
        if isinstance(exc, ConnectionValidationError):
            return cls(exc.code, "ConnectionValidationError", str(exc))
        if isinstance(exc, FacebookConfigurationError):
            return cls("configuration_error", "FacebookConfigurationError", str(exc))
        return cls("unexpected_error", safe_exception_type(exc), UNEXPECTED_RECOMMENDATIONS[stage])


@dataclass(frozen=True)
class ConnectionResult:
    stage: Stage
    token_verified: bool = False
    page_verified: bool = False
    page_id: str | None = field(default=None, repr=False)
    page_name: str | None = field(default=None, repr=False)
    available_scopes: frozenset[str] = field(default_factory=frozenset, repr=False)
    missing_permissions: tuple[str, ...] = ()
    diagnostic: Diagnostic | None = None

    @property
    def passed(self) -> bool:
        return self.token_verified and self.page_verified and not self.missing_permissions and self.diagnostic is None

    def summary(self) -> str:
        lines = [
            "## Facebook connection test",
            f"- Result: {'passed' if self.passed else 'failed'}",
            f"- Page token validation: {'passed' if self.token_verified else 'not verified'}",
            f"- Configured Page identity: {'verified' if self.page_verified else 'not verified'}",
            "- Publishing capability: not tested",
            f"- Last attempted stage: {self.stage}",
        ]
        if self.missing_permissions:
            lines.append(f"- Missing permissions: {', '.join(self.missing_permissions)}")
        if diagnostic := self.diagnostic:
            lines.extend((
                f"- Error classification: {diagnostic.classification}",
                f"- Exception type: {diagnostic.exception_type}",
            ))
            for label, value in (
                ("HTTP status", diagnostic.status),
                ("Meta API error code", diagnostic.meta_code),
                ("Meta API error subcode", diagnostic.meta_subcode),
            ):
                if value is not None:
                    lines.append(f"- {label}: {value}")
            lines.append(f"- Next step: {diagnostic.recommendation}")
        return "\n".join(lines) + "\n"


def _validate_token(data: object, config: FacebookConfig, now: float) -> None:
    if not isinstance(data, dict) or type(data.get("is_valid")) is not bool:
        raise ConnectionValidationError("invalid_response", "Meta returned incomplete token metadata.")
    if not data["is_valid"]:
        error = data.get("error")
        if isinstance(error, dict):
            raise FacebookAPIError(
                "invalid_token",
                meta_code=error.get("code"),
                meta_subcode=error.get("error_subcode", error.get("subcode")),
            )
        raise FacebookAPIError("invalid_token")
    if data.get("app_id") != config.app_id:
        raise ConnectionValidationError("app_mismatch", "The Page token was issued to a different app. Generate it with the configured Meta app.")
    if data.get("type") != "PAGE":
        raise ConnectionValidationError("wrong_token_type", "Meta did not identify this credential as a Page token. Generate a Page access token.")

    for key in ("expires_at", "data_access_expires_at"):
        timestamp = data.get(key, 0) if key == "data_access_expires_at" else data.get(key)
        if type(timestamp) is not int or timestamp < 0:
            raise ConnectionValidationError("invalid_response", "Meta returned invalid token expiration metadata.")
        if 0 < timestamp <= now:
            raise ConnectionValidationError("expired_token", "The Page token or its data access has expired. Reauthorize and rotate the Page token.")


def _token_scopes(data: dict) -> frozenset[str]:
    scopes = data.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise ConnectionValidationError("invalid_response", "Meta returned invalid permission metadata.")
    return frozenset(scopes)


def _validate_page(page: dict, config: FacebookConfig) -> tuple[str, str]:
    page_id, page_name = page.get("id"), page.get("name")
    if not isinstance(page_id, str) or not isinstance(page_name, str) or not page_name.strip():
        raise ConnectionValidationError("invalid_response", "Meta returned incomplete Page identity fields.")
    if page_id != config.page_id:
        raise ConnectionValidationError("page_mismatch", "The token resolves to a different Page. Check the configured Page ID and rotate the token if needed.")
    return page_id, page_name


def check_connection(config: FacebookConfig, client: FacebookClient, *, now: float | None = None) -> ConnectionResult:
    result = ConnectionResult(stage=Stage.TOKEN_INSPECTION)
    try:
        inspection = client.inspect_page_token()
        result = replace(result, stage=Stage.TOKEN_VALIDATION)
        data = inspection.get("data")
        _validate_token(data, config, time.time() if now is None else now)
        result = replace(result, stage=Stage.PERMISSION_VALIDATION, token_verified=True)
        scopes = _token_scopes(data)
        missing = tuple(sorted(REQUIRED_SCOPES - scopes))
        result = replace(result, stage=Stage.PAGE_LOOKUP, available_scopes=scopes, missing_permissions=missing)
        page = client.get_page_identity()
        result = replace(result, stage=Stage.PAGE_VALIDATION)
        page_id, page_name = _validate_page(page, config)
    except Exception as exc:
        return replace(result, diagnostic=Diagnostic.from_error(result.stage, exc))

    return replace(result, stage=Stage.CONNECTION_COMPLETE, page_verified=True, page_id=page_id, page_name=page_name)


def _run_connection() -> ConnectionResult:
    stage = Stage.CONFIG_VALIDATION
    try:
        config = FacebookConfig.from_env()
        stage = Stage.CLIENT_INITIALIZATION
        client = FacebookClient(config)
    except Exception as exc:
        return ConnectionResult(stage=stage, diagnostic=Diagnostic.from_error(stage, exc))
    return check_connection(config, client)


def main() -> int:
    result = _run_connection()
    summary = result.summary()
    print(summary, end="")
    if summary_path := os.getenv("GITHUB_STEP_SUMMARY"):
        try:
            with open(summary_path, "a", encoding="utf-8") as file:
                file.write(summary)
        except OSError:
            print("Could not write the GitHub Actions job summary.")
            return 1
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
