import io
import uuid
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from config import get_settings
from review_api.main import app
from storage.db import get_db
from storage.models import (
    Document,
    DocumentStatus,
    Entity,
    EntityCorrection,
    EntityType,
    FlagSeverity,
    FlagType,
    OCRResultRecord,
    OCRStatus,
    Page,
    Region,
    RegionType,
    ReviewFlag,
    ReviewFlagStatus,
)


def auth_headers() -> dict:
    return {"Authorization": f"Bearer {get_settings().review_api_token}"}


@pytest.fixture()
def api(sqlite_session_factory, tmp_path, monkeypatch):
    def override_get_db():
        db = sqlite_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    # Never hit real Celery/Redis in tests.
    enqueued: list[str] = []
    monkeypatch.setattr("review_api.documents.run_ocr_job.delay", lambda doc_id: enqueued.append(doc_id))

    # Uploads write under a disposable temp dir instead of the real storage path.
    fake_settings = SimpleNamespace(
        storage_backend="local",
        storage_local_path=str(tmp_path),
        max_upload_size_bytes=50 * 1024 * 1024,
        max_image_pixels=40_000_000,
        max_pages_per_document=200,
        pdf_render_dpi=300,
        max_files_per_upload=get_settings().max_files_per_upload,
    )
    monkeypatch.setattr("ingestion.upload.get_settings", lambda: fake_settings)
    monkeypatch.setattr("ingestion.validate.get_settings", lambda: fake_settings)
    monkeypatch.setattr("storage.paths.get_settings", lambda: fake_settings)

    try:
        yield TestClient(app), sqlite_session_factory, tmp_path, enqueued
    finally:
        app.dependency_overrides.clear()


def make_png_bytes(width: int = 20, height: int = 20) -> bytes:
    image = np.full((height, width), 255, dtype=np.uint8)
    ok, buffer = cv2.imencode(".png", image)
    assert ok
    return buffer.tobytes()


def seed_document_with_page_region(session_factory, *, with_entity: bool = True) -> dict:
    """Seeds a document -> page -> region -> ocr_result (+ optional entity),
    returns the ids as strings for use in requests.
    """
    session = session_factory()
    document = Document(filename="ledger.png", status=DocumentStatus.indexed, raw_image_path="/data/ledger.png")
    session.add(document)
    session.flush()

    page = Page(document_id=document.id, page_number=1, full_text="John Smith paid $45.00")
    session.add(page)
    session.flush()

    region = Region(
        page_id=page.id, bbox_x=1, bbox_y=2, bbox_w=100, bbox_h=50,
        region_type=RegionType.paragraph, reading_order=0, confidence=0.9,
    )
    session.add(region)
    session.flush()

    ocr_result = OCRResultRecord(
        region_id=region.id, engine="tesseract", text="John Smith paid $45.00",
        confidence=88.0, status=OCRStatus.ok,
    )
    session.add(ocr_result)

    entity_id = None
    if with_entity:
        entity = Entity(
            region_id=region.id, entity_type=EntityType.person, raw_text="John Smith",
            normalized_value="John Smith", confidence=0.7, start_char=0, end_char=10,
        )
        session.add(entity)
        session.flush()
        entity_id = entity.id

    session.commit()
    ids = {"document_id": str(document.id), "page_id": str(page.id), "region_id": str(region.id), "entity_id": str(entity_id) if entity_id else None}
    session.close()
    return ids


