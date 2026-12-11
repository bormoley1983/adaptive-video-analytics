"""Dispatch source validations in individually terminable child processes."""
from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from ..application.source_validation import (
    ERROR_AUTH_FAILED,
    ERROR_INTERNAL,
    ERROR_NO_FRAMES,
    ERROR_SOURCE_UNRESOLVABLE,
    ERROR_TIMEOUT,
    ERROR_UNREACHABLE,
    ERROR_UNSUPPORTED_CODEC,
    SourceCredentialResolver,
    SourceValidationJob,
    safe_error_message,
)
from ..persistence.source_validation_postgres import PostgresSourceValidationRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DispatcherConfig:
    probe_deadline_s: float = 30.0
    pool_size: int = 4
    queue_limit: int = 16
    poll_interval_s: float = 1.0
    max_requeues: int = 3


def _probe_worker(resolver: SourceCredentialResolver, source_ref: str, deadline_s: float) -> dict[str, Any]:
    """Resolve and probe inside the child; no credential or exception is returned."""
    import av

    credential = resolver.resolve(source_ref)
    if credential is None:
        return {"ok": False, "error_code": ERROR_SOURCE_UNRESOLVABLE}
    url = credential.url
    if credential.username is not None or credential.password is not None:
        parsed = urlsplit(url)
        if parsed.scheme not in {"rtsp", "rtsps"} or not parsed.hostname or parsed.username:
            return {"ok": False, "error_code": ERROR_UNREACHABLE}
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        if parsed.port:
            host += f":{parsed.port}"
        auth = f"{quote(credential.username or '', safe='')}:{quote(credential.password or '', safe='')}@"
        url = urlunsplit((parsed.scheme, auth + host, parsed.path, parsed.query, parsed.fragment))
    opened = False
    try:
        av.logging.set_level(av.logging.PANIC)
        # The controller owns the deadline and reports timeout after reaping the child.
        with av.open(url, timeout=deadline_s + 5) as container:
            opened = True
            if not container.streams.video:
                return {"ok": False, "error_code": ERROR_NO_FRAMES}
            stream = container.streams.video[0]
            frame = next(container.decode(stream), None)
            if frame is None:
                return {"ok": False, "error_code": ERROR_NO_FRAMES}
            return {
                "ok": True,
                "width": frame.width,
                "height": frame.height,
                "fps": float(stream.average_rate) if stream.average_rate else 0.0,
                "codec": stream.codec_context.name,
            }
    except av.error.HTTPUnauthorizedError:
        return {"ok": False, "error_code": ERROR_AUTH_FAILED}
    except av.error.DecoderNotFoundError:
        return {"ok": False, "error_code": ERROR_UNSUPPORTED_CODEC}
    except av.error.FFmpegError:
        return {"ok": False, "error_code": ERROR_NO_FRAMES if opened else ERROR_UNREACHABLE}


def _child_entry(send: Any, worker: Any, resolver: Any, source_ref: str, deadline_s: float) -> None:
    # Native FFmpeg diagnostics may contain credential-bearing URLs.
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, 2)
    finally:
        os.close(devnull)
    try:
        send.send(worker(resolver, source_ref, deadline_s))
    except BaseException:  # noqa: BLE001
        try:
            send.send({"ok": False, "error_code": ERROR_INTERNAL})
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        send.close()


