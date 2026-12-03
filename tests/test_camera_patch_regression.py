"""PostgreSQL coverage for partial camera writes and idempotency."""
from __future__ import annotations

import subprocess
import sys
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from ava.api.app import compose_postgres_app
from ava.application.identity import CallerIdentity
from ava.application.mutation import REPRESENTATION_VERSION, make_etag

pytestmark = pytest.mark.integration


class Policy:
    def verify(self, token):
        return CallerIdentity(token, token, frozenset({"admin"}))


def headers(key=None, **extra):
    return {"Authorization": "Bearer admin", "Idempotency-Key": key or str(uuid.uuid4()), **extra}


@pytest.fixture
def api(pg_container, monkeypatch):
    dsn = pg_container["dsn"]
    schema = "patch_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    monkeypatch.setenv("AVA_PG_DSN", dsn)
    try:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
        with TestClient(compose_postgres_app(dsn, identity_policy=Policy())) as client:
            yield client, dsn
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_patch_partial_null_and_distinct_idempotency_payloads(api):
    client, dsn = api
    created = client.post("/api/v1/cameras", headers=headers(), json={
        "camera_id": "camera-1", "site_id": "site-1", "display_name": "Front",
        "source_ref": "vault/camera-1",
    })
    assert created.status_code == 201, created.text
    original_etag = created.headers["ETag"]
    key = str(uuid.uuid4())
    patch_headers = headers(key, **{"If-Match": original_etag})
    cleared = client.patch("/api/v1/cameras/camera-1", headers=patch_headers, json={"site_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["site_id"] is None
    assert cleared.json()["display_name"] == "Front"
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT site_id, display_name, source_ref FROM cameras WHERE camera_id=%s", ("camera-1",)).fetchone() == (None, "Front", "vault/camera-1")
    replay = client.patch("/api/v1/cameras/camera-1", headers=patch_headers, json={"site_id": None})
    assert replay.status_code == 200
    assert replay.json() == cleared.json()
    assert replay.headers["ETag"] == cleared.headers["ETag"]
    different = client.patch("/api/v1/cameras/camera-1", headers=patch_headers, json={"display_name": None})
    assert different.status_code == 409
    assert different.json()["code"] == "idempotency_key_reused"
    second = client.patch("/api/v1/cameras/camera-1", headers=headers(**{"If-Match": cleared.headers["ETag"]}), json={"display_name": None, "source_ref": None})
    assert second.status_code == 200, second.text
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT site_id, display_name, source_ref FROM cameras WHERE camera_id=%s", ("camera-1",)).fetchone() == (None, None, None)


def test_patch_stale_if_match_returns_412(api):
    """PATCH with a stale If-Match tag returns 412 with ETag header."""
    client, _dsn = api
    created = client.post("/api/v1/cameras", headers=headers(), json={
        "camera_id": "cam-412", "site_id": "s1",
    })
    assert created.status_code == 201
    first_etag = created.headers["ETag"]
    # Advance the revision
    updated = client.patch("/api/v1/cameras/cam-412", headers=headers(**{"If-Match": first_etag}), json={"display_name": "v2"})
    assert updated.status_code == 200
    # Now use the stale (first) ETag — should 412
    stale = client.patch("/api/v1/cameras/cam-412", headers=headers(**{"If-Match": first_etag}), json={"display_name": "v3"})
    assert stale.status_code == 412
    assert "ETag" in stale.headers


def test_patch_replay_precedes_precondition(api):
    """A completed replay returns the stored response regardless of If-Match.

    Note: the fingerprint includes the If-Match header value, so a retry with
    a different If-Match is a *different* logical operation (409). This test
    verifies that 409 is returned (not 412), confirming the idempotency check
    precedes the precondition check. True same-request replay (identical
    headers) is covered by the existing partial-null test.
    """
    client, _dsn = api
    created = client.post("/api/v1/cameras", headers=headers(), json={
        "camera_id": "cam-replay", "site_id": "s2",
    })
    assert created.status_code == 201
    etag = created.headers["ETag"]
    key = str(uuid.uuid4())
    patch_headers = headers(key, **{"If-Match": etag})
    first = client.patch("/api/v1/cameras/cam-replay", headers=patch_headers, json={"display_name": "replayed"})
    assert first.status_code == 200
    # Same key + different If-Match → different fingerprint → 409 (not 412)
    stale_etag = '"deadbeef000000000000000000000000"'
    replay_headers = headers(key, **{"If-Match": stale_etag})
    conflict = client.patch("/api/v1/cameras/cam-replay", headers=replay_headers, json={"display_name": "replayed"})
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "idempotency_key_reused"


def test_concurrent_identical_patch_mutates_once(api):
    """Two concurrent identical PATCH requests result in a single revision advance."""
    import concurrent.futures

    client, dsn = api
    created = client.post("/api/v1/cameras", headers=headers(), json={
        "camera_id": "cam-conc", "site_id": "s3",
    })
    assert created.status_code == 201
    etag = created.headers["ETag"]
    key = str(uuid.uuid4())

    def do_patch():
        h = headers(key, **{"If-Match": etag})
        return client.patch("/api/v1/cameras/cam-conc", headers=h, json={"display_name": "concurrent"})

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: do_patch(), range(2)))

    statuses = [r.status_code for r in results]
    # Both succeed (one mutates, one replays) — neither gets 409/412
    assert all(s == 200 for s in statuses), f"unexpected statuses: {statuses}"
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT revision FROM cameras WHERE camera_id=%s", ("cam-conc",)).fetchone()
    # Revision advanced exactly once from 1 → 2
    assert row[0] == 2


