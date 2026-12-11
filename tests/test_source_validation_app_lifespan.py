"""Application lifecycle checks for source validation."""

import pytest
from fastapi.testclient import TestClient

from ava.api.app import AppConfig, create_app

pytestmark = pytest.mark.integration


def test_validation_unavailable_without_resolver():
    app = create_app(AppConfig(source_validation_repo=object()))

    with TestClient(app):
        assert app.state.source_validation_available is False


def test_validation_dispatcher_starts_and_stops_with_app(monkeypatch):
    from ava.application import source_validation_dispatcher

    events = []

    class Dispatcher:
        def __init__(self, repo, resolver, config, **kwargs):
            events.append((repo, resolver, config.probe_deadline_s))

        async def start(self):
            events.append("started")

        async def stop(self):
            events.append("stopped")

    monkeypatch.setattr(source_validation_dispatcher, "SourceValidationDispatcher", Dispatcher)
    repo, resolver = object(), object()
    app = create_app(AppConfig(source_validation_repo=repo, source_credential_resolver=resolver))

    with TestClient(app):
        assert app.state.source_validation_available is True
        assert events == [(repo, resolver, 30.0), "started"]

    assert app.state.source_validation_available is False
    assert events[-1] == "stopped"


def test_maintenance_starts_without_resolver(monkeypatch):
    from ava.application import source_validation_dispatcher

    events = []

    class Dispatcher:
        def __init__(self, repo, resolver, config, **kwargs):
            events.append((repo, resolver))

        async def start(self):
            events.append("started")

        async def stop(self):
            events.append("stopped")

    monkeypatch.setattr(source_validation_dispatcher, "SourceValidationDispatcher", Dispatcher)
    repo = object()
    app = create_app(AppConfig(source_validation_repo=repo))

    with TestClient(app):
        assert app.state.source_validation_available is False
        assert events == [(repo, None), "started"]

    assert events[-1] == "stopped"
