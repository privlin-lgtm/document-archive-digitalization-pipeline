# Intent

## What it is

A pipeline for small historical archives, legal teams and community centres
that hold scans of handwritten or poorly typed old documents. It takes the
scans in, runs OCR, pulls out structured entities (names, dates, locations,
money amounts), indexes everything for search in Postgres, and flags
low-confidence or anomalous results for a person to review in a web UI.

## Who it is for

Small organisations with a backlog of scanned paper records and no
digitisation team: an archivist or reviewer who uploads scans, searches the
results, and corrects what the machine got wrong.

## The problem it solves

Scans of old documents are images, so nobody can search them, and generic
OCR on faded ink, handwriting and old typescript is unreliable. This tool
makes the text and its key facts searchable while showing a reviewer where
the machine is unsure, instead of silently trusting its output.

## In scope

- Upload of images (PNG, JPEG, BMP, TIFF), multi-page TIFFs and PDFs, by
  API, web UI or batch/folder-watch CLI.
- Preprocessing (deskew, denoise, binarise, quality score), layout regions,
  multi-backend OCR (Tesseract by default, an optional transformer
  handwriting backend).
- Entity extraction for people, dates, locations and money amounts,
  including historical formats such as pounds/shillings/pence.
- Postgres storage with full-text search, trigram fuzzy location search and
  a BRIN index on entity dates.
- Review flags for illegible regions, low OCR confidence and implausible
  entities, and a review queue.
- A review UI: document view with region overlays, entity corrections with
  an audit trail, search, dashboard.
- An evaluation harness for measuring OCR and extraction quality on
  synthetic and real scans.
- Running as a Docker Compose stack (API, worker, web, gateway, backups).

## Out of scope (today)

- Per-user accounts: one shared password, reviewer name self-declared at
  login.
- Object storage (S3 is selectable but not implemented) and a retention
  policy for stored scans.
- TLS out of the box (the gateway needs a real domain).
- Full observability (metrics beyond basic counters, tracing, alerting).
- Using a PDF's embedded text layer instead of OCR.

## What "done" means

- A scan uploaded through the UI or API reaches `ready` or `needs_review`
  with its pages, regions, entities and flags stored and searchable.
- Anything the pipeline is unsure of shows up in the review queue, and a
  reviewer's correction is recorded without touching the original OCR text.
- CI is green: lint, type check, dependency audits, the full test suite
  against real Postgres and Redis, the web lint/test/build, and the Docker
  Compose smoke test.
- Quality claims are backed by the evaluation harness, not by inspection.
