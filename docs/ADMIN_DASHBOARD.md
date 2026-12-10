# Vision Sport administration dashboard

The Hub manages recruitment markets, immutable marketing drafts, editorial review requests, and publication history. Routes are under `/admin`. The public `/health` route reports application liveness only and needs no integration configuration.

## Local setup on Windows

From the checkout, use Python 3.12 and install the project dependencies.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pytest tests
```

Set the hosted project origin and publishable key in the current PowerShell session. Inject the backend secret through an approved secret manager or a masked prompt. Generate a high-entropy session secret for local testing, or load the stable Render value from its approved secret store.

```powershell
$env:SUPABASE_URL = Read-Host 'Supabase project HTTPS origin'
$env:SUPABASE_PUBLISHABLE_KEY = Read-Host 'Supabase publishable key'
$hubSecret = Read-Host 'Supabase backend secret key' -AsSecureString
$env:SUPABASE_SECRET_KEY = [pscredential]::new('supabase', $hubSecret).GetNetworkCredential().Password
$hubSecret.Dispose()
Remove-Variable hubSecret
$env:SESSION_SECRET = python -c "import secrets; print(secrets.token_urlsafe(48))"
$env:AUTO_PUBLISH_ENABLED = 'false'
$env:DRY_RUN = 'true'
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Use a browser that accepts Secure cookies on loopback or use a trusted local TLS reverse proxy. After testing, unset the temporary Supabase and session variables. Keep them out of source, logs, screenshots, and shared shells.

| Setting | Purpose |
| --- | --- |
| `SUPABASE_URL` | HTTPS hosted Supabase origin |
| `SUPABASE_SECRET_KEY` | Backend database and private storage access |
| `SUPABASE_PUBLISHABLE_KEY` | Server-side password authentication request |
| `SESSION_SECRET` | High-entropy secret for CSRF signatures, at least 32 characters |
| `AUTO_PUBLISH_ENABLED` | Keep `false` on Render |
| `DRY_RUN` | Keep `true` on Render |

No Facebook credential is required by the Hub. Protected routes return an unavailable status when dashboard integration settings are absent.

## Migration and administrator provisioning

Have an authorized operator review and apply the migrations through `20261210000100_admin_hub.sql` using the [manual Supabase procedure](SUPABASE_INTEGRATION.md). Confirm the Supabase diagnostic and test with a disposable project before enabling shared access.

Disable public sign-ups in Supabase Auth. Create or invite each approved operator using the Auth administration interface. Confirm the verified email and Auth UUID, then use a trusted database owner account to insert the lowercased email, UUID and role into `public.hub_members`. The dashboard has no membership or role mutation endpoint. Example for the trusted SQL editor:

```sql
insert into public.hub_members (user_id, email, role)
values ('<verified-auth-uuid>', '<verified-email-in-lowercase>', 'editor');
```

Deactivate the membership and delete that member's `hub_sessions` rows to revoke dashboard access immediately. Deactivating a Supabase Auth account should be paired with this operator action. Remove expired session rows periodically using the trusted SQL operator. After compromising or rotating the session secret, remove all stored sessions to force fresh sign-ins.

| Role | Read Hub | Manage markets | Create drafts and request review | Settings |
| --- | --- | --- | --- | --- |
| Owner | Yes | Yes | All categories | Read |
| Administrator | Yes | Yes | All categories | Read |
| Editor | Yes | No | All categories | No |
| Recruitment Manager | Yes | Yes | Recruitment categories | No |
| Viewer | Yes | No | No | No |

No dashboard role can create final publication approvals. Account membership is checked on every protected request. Sessions expire after eight hours. Login limits are eight attempts per authorized account and sixty overall in a five-minute database window. Use an operational access layer before broad public exposure if denial-of-service risk warrants it.

## Recruitment and Content Studio

1. Open **Global Recruitment**. Create a market with country, ISO code, sport, competition, reporter demand, priority and status. Add an HTTPS application link and internal notes as needed. Archive covered, paused or closed markets when appropriate.
2. Select **Create draft** from a market or open **Content Studio → New draft**. Enter a content ID, new edition, title, copy, category and UTC schedule. Market links are immutable with the edition and require a recruitment category.
3. Choose text only, a built-in template or a PNG/JPEG upload. Imports are bounded to 10 MB, validated and normalized using the existing pipeline. Preview preserves the final bytes and stays temporary. Save commits the validated edition and verified private asset through the existing Supabase adapters.
4. Open a stored edition to see its fingerprint, checksum and approval state. Use **Create revised edition** for changes. Choose a new edition number and optionally reuse the verified prior artwork.
5. Use **Request review** to record a request against the exact fingerprint. The trusted database owner follows the [existing editorial approval procedure](FIRST_LIVE_PUBLICATION.md). A review request has no publishing authority.

## History, calendar and health

History shows persisted registry state, latest recorded attempt for each key, sanitized reason, post and photo IDs, and reconciliation status. Use the date, platform, category and state filters. Unknown or interrupted outcomes require the [trusted reconciliation procedure](SUPABASE_INTEGRATION.md#publication-registry-and-recovery).

The Content Calendar supports monthly and weekly schedules and IANA timezone display. Change a schedule by creating a new edition. Agent runs appear when recorded. The dashboard does not dispatch agents. System Health reports actual Supabase and private bucket checks and the latest persisted Facebook connection run when one is available. Planned sections are labeled.

## Render Free deployment

After authorization, use the existing Render Blueprint with manual deployment. Set the four Supabase/session variables. Keep the existing Uvicorn command, Render-managed `PORT`, and `/health` check. Confirm HTTPS, cookie behavior, Auth redirects, roles and private image access in a test deployment. No disk, worker, background scheduler, migrations at startup or Facebook write route is configured.

Render Free instances may sleep and have resource and usage limits. Use Supabase for durable data and media. Large previews consume temporary request memory, and the dashboard is intended for a small operator team. Authorization-dependent hosted flows require an approved test against the actual Supabase gateway before rollout.

## Security and recovery

The shared Supabase backend key stays on the server and bypasses RLS. Direct anonymous and authenticated database roles lack Hub grants. The service role can read editorial state and insert review requests. It has no new approval, reconciliation or publishing privileges. The dashboard enforces role permissions and CSRF, validates bounded uploads and renders escaped templates. Browser sessions are Secure, HttpOnly and SameSite Strict. Private media is fetched through authenticated routes and verified on each download.

If an upload succeeded before a save failed, an unreferenced private content-addressed asset may remain. Retry the identical edition or review references through the existing retention procedure. Do not retry an uncertain Meta write through the dashboard. Disable compromised members, delete sessions, and rotate exposed backend credentials through trusted operator tooling.

The dashboard does not collect candidate contact details. Full reporter onboarding, platform analytics, automated agent dispatch and final approval writes remain future work.
