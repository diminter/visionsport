"""Read-only hosted Supabase diagnostics."""

import os

from config.supabase import SupabaseConfig, SupabaseConfigurationError
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_storage import BUCKETS

SCHEMA_VERSION = "20261210000100"
SAFE_ERRORS = {
    "authentication_failed": "Verify the project secret key.",
    "access_denied": "Check backend privileges and bucket access.",
    "not_found": "Check the project URL and reviewed migration state.",
    "timeout": "The request timed out. Check connectivity and retry.",
    "schema_mismatch": "Check the expected migration, tables, and registry functions.",
    "bucket_mismatch": "Check that the required buckets exist and are private.",
}


def check_connection(client: SupabaseClient) -> None:
    schema = client.json("GET", "/rest/v1/rpc/vs_schema_status")
    if not isinstance(schema, dict) or schema.get("version") != SCHEMA_VERSION or (
        schema.get("tables_ready") is not True or schema.get("registry_ready") is not True
        or schema.get("lifecycle_ready") is not True
        or schema.get("marketing_ready") is not True
        or schema.get("hub_ready") is not True
    ):
        raise SupabaseError("schema_mismatch")
    for bucket in BUCKETS:
        metadata = client.json("GET", f"/storage/v1/bucket/{bucket}")
        if not isinstance(metadata, dict) or metadata.get("id") != bucket or metadata.get("public") is not False:
            raise SupabaseError("bucket_mismatch")


def main() -> int:
    success = False
    try:
        check_connection(SupabaseClient(SupabaseConfig.from_env()))
    except SupabaseConfigurationError:
        details = "Check the Supabase project URL and secret key configuration."
    except SupabaseError as exc:
        details = SAFE_ERRORS.get(exc.code, "Check the Supabase service and backend connectivity.")
    except Exception:
        details = "Unexpected diagnostic failure. Review the adapter with mocked requests."
    else:
        success = True
        details = "Configuration, schema, registry functions, and three private buckets verified."

    summary = f"## Supabase connection test\n\n- Result: {'passed' if success else 'failed'}\n- {details}\n"
    print(summary, end="")
    if summary_path := os.getenv("GITHUB_STEP_SUMMARY"):
        try:
            with open(summary_path, "a", encoding="utf-8") as file:
                file.write(summary)
        except OSError:
            print("Could not write the GitHub Actions job summary.")
            return 1
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