class TestUploadDocuments:
    def test_requires_auth(self, api):
        client, *_ = api
        response = client.post("/documents", files={"files": ("a.png", make_png_bytes(), "image/png")})
        assert response.status_code == 401

    def test_uploads_single_file(self, api):
        client, session_factory, *_ = api
        response = client.post(
            "/documents", headers=auth_headers(), files={"files": ("scan.png", make_png_bytes(), "image/png")}
        )
        assert response.status_code == 201
        body = response.json()
        assert len(body) == 1
        assert body[0]["filename"] == "scan.png"
        assert body[0]["status"] == "uploaded"

        session = session_factory()
        assert session.get(Document, uuid.UUID(body[0]["id"])) is not None
        session.close()

    def test_uploads_batch_of_files(self, api):
        client, *_ = api
        response = client.post(
            "/documents",
            headers=auth_headers(),
            files=[
                ("files", ("a.png", make_png_bytes(), "image/png")),
                ("files", ("b.png", make_png_bytes(), "image/png")),
            ],
        )
        assert response.status_code == 201
        assert len(response.json()) == 2

    def test_enqueues_ocr_job(self, api):
        client, _, _, enqueued = api
        response = client.post(
            "/documents", headers=auth_headers(), files={"files": ("scan.png", make_png_bytes(), "image/png")}
        )
        document_id = response.json()[0]["id"]
        assert enqueued == [document_id]

    def test_broker_failure_does_not_fail_the_upload(self, api, monkeypatch):
        client, *_ = api

        def boom(_doc_id):
            raise RuntimeError("redis unreachable")

        monkeypatch.setattr("review_api.documents.run_ocr_job.delay", boom)
        response = client.post(
            "/documents", headers=auth_headers(), files={"files": ("scan.png", make_png_bytes(), "image/png")}
        )
        assert response.status_code == 201
        body = response.json()[0]
        assert body["status"] == "enqueue_failed"
        assert body["enqueued"] is False

    def test_rejects_oversized_upload(self, api, monkeypatch):
        client, *_ = api
        tiny_settings = SimpleNamespace(storage_backend="local", storage_local_path=".", max_upload_size_bytes=10)
        monkeypatch.setattr("ingestion.upload.get_settings", lambda: tiny_settings)

        response = client.post(
            "/documents", headers=auth_headers(), files={"files": ("scan.png", make_png_bytes(), "image/png")}
        )
        assert response.status_code == 413

    def test_rejects_non_image_content(self, api):
        """Filename sanitization alone doesn't stop someone uploading an
        arbitrary file under an innocuous name -- content must actually
        decode as an image.
        """
        client, session_factory, *_ = api
        response = client.post(
            "/documents",
            headers=auth_headers(),
            files={"files": ("scan.png", b"#!/bin/sh\necho not an image\n", "image/png")},
        )
        assert response.status_code == 400
        assert session_factory().query(Document).count() == 0

    def test_rejects_empty_file(self, api):
        client, *_ = api
        response = client.post(
            "/documents", headers=auth_headers(), files={"files": ("scan.png", b"", "image/png")}
        )
        assert response.status_code == 400

    def test_rejects_too_many_files_in_one_request(self, api):
        client, *_ = api
        max_files = get_settings().max_files_per_upload
        files = [("files", (f"scan-{i}.png", make_png_bytes(), "image/png")) for i in range(max_files + 1)]

        response = client.post("/documents", headers=auth_headers(), files=files)

        assert response.status_code == 413

    def test_a_valid_batch_at_exactly_the_file_limit_is_accepted(self, api):
        client, *_ = api
        max_files = get_settings().max_files_per_upload
        files = [("files", (f"scan-{i}.png", make_png_bytes(), "image/png")) for i in range(max_files)]

        response = client.post("/documents", headers=auth_headers(), files=files)

        assert response.status_code == 201
        assert len(response.json()) == max_files


