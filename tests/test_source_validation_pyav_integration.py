"""Owned loopback RTSP tests for the production source probe."""
from __future__ import annotations

import asyncio
import socketserver
import threading

import pytest
from test_source_validation_dispatcher_unit import FileResolver, Repo, make_job, wait_for

from ava.application.source_validation_dispatcher import (
    DispatcherConfig,
    SourceValidationDispatcher,
)

pytestmark = pytest.mark.integration


class RtspHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        buffer = b""
        try:
            while True:
                while b"\r\n\r\n" not in buffer:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    buffer += chunk
                request, buffer = buffer.split(b"\r\n\r\n", 1)
                lines = request.decode("ascii", "replace").split("\r\n")
                method = lines[0].split()[0]
                seq = next((line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("cseq:")), "1")
                if self.server.case == "hang":
                    self.server.release.wait(10)
                    return
                if self.server.case == "auth":
                    reply = f'RTSP/1.0 401 Unauthorized\r\nCSeq: {seq}\r\nWWW-Authenticate: Basic realm="fixture"\r\n\r\n'.encode()
                elif method == "OPTIONS":
                    reply = f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nPublic: OPTIONS, DESCRIBE, SETUP, PLAY\r\n\r\n".encode()
                elif method == "DESCRIBE":
                    body = b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=fixture\r\nt=0 0\r\na=control:*\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 X-NOTACODEC/90000\r\na=control:trackID=0\r\n"
                    reply = f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nContent-Type: application/sdp\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                elif method == "SETUP":
                    transport = next((line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("transport:")), "RTP/AVP/TCP;unicast;interleaved=0-1")
                    reply = f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nSession: fixture\r\nTransport: {transport}\r\n\r\n".encode()
                elif method == "PLAY":
                    reply = f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nSession: fixture\r\n\r\n".encode()
                else:
                    return
                self.request.sendall(reply)
                if method == "PLAY":
                    return
        except OSError:
            return


class RtspServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@pytest.mark.parametrize(("case", "expected"), [("auth", "auth_failed"), ("codec", "unsupported_codec")])
def test_production_worker_reports_observed_rtsp_error(case, expected, caplog):
    with RtspServer(("127.0.0.1", 0), RtspHandler) as server:
        server.case = case
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            async def run():
                secret = f"rtsp://test-user:test-password@127.0.0.1:{server.server_address[1]}/stream"
                job = make_job("rtsp")
                repo = Repo([job], secret)
                dispatcher = SourceValidationDispatcher(repo, FileResolver(), DispatcherConfig(
                    probe_deadline_s=5, poll_interval_s=0.02))
                await dispatcher.start()
                try:
                    await wait_for(lambda: job.job_id in repo.outcomes)
                    assert repo.outcomes[job.job_id] == expected
                    assert "test-password" not in caplog.text
                    assert "test-user" not in caplog.text
                finally:
                    await dispatcher.stop()
            asyncio.run(run())
        finally:
            server.shutdown()
            thread.join()


def test_hanging_rtsp_probe_times_out():
    with RtspServer(("127.0.0.1", 0), RtspHandler) as server:
        server.case = "hang"
        server.release = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            async def run():
                source = f"rtsp://127.0.0.1:{server.server_address[1]}/stream"
                job = make_job("hanging")
                repo = Repo([job], source)
                dispatcher = SourceValidationDispatcher(repo, FileResolver(), DispatcherConfig(
                    probe_deadline_s=1, poll_interval_s=0.02))
                await dispatcher.start()
                try:
                    await wait_for(lambda: job.job_id in repo.outcomes)
                    assert repo.outcomes[job.job_id] == "timeout"
                finally:
                    await dispatcher.stop()
            asyncio.run(run())
        finally:
            server.release.set()
            server.shutdown()
            thread.join()
