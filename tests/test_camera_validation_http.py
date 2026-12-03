"""HTTP validation errors must remain serializable and protect write-only data."""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from ava.api.app import AppConfig, create_app
from ava.application.identity import CallerIdentity


class AdminPolicy:
    def verify(self, token: str) -> CallerIdentity:
        return CallerIdentity("test", "tenant", frozenset({"admin"}))


@pytest.fixture
def client():
    app = create_app(AppConfig(
        identity_policy=AdminPolicy(),
        grant_repository=MagicMock(),
        event_repository=MagicMock(),
        camera_repository=MagicMock(),
    ))
    with TestClient(app) as test_client:
        yield test_client


HEADERS = {
    "Authorization": "Bearer token",
    "Idempotency-Key": "abcdefab-0000-4000-8000-000000000001",
    "If-Match": '"etag"',
}


def test_whitespace_camera_id_returns_serialized_validation_error(client):
    response = client.post(
        "/api/v1/cameras", json={"camera_id": "bad id"}, headers=HEADERS
    )
    assert response.status_code == 422
    errors = response.json()["errors"]
    assert any(error["field"] == "camera_id" for error in errors)
    assert all(set(error) == {"field", "message"} for error in errors)
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["request_id"] == response.headers["x-request-id"]


def test_empty_patch_returns_serialized_model_validation_error(client):
    response = client.patch("/api/v1/cameras/cam-1", json={}, headers=HEADERS)
    assert response.status_code == 422
    assert response.json()["errors"]
    assert all(set(error) == {"field", "message"} for error in response.json()["errors"])


def test_invalid_source_reference_is_not_exposed(client):
    secret = "invalid secret reference"
    response = client.post(
        "/api/v1/cameras",
        json={"camera_id": "cam-1", "source_ref": secret},
        headers=HEADERS,
    )
    assert response.status_code == 422
    assert secret not in response.text
    assert any(error["field"] == "source_ref" for error in response.json()["errors"])


def test_invalid_non_secret_field_does_not_reflect_sensitive_input(client):
    secret = "rtsp://user:password@example.test/stream bad"
    response = client.post(
        "/api/v1/cameras", json={"camera_id": secret}, headers=HEADERS
    )
    assert response.status_code == 422
    assert secret not in response.text
    assert response.json()["errors"] == [{"field": "camera_id", "message": "Invalid value"}]


def test_malformed_json_returns_problem_without_reflecting_body(client):
    secret = "private-secret-path"
    response = client.post(
        "/api/v1/cameras", content='{"source_ref": "' + secret,
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["request_id"] == response.headers["x-request-id"]
    assert secret not in response.text