class TestGetDocument:
    def test_requires_auth(self, api):
        client, *_ = api
        response = client.get(f"/documents/{uuid.uuid4()}")
        assert response.status_code == 401

    def test_not_found(self, api):
        client, *_ = api
        response = client.get(f"/documents/{uuid.uuid4()}", headers=auth_headers())
        assert response.status_code == 404

    def test_returns_nested_pages_regions_entities(self, api):
        client, session_factory, *_ = api
        ids = seed_document_with_page_region(session_factory)

        response = client.get(f"/documents/{ids['document_id']}", headers=auth_headers())

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "indexed"
        assert len(body["pages"]) == 1
        page = body["pages"][0]
        assert len(page["regions"]) == 1
        region = page["regions"][0]
        assert region["ocr_result"]["text"] == "John Smith paid $45.00"
        assert len(region["entities"]) == 1
        assert region["entities"][0]["raw_text"] == "John Smith"
        assert region["entities"][0]["corrected"] is False

    def test_entity_marked_corrected_after_a_correction(self, api):
        client, session_factory, *_ = api
        ids = seed_document_with_page_region(session_factory)

        client.patch(
            f"/entities/{ids['entity_id']}",
            headers=auth_headers(),
            json={"corrected_value": "John A. Smith", "reviewer": "alice"},
        )
        response = client.get(f"/documents/{ids['document_id']}", headers=auth_headers())

        entity = response.json()["pages"][0]["regions"][0]["entities"][0]
        assert entity["corrected"] is True
        assert entity["normalized_value"] == "John A. Smith"

    def test_freshly_uploaded_document_has_empty_pages(self, api):
        client, session_factory, *_ = api
        session = session_factory()
        document = Document(filename="new.png", status=DocumentStatus.uploaded, raw_image_path="/x/new.png")
        session.add(document)
        session.commit()
        document_id = str(document.id)
        session.close()

        response = client.get(f"/documents/{document_id}", headers=auth_headers())

        assert response.status_code == 200
        assert response.json()["pages"] == []
        assert response.json()["flags"] == []


class TestGetDocumentImage:
    def test_requires_auth(self, api):
        client, *_ = api
        response = client.get(f"/documents/{uuid.uuid4()}/image")
        assert response.status_code == 401

    def test_document_not_found(self, api):
        client, *_ = api
        response = client.get(f"/documents/{uuid.uuid4()}/image", headers=auth_headers())
        assert response.status_code == 404

    def test_missing_file_on_disk_is_404(self, api):
        client, session_factory, tmp_path, _ = api
        session = session_factory()
        document = Document(filename="ghost.png", status=DocumentStatus.uploaded, raw_image_path=str(tmp_path / "ghost.png"))
        session.add(document)
        session.commit()
        document_id = str(document.id)
        session.close()

        response = client.get(f"/documents/{document_id}/image", headers=auth_headers())
        assert response.status_code == 404

    def test_path_outside_storage_root_is_rejected(self, api):
        client, session_factory, *_ = api
        session = session_factory()
        document = Document(
            filename="escape.png",
            status=DocumentStatus.uploaded,
            raw_image_path="/etc/passwd",
        )
        session.add(document)
        session.commit()
        document_id = str(document.id)
        session.close()

        response = client.get(f"/documents/{document_id}/image", headers=auth_headers())
        assert response.status_code == 403

    def test_serves_plain_image(self, api):
        client, session_factory, tmp_path, _ = api
        image_path = tmp_path / "real.png"
        image_path.write_bytes(make_png_bytes())

        session = session_factory()
        document = Document(filename="real.png", status=DocumentStatus.uploaded, raw_image_path=str(image_path))
        session.add(document)
        session.commit()
        document_id = str(document.id)
        session.close()

        response = client.get(f"/documents/{document_id}/image", headers=auth_headers())
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"

    def test_serves_annotated_image_with_region_boxes(self, api):
        client, session_factory, tmp_path, _ = api
        image_path = tmp_path / "real.png"
        image_path.write_bytes(make_png_bytes(width=100, height=100))

        session = session_factory()
        document = Document(filename="real.png", status=DocumentStatus.uploaded, raw_image_path=str(image_path))
        session.add(document)
        session.flush()
        page = Page(document_id=document.id, page_number=1, full_text="x")
        session.add(page)
        session.flush()
        session.add(
            Region(
                page_id=page.id, bbox_x=5, bbox_y=5, bbox_w=50, bbox_h=50,
                region_type=RegionType.paragraph, reading_order=0, confidence=0.9,
            )
        )
        session.commit()
        document_id = str(document.id)
        session.close()

        plain = client.get(f"/documents/{document_id}/image?annotate=false", headers=auth_headers())
        annotated = client.get(f"/documents/{document_id}/image?annotate=true", headers=auth_headers())

        assert plain.status_code == 200
        assert annotated.status_code == 200
        assert annotated.headers["content-type"] == "image/png"
        # drawing a box changes the pixel data
        assert annotated.content != plain.content


