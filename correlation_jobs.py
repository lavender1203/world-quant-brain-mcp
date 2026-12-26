"""Background platform-correlation jobs.

The platform can take an hour to answer one correlation, and allows one check per
account at a time. A check therefore runs as a job of the server, not of the tool
call that asked for it: the call waits a little, returns ``pending`` if there is no
answer yet, and any later call for the same alpha picks the result up. Nothing is
lost when a client times out, and further alphas queue instead of being refused.
"""
import asyncio
import time
from collections import deque
from typing import Any, Awaitable, Callable, Deque, Dict, Optional, Tuple

Key = Tuple[str, str]        # (endpoint, alpha_id)


class Job:
    def __init__(self, key: Key):
        self.key = key
        self.created = time.time()
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.polled = 0.0            # seconds spent holding the platform slot
        self.phase = 'queued'
        self.note = ''
        self.result: Optional[Dict[str, Any]] = None
        self.error: Optional[Exception] = None
        self.collected = False
        self.done = asyncio.Event()


class CorrelationJobs:
    def __init__(self, *, acquire: Callable[[str], Awaitable[Dict[str, Any]]],
                 release: Callable[[Dict[str, Any], str], Awaitable[None]],
                 poll: Callable[[str, str], Awaitable[Dict[str, Any]]],
                 log: Callable[..., None], budget: float, yield_after: float,
                 max_hold: float, keep: float = 6 * 3600, tick: float = 5.0):
        self._acquire, self._release, self._poll, self._log = acquire, release, poll, log
        self.budget, self.yield_after, self.max_hold = budget, yield_after, max_hold
        self.keep, self.tick = keep, tick
        self.jobs: Dict[Key, Job] = {}
        self.queue: Deque[Job] = deque()
        self.running: Optional[Job] = None
        self.stale_before = 0.0      # results of jobs begun earlier are outdated
        self._worker: Optional[asyncio.Task] = None

    def invalidate(self) -> None:
        """Something was submitted: earlier answers no longer describe the pool."""
        self.stale_before = time.time()

    def _usable(self, job: Job, force_refresh: bool) -> bool:
        if not job.done.is_set():
            return True
        if job.error is not None or job.result is None:
            return not job.collected
        if (job.started or 0) < self.stale_before or time.time() - job.finished > self.keep:
            return False
        # A finished answer nobody has seen yet is what a repeated call is after,
        # force_refresh or not. Once delivered, the ordinary cache takes over.
        return not job.collected

    async def get(self, endpoint: str, alpha_id: str, wait: float,
                  force_refresh: bool = False) -> Dict[str, Any]:
        key = (endpoint, alpha_id)
        for k, j in list(self.jobs.items()):
            if j.done.is_set() and time.time() - j.finished > self.keep:
                del self.jobs[k]
        job = self.jobs.get(key)
        if job is None or not self._usable(job, force_refresh):
            job = self.jobs[key] = Job(key)
            self.queue.append(job)
        if self.queue and (self._worker is None or self._worker.done()):
            self._worker = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(job.done.wait(), max(0.0, wait))
        except asyncio.TimeoutError:
            return self._pending(job)
        job.collected = True
        if job.error is not None:
            raise job.error
        out = dict(job.result)
        out['computed_seconds_ago'] = int(time.time() - job.finished)
        return out

    def _pending(self, job: Job) -> Dict[str, Any]:
        waited = int(time.time() - job.created)
        if job is self.running:
            state = f"The platform is still computing it ({waited}s so far)."
        else:
            ahead = self.queue.index(job) + (1 if self.running else 0) if job in self.queue else 0
            state = f"Queued with {ahead} check(s) ahead ({waited}s so far). {job.note}".strip()
        return {
            'status': 'pending', 'phase': job.phase, 'max': None, 'records': [],
            'waited_seconds': waited, 'retry_after': 60,
            'message': (f"{state} The check keeps running in the server; call again with the "
                        "same alpha to collect the result. Do other work meanwhile: other "
                        "tools are not blocked, and asking again does not start a second check."),
        }

    async def _run(self) -> None:
        while self.queue:
            job = self.queue.popleft()
            self.running = job
            try:
                await self._work(job)
            except Exception as e:                       # noqa: BLE001 - reported to the caller
                self._finish(job, error=e)
            finally:
                self.running = None

    def _finish(self, job: Job, result=None, error=None) -> None:
        job.result, job.error, job.finished = result, error, time.time()
        job.phase = 'done'
        job.done.set()

    async def _work(self, job: Job) -> None:
        endpoint, alpha_id = job.key
        op = f"{endpoint}_correlation_job({alpha_id})"
        job.phase = 'waiting_for_slot'
        while True:
            slot = await self._acquire(op)
            if slot.get('acquired'):
                break
            job.note = f"Account slot: {slot.get('reason')}."
            await asyncio.sleep(max(0.05, min(slot.get('retry_after') or self.tick, self.tick * 3)))
        job.note = ''
        job.phase = 'computing'
        began = time.time()
        if job.started is None or job.started < self.stale_before:
            job.started = began
        poll = asyncio.create_task(self._poll(alpha_id, endpoint))
        try:
            while True:
                done, _ = await asyncio.wait({poll}, timeout=self.tick)
                held = time.time() - began
                if done:
                    result = poll.result()
                    if isinstance(result, dict) and result.get('max') is not None:
                        self._finish(job, result=result)
                        return
                    break
                if (job.polled + held > self.budget or held > self.max_hold
                        or (self.queue and held > self.yield_after)):
                    break
        finally:
            if not poll.done():
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)
            job.polled += time.time() - began
            await self._release(slot, op)
        if job.polled > self.budget:
            self._finish(job, error=TimeoutError(
                f"The platform gave no {endpoint} correlation for {alpha_id} in "
                f"{int(job.polled)}s of polling. Ask again to start a new check."))
            return
        # Let the others have a turn; the platform keeps computing this one.
        self._log(f"[corr-job] {alpha_id} {endpoint} unanswered after {int(job.polled)}s, requeued", "INFO")
        job.phase = 'queued'
        self.queue.append(job)

    def snapshot(self) -> Dict[str, Any]:
        def row(j: Job):
            return {'endpoint': j.key[0], 'alpha_id': j.key[1], 'phase': j.phase,
                    'age_seconds': int(time.time() - j.created)}
        return {'running': row(self.running) if self.running else None,
                'queued': [row(j) for j in self.queue],
                'uncollected': [row(j) for j in self.jobs.values()
                                if j.done.is_set() and not j.collected]}
