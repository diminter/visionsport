# Supabase database and storage

VS-004 adds durable PostgreSQL publication state, a read-only approval repository, and private media storage. FastAPI starts without Supabase credentials. Publishing remains disabled with `AUTO_PUBLISH_ENABLED=false` and `DRY_RUN=true`.

## Free project setup and keys

Use a Supabase Free project. Store the hosted project origin `https://<project-ref>.supabase.co` as the GitHub Actions secret `SUPABASE_URL`. Store a current backend secret API key (`sb_secret_…`) as `SUPABASE_SECRET_KEY`. The client sends the opaque secret in the `apikey` header. Keep it in a trusted backend, outside frontend code, logs, PR workflows, and shared agent environments. This key bypasses RLS, so ordinary agents must not receive it. Rotate by creating a new secret key, switching trusted consumers, verifying access, and deleting the previous key. [Supabase API keys](https://supabase.com/docs/guides/getting-started/api-keys)

## Review and apply migrations manually

Use the Supabase CLI from the repository root. Run `supabase init` once if `supabase/config.toml` is absent, then authenticate and link the intended project. Keep credentials and project-local CLI state out of version control.

```sh
supabase login
supabase link --project-ref <project-ref>
supabase migration list
supabase db push --dry-run
# After explicit approval and backup, apply the reviewed migrations.
supabase db push
supabase migration list
```

The migration under `supabase/migrations/` creates application tables, RPCs, and private buckets. Use forward migrations for reviewed changes. CI gives integration tests an ephemeral PostgreSQL server with a minimal stand-in for Supabase-managed Storage tables and roles. It never uses hosted credentials and does not exercise the hosted gateway. For an additional end-to-end migration check, use a disposable local Supabase stack. [Supabase CLI reference](https://supabase.com/docs/reference/cli/introduction)

## Connection check

After review, merge, and authorized migration application, open **Actions → Supabase connection test → Run workflow** and select `main`. The workflow performs GET requests for the expected schema version, table and registry-function readiness, and metadata for all three private buckets. It writes a sanitized summary and returns a failing exit status on incomplete checks. It does not test row writes, uploads, or the Facebook connection.

## Publication registry and recovery

`SupabasePublicationRegistry` implements the existing publisher contract through PostgREST. A unique key and transactional `INSERT … ON CONFLICT` permit only one claim for a new or explicitly cleared key. The attempt and outcome RPCs check the key, claim UUID, and expected state, and append audit events in the same transaction. The database retains attempted and unknown keys across process and workflow restarts. The backend role can read history and invoke the scoped RPCs. It cannot alter audit rows directly.

Use an authorized database operator to recover a stuck claim. Verify from external evidence that the worker has stopped before calling `public.vs_recover_abandoned(key, claim_uuid, expected_state, operator_identity, evidence_ref)`. Capture the incident ID, operator and worker details in a trusted record. The RPC clears a matching `claimed` row, because the required write attempt was never recorded. It moves a matching `attempted` row to `unknown`, because Meta could have accepted the write. A timeout or the age of a claim is insufficient evidence to clear an attempted publication.

Then reconcile `unknown` through the trusted backend with the current claim ID and a reference to verified evidence. Supply the Facebook post ID for a confirmed publication. Supply null only after confirming the prior attempt did not publish. If the result is inconclusive, leave it blocked. The reconciliation audit records the evidence reference, state transition, and claim. The shared API role cannot identify an individual operator, so the evidence record must identify the authorized reviewer.

## Approvals and production activation

A trusted database owner records the approval and can revoke it. The API service role can read approvals but cannot create or revoke them, and ordinary clients have no access. Each approval references an immutable content edition and its exact publisher fingerprint. An edited message, changed banner bytes, or revised UTC schedule changes that fingerprint. The repository excludes revoked and expired records, and the publisher checks the fingerprint before claiming a write.

Before production publishing, implement authenticated editorial and reconciliation procedures with separation of duties and an auditable identity. Coordinate approval revocation with claim and dispatch so an approval cannot be revoked unnoticed between its final read and dispatch. Test the hosted gateway and privileges in an approved nonproduction environment, then separately authorize activation. This milestone does not wire the adapters into an enabled publisher.

## Storage and retention

| Private bucket | Purpose |
| --- | --- |
| `brand-assets` | Brand artwork |
| `generated-comics` | Generated comic images |
| `social-banners` | Social publication banners |

The adapter accepts PNG and JPEG, validates bytes and decoded dimensions, caps file size at 10,000,000 bytes by default, and uses `<namespace>/<sha256>.<extension>` with overwrite disabled. Downloads use the authenticated endpoint and verify the checksum and image type. No public links are generated. The adapter returns object metadata for the caller to persist in `media_assets`. When the same object already exists, confirm the stored bytes with the verified download method before reusing it.

Configure a smaller upload limit or retention window through `StoragePolicy`. Deletion is disabled by default and has no automatic job. Enable it only in a dedicated trusted tool that verifies authoritative creation timestamps, checks references and legal retention, and records the explicit deletion approval. The adapter enforces the minimum age supplied by that tool. [Supabase Storage access control](https://supabase.com/docs/guides/storage/security/access-control)

## Backup, recovery, and future Render use

Before applying migrations, export database schema and data under the approved backup procedure. Store exports securely and back up Storage object bytes separately, together with a checksum manifest. Test restoration in a disposable project or local stack. Restore both database audit history and media, and reconcile in-flight publication keys before resuming automation.

Free projects have usage and storage quotas and may pause when inactive. Plan for availability interruptions, monitor usage, and confirm backup capabilities for the selected plan. In a future Render backend, inject the server-only environment variables into the trusted service. Keep migrations manual and keep dashboard users behind application authorization. [Supabase database backups](https://supabase.com/docs/guides/platform/backups) · [Supabase pricing](https://supabase.com/pricing)