class TestCorrectEntity:
    def test_requires_auth(self, api):
        client, *_ = api
        response = client.patch(f"/entities/{uuid.uuid4()}", json={"corrected_value": "x", "reviewer": "r"})
        assert response.status_code == 401

    def test_not_found(self, api):
        client, *_ = api
        response = client.patch(
            f"/entities/{uuid.uuid4()}", headers=auth_headers(), json={"corrected_value": "x", "reviewer": "r"}
        )
        assert response.status_code == 404

    def test_records_correction_and_updates_normalized_value(self, api):
        client, session_factory, *_ = api
        ids = seed_document_with_page_region(session_factory)

        response = client.patch(
            f"/entities/{ids['entity_id']}",
            headers=auth_headers(),
            json={"corrected_value": "John A. Smith", "reviewer": "alice@example.com"},
        )

        assert response.status_code == 200
        body = response.json()
        assert body["original_value"] == "John Smith"
        assert body["corrected_value"] == "John A. Smith"
        assert body["reviewer"] == "service-account"

        session = session_factory()
        entity = session.get(Entity, uuid.UUID(ids["entity_id"]))
        assert entity.normalized_value == "John A. Smith"
        assert entity.raw_text == "John Smith"  # original OCR output untouched
        session.close()

    def test_multiple_corrections_build_a_history(self, api):
        client, session_factory, *_ = api
        ids = seed_document_with_page_region(session_factory)

        client.patch(
            f"/entities/{ids['entity_id']}",
            headers=auth_headers(),
            json={"corrected_value": "John A. Smith", "reviewer": "alice"},
        )
        second = client.patch(
            f"/entities/{ids['entity_id']}",
            headers=auth_headers(),
            json={"corrected_value": "Jonathan Smith", "reviewer": "bob"},
        )

        assert second.json()["original_value"] == "John A. Smith"  # picks up alice's edit, not the raw OCR value

        session = session_factory()
        corrections = session.query(EntityCorrection).all()
        assert len(corrections) == 2
        session.close()

    def test_session_reviewer_cannot_be_spoofed_in_the_body(self, api):
        client, session_factory, *_ = api
        ids = seed_document_with_page_region(session_factory)
        client.post(
            "/auth/login",
            json={"reviewer": "paul@archive", "password": get_settings().review_api_token},
        )
        response = client.patch(
            f"/entities/{ids['entity_id']}",
            json={"corrected_value": "Jonathan Smith", "reviewer": "mallory"},
        )
        assert response.status_code == 200
        assert response.json()["reviewer"] == "paul@archive"

    def test_reviewer_identity_is_self_declared_at_login(self, api):
        """Documents a known limit, not a guarantee: there is one shared
        password and no per-user accounts, so anyone who knows it can log
        in under any reviewer name, and that typed name is what lands on
        the entity_corrections row. Corrections are attributable to a
        session, not to a verified person. If per-user credentials are
        added, this test should change to expect the second login to fail.
        """
        _client, session_factory, *_ = api
        ids = seed_document_with_page_region(session_factory)
        password = get_settings().review_api_token

        for name, value in (("alice@archive", "John A. Smith"), ("bob@archive", "Jonathan Smith")):
            client = TestClient(app)
            login = client.post("/auth/login", json={"reviewer": name, "password": password})
            assert login.status_code == 200
            response = client.patch(f"/entities/{ids['entity_id']}", json={"corrected_value": value})
            assert response.status_code == 200

        session = session_factory()
        reviewers = sorted(c.reviewer for c in session.query(EntityCorrection).all())
        session.close()
        assert reviewers == ["alice@archive", "bob@archive"]

    def test_date_correction_updates_typed_column(self, api):
        client, session_factory, *_ = api
        session = session_factory()
        document = Document(filename="d.png", status=DocumentStatus.indexed, raw_image_path="/x/d.png")
        session.add(document)
        session.flush()
        page = Page(document_id=document.id, page_number=1)
        session.add(page)
        session.flush()
        region = Region(
            page_id=page.id, bbox_x=1, bbox_y=2, bbox_w=10, bbox_h=10,
            region_type=RegionType.paragraph, reading_order=0, confidence=0.9,
        )
        session.add(region)
        session.flush()
        entity = Entity(
            region_id=region.id, entity_type=EntityType.date, raw_text="3 March 1897",
            normalized_value="1897-03-03", confidence=0.8, start_char=0, end_char=12,
        )
        session.add(entity)
        session.commit()
        entity_id = str(entity.id)
        session.close()

        response = client.patch(
            f"/entities/{entity_id}",
            headers=auth_headers(),
            json={"corrected_value": "1897-04-01"},
        )
        assert response.status_code == 200

        session = session_factory()
        updated = session.get(Entity, uuid.UUID(entity_id))
        assert str(updated.date_value) == "1897-04-01"
        session.close()


