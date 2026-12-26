"""Stand-in for the BRAIN API with switchable faults. Test use only."""
import json, random, socket, threading, time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


class Fake:
    def __init__(self, port=0, tls=None):
        self.hits = Counter(); self.hang = set(); self.drop = Counter(); self.drop_rate = 0.0
        self.hang_once = Counter(); self.valid = 'tok1'; self.logins = 0; self.corr = {}; self.corr_silent = {}
        self.pages = 30; self.page_delay = 0.0; self.submitted = set(); self.live = set(); self.ends = {}; self.submit_polls = 0
        self.pool = []; self.meta = {}; self.hide = 0; self.points = {}; self.lost_after = Counter(); self.lock = threading.Lock(); self.corr_active = 0; self.corr_first = {}
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *a): pass
            def reply(self, code, body=None, headers=None):
                raw = b'' if body is None else json.dumps(body).encode()
                self.send_response(code)
                for k, v in (headers or {}).items(): self.send_header(k, v)
                self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
            def cut(self):
                self.close_connection = True
                try: self.connection.shutdown(socket.SHUT_RDWR)
                except OSError: pass
            def silent(self):          # hold the connection until the client leaves
                self.close_connection = True
                try:
                    self.connection.settimeout(7200); self.connection.recv(1)
                except Exception: pass
            def handle_any(self):
                n = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(n) if n else b''
                if self.command == 'PATCH': fake.body = json.loads(raw)
                u = urlparse(self.path); path = u.path; q = parse_qs(u.query); m = self.command
                with fake.lock:
                    fake.hits[(m, path)] += 1
                    dropped = fake.drop[(m, path)] > 0
                    if dropped: fake.drop[(m, path)] -= 1
                    once = fake.hang_once[(m, path)] > 0
                    if once: fake.hang_once[(m, path)] -= 1
                if (m, path) in fake.hang or once: return self.silent()
                if dropped or random.random() < fake.drop_rate: return self.cut()
                if path == '/authentication' and m == 'POST':
                    time.sleep(0.05)
                    with fake.lock: fake.logins += 1
                    return self.reply(201, {}, {'Set-Cookie': f't={fake.valid}; Path=/'})
                ok = f't={fake.valid}' in (self.headers.get('Cookie') or '')
                if path == '/authentication': return self.reply(200 if ok else 204, {} if ok else None)
                if not ok: return self.reply(401, {'detail': 'Incorrect authentication credentials.'})
                parts = path.strip('/').split('/')
                if '/correlations/' in path:
                    aid = parts[1]
                    if aid == 'GONE': return self.reply(404, {'detail': 'Not found.'})
                    with fake.lock: first = fake.corr_first.setdefault(aid, time.time())
                    ready = first + fake.corr.get(aid, 0)
                    if aid in fake.corr_silent:
                        if time.time() < ready: return self.silent()
                    elif time.time() < ready: return self.reply(200, None, {'Retry-After': '1'})
                    return self.reply(200, {'schema': {'properties': [{'name': 'min'}, {'name': 'max'}, {'name': 'alphas'}]},
                                            'records': [[0.3, 0.4, 5], [0.4, 0.5, 1], [0.5, 0.6, 0]]})
                if path.endswith('/submit'):
                    aid = parts[1]
                    end = fake.ends.get(aid)                     # how the check ends for this alpha
                    if end:
                        if m == 'POST':
                            if aid in fake.live: return self.reply(403, {'detail': 'Forbidden'})
                            if end == 'refused': return self.reply(403, {'is': {'checks': [{'name': 'LOW_SHARPE', 'result': 'FAIL', 'limit': 1.58, 'value': 1}]}})
                            if end == 'busy_once': fake.ends[aid] = 'gone'; return self.reply(503, {'detail': 'busy'})
                            fake.submitted.add(aid); return self.reply(201, None, {'Retry-After': '0.05'})
                        fake.corr_first.setdefault('end' + aid, time.time())
                        if end != 'lost': threading.Timer({'late': 0.6, 'very_late': 2.5}.get(end, 0), fake.live.add, [aid]).start()
                        return self.reply(404, {'detail': 'Not found.'})   # done: /submit is gone
                    if m == 'POST': fake.submitted.add(aid); return self.reply(200, None, {'Retry-After': '0.05'})
                    fake.submit_polls += 1
                    if aid not in fake.submitted: return self.reply(404, {'detail': 'Not found.'})
                    if fake.submit_polls < 5: return self.reply(200, None, {'Retry-After': '0.05'})
                    return self.reply(200, {'is': {'checks': [{'name': 'X', 'result': 'PASS'}]}})
                if path == '/consultant/boards/genius':
                    time.sleep(fake.page_delay); off = int(q['offset'][0])
                    with fake.lock: fake.hits[('page', off)] += 1
                    return self.reply(200, {'count': fake.pages * 100, 'results': [{'user': f'U{off + i}'} for i in range(100)]})
                if path == '/users/self/alphas':
                    rows = [{'id': a, 'type': fake.meta.get(a, {}).get('type', 'REGULAR'), 'osmosisPoints': fake.points.get(a), 'classifications': [{'id': k} for k in fake.meta.get(a, {}).get('cls', [])],
                             'settings': {'instrumentType': 'EQUITY', 'region': 'GLB', 'universe': fake.meta.get(a, {}).get('universe', 'MINVOL1M'), 'delay': 1}} for a in fake.pool]
                    # Like the platform: settings.* filters are applied by the server.
                    rows = [x for x in rows if all(str(x['settings'][k]) == q['settings.' + k][0] for k in ('region', 'universe', 'delay') if 'settings.' + k in q)]
                    off = int((q.get('offset') or ['0'])[0]); lim = int(q['limit'][0])
                    return self.reply(200, {'count': len(rows), 'results': rows[:len(rows) - fake.hide][off:off + lim]})
                if path == '/data-fields':
                    time.sleep(fake.page_delay); off = int(q['offset'][0])
                    with fake.lock: fake.hits[('field_page', off)] += 1
                    return self.reply(200, {'count': fake.pages * 50, 'results': [{'id': f'f{off + i}', 'description': 'confidence bucket' if off + i == 7 else 'x', 'type': 'MATRIX', 'dataset': {'id': 'd'}} for i in range(50)]})
                if path == '/users/self': return self.reply(200, {'id': 'U1'})
                if path.endswith('/recordsets/pnl'):
                    r = random.Random(parts[1]); v = 0; recs = []
                    for d in range(60):
                        v += r.gauss(1, 5); recs.append([f'2026-{9 + d // 28:02d}-{d % 28 + 1:02d}', v])
                    return self.reply(200, {'schema': {'properties': [{'name': 'date'}, {'name': 'pnl'}]}, 'records': recs})
                if parts[0] == 'alphas' and len(parts) == 2:
                    if m == 'PATCH':
                        time.sleep(fake.page_delay)
                        fake.points[parts[1]] = fake.body.get('osmosisPoints')
                        if fake.lost_after[parts[1]]: fake.lost_after[parts[1]] -= 1; return self.cut()   # done, reply lost
                    return self.reply(200, {'id': parts[1], 'stage': 'OS' if parts[1] in fake.live else 'IS', 'dateSubmitted': '2026-12-26' if parts[1] in fake.live else None, 'status': 'ACTIVE', 'osmosisPoints': fake.points.get(parts[1]), 'settings': {
                        'instrumentType': 'EQUITY', 'region': 'GLB', 'universe': 'MINVOL1M', 'delay': 1}})
                return self.reply(200, {'ok': True, 'path': path})
            do_GET = do_POST = do_PATCH = handle_any

        class S(ThreadingHTTPServer):
            daemon_threads = True; request_queue_size = 512
            def handle_error(self, *a): pass
        self.server = S(('127.0.0.1', port), H)
        if tls:
            import ssl
            c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain(*tls)
            self.server.socket = c.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        self.url = f"http{'s' if tls else ''}://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
