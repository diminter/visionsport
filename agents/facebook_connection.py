"""Validate a Page connection and emit only sanitized diagnostics."""

import os
import time
from dataclasses import dataclass, field

from config.facebook import FacebookConfig, FacebookConfigurationError
from publishers.facebook import FacebookAPIError, FacebookClient

REQUIRED_SCOPES = frozenset({"pages_manage_posts", "pages_read_engagement"})


@dataclass(frozen=True)
class ConnectionResult:
    token_verified: bool = False
    page_verified: bool = False
    page_id: str | None = field(default=None, repr=False)
    page_name: str | None = field(default=None, repr=False)
    available_scopes: frozenset[str] = field(default_factory=frozenset, repr=False)
    missing_permissions: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.token_verified and self.page_verified and not self.missing_permissions and not self.issues

    def summary(self) -> str:
        lines = [
            "## Facebook connection test",
            f"- Result: {'passed' if self.passed else 'failed'}",
            f"- Page token validation: {'passed' if self.token_verified else 'not verified'}",
            f"- Configured Page identity: {'verified' if self.page_verified else 'not verified'}",
            "- Publishing capability: not tested",
        ]
        if self.missing_permissions:
            lines.append(f"- Missing permissions: {', '.join(self.missing_permissions)}")
        lines.extend(f"- {issue}" for issue in self.issues)
        return "\n".join(lines) + "\n"


def _validate_token(data: object, config: FacebookConfig, now: float) -> frozenset[str]:
    if not isinstance(data, dict) or type(data.get("is_valid")) is not bool:
        raise FacebookAPIError("invalid_response", "Meta returned incomplete token metadata.")
    if not data["is_valid"]:
        raise FacebookAPIError("invalid_token", "Meta reported the Page token is invalid. Rotate the Page token.")
    if data.get("app_id") != config.app_id:
        raise FacebookAPIError("app_mismatch", "The Page token was issued to a different app. Generate it with the configured Meta app.")
    if data.get("type") != "PAGE":
        raise FacebookAPIError("wrong_token_type", "Meta did not identify this credential as a Page token. Generate a Page access token.")

    for key in ("expires_at", "data_access_expires_at"):
        timestamp = data.get(key, 0) if key == "data_access_expires_at" else data.get(key)
        if type(timestamp) is not int or timestamp < 0:
            raise FacebookAPIError("invalid_response", "Meta returned invalid token expiration metadata.")
        if 0 < timestamp <= now:
            raise FacebookAPIError("expired_token", "The Page token or its data access has expired. Reauthorize and rotate the Page token.")

    scopes = data.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise FacebookAPIError("invalid_response", "Meta returned invalid permission metadata.")
    return frozenset(scopes)


def check_connection(config: FacebookConfig, client: FacebookClient, *, now: float | None = None) -> ConnectionResult:
    try:
        inspection = client.inspect_page_token()
        scopes = _validate_token(inspection.get("data"), config, time.time() if now is None else now)
    except FacebookAPIError as exc:
        return ConnectionResult(issues=(f"Token inspection: {exc}",))

    missing = tuple(sorted(REQUIRED_SCOPES - scopes))
    try:
        page = client.get_page_identity()
        page_id, page_name = page.get("id"), page.get("name")
        if not isinstance(page_id, str) or not isinstance(page_name, str) or not page_name.strip():
            raise FacebookAPIError("invalid_response", "Meta returned incomplete Page identity fields.")
        if page_id != config.page_id:
            raise FacebookAPIError("page_mismatch", "The token resolves to a different Page. Check the configured Page ID and rotate the token if needed.")
    except FacebookAPIError as exc:
        return ConnectionResult(
            token_verified=True,
            available_scopes=scopes,
            missing_permissions=missing,
            issues=(f"Page lookup: {exc}",),
        )

    return ConnectionResult(
        token_verified=True,
        page_verified=True,
        page_id=page_id,
        page_name=page_name,
        available_scopes=scopes,
        missing_permissions=missing,
    )


def main() -> int:
    try:
        config = FacebookConfig.from_env()
        result = check_connection(config, FacebookClient(config))
    except FacebookConfigurationError as exc:
        result = ConnectionResult(issues=(str(exc),))
    except Exception:
        # Keep unexpected tracebacks and transport internals out of the workflow.
        result = ConnectionResult(issues=("Unexpected connection check failure. Review the integration with mocked tests.",))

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
