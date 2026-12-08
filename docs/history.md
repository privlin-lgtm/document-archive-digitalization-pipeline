# Build history

How the security and production hardening came together, kept for the
record. The current state is in the README's "Security & production
hardening" section; where this file and the README disagree, the README is
right. Known corrections to the text below (December 2026):

- The session cookie did **not** close audit-trail forgery. Reviewer
  identity is self-declared at login with one shared password, so a
  correction is attributable to a session, not a verified person.
- `/metrics` is Redis-backed (`review_api/metrics.py`), not in-memory.
- CI now runs `pip-audit` and `npm audit` as blocking steps.

The build prompts the project started from are in
[`document-archive-pipeline-prompts.md`](document-archive-pipeline-prompts.md).

## First pass: production readiness and security

A full production-readiness/security review pass covered auth, rate
limiting, upload handling, container hardening, CI, and reliability under
concurrent/degraded conditions. What it found and fixed:

- Bearer-token comparison is constant-time (`secrets.compare_digest`, not
  `==`) and was already correct before this pass.
- Per-(client IP, route) rate limiting on every route except `/health*`
  (`review_api.rate_limit`) — see Configuration above. Note this was
  genuinely re-implemented, not just added: a first attempt used the
  `slowapi` library, which turned out to have two real bugs against this
  project's FastAPI version (documented in `review_api/rate_limit.py`'s
  module docstring) — caught by testing against a live Redis rather than
  trusting the library, not by inspection.
- `POST /documents` validates that uploaded content actually decodes as an
  image before it's written to disk, and caps both per-file size
  (pre-existing) and the number of files per request (new).
- `app`/`worker` run as a non-root container user; both have CPU/memory
  limits in docker-compose.yml; `app`/`worker` gained Docker healthchecks
  (`db`/`redis` already had them).
- `/health/ready` (checks Postgres connectivity, 503 if unreachable) added
  alongside the existing liveness-only `/health`.
- `config.Settings` fails fast at startup on `STORAGE_BACKEND=s3`
  (selectable but not implemented) and, in `APP_ENV=production`, on
  default DB credentials, a short `REVIEW_API_TOKEN`, or wildcard CORS —
  see Configuration above.
- A race between two pipeline runs for the same document (Celery's
  at-least-once delivery can redeliver a job) creating duplicate `pages`
  rows is now caught and recovered from instead of crashing the task —
  see `pipeline.run._ensure_page_and_regions`'s docstring.
- `.github/workflows/ci.yml`: lint + the full test suite against a real
  Postgres, plus a `web/` lint+build job, on every push/PR — there was no
  CI before this pass, so nothing gated a regression from reaching `main`.
- A genuine SQLite thread-safety bug in the test suite itself (not
  application code) was found and fixed: `tests/conftest.py`'s shared
  fixture used to hand every session the same in-memory `:memory:`
  connection via `StaticPool`, which the stdlib `sqlite3` module doesn't
  support truly concurrent access to — it now uses a real temp-file-backed
  database instead, verified stable across repeated runs of the
  `ThreadPoolExecutor`-based batch-ingestion tests that had been
  intermittently tripping it.

## Follow-up pass: session auth, gateway, backups, and two boot-breaking bugs

A second pass (via Cursor) closed several of the gaps the first pass had
left deliberately open, then a third pass found and fixed two bugs the
second one had introduced — the kind of thing that only surfaces by
actually running the stack, not by reading the code:

- **Session auth replaces the bare bearer token in the browser**
  (`review_api/session.py`, `review_api/auth_routes.py`) — `POST
  /auth/login` exchanges the shared token for an HMAC-signed, HttpOnly,
  12-hour session cookie; the token itself is typed once and never stored
  in JavaScript. This directly fixes the old "token embedded in the SPA
  bundle" and "forgeable `reviewer` field" issues: `PATCH /entities/{id}`'s
  audit-trail identity now comes from the signed session, not a
  client-supplied string. It is *not* yet full per-user accounts — every
  reviewer still logs in with the same shared password — but the
  audit-trail forgery gap is closed.
- **A reverse-proxy gateway** (`gateway/Caddyfile`, the `gateway` service)
  fronts `web`/`app` on one origin. It's TLS-*ready* (Caddy auto-provisions
  HTTPS the moment it's given a real domain instead of `:80`), but not
  TLS-*enabled* out of the box — there's still no certificate without that
  extra step.
- **Scheduled backups** (`scripts/backup.sh`, the `backup` service) —
  periodic `pg_dump` + a tar of the documents volume, with 14-copy
  rotation. This covers disaster recovery; it does not add a retention/
  quota policy for the live serving volume, which still grows unbounded.
- **A minimal `/metrics` endpoint** (`review_api/metrics.py`) — in-memory
  request counters, not a real time-series/Prometheus setup. A first step,
  not "full observability."
- **Two bugs from that pass, found by actually running `docker compose up`
  with a fresh `.env.example`, not by reading the diff:** `.env.example`
  shipped `RATE_LIMIT_FAIL_CLOSED_MUTATING=` (blank) for a field typed
  `bool | None` — pydantic-settings treats a *present-but-empty* env var
  differently from an *absent* one, so it crashed `Settings()` on every
  boot rather than falling through to the default (fixed: `config.py` now
  treats a blank value as unset). Separately, `docker-compose.yml`'s
  `${DATABASE_URL:-db:5432/...}` pattern let a host-oriented `.env` value
  (needed for `uv run` local dev, which legitimately needs `localhost`
  instead of `db`) silently leak into the container via Compose's own
  variable interpolation — the app tried to reach its own loopback instead
  of the `db` service. Fixed by hardcoding the in-network values for
  `app`/`worker` directly rather than making them overridable through the
  same `.env` a host-dev workflow also uses.

What's still genuinely open:

- **Real per-user accounts** — one shared login password for every
  reviewer, by original design (see stage 8's "assume a single reviewer
  role for MVP" in `docs/document-archive-pipeline-prompts.md`). Individual
  login/logout and per-user revocation would be a real feature to add, not
  a patch.
- **TLS actually enabled** — needs a real domain pointed at the gateway.
- **A real S3 backend and a storage retention/quota policy** —
  `storage_backend=s3` fails fast instead of failing confusingly on first
  upload, but "local disk" is still the only backend that actually works,
  and nothing prunes it.
- **Real observability** — metrics/tracing/alerting beyond the minimal
  counter above.
- **A dependency vulnerability scan** — not run as part of either pass
  (network-restricted environment). `web/`'s production deps showed 0
  known vulnerabilities via `npm audit` at the time of the first review;
  the Python side wasn't checked the same way — run `uvx pip-audit` before
  a real deployment.