class TestUpdateReviewFlag:
    def _seed_flag(self, session_factory) -> str:
        session = session_factory()
        document = Document(filename="a.png", status=DocumentStatus.needs_review, raw_image_path="/x/a.png")
        session.add(document)
        session.flush()
        flag = ReviewFlag(
            document_id=document.id, flag_type=FlagType.low_ocr_confidence, severity=FlagSeverity.medium,
            explanation="test", status=ReviewFlagStatus.open,
        )
        session.add(flag)
        session.commit()
        flag_id = str(flag.id)
        session.close()
        return flag_id

    def test_requires_auth(self, api):
        client, *_ = api
        response = client.patch(f"/review_flags/{uuid.uuid4()}", json={"status": "resolved"})
        assert response.status_code == 401

    def test_not_found(self, api):
        client, *_ = api
        response = client.patch(f"/review_flags/{uuid.uuid4()}", headers=auth_headers(), json={"status": "resolved"})
        assert response.status_code == 404

    def test_resolve_sets_status_and_timestamp(self, api):
        client, session_factory, *_ = api
        flag_id = self._seed_flag(session_factory)

        response = client.patch(f"/review_flags/{flag_id}", headers=auth_headers(), json={"status": "resolved"})

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "resolved"
        assert body["status_changed_at"] is not None

    def test_dismiss(self, api):
        client, session_factory, *_ = api
        flag_id = self._seed_flag(session_factory)

        response = client.patch(f"/review_flags/{flag_id}", headers=auth_headers(), json={"status": "dismissed"})

        assert response.status_code == 200
        assert response.json()["status"] == "dismissed"

    def test_rejects_invalid_target_status(self, api):
        client, session_factory, *_ = api
        flag_id = self._seed_flag(session_factory)

        response = client.patch(f"/review_flags/{flag_id}", headers=auth_headers(), json={"status": "open"})

        assert response.status_code == 422