class SourceValidationDispatcher:
    def __init__(self, repo: PostgresSourceValidationRepository, resolver: SourceCredentialResolver | None,
                 config: DispatcherConfig | None = None, worker: Any = _probe_worker) -> None:
        if resolver is not None:
            try:
                multiprocessing.reduction.ForkingPickler.dumps(resolver)
            except Exception:  # noqa: BLE001
                raise ValueError("source credential resolver must support process spawning") from None
        self._repo = repo
        self._resolver = resolver
        self._config = config or DispatcherConfig()
        if self._config.pool_size < 1 or self._config.probe_deadline_s <= 0 or self._config.poll_interval_s <= 0:
            raise ValueError("invalid dispatcher limits")
        self._worker = worker
        self._task: asyncio.Task[None] | None = None
        self._active: set[asyncio.Task[None]] = set()
        self._context = multiprocessing.get_context("spawn")
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("dispatcher already started")
        self._stopping.clear()
        self._task = asyncio.create_task(self._run_loop(), name="source-validation-dispatcher")

    async def stop(self) -> None:
        self._stopping.set()
        for task in tuple(self._active):
            task.cancel()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await asyncio.gather(*tuple(self._active), return_exceptions=True)

    async def _run_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self._poll_cycle()
            except Exception:  # noqa: BLE001
                logger.error("Source validation poll failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), self._config.poll_interval_s)
            except TimeoutError:
                pass

    async def _poll_cycle(self) -> None:
        await self._repo_call(self._repo.requeue_stale_running, self._config.max_requeues)
        await self._repo_call(self._repo.purge_expired)
        while self._resolver is not None and not self._stopping.is_set() and len(self._active) < self._config.pool_size:
            lease = max(self._config.probe_deadline_s * 2, self._config.probe_deadline_s + 10)
            job = await self._repo_call(self._repo.claim_oldest_queued, lease)
            if job is None:
                break
            if self._stopping.is_set():
                await self._repo_call(self._repo.release_unstarted_claim, job.job_id, job.claim_token)
                break
            task = asyncio.create_task(self._execute_job(job))
            self._active.add(task)
            task.add_done_callback(self._active.discard)

    @staticmethod
    async def _repo_call(function: Any, *args: Any) -> Any:
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _execute_job(self, job: SourceValidationJob) -> None:
        token = job.claim_token
        if not token:
            logger.error("Claimed source validation job without fencing token")
            return
        process = None
        receive = None
        try:
            source_ref = await self._repo_call(self._repo.get_claim_source_ref, job.job_id, token)
            if not source_ref:
                await self._repo_call(self._repo.mark_failed, job.job_id, token,
                                        ERROR_SOURCE_UNRESOLVABLE, safe_error_message(ERROR_SOURCE_UNRESOLVABLE))
                return
            receive, send = self._context.Pipe(duplex=False)
            process = self._context.Process(target=_child_entry,
                                            args=(send, self._worker, self._resolver, source_ref,
                                                  self._config.probe_deadline_s))
            try:
                process.start()
            finally:
                send.close()
            deadline = asyncio.get_running_loop().time() + self._config.probe_deadline_s
            while True:
                state = await self._repo_call(self._repo.get_claim_state, job.job_id, token)
                if state != "running":
                    await self._reap(process)
                    if state == "cancellation_requested":
                        await self._repo_call(self._repo.mark_cancelled, job.job_id, token)
                    return
                if receive.poll():
                    try:
                        result = receive.recv()
                    except (EOFError, OSError):
                        result = {"ok": False, "error_code": ERROR_INTERNAL}
                    await self._reap(process)
                    if result.get("ok"):
                        payload = {k: result.get(k) for k in ("width", "height", "fps", "codec")}
                        payload["reachable"] = True
                        await self._repo_call(self._repo.mark_succeeded, job.job_id, token, payload)
                    else:
                        code = result.get("error_code", ERROR_INTERNAL)
                        await self._repo_call(self._repo.mark_failed, job.job_id, token, code,
                                                safe_error_message(code))
                    return
                if not process.is_alive():
                    await self._repo_call(self._repo.mark_failed, job.job_id, token, ERROR_INTERNAL,
                                            safe_error_message(ERROR_INTERNAL))
                    return
                if asyncio.get_running_loop().time() >= deadline:
                    await self._reap(process)
                    await self._repo_call(self._repo.mark_failed, job.job_id, token, ERROR_TIMEOUT,
                                            safe_error_message(ERROR_TIMEOUT))
                    return
                await asyncio.sleep(min(self._config.poll_interval_s, 0.1))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.error("Source validation worker failed")
            await self._repo_call(self._repo.mark_failed, job.job_id, token, ERROR_INTERNAL,
                                    safe_error_message(ERROR_INTERNAL))
        finally:
            if process is not None and process.pid is not None:
                await self._reap(process)
                process.close()
            if receive is not None:
                receive.close()
            await self._repo_call(self._repo.mark_cancelled, job.job_id, token)

    @staticmethod
    async def _reap(process: Any) -> None:
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 1.0)
        if process.is_alive():
            process.kill()
        await asyncio.to_thread(process.join)
