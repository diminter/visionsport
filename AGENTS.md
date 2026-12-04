# Repository instructions

- Use Python 3.12. Run `python -m pytest` before submitting changes.
- Keep HTTP handlers in `app/`, external inputs in `providers/`, workflow logic in `agents/`, and outbound social adapters in `publishers/`.
- Keep secrets out of code, commits, fixtures, and logs. Use dummy data and stub external APIs in tests.
- Keep automatic publishing disabled by default. Live posting requires separate authorization. CI and local tests must avoid external service calls from the app.
- Use feature branches and pull requests. Merge into main only with approval.
- See [runtime agent contracts](docs/AGENTS.md) for planned responsibilities and interfaces.