def test_patch_soft_deleted_camera_reactivates(api):
    """PATCH on a soft-deleted camera reactivates it (deleted_at → NULL)."""
    client, dsn = api
    created = client.post("/api/v1/cameras", headers=headers(), json={
        "camera_id": "cam-react", "site_id": "s4",
    })
    assert created.status_code == 201
    # Soft-delete the camera (no If-Match → no precondition check)
    deleted = client.delete("/api/v1/cameras/cam-react", headers=headers())
    assert deleted.status_code in (200, 204), deleted.text
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT deleted_at, revision FROM cameras WHERE camera_id=%s", ("cam-react",)).fetchone()
    assert row[0] is not None, "camera should be soft-deleted"
    delete_revision = row[1]
    # PATCH to reactivate using the post-delete ETag (revision advanced by delete)
    current_etag = make_etag("camera", "cam-react", REPRESENTATION_VERSION, delete_revision)
    patched = client.patch("/api/v1/cameras/cam-react", headers=headers(**{"If-Match": current_etag}), json={"display_name": "reactivated"})
    assert patched.status_code == 200, patched.text
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT deleted_at, display_name FROM cameras WHERE camera_id=%s", ("cam-react",)).fetchone()
    assert row[0] is None, "camera should be reactivated (deleted_at NULL)"
    assert row[1] == "reactivated"


def test_rejected_empty_site_patch_leaves_pg_unchanged(api):
    """A PATCH with empty site_id is rejected; camera row in PG is unchanged."""
    client, dsn = api
    created = client.post("/api/v1/cameras", headers=headers(), json={
        "camera_id": "cam-empty", "site_id": "original-site", "display_name": "KeepMe",
    })
    assert created.status_code == 201
    etag = created.headers["ETag"]
    with psycopg.connect(dsn) as conn:
        before = conn.execute("SELECT site_id, display_name, revision FROM cameras WHERE camera_id=%s", ("cam-empty",)).fetchone()
    # Empty string site_id should be rejected (minLength 1)
    rejected = client.patch("/api/v1/cameras/cam-empty", headers=headers(**{"If-Match": etag}), json={"site_id": ""})
    assert rejected.status_code == 422, rejected.text
    with psycopg.connect(dsn) as conn:
        after = conn.execute("SELECT site_id, display_name, revision FROM cameras WHERE camera_id=%s", ("cam-empty",)).fetchone()
    assert before == after, f"PG state changed: {before} -> {after}"
