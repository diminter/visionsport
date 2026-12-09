# First controlled Facebook publication

The first Vision Sport post is a draft. The publication workflow is manual, defaults to dry run, and targets Page `1482824814918153`. This change does not authorize the first live post.

## Prerequisites

1. Review and merge the change. Verify the unit and isolated PostgreSQL jobs passed.
2. Follow the [Supabase migration procedure](SUPABASE_INTEGRATION.md). Verify the intended project and review the CLI dry run before an authorized operator applies migrations through `20261209000200`. Confirm the migration list and run **Supabase connection test** from `main`. Its GET checks must pass. Run the separate read-only Facebook connection check for the expected Page.
3. Verify the hosted gateway in a separate, explicitly authorized nonproduction Supabase project using the procedure below.
4. Configure the `facebook-live-publication` GitHub Environment before enabling any live run. Restrict its deployment branch to `main`, require an owner-authorized reviewer, and prevent self-review when available. Put the existing secret names and activation variables in that environment. Keep repository-wide activation variables unset. The workflow reference alone does not configure GitHub protection rules. [GitHub environment protection](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)

## Prepare and preview

Run **Prepare Facebook publication** on `main` with an edition and an explicit ISO 8601 UTC schedule. It renders the 1080 × 1350 launch banner using Pillow and stores the draft and banner metadata. The uploaded banner resides in the private `social-banners` bucket. Repeating the same edition with identical input is safe. A change to the message, image, title, or schedule requires a new edition. A rejected concurrent preparation can leave an unreferenced private blob. Review references and retention before any later cleanup.

Download the `vision-sport-publication-preview` artifact and open `message.txt`, `banner.png`, and `preview.json`. Check the image checksum, Page, schedule, and approval fingerprint against the run summary and database. GitHub artifacts follow repository access rules. In this public repository, use the workflow only for drafts suitable for GitHub visibility. The Supabase objects remain private. For a local design preview without Supabase, run `python -m agents.publication_preparation --preview-only`.

For the owner's custom comic, use the [local comic import procedure](CUSTOM_COMIC_UPLOAD.md) with edition 2. That flow preserves edition 1 and keeps the preview local. The dispatch guard blocks another edition of the same story while a prior claim is unresolved. Use the exact edition from the reviewed manifest in the approval SQL.

## Record editorial approval

A trusted database owner uses the Supabase SQL Editor separately from both workflows. The Supabase API role cannot insert or revoke an approval. Review the exact preview and enter its content ID, edition, and fingerprint below. Replace the illustrative reference and editor with the approved record identifier and the verified operator identity. Set an expiration that covers the due time and intended run.

```sql
insert into public.editorial_approvals
    (reference, content_id, edition, fingerprint, approved_by, expires_at)
select 'owner-review-001', content_id, edition, fingerprint, '<verified-editor-identity>',
       now() + interval '2 hours'
from public.content_items
where content_id = 'vision-sport-launch' and edition = '1'
  and fingerprint = '<exact-preview-fingerprint>'
  and destination_page_id = '1482824814918153'
returning reference, content_id, edition, fingerprint, expires_at;
```

Require exactly one returned row. To revoke, have the trusted operator set `revoked = true` for that reference. Keep an audit record of the reviewer, preview, and reason. Verify approval and revocation as an operator before attempting production dispatch.

### Dispatch authorization boundary

The live runner loads the immutable draft, downloads and verifies the image, recalculates the fingerprint, and uses the existing publisher to verify current approval, due time, Page token, and Page permissions. Immediately before a write, `vs_authorize_dispatch` locks the approval row and checks its identity, fingerprint, expiration, and revocation flag. In the same transaction it claims the publication key, records the attempt, and saves an authorization record that links the claim, content edition, platform, and approval reference.

A revocation committed before this transaction obtains the approval lock blocks dispatch. A revocation after dispatch authorization commits blocks future authorizations and cannot cancel the already authorized HTTP request. The transaction ends before any Facebook request. If the authorization response is lost, the workflow does not send a POST and the committed attempt may still require operator recovery. There is no lease-based reclaim.

## Activate one live run after separate owner authorization

1. Use **Controlled Facebook publication** on `main` with `live` unchecked to verify the stored edition and image. Dry run reads Supabase without Facebook credentials and never claims the edition.
2. After owner authorization for the exact post, configure the protected environment variables `AUTO_PUBLISH_ENABLED=true`, `DRY_RUN=false`, and `VS_005_LIVE_AUTHORIZED=true`. These variables must remain disabled or unset outside the reviewed activation window.
3. Dispatch the workflow on `main` with the exact content ID, edition, and approval reference. Check `live` and enter `PUBLISH VISION SPORT` as confirmation. The environment reviewer must verify these inputs before allowing the job to proceed.
4. Inspect the sanitized workflow summary and the linked registry, dispatch, and attempt records. The runner persists the post and photo IDs before issuing a GET to verify the post ID. If read-back fails, independently verify Page activity. The registry remains published and subsequent runs cannot create another POST for that key. [Meta Page Post reference](https://developers.facebook.com/docs/graph-api/reference/page-post/)
5. Disable publishing by setting `AUTO_PUBLISH_ENABLED=false`, `DRY_RUN=true`, and removing `VS_005_LIVE_AUTHORIZED`. Revoke unused editorial approval and reject any queued environment deployment. An already authorized POST may still complete.

## Recovery

A duplicate key never starts a second write. For `ATTEMPTED` or `UNKNOWN`, identify the claim using the registry and consult Page activity and the attempt audit. Confirm the original worker has stopped before using `vs_recover_abandoned`. Reconcile to published only with an observed post ID. Clear an unknown key only with positive evidence that no publication occurred and record the evidence reference. Leave inconclusive results blocked. A missing read-back alone is insufficient evidence to clear a claim. Use the existing [recovery procedure](SUPABASE_INTEGRATION.md#publication-registry-and-recovery).

## Isolated hosted gateway smoke test

Obtain explicit permission for writes to a disposable Supabase Free project with no production content. Apply the reviewed migrations to that project only. Set its secret and hosted URL in a trusted local shell, with Facebook credentials absent. Run the diagnostic command and then exercise these operations against that same project.

1. With `SupabaseDraftRepository`, `SupabaseStorage`, and `prepare_draft()`, prepare a synthetic draft with a unique `smoke-<random>` content ID, edition `1`, a past UTC schedule, and PNG bytes from `render_banner()`. Repeat preparation and compare the returned fingerprint. Download and compare the bytes and SHA-256. Verify that a public object GET is denied.
2. Using the production adapter's Supabase client, attempt an approval insert and revoke through PostgREST. Both must fail for the backend secret. Verify an anonymous client cannot read approvals or execute the dispatch RPC. Record the synthetic approval through the trusted SQL procedure.
3. Call `repository.authorize_dispatch(draft, approval_reference)` concurrently from at least two independent clients. Exactly one call must return a UUID. Check the registry and dispatch history. Call `SupabasePublicationRegistry.record_outcome()` with the winning claim and `RegistryState.UNKNOWN` plus a fixed synthetic reason. Verify a duplicate authorization returns null and that the recorded outcome remains unknown.
4. Since the harness makes no Facebook calls, use that evidence to reconcile the unknown claim with a synthetic incident reference and null post ID. Confirm one fresh claim can be authorized. Preserve the audit results for review and retire the disposable project after approval. Keep the application workflows and live publishing disabled throughout.
