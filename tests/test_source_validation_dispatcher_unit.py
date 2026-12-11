"""Dispatcher process lifetime and queue tests."""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ava.application.source_validation import SourceValidationJob, SourceValidationStatus
from ava.application.source_validation_dispatcher import (
    DispatcherConfig,
    SourceValidationDispatcher,
)


class Resolver:
    pass


def blocking_worker(resolver, source_ref, deadline):
    Path(source_ref).write_text(str(os.getpid()))
    time.sleep(60)
    return {"ok": True}


class Repo:
    def __init__(self, jobs, reference):
        self.jobs = list(jobs)
        self.reference = reference
        self.state = {}
        self.outcomes = {}

    def requeue_stale_running(self, max_requeues):
        return 0

    def purge_expired(self):
        return 0

    def claim_oldest_queued(self, lease):
        if not self.jobs:
            return None
        job = self.jobs.pop(0)
        self.state[job.job_id] = "running"
        return job

    def release_unstarted_claim(self, job_id, token):
        self.state[job_id] = "queued"
        return True

    def get_claim_source_ref(self, job_id, token):
        return self.reference

    def get_claim_state(self, job_id, token):
        return self.state.get(job_id)

    def mark_failed(self, job_id, token, code, detail):
        if self.state.get(job_id) == "running":
            self.outcomes[job_id] = code
            self.state[job_id] = "failed"
            return True
        return False

    def mark_cancelled(self, job_id, token):
        if self.state.get(job_id) == "cancellation_requested":
            self.outcomes[job_id] = "cancelled"
            self.state[job_id] = "cancelled"
            return True
        return False

    def mark_succeeded(self, job_id, token, result):
        self.outcomes[job_id] = result


def make_job(name):
    return SourceValidationJob(
        job_id=name, tenant_id="tenant", site_id=None, camera_id=None,
        created_by_subject="alice", status=SourceValidationStatus.RUNNING,
        probe_deadline_s=1.0, created_at=datetime.now(UTC), claim_token=name,
    )


async def wait_for(predicate, timeout=5):
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


