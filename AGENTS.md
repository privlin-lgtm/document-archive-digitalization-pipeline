# AGENTS.md

Scanned historical documents in, searchable OCR text and entities out, with
uncertain results flagged for human review. Python backend (FastAPI, Celery,
Postgres, Redis), React/TypeScript review UI in `web/`. See `INTENT.md` for
scope.

## Commands and healthy output

Backend (from the repo root; tests need Postgres and Redis, see
`.github/workflows/ci.yml` for the env vars):

| Step | Command | Healthy output |
|---|---|---|
| Install | `uv sync --extra dev` | exits 0 |
| Lint | `uv run ruff check .` | `All checks passed!` |
| Type check | `uv run mypy` | `Success: no issues found in 48 source files` |
| Audit | `uv run --with pip-audit pip-audit` | `No known vulnerabilities found` (this project and en-core-web-sm are listed as skipped; that's expected) |
| Migrate | `uv run alembic upgrade head` | ends at revision `0007` |
| Seed search data | `psql -v ON_ERROR_STOP=1 -f scripts/seed_synthetic_data.sql` | exits 0 |
| Test | `uv run pytest -rs` | all passed, nothing skipped (365 at the time of writing) |

Web (from `web/`, Node 22):

| Step | Command | Healthy output |
|---|---|---|
| Install | `npm ci` | exits 0 |
| Lint | `npm run lint` | no output, exits 0 (warnings fail) |
| Test | `npm test` | all test files passed (26 tests at the time of writing) |
| Build | `npm run build` | `✓ built in …` |
| Audit | `npm audit --omit=dev` | `found 0 vulnerabilities` |

Full stack: `docker compose up -d --build`, then
`docker compose exec -T app python scripts/smoke_test.py` ends with `PASS`.

## Layout and boundaries

```
ingestion/   upload handling, validation, batch/folder-watch CLI
ocr/         preprocessing, layout regions, OCR backends, page rendering
extraction/  entity extraction and anomaly/review-flag detection
pipeline/    orchestrates ingestion -> ocr -> extraction -> storage
storage/     SQLAlchemy models, DB session, search queries, safe paths
review_api/  FastAPI app: auth, documents, search, entities, flags, stats
worker.py    Celery app and tasks; config.py  settings from the environment
eval/        OCR/extraction quality harness; eval/real/ is gitignored
web/         standalone Vite review UI; talks to the backend only over HTTP
alembic/     migrations; scripts/  seed SQL, smoke test, backups
tests/       backend pytest suite; web tests sit next to their components
```

- HTTP routes live only in `review_api/`. Pipeline code may use its
  metrics counter (`review_api.metrics`) and nothing else from it.
- Filename sanitising and storage-root confinement live in
  `ingestion/upload.py` and `storage/paths.py`; new path handling goes
  there, not inline.
- Schema changes go through a new Alembic migration, never by editing an
  old one.
- Real client scans never go into git, images or tests (`eval/real/`).

## Rules

- Tests first: write or adjust the test that pins the intended behaviour,
  see it fail, then change the code.
- Fix the code, not the test. Never skip, loosen or delete a test to get
  green.
- Validate at the edges (uploads, API input, config) and never swallow
  exceptions. Where a dependency is deliberately allowed to fail open (the
  Redis-backed rate limiter and session revocation), it is documented in
  the module and logged.
- Never read `.env` files or commit secrets.
- One branch per change, PR into `master`.
- Merge commits only, never squash or rebase.
- Never merge your own PR.
