"""Network lanes for the BRAIN client.

``requests`` blocks a thread per call and Python cannot cancel a thread. Run
through ``asyncio.to_thread`` that meant one unanswered connection kept a slot of
the shared default executor until its socket timeout, even after the caller had
gone, and 24 of them froze every tool (disk and SQLite work included).

* Each lane has its own threads and concurrency limit, so slow work (platform
  correlation, bulk boards) cannot starve ordinary queries or the login check.
* A call that is cancelled or passes its deadline has its socket shut down, which
  wakes the blocked thread at once and gives the slot back.
"""
import asyncio
import itertools
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

CONNECT_TIMEOUT = 10.0
MAX_IDLE_SECONDS = 30.0      # an older pooled connection is reopened, not trusted

_local = threading.local()


class RequestAborted(requests.ConnectionError):
    """The call was abandoned and its socket closed."""


class Ticket:
    """Handle on the socket one in-flight call is blocked on."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self.aborted = False
        self.finished = False

    def attach(self, sock) -> None:
        with self._lock:
            self._sock = sock
            aborted = self.aborted
        if aborted:
            self._shutdown(sock)
            raise RequestAborted("request aborted")

    def finish(self) -> None:
        # After this the socket may already serve another call: never touch it.
        with self._lock:
            self.finished = True
            self._sock = None

    def abort(self) -> None:
        with self._lock:
            if self.finished:
                return
            self.aborted = True
            self._shutdown(self._sock)

    @staticmethod
    def _shutdown(sock) -> None:
        if sock is None:
            return
        try:
            # The plain socket method: SSLSocket.shutdown() would drop the TLS
            # state under the thread that is still reading from it.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass


def _attach(sock) -> None:
    ticket = getattr(_local, 'ticket', None)
    if ticket is not None and sock is not None:
        ticket.attach(sock)


class _TrackedHTTP(HTTPConnection):
    def connect(self):
        super().connect()
        _attach(self.sock)


class _TrackedHTTPS(HTTPSConnection):
    def connect(self):
        super().connect()
        _attach(self.sock)


class _PoolMixin:
    def _get_conn(self, timeout=None):
        conn = super()._get_conn(timeout=timeout)
        since = getattr(conn, '_idle_since', None)
        if since is not None and time.monotonic() - since > MAX_IDLE_SECONDS:
            conn.close()             # urllib3 reconnects a closed connection
        return conn

    def _put_conn(self, conn):
        if conn is not None:
            conn._idle_since = time.monotonic()
        super()._put_conn(conn)

    def _make_request(self, conn, *args, **kwargs):
        _attach(getattr(conn, 'sock', None))      # reused connection
        return super()._make_request(conn, *args, **kwargs)


class _HTTPPool(_PoolMixin, HTTPConnectionPool):
    ConnectionCls = _TrackedHTTP


class _HTTPSPool(_PoolMixin, HTTPSConnectionPool):
    ConnectionCls = _TrackedHTTPS


class TrackedAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _HTTPPool, 'https': _HTTPSPool}


def mount(session: requests.Session, pool: int) -> requests.Session:
    adapter = TrackedAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    return session


class Lane:
    def __init__(self, name: str, concurrency: int):
        self.name = name
        self.concurrency = concurrency
        self.semaphore = asyncio.Semaphore(concurrency)
        # Spare threads cover the moments between an abort and the thread's exit
        # (a TCP/TLS connect in progress ends at CONNECT_TIMEOUT, not at once).
        self.executor = ThreadPoolExecutor(
            max_workers=concurrency * 2 + 4, thread_name_prefix=f'brain-{name}')


class Transport:
    def __init__(self, session: requests.Session, lanes: Dict[str, int]):
        self.session = session
        self.lanes = {name: Lane(name, n) for name, n in lanes.items()}
        self._ids = itertools.count(1)
        self._inflight: Dict[int, Dict[str, Any]] = {}
        self._threads: Dict[int, str] = {}
        self.counters = {'ok': 0, 'timeouts': 0, 'connection_errors': 0,
                         'cancelled': 0, 'retries': 0}

    async def send(self, lane_name: str, method: str, url: str, *, read_timeout: float,
                   session: Optional[requests.Session] = None, **kwargs) -> requests.Response:
        """One attempt. Raises requests.Timeout / requests.ConnectionError."""
        lane = self.lanes[lane_name]
        session = session or self.session
        async with lane.semaphore:
            call_id = next(self._ids)
            ticket = Ticket()

            def run():
                _local.ticket = ticket
                self._threads[call_id] = lane_name
                try:
                    if ticket.aborted:
                        raise RequestAborted("request aborted")
                    return session.request(
                        method, url, timeout=(CONNECT_TIMEOUT, read_timeout), **kwargs)
                finally:
                    ticket.finish()
                    _local.ticket = None
                    self._threads.pop(call_id, None)

            self._inflight[call_id] = {
                'lane': lane_name, 'method': method, 'path': urlparse(url).path,
                'since': time.monotonic(), 'read_timeout': read_timeout}
            # read_timeout is per recv(); the overall deadline also ends a
            # response that trickles forever.
            deadline = CONNECT_TIMEOUT * 2 + read_timeout * 3
            future = asyncio.get_running_loop().run_in_executor(lane.executor, run)
            try:
                done, _ = await asyncio.wait({future}, timeout=deadline)
                if not done:
                    ticket.abort()
                    future.add_done_callback(_swallow)
                    self.counters['timeouts'] += 1
                    raise requests.Timeout(f"no complete response within {deadline:.0f}s")
                try:
                    response = future.result()
                except requests.Timeout:
                    self.counters['timeouts'] += 1
                    raise
                except requests.ConnectionError:
                    self.counters['connection_errors'] += 1
                    raise
                self.counters['ok'] += 1
                return response
            except asyncio.CancelledError:
                ticket.abort()
                future.add_done_callback(_swallow)
                self.counters['cancelled'] += 1
                raise
            finally:
                self._inflight.pop(call_id, None)

    def snapshot(self) -> Dict[str, Any]:
        now = time.monotonic()
        calls: List[Dict[str, Any]] = [
            {'lane': c['lane'], 'method': c['method'], 'path': c['path'],
             'age_seconds': round(now - c['since'], 1), 'read_timeout': c['read_timeout']}
            for c in list(self._inflight.values())]
        calls.sort(key=lambda c: -c['age_seconds'])
        busy = list(self._threads.values())
        return {
            'lanes': {n: {'in_flight': sum(c['lane'] == n for c in calls),
                          'limit': lane.concurrency, 'threads_busy': busy.count(n)}
                      for n, lane in self.lanes.items()},
            'oldest_calls': calls[:10],
            'counters': dict(self.counters),
        }


def _swallow(future) -> None:
    if not future.cancelled():
        future.exception()
