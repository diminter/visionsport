# Vision Sport

VISION SPORT is a global live sports data and coverage company. Its work spans real-time sports data collection, live stadium coverage, global sports reporter recruitment, international network expansion, cooperation with sports federations, clubs, and organizations, and sports marketing and brand development. Sports comics are one editorial and marketing category. The foundation provides a FastAPI service, a health check, and a Python 3.12 CI workflow.

## Run locally

Create a virtual environment with Python 3.12 and activate it.

```bash
python -m venv .venv
source .venv/bin/activate
```

On Windows PowerShell, activate it with `.\.venv\Scripts\Activate.ps1`.

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests
python -m uvicorn app.main:app --reload
```

`GET http://127.0.0.1:8000/health` returns HTTP 200 with `{"status":"ok"}`. The app starts without credentials or external services.

## Deployment

After review, connect the repository to Render using the included Blueprint. It specifies a Free Python web service, installs runtime dependencies, and checks `/health`. Trigger deployments manually. Current functionality requires no Render secrets.

Automatic publishing is disabled by default. The keys in `.env.example` describe future integration settings, and the health service does not load them.

See the [architecture](docs/ARCHITECTURE.md), [runtime agent contracts](docs/AGENTS.md), and [roadmap](docs/ROADMAP.md).

## Facebook publisher

Run `python -m agents.facebook_publisher` for an offline smoke test. Automatic publishing is disabled by default. See the [publisher guide](docs/FACEBOOK_PUBLISHER.md) for request validation, approval, and reconciliation.

## Supabase persistence

See the [Supabase integration guide](docs/SUPABASE_INTEGRATION.md) for private storage, the durable publication registry, manual migrations, and the isolated PostgreSQL tests.

## Controlled Facebook launch

Render an offline launch preview with `python -m agents.publication_preparation --preview-only`. The [first publication runbook](docs/FIRST_LIVE_PUBLICATION.md) covers reviewed preparation, manual editorial approval, and owner-authorized dispatch.

## Universal Marketing Content Studio

Use the [Custom Media Upload guide](docs/CUSTOM_MEDIA_UPLOAD.md) to prepare exact PNG or JPEG previews offline and save reviewed editions to private Storage.

## Administration dashboard

See [Admin Dashboard](docs/ADMIN_DASHBOARD.md) for recruitment, Content Studio, editorial review, history, and local setup.
