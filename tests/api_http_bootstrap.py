"""Test-only bootstrap for the installed API on an inherited HTTP socket."""

from __future__ import annotations

import hashlib
import json
import signal
import socket
import sys
from contextlib import asynccontextmanager
from importlib import import_module
from importlib.metadata import distribution
from pathlib import Path


def installed_api_provenance() -> dict:
    package = distribution("ava")
    origin = json.loads(package.read_text("direct_url.json") or "{}")
    if origin.get("dir_info", {}).get("editable"):
        raise RuntimeError("API acceptance requires a non-editable installation")
    prefix = Path(sys.prefix).resolve()
    modules = {}
    module_hashes = {}
    for name in ("ava", "ava.api.app", "ava.infrastructure.jwks_verifier",
                 "ava.persistence.postgres", "ava.api.routes_events",
                 "ava.api.dto_events", "ava.application.mutation",
                 "ava.persistence.mutation_postgres", "ava.api.routes_source_validation",
                 "ava.application.source_validation_dispatcher",
                 "ava.persistence.source_validation_postgres"):
        path = Path(import_module(name).__file__).resolve()
        if not path.is_relative_to(prefix) or "site-packages" not in path.parts:
            raise RuntimeError("API acceptance cannot load source-checkout modules")
        modules[name] = str(path)
        module_hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"noneditable": True, "version": package.version,
            "python_prefix": str(prefix), "modules": modules, "module_sha256": module_hashes}


class AcceptanceSourceResolver:
    """Return only the known synthetic credential used by the acceptance probe."""

    def resolve(self, source_ref):
        from ava.application.source_validation import SourceCredential

        if source_ref.startswith(("vault://e2e-unreachable-", "vault://e2e-auth-", "vault://e2e-codec-")):
            port = int(source_ref.rsplit("-", 1)[1])
            return SourceCredential(url=f"rtsp://e2e-private-user:e2e-private-password@127.0.0.1:{port}/stream")
        if source_ref != "vault://e2e-source-validation-private-ref":
            return None
        return SourceCredential(
            url="rtsp://e2e-private-user:e2e-private-password@127.0.0.1/stream"
        )


def acceptance_source_worker(resolver, source_ref, deadline_s):
    """Exercise the resolver handoff in a subprocess without network access."""
    if source_ref.startswith(("vault://e2e-unreachable-", "vault://e2e-auth-", "vault://e2e-codec-")):
        from ava.application.source_validation_dispatcher import _probe_worker

        return _probe_worker(resolver, source_ref, deadline_s)
    credential = resolver.resolve(source_ref)
    if (credential is None or credential.url !=
            "rtsp://e2e-private-user:e2e-private-password@127.0.0.1/stream"):
        return {"ok": False, "error_code": "source_unresolvable"}
    return {"ok": True, "width": 320, "height": 240, "fps": 25.0, "codec": "H264"}


def main():
    import uvicorn

    from ava.api.app import compose_postgres_app
    from ava.infrastructure.jwks_verifier import JwksRsaVerifier

    config = json.load(sys.stdin)
    proof = installed_api_provenance()
    proof.update(startup_complete=False, shutdown_complete=False)
    proof_path = Path(config["provenance_path"])
    proof_path.write_text(json.dumps(proof, indent=2))
    policy = JwksRsaVerifier(config["issuer"], config["jwks_uri"], "ava-api")
    app = compose_postgres_app(
        config["dsn"], identity_policy=policy,
        source_credential_resolver=AcceptanceSourceResolver(),
        source_validation_worker=acceptance_source_worker,
    )
    production_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def recorded_lifespan(application):
        async with production_lifespan(application):
            proof["startup_complete"] = True
            proof_path.write_text(json.dumps(proof, indent=2))
            yield
        proof["shutdown_complete"] = True
        proof_path.write_text(json.dumps(proof, indent=2))

    app.router.lifespan_context = recorded_lifespan
    server = uvicorn.Server(uvicorn.Config(
        app, access_log=False, log_level="warning", lifespan="on",
        timeout_graceful_shutdown=5,
    ))
    # Uvicorn re-delivers shutdown signals to the previous handler after cleanup.
    signal.signal(signal.SIGTERM, lambda *_: setattr(server, "should_exit", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(server, "should_exit", True))
    with socket.socket(fileno=int(sys.argv[1])) as listener:
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
