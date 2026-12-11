"""Installed HTTP API, real identities and an approved event fixture."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
import uuid
from datetime import datetime

import psycopg
import pytest
from alembic.config import Config
from api_acceptance_support import (
    APPROVED_EVENTS_SHA256,
    ROOT,
    SITE,
    IdentityStack,
    load_approved_events,
    running_api,
)
from api_http_bootstrap import installed_api_provenance

from alembic import command
from ava.events import EventRecord, EvidenceLocator
from ava.persistence.postgres import PostgresEventSink

pytestmark = pytest.mark.e2e


def headers(token, correlation=None):
    return {"Authorization": "Bearer " + token, "Idempotency-Key": str(uuid.uuid4()),
            "X-Correlation-Id": correlation or str(uuid.uuid4())}


@pytest.fixture(scope="module")
def api():
    runner_proof = installed_api_provenance()
    for name, digest in runner_proof["module_sha256"].items():
        relative = "ava/__init__.py" if name == "ava" else name.replace(".", "/") + ".py"
        assert hashlib.sha256((ROOT / "src" / relative).read_bytes()).hexdigest() == digest
    records = load_approved_events(ROOT / "tests/fixtures/f1_s6_real_events_sanitized.json")
    with IdentityStack() as identity:
        dsn = identity.event_database()
        identity.source_validation_dsn = dsn
        # Alembic's environment reads the DSN; never inherit a developer database or schema.
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("AVA_PG_DSN", dsn)
            patch.delenv("PGOPTIONS", raising=False)
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("script_location", str(ROOT / "alembic"))
            config.set_main_option("prepend_sys_path", "")
            command.upgrade(config, "head")
            sink = PostgresEventSink(dsn)
            try:
                sink.check_schema()
                for data in records:
                    assert sink.write(EventRecord(**{**data, "evidence": EvidenceLocator(**data["evidence"])}))
            finally:
                sink.close()
            evidence = identity.evidence_root / identity.name
            evidence.mkdir(parents=True, exist_ok=True)
            runner_proof.update(fixture_sha256=APPROVED_EVENTS_SHA256, seeded_records=len(records))
            (evidence / "runner-package.json").write_text(json.dumps(runner_proof, indent=2))
            identity.camera_log_markers = set()
            with running_api(identity, dsn) as (client, proof_path):
                proof = json.loads(proof_path.read_text())
                assert proof["noneditable"] and proof["startup_complete"]
                assert proof["module_sha256"] == runner_proof["module_sha256"]
                yield client, identity, records
            if identity.camera_log_markers:
                server_log = identity.evidence_root / (identity.name + "-http") / "server.log"
                assert server_log.is_file(), "server log missing after shutdown"
                log_text = server_log.read_text()
                assert all(marker not in log_text for marker in identity.camera_log_markers), (
                    "camera source reference leaked into server log"
                )


@pytest.fixture
def assigned(api):
    client, identity, records = api
    admin = identity.service_token()
    camera = records[0]["camera_id"]
    response = client.put(f"/api/v1/grants/{camera}", headers=headers(admin),
                          json={"site_id": SITE, "tenant_ids": ["tenant-a"]})
    assert response.status_code == 200
    assert response.headers["ETag"].startswith('"')
    try:
        yield client, identity, records, admin
    finally:
        response = client.delete(f"/api/v1/grants/{camera}", headers=headers(admin))
        assert response.status_code == 204


def test_approved_events_are_retrieved_over_installed_http_api(assigned):
    client, identity, records, admin = assigned
    viewer = identity.human_token()
    correlation = str(uuid.uuid4())
    expected = {record["event_id"]: record for record in records}
    observed = []
    cursors = set()
    cursor = None
    for _ in range(len(records) + 1):
        params = {"limit": 5}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/api/v1/events", headers=headers(viewer, correlation), params=params)
        assert response.status_code == 200
        assert response.headers["X-Correlation-Id"] == correlation
        uuid.UUID(response.headers["X-Request-Id"])
        body = response.json()
        observed.extend(body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
        assert cursor not in cursors
        cursors.add(cursor)
    else:
        pytest.fail("Event cursor did not terminate")

    assert len(cursors) == 2
    assert [item["event_id"] for item in observed] == [
        row["event_id"] for row in sorted(records, key=lambda row: (
            datetime.fromisoformat(row["emitted_utc"]), row["event_id"]), reverse=True)
    ]
    for item in observed:
        original = expected[item["event_id"]]
        for name in ("camera_id", "session_id", "track_id", "rule_id", "rule_type",
                     "class_label", "confidence", "source_time_s", "schema_version", "config_version"):
            assert item[name] == original[name]
        assert datetime.fromisoformat(item["emitted_utc"]) == datetime.fromisoformat(original["emitted_utc"])
        kind = original["evidence"]["kind"]
        assert item["evidence"] == ({"kind": kind} if kind is not None else None)
        assert not {"path", "payload", "model_ref", "frame_index", "tenant_id", "tenant"}.intersection(item)
        if item["evidence"] is not None:
            assert "path" not in item["evidence"]
        assert item["capture_utc"] is None and item["time_basis"] is None
    selected = records[0]["event_id"]
    detail = client.get(f"/api/v1/events/{selected}", headers=headers(viewer))
    service_detail = client.get(f"/api/v1/events/{selected}", headers=headers(admin))
    assert detail.status_code == service_detail.status_code == 200
    assert detail.json() == service_detail.json() == next(
        item for item in observed if item["event_id"] == selected
    )


@pytest.mark.parametrize("username", ["other-tenant", "other-site"])
def test_real_identity_without_camera_scope_cannot_discover_events(assigned, username):
    client, identity, records, _ = assigned
    token = identity.human_token(username)
    allowed = client.get(f"/api/v1/events/{records[0]['event_id']}",
                         headers=headers(identity.human_token()))
    assert allowed.status_code == 200

    detail = client.get(f"/api/v1/events/{records[0]['event_id']}", headers=headers(token))
    collection = client.get("/api/v1/events", headers=headers(token))

    assert detail.status_code == 404
    assert detail.json()["code"] == "not_found"
    assert collection.status_code == 200
    assert collection.json() == {"items": [], "next_cursor": None}


def test_revocation_hides_history_and_regrant_restores_it(assigned):
    client, identity, records, admin = assigned
    viewer = identity.human_token()
    camera = records[0]["camera_id"]
    path = f"/api/v1/events/{records[0]['event_id']}"
    before = client.get(path, headers=headers(viewer))
    assert before.status_code == 200

    removed = client.delete(f"/api/v1/grants/{camera}", headers=headers(admin))
    after = client.get(path, headers=headers(viewer))
    collection = client.get("/api/v1/events", headers=headers(viewer))

    assert removed.status_code == 204 and removed.content == b""
    assert "ETag" not in removed.headers
    assert after.status_code == 404
    assert collection.json() == {"items": [], "next_cursor": None}
    restored = client.put(f"/api/v1/grants/{camera}", headers=headers(admin),
                          json={"site_id": SITE, "tenant_ids": ["tenant-a"]})
    assert restored.status_code == 200
    assert client.get(path, headers=headers(viewer)).json() == before.json()


def test_human_viewer_cannot_replace_the_trusted_grant(assigned):
    client, identity, records, _ = assigned
    viewer = identity.human_token()
    camera = records[0]["camera_id"]

    denied = client.put(f"/api/v1/grants/{camera}", headers=headers(viewer),
                        json={"site_id": SITE, "tenant_ids": ["tenant-b"]})

    assert denied.status_code == 401
    assert denied.json()["code"] == "insufficient_role"
    assert client.get(f"/api/v1/events/{records[0]['event_id']}", headers=headers(viewer)).status_code == 200


# --- Camera write workflow (installed real-HTTP API) ---

def _camera_headers(admin: str, idempotency_key: str | None = None) -> dict:
    h = {"Authorization": "Bearer " + admin,
         "X-Correlation-Id": str(uuid.uuid4())}
    if idempotency_key is not None:
        h["Idempotency-Key"] = idempotency_key
    return h


def test_camera_create_patch_replay_and_redaction(assigned):
    client, identity, _records, admin = assigned
    camera_id = "cam-e2e-" + uuid.uuid4().hex[:12]
    source_ref = "secret-manager:cam/e2e-test/rtsp"
    idem_key = str(uuid.uuid4())

    # POST create
    created = client.post("/api/v1/cameras", headers=_camera_headers(admin, idem_key),
                          json={"camera_id": camera_id, "display_name": "E2E Test Cam",
                                "site_id": SITE, "source_ref": source_ref})
    assert created.status_code == 201, created.text
    body = created.json()
    etag = created.headers["ETag"]
    assert etag.startswith('"')
    # source_ref must never appear in the response
    assert source_ref not in created.text
    assert "source_ref" not in body

    # Same-request replay (same key + same fingerprint)
    replayed = client.post("/api/v1/cameras", headers=_camera_headers(admin, idem_key),
                           json={"camera_id": camera_id, "display_name": "E2E Test Cam",
                                 "site_id": SITE, "source_ref": source_ref})
    assert replayed.status_code == 201
    assert replayed.json() == body

    # Fresh key on active camera → 409
    conflict = client.post("/api/v1/cameras", headers=_camera_headers(admin, str(uuid.uuid4())),
                           json={"camera_id": camera_id, "display_name": "E2E Test Cam"})
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "camera_exists"

    # PATCH with If-Match
    patched = client.patch(f"/api/v1/cameras/{camera_id}",
                           headers={**_camera_headers(admin, str(uuid.uuid4())),
                                    "If-Match": etag},
                           json={"display_name": "E2E Renamed"})
    assert patched.status_code == 200, patched.text
    new_etag = patched.headers["ETag"]
    assert new_etag != etag
    assert patched.json()["display_name"] == "E2E Renamed"
    assert source_ref not in patched.text

    # Stale If-Match → 412
    stale = client.patch(f"/api/v1/cameras/{camera_id}",
                         headers={**_camera_headers(admin, str(uuid.uuid4())),
                                  "If-Match": etag},
                         json={"display_name": "Stale"})
    assert stale.status_code == 412

    # PATCH without If-Match → 400
    no_precondition = client.patch(f"/api/v1/cameras/{camera_id}",
                                   headers=_camera_headers(admin, str(uuid.uuid4())),
                                   json={"display_name": "No Precondition"})
    assert no_precondition.status_code == 400

    # Rejected validation input (invalid source_ref pattern)
    invalid_source_ref = "bad ref with whitespace"
    identity.camera_log_markers.update((source_ref, invalid_source_ref))
    rejected = client.post("/api/v1/cameras", headers=_camera_headers(admin, str(uuid.uuid4())),
                           json={"camera_id": "cam-e2e-" + uuid.uuid4().hex[:8],
                                 "source_ref": invalid_source_ref})
    assert rejected.status_code == 422
    # The rejected input must not appear in the response body
    assert invalid_source_ref not in rejected.text
    # The valid source_ref from the create must also not leak
    assert source_ref not in rejected.text

    # Human viewer cannot create cameras
    viewer = identity.human_token()
    denied = client.post("/api/v1/cameras", headers=_camera_headers(viewer, str(uuid.uuid4())),
                         json={"camera_id": "cam-e2e-" + uuid.uuid4().hex[:8]})
    assert denied.status_code == 401

def test_camera_create_replay_changed_fingerprint_409(assigned):
    client, _identity, _records, admin = assigned
    camera_id = "cam-e2e-" + uuid.uuid4().hex[:12]
    idem_key = str(uuid.uuid4())

    first = client.post("/api/v1/cameras", headers=_camera_headers(admin, idem_key),
                        json={"camera_id": camera_id, "display_name": "First"})
    assert first.status_code == 201

    # Same key, different payload → 409 idempotency_key_reused
    changed = client.post("/api/v1/cameras", headers=_camera_headers(admin, idem_key),
                          json={"camera_id": camera_id, "display_name": "Changed"})
    assert changed.status_code == 409
    assert changed.json()["code"] == "idempotency_key_reused"


@pytest.mark.parametrize("stored_source", [False, True])
def test_source_validation_runs_through_installed_app_lifespan(assigned, stored_source):
    client, identity, _records, admin = assigned
    source_ref = "vault://e2e-source-validation-private-ref"
    credential_url = "rtsp://e2e-private-user:e2e-private-password@127.0.0.1/stream"
    markers = (source_ref, credential_url, "e2e-private-user", "e2e-private-password")
    reference_hash = hashlib.sha256(source_ref.encode()).hexdigest()
    identity.camera_log_markers.update(markers)
    if stored_source:
        camera_id = "cam-sv-e2e-" + uuid.uuid4().hex[:12]
        created = client.post(
            "/api/v1/cameras", headers=headers(admin),
            json={"camera_id": camera_id, "site_id": SITE, "source_ref": source_ref},
        )
        assert created.status_code == 201, created.text
        granted = client.put(
            f"/api/v1/grants/{camera_id}", headers=headers(admin),
            json={"site_id": SITE, "tenant_ids": ["tenant-a"]},
        )
        assert granted.status_code == 200, granted.text
        request = {"camera_id": camera_id}
    else:
        request = {"source_ref": source_ref}

    request_headers = headers(admin)
    created = client.post("/api/v1/source-validations", headers=request_headers, json=request)
    assert created.status_code == 202, created.text
    job_id = created.json()["job_id"]
    replay = client.post("/api/v1/source-validations", headers=request_headers, json=request)
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == job_id

    deadline = time.monotonic() + 15
    while True:
        response = client.get(f"/api/v1/source-validations/{job_id}", headers=headers(admin))
        assert response.status_code == 200, response.text
        if response.json()["status"] in {"succeeded", "failed", "cancelled"}:
            break
        assert time.monotonic() < deadline, "Accepted job did not reach a terminal state"
        time.sleep(0.1)

    assert response.json()["status"] == "succeeded", response.text
    assert response.json()["result"]["width"] == 320
    assert response.json()["result"]["height"] == 240
    assert response.json()["result"]["fps"] == 25.0
    assert reference_hash not in response.text
    for marker in markers:
        assert marker not in created.text
        assert marker not in replay.text
        assert marker not in response.text
    with psycopg.connect(identity.source_validation_dsn) as connection:
        row = connection.execute(
            "SELECT source_ref, row_to_json(v)::text FROM source_validations v WHERE job_id = %s", (job_id,)
        ).fetchone()
    assert row is not None
    assert row[0] == source_ref
    assert all(marker not in row[1] for marker in markers[1:])


def test_installed_production_probe_reports_unreachable(assigned):
    client, identity, _records, admin = assigned
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        source_ref = f"vault://e2e-unreachable-{reserved.getsockname()[1]}"
        markers = (source_ref, "e2e-private-user", "e2e-private-password")
        identity.camera_log_markers.update(markers)
        created = client.post("/api/v1/source-validations", headers=headers(admin), json={"source_ref": source_ref})
        assert created.status_code == 202
        job_id = created.json()["job_id"]
        deadline = time.monotonic() + 15
        while True:
            response = client.get(f"/api/v1/source-validations/{job_id}", headers=headers(admin))
            assert response.status_code == 200
            if response.json()["status"] in {"succeeded", "failed", "cancelled"}:
                break
            assert time.monotonic() < deadline
            time.sleep(0.1)
        assert response.json()["status"] == "failed"
        assert response.json()["error_code"] == "unreachable"
        assert all(marker not in response.text for marker in markers)
        with psycopg.connect(identity.source_validation_dsn) as connection:
            row = connection.execute("SELECT row_to_json(v)::text FROM source_validations v WHERE job_id = %s", (job_id,)).fetchone()
        assert all(marker not in row[0] for marker in markers[1:])


@pytest.mark.parametrize(("case", "expected"), [("auth", "auth_failed"), ("codec", "unsupported_codec")])
def test_installed_production_probe_classifies_rtsp_errors(assigned, case, expected):
    from test_source_validation_pyav_integration import RtspHandler, RtspServer

    client, identity, _records, admin = assigned
    with RtspServer(("127.0.0.1", 0), RtspHandler) as server:
        server.case = case
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            source_ref = f"vault://e2e-{case}-{server.server_address[1]}"
            markers = (source_ref, "e2e-private-user", "e2e-private-password")
            identity.camera_log_markers.update(markers)
            created = client.post("/api/v1/source-validations", headers=headers(admin), json={"source_ref": source_ref})
            assert created.status_code == 202
            job_id = created.json()["job_id"]
            deadline = time.monotonic() + 15
            while True:
                response = client.get(f"/api/v1/source-validations/{job_id}", headers=headers(admin))
                assert response.status_code == 200
                if response.json()["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                assert time.monotonic() < deadline
                time.sleep(0.1)
            assert response.json()["status"] == "failed"
            assert response.json()["error_code"] == expected
            assert all(marker not in created.text and marker not in response.text for marker in markers)
            with psycopg.connect(identity.source_validation_dsn) as connection:
                row = connection.execute("SELECT source_ref, row_to_json(v)::text FROM source_validations v WHERE job_id = %s", (job_id,)).fetchone()
            assert row[0] == source_ref
            assert all(marker not in row[1] for marker in markers[1:])
        finally:
            server.shutdown()
            thread.join()