def pid_exists(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_timeout_kills_and_reaps_real_child(tmp_path):
    async def run():
        marker = tmp_path / "pid"
        job = make_job("one")
        repo = Repo([job], str(marker))
        dispatcher = SourceValidationDispatcher(repo, Resolver(), DispatcherConfig(
            probe_deadline_s=0.5, poll_interval_s=0.02), worker=blocking_worker)
        await dispatcher.start()
        await wait_for(marker.exists)
        pid = int(marker.read_text())
        await wait_for(lambda: job.job_id in repo.outcomes)
        assert repo.outcomes[job.job_id] == "timeout"
        assert not pid_exists(pid)
        await dispatcher.stop()
    asyncio.run(run())


def test_running_cancel_kills_and_reaps_child(tmp_path):
    async def run():
        marker = tmp_path / "pid"
        job = make_job("one")
        repo = Repo([job], str(marker))
        dispatcher = SourceValidationDispatcher(repo, Resolver(), DispatcherConfig(
            probe_deadline_s=10, poll_interval_s=0.02), worker=blocking_worker)
        await dispatcher.start()
        await wait_for(marker.exists)
        pid = int(marker.read_text())
        repo.state[job.job_id] = "cancellation_requested"
        await wait_for(lambda: job.job_id in repo.outcomes)
        assert repo.outcomes[job.job_id] == "cancelled"
        assert not pid_exists(pid)
        await dispatcher.stop()
    asyncio.run(run())


def test_claims_up_to_pool_limit_even_when_queue_is_full(tmp_path):
    async def run():
        job = make_job("one")
        jobs = [replace(job, job_id=str(i), claim_token=str(i)) for i in range(3)]
        repo = Repo(jobs, str(tmp_path / "pid"))
        dispatcher = SourceValidationDispatcher(repo, Resolver(), DispatcherConfig(
            pool_size=2, queue_limit=1, probe_deadline_s=10, poll_interval_s=0.02), worker=blocking_worker)
        await dispatcher.start()
        await wait_for(lambda: len(dispatcher._active) == 2)
        assert len(repo.jobs) == 1
        await dispatcher.stop()
        assert not dispatcher._active
    asyncio.run(run())


def test_cancellation_winning_completion_race_is_finalized(tmp_path):
    class RacingRepo(Repo):
        def mark_succeeded(self, job_id, token, result):
            self.state[job_id] = "cancellation_requested"
            return False

    async def run():
        job = make_job("race")
        repo = RacingRepo([job], str(tmp_path))
        dispatcher = SourceValidationDispatcher(repo, Resolver(), DispatcherConfig(
            probe_deadline_s=5, poll_interval_s=0.02), worker=successful_worker)
        await dispatcher.start()
        await wait_for(lambda: job.job_id in repo.outcomes)
        assert repo.outcomes[job.job_id] == "cancelled"
        await dispatcher.stop()
    asyncio.run(run())


def successful_worker(resolver, source_ref, deadline):
    return {"ok": True, "width": 1, "height": 1, "fps": 1, "codec": None}


class MissingResolver:
    def resolve(self, source_ref):
        return None


@pytest.mark.integration
def test_real_probe_reports_unresolvable_reference():
    async def run():
        job = make_job("missing")
        repo = Repo([job], "vault://missing")
        dispatcher = SourceValidationDispatcher(repo, MissingResolver(), DispatcherConfig(
            probe_deadline_s=5, poll_interval_s=0.02))
        await dispatcher.start()
        try:
            await wait_for(lambda: job.job_id in repo.outcomes)
            assert repo.outcomes[job.job_id] == "source_unresolvable"
        finally:
            await dispatcher.stop()
    asyncio.run(run())


def test_poll_cycle_purges_expired_jobs():
    class RetentionRepo(Repo):
        purged = False

        def purge_expired(self):
            self.purged = True
            return 1

    repo = RetentionRepo([], "vault://unused")
    dispatcher = SourceValidationDispatcher(repo, Resolver())
    asyncio.run(dispatcher._poll_cycle())
    assert repo.purged


class FileResolver:
    def resolve(self, source_ref):
        from ava.application.source_validation import SourceCredential

        return SourceCredential(url=source_ref)


@pytest.mark.integration
def test_real_probe_reports_unreachable_source(tmp_path):
    async def run():
        job = make_job("unreachable")
        repo = Repo([job], str(tmp_path / "missing-video.mp4"))
        dispatcher = SourceValidationDispatcher(repo, FileResolver(), DispatcherConfig(
            probe_deadline_s=5, poll_interval_s=0.02))
        await dispatcher.start()
        try:
            await wait_for(lambda: job.job_id in repo.outcomes)
            assert repo.outcomes[job.job_id] == "unreachable"
        finally:
            await dispatcher.stop()
    asyncio.run(run())


def test_shutdown_reaps_running_child_while_claim_is_blocked(tmp_path):
    import threading

    entered = threading.Event()
    release = threading.Event()

    class DelayedSecondClaim(Repo):
        def __init__(self, jobs, reference):
            super().__init__(jobs, reference)
            self.claims = 0
            self.started_jobs = []

        def claim_oldest_queued(self, lease):
            self.claims += 1
            if self.claims == 2:
                entered.set()
                assert release.wait(10)
            return super().claim_oldest_queued(lease)

        def get_claim_source_ref(self, job_id, token):
            self.started_jobs.append(job_id)
            return super().get_claim_source_ref(job_id, token)

    async def run():
        marker = tmp_path / "child"
        repo = DelayedSecondClaim([make_job("first"), make_job("second")], str(marker))
        dispatcher = SourceValidationDispatcher(repo, Resolver(), DispatcherConfig(
            pool_size=2, probe_deadline_s=20, poll_interval_s=0.02), worker=blocking_worker)
        await dispatcher.start()
        try:
            await wait_for(marker.exists)
            assert await asyncio.to_thread(entered.wait, 5)
            pid = int(marker.read_text())
            stopping = asyncio.create_task(dispatcher.stop())
            await wait_for(lambda: not pid_exists(pid))
            assert not stopping.done()
            release.set()
            await asyncio.wait_for(stopping, 5)
            assert repo.started_jobs == ["first"]
            assert repo.state["second"] == "queued"
        finally:
            release.set()
            await dispatcher.stop()
    asyncio.run(run())


@pytest.mark.integration
def test_real_probe_decodes_local_video(tmp_path):
    import cv2
    import numpy as np

    path = tmp_path / "sample.avi"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 5.0, (16, 16))
    assert writer.isOpened(), "OpenCV MJPEG writer is required for this integration test"
    try:
        writer.write(np.zeros((16, 16, 3), dtype=np.uint8))
    finally:
        writer.release()

    async def run():
        job = make_job("video")
        repo = Repo([job], str(path))
        dispatcher = SourceValidationDispatcher(repo, FileResolver(), DispatcherConfig(
            probe_deadline_s=5, poll_interval_s=0.02))
        await dispatcher.start()
        try:
            await wait_for(lambda: job.job_id in repo.outcomes)
            assert repo.outcomes[job.job_id]["reachable"] is True
            assert repo.outcomes[job.job_id]["width"] == 16
            assert repo.outcomes[job.job_id]["height"] == 16
            assert repo.outcomes[job.job_id]["fps"] == pytest.approx(5.0)
            assert repo.outcomes[job.job_id]["codec"] == "mjpeg"
        finally:
            await dispatcher.stop()
    asyncio.run(run())


@pytest.mark.integration
def test_real_probe_reports_no_video_frames(tmp_path):
    import wave

    path = tmp_path / "audio.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x00" * 80)

    async def run():
        job = make_job("no-video")
        repo = Repo([job], str(path))
        dispatcher = SourceValidationDispatcher(repo, FileResolver(), DispatcherConfig(
            probe_deadline_s=5, poll_interval_s=0.02))
        await dispatcher.start()
        try:
            await wait_for(lambda: job.job_id in repo.outcomes)
            assert repo.outcomes[job.job_id] == "no_frames"
        finally:
            await dispatcher.stop()
    asyncio.run(run())


def test_unspawnable_resolver_is_rejected_at_startup():
    resolver = lambda reference: None
    with pytest.raises(ValueError, match="resolver must support process spawning"):
        SourceValidationDispatcher(Repo([], "unused"), resolver)