class TestListReviewFlags:
    def _seed_flag(
        self, session_factory, *, severity=FlagSeverity.medium, status=ReviewFlagStatus.open, filename="a.png"
    ) -> str:
        session = session_factory()
        document = Document(filename=filename, status=DocumentStatus.needs_review, raw_image_path="/x/a.png")
        session.add(document)
        session.flush()
        flag = ReviewFlag(
            document_id=document.id, flag_type=FlagType.low_ocr_confidence, severity=severity,
            explanation="test", status=status,
        )
        session.add(flag)
        session.commit()
        flag_id = str(flag.id)
        session.close()
        return flag_id

    def test_requires_auth(self, api):
        client, *_ = api
        assert client.get("/review_flags").status_code == 401

    def test_defaults_to_open_flags_only(self, api):
        client, session_factory, *_ = api
        self._seed_flag(session_factory, status=ReviewFlagStatus.open)
        self._seed_flag(session_factory, status=ReviewFlagStatus.resolved)

        response = client.get("/review_flags", headers=auth_headers())

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["results"][0]["status"] == "open"

    def test_includes_document_filename(self, api):
        client, session_factory, *_ = api
        self._seed_flag(session_factory, filename="important-ledger.png")

        response = client.get("/review_flags", headers=auth_headers())

        assert response.json()["results"][0]["document_filename"] == "important-ledger.png"

    def test_sorted_by_severity_high_first(self, api):
        client, session_factory, *_ = api
        self._seed_flag(session_factory, severity=FlagSeverity.low)
        self._seed_flag(session_factory, severity=FlagSeverity.high)
        self._seed_flag(session_factory, severity=FlagSeverity.medium)

        response = client.get("/review_flags", headers=auth_headers())

        severities = [r["severity"] for r in response.json()["results"]]
        assert severities == ["high", "medium", "low"]

    def test_severity_filter(self, api):
        client, session_factory, *_ = api
        self._seed_flag(session_factory, severity=FlagSeverity.low)
        self._seed_flag(session_factory, severity=FlagSeverity.high)

        response = client.get("/review_flags", headers=auth_headers(), params={"severity": "high"})

        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["severity"] == "high"


class TestStats:
    def test_requires_auth(self, api):
        client, *_ = api
        assert client.get("/stats").status_code == 401

    def test_reflects_seeded_data(self, api):
        client, session_factory, *_ = api
        seed_document_with_page_region(session_factory)

        response = client.get("/stats", headers=auth_headers())

        assert response.status_code == 200
        body = response.json()
        assert body["total_documents"] == 1
        assert body["documents_indexed"] == 1
        assert body["average_ocr_confidence"] == pytest.approx(88.0)
        assert body["average_entity_confidence"] == pytest.approx(0.7)

    def test_empty_database_returns_zeros_not_errors(self, api):
        client, *_ = api
        response = client.get("/stats", headers=auth_headers())
        assert response.status_code == 200
        body = response.json()
        assert body["total_documents"] == 0
        assert body["average_ocr_confidence"] is None
        assert body["open_flags_by_type"] == {}


# --------------------------------------------------------------------------
# GET /search — needs real Postgres (tsvector/pg_trgm); skipped otherwise,
# mirroring tests/test_queries.py's pattern.
# --------------------------------------------------------------------------


def _make_postgres_session_factory():
    try:
        engine = create_engine(get_settings().database_url, pool_pre_ping=True)
        with engine.connect() as conn:
            has_seed_data = conn.execute(
                text("SELECT 1 FROM documents WHERE filename = 'ledger_1897_smith_bombay.png'")
            ).first()
        if not has_seed_data:
            return None
    except Exception:  # noqa: BLE001 - any connectivity failure means "skip", not "fail"
        return None
    return sessionmaker(bind=engine)


_pg_session_factory = _make_postgres_session_factory()


@pytest.mark.skipif(
    _pg_session_factory is None,
    reason="requires a live Postgres with the stage 5 schema + scripts/seed_synthetic_data.sql applied",
)
class TestSearchEndpoint:
    @pytest.fixture()
    def pg_client(self, monkeypatch):
        def override_get_db():
            db = _pg_session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            yield TestClient(app)
        finally:
            app.dependency_overrides.clear()

    def test_requires_auth(self, pg_client):
        assert pg_client.get("/search", params={"q": "John Smith"}).status_code == 401

    def test_finds_seeded_document(self, pg_client):
        response = pg_client.get("/search", params={"q": "John Smith Bombay"}, headers=auth_headers())
        assert response.status_code == 200
        body = response.json()
        assert body["total"] >= 1
        assert any(r["filename"] == "ledger_1897_smith_bombay.png" for r in body["results"])

    def test_date_range_filter_excludes_out_of_range(self, pg_client):
        response = pg_client.get(
            "/search",
            params={"q": "John Smith", "date_from": "1600-01-01", "date_to": "1600-12-31"},
            headers=auth_headers(),
        )
        assert response.status_code == 200
        assert response.json()["results"] == []

    def test_location_filter(self, pg_client):
        response = pg_client.get(
            "/search", params={"q": "paid", "location": "Bombay"}, headers=auth_headers()
        )
        assert response.status_code == 200
        assert any(r["filename"] == "ledger_1897_smith_bombay.png" for r in response.json()["results"])

    def test_missing_query_param_is_422(self, pg_client):
        response = pg_client.get("/search", headers=auth_headers())
        assert response.status_code == 422


class TestMultiPageUploads:
    """PDF and multi-page TIFF uploads (see tests/test_multipage.py for the
    page splitter and pipeline side)."""

    @staticmethod
    def _pdf(page_count: int) -> bytes:
        from PIL import Image

        frames = [Image.new("RGB", (200, 100), "white") for _ in range(page_count)]
        buf = io.BytesIO()
        frames[0].save(buf, "PDF", save_all=True, append_images=frames[1:])
        return buf.getvalue()

    def test_a_multi_page_pdf_upload_is_accepted_and_enqueued(self, api):
        client, session_factory, _tmp, enqueued = api
        response = client.post(
            "/documents",
            headers=auth_headers(),
            files={"files": ("deed.pdf", self._pdf(3), "application/pdf")},
        )
        assert response.status_code == 201, response.text
        body = response.json()[0]
        assert body["filename"] == "deed.pdf"
        assert enqueued == [body["id"]]
        document = session_factory().get(Document, uuid.UUID(body["id"]))
        assert document.raw_image_path.endswith("deed.pdf")

    def test_a_pdf_over_the_page_limit_is_rejected(self, api, monkeypatch):
        client, session_factory, *_ = api
        monkeypatch.setattr("ingestion.validate.get_settings", lambda: SimpleNamespace(
            max_image_pixels=40_000_000, max_pages_per_document=2, pdf_render_dpi=300,
        ))
        response = client.post(
            "/documents",
            headers=auth_headers(),
            files={"files": ("deed.pdf", self._pdf(3), "application/pdf")},
        )
        assert response.status_code == 400
        assert "over the 2-page limit" in response.json()["detail"]
        assert session_factory().query(Document).count() == 0

    def test_image_endpoint_serves_each_pages_own_processed_image(self, api):
        client, session_factory, tmp_path, _ = api
        raw = tmp_path / "doc_deed.pdf"
        raw.write_bytes(self._pdf(2))
        page2_png = tmp_path / "page2.png"
        page2_png.write_bytes(make_png_bytes(30, 10))

        session = session_factory()
        document = Document(
            id=uuid.uuid4(), filename="deed.pdf", raw_image_path=str(raw), status=DocumentStatus.ready
        )
        session.add(document)
        session.flush()
        session.add(Page(document_id=document.id, page_number=1))
        session.add(Page(document_id=document.id, page_number=2, processed_image_path=str(page2_png)))
        session.commit()
        document_id = str(document.id)
        session.close()

        page2 = client.get(f"/documents/{document_id}/image?page=2", headers=auth_headers())
        assert page2.status_code == 200
        assert page2.content == page2_png.read_bytes()

        # Page 1 isn't rendered yet and the raw file is a PDF: 404, not PDF
        # bytes served to an <img>.
        page1 = client.get(f"/documents/{document_id}/image?page=1", headers=auth_headers())
        assert page1.status_code == 404

        page3 = client.get(f"/documents/{document_id}/image?page=3", headers=auth_headers())
        assert page3.status_code == 404
