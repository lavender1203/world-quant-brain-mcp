"""Fault tests against fake_platform. Never talks to the real API.

Run in a throwaway container with its own Redis and no outside network.
"""
import asyncio, os, subprocess, sys, tempfile, time, unittest, uuid
from pathlib import Path
from unittest.mock import AsyncMock

os.environ.setdefault('BRAIN_CACHE_DIR', tempfile.mkdtemp())
import requests
import main
from fake_platform import Fake

OLD = not hasattr(main, 'net_transport')


def client(fake, reads=(1.0, 3.0), wait=1.0):
    c = main.BrainApiClient()
    c.log = lambda *a, **k: None
    c.base_url = fake.url
    c.auth_credentials = {'email': f'{uuid.uuid4().hex}@example.com', 'password': 'x'}
    c._shared_jwt_get = lambda: None; c._shared_jwt_put = lambda t: None
    root = Path(tempfile.mkdtemp()); c.store = main.PersistentStore(root, c.log); c.root = root
    c.session.cookies.set('t', 'tok1', domain='127.0.0.1', path='/'); c._auth_validated_until = time.time() + 300
    c._tool_wait_seconds = wait
    c._brain_correlation_min_interval_seconds = 0
    c._brain_correlation_lock_file = lambda: root / 'slot.json'
    c._os_pnl_pool_path = lambda *a: root / ('pool_' + '_'.join(map(str, a)) + '.pkl')
    list_key = f'os_alpha_ids:test:{uuid.uuid4().hex}'; c._os_list_cache_key = lambda *a: list_key   # Redis is shared between tests
    os.environ['BRAIN_CORRELATION_POLL_MIN_SECONDS'] = '0.5'
    if not OLD:
        policy = c._lane_policy
        c._lane_policy = lambda m, u: (policy(m, u)[0], list(reads) if m == 'GET' else [reads[-1]])
    return c


async def quick(c, limit=3.0):
    t = time.time()
    r = await asyncio.wait_for(c._request('GET', c.base_url + '/operators'), limit)
    assert r.status_code == 200
    return time.time() - t


class Stall(unittest.IsolatedAsyncioTestCase):
    async def test_01_cancelled_calls_free_everything(self):
        f = Fake(); f.hang.add(('GET', '/dead')); c = client(f, reads=(3600, 3600))
        if OLD: c._default_timeout_seconds = 3600
        for _ in range(5):          # 40 calls, as clients that time out and try again
            ts = [asyncio.create_task(c._request('GET', f.url + '/dead')) for _ in range(8)]
            await asyncio.sleep(0.4)
            for t in ts: t.cancel()
            await asyncio.gather(*ts, return_exceptions=True)
        self.assertLess(await quick(c), 1.0)
        await c.store.put('x', 'k', {'a': 1}); self.assertEqual(await asyncio.wait_for(c.store.get('x', 'k'), 1), {'a': 1})
        await asyncio.sleep(0.3)
        self.assertEqual(c.transport.snapshot()['lanes']['general']['threads_busy'], 0)

    async def test_02_dead_connection_then_fresh_one(self):
        f = Fake(); f.hang_once[('GET', '/operators')] = 1; c = client(f)
        self.assertLess(await quick(c, 5), 2.5)
        f.hang.add(('GET', '/dead'))
        t = time.time()
        with self.assertRaises(TimeoutError): await c._request('GET', f.url + '/dead')
        self.assertLess(time.time() - t, 6)

    async def test_03_full_general_lane_leaves_the_others(self):
        f = Fake(); f.hang.add(('GET', '/dead')); c = client(f, reads=(3600,))
        ts = [asyncio.create_task(c._request('GET', f.url + '/dead')) for _ in range(60)]
        await asyncio.sleep(0.5)
        self.assertEqual(c.transport.snapshot()['lanes']['general']['in_flight'], 8)
        r = await asyncio.wait_for(c._request('GET', f.url + '/authentication'), 2); self.assertEqual(r.status_code, 200)
        self.assertEqual((await asyncio.wait_for(c.get_production_correlation('A'), 2))['max'], 0.5)
        await asyncio.wait_for(c.store.get('x', 'y'), 1)
        for t in ts: t.cancel()
        await asyncio.gather(*ts, return_exceptions=True)
        self.assertLess(await quick(c), 1.0)

    async def test_04_slow_correlation_outlives_the_caller(self):
        f = Fake(); f.corr.update(SLOW=5); c = client(f)
        self.assertEqual((await c.get_production_correlation('SLOW'))['status'], 'pending')
        t = asyncio.create_task(c.get_production_correlation('SLOW', force_refresh=True)); await asyncio.sleep(0.2); t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        self.assertLess(await quick(c), 0.5)
        self.assertEqual((await c.get_production_correlation('B'))['phase'], 'queued')
        await asyncio.sleep(4.5)
        r = await c.get_production_correlation('SLOW', force_refresh=True); self.assertEqual(r['max'], 0.5)
        self.assertEqual((await c.get_production_correlation('B'))['max'], 0.5)
        n = f.hits[('GET', '/alphas/SLOW/correlations/prod')]; self.assertLess(n, 14)

    async def test_05_silent_correlation_and_turn_taking(self):
        f = Fake(); f.corr.update(MUTE=6); f.corr_silent['MUTE'] = 1; c = client(f, wait=0.3)
        orig = c._request
        async def fast(m, u, **k):
            if '/correlations/' in u: k['timeout'] = min(k['timeout'], 2)
            return await orig(m, u, **k)
        c._request = fast; c.corr_jobs.yield_after = 1.0; c.corr_jobs.tick = 0.2
        await c.get_production_correlation('MUTE'); c._tool_wait_seconds = 4
        t = time.time(); self.assertEqual((await c.get_production_correlation('FAST'))['max'], 0.5); self.assertLess(time.time() - t, 4)
        c._tool_wait_seconds = 15; self.assertEqual((await c.get_production_correlation('MUTE'))['max'], 0.5)
        with self.assertRaises(RuntimeError): await c.get_production_correlation('GONE')
        c.corr_jobs.budget = 1; f.corr['NEVER'] = 999
        with self.assertRaises(TimeoutError): await c.get_production_correlation('NEVER')

    async def test_06_submission_outdates_a_running_check(self):
        f = Fake(); f.corr.update(S=1); c = client(f, wait=0.2)
        await c.get_production_correlation('S'); await asyncio.sleep(2)
        c._invalidate_os_list_cache('test'); c._tool_wait_seconds = 3; n = f.hits[('GET', '/alphas/S/correlations/prod')]
        await c.get_production_correlation('S', force_refresh=True)
        self.assertGreater(f.hits[('GET', '/alphas/S/correlations/prod')], n)

    async def test_07_expired_login(self):
        f = Fake(); c = client(f); f.valid = 'tok2'
        rs = await asyncio.gather(*(c._request('GET', f.url + f'/q{i}') for i in range(20)))
        self.assertEqual({r.status_code for r in rs}, {200}); self.assertEqual(f.logins, 1)

    async def test_08_login_check_without_answer(self):
        f = Fake(); c = client(f, reads=(0.5, 1)); f.hang.add(('GET', '/authentication')); c._auth_validated_until = 0
        t = time.time(); await asyncio.gather(*(c.ensure_authenticated() for _ in range(30)))
        self.assertLess(time.time() - t, 3); self.assertEqual(f.logins, 0); self.assertLess(await quick(c), 1)
        f.hang.clear(); f.valid = 'tok3'; f.drop[('POST', '/authentication')] = 99
        t = time.time(); rs = await asyncio.gather(*(c._request('GET', f.url + f'/z{i}') for i in range(20)))
        self.assertLess(time.time() - t, 5); self.assertEqual({r.status_code for r in rs}, {401})
        self.assertLessEqual(f.hits[('POST', '/authentication')], 3)
        f.drop.clear(); c._auth_failure = (0.0, None); self.assertLess(await quick(c), 1)

    async def test_09_flaky_network(self):
        f = Fake(); f.drop_rate = 0.15; c = client(f)
        rs = await asyncio.gather(*(c._request_json_with_retries('GET', f.url + f'/n{i}', op_name='t') for i in range(300)))
        self.assertEqual(len(rs), 300)

    async def test_10_writes_are_not_repeated(self):
        f = Fake(); c = client(f); f.drop[('POST', '/simulations')] = 1
        with self.assertRaises(ConnectionError): await c._request('POST', f.url + '/simulations', json={})
        self.assertEqual(f.hits[('POST', '/simulations')], 1)
        f.drop[('POST', '/alphas/P/submit')] = 1
        with self.assertRaises(RuntimeError): await c.submit_alpha('P')
        self.assertEqual(f.hits[('POST', '/alphas/P/submit')], 1)
        f.drop[('GET', '/alphas/Q/submit')] = 5
        self.assertEqual((await c.submit_alpha('Q'))['status'], 'SUCCESS'); self.assertEqual(f.hits[('POST', '/alphas/Q/submit')], 1)

    async def test_11_board_resumes(self):
        f = Fake(); f.page_delay = 0.15; c = client(f, wait=0.6)
        import genius_rank; self.addCleanup(setattr, genius_rank, 'analyse', genius_rank.analyse)
        genius_rank.analyse = lambda board, *a, **k: {'users': len(board)}
        r = await c.get_genius_ranking(force_refresh=True); self.assertEqual(r['status'], 'pending')
        for t in c._bg_tasks.values(): t.cancel()        # a restart in mid-fetch
        await asyncio.sleep(0.3)
        d = client(f, wait=10); d.store = c.store
        self.assertEqual((await d.get_genius_ranking(force_refresh=True))['users'], 3000)
        pages = [n for k, n in f.hits.items() if k[0] == 'page']; self.assertEqual(len(pages), 30); self.assertLessEqual(sum(pages), 33)
        await d.get_genius_ranking(force_refresh=True); self.assertLessEqual(sum(n for k, n in f.hits.items() if k[0] == 'page'), 33)

    async def test_12_self_correlation_with_gaps(self):
        f = Fake(); f.pool = [f'P{i}' for i in range(12)]; c = client(f, wait=20)
        full = await c.check_self_correlation('T', threshold=2); self.assertTrue(full['passes_check'])
        self.assertEqual(full['correlation_data']['pool_size'], 12)
        d = client(f, reads=(0.3, 0.3), wait=20); f.hang.add(('GET', '/alphas/P3/recordsets/pnl'))
        r = await d.check_self_correlation('T', threshold=2)
        self.assertIsNone(r['passes_check']); self.assertIsNone(r['max_correlation']); self.assertEqual(r['status'], 'incomplete')
        r = await d.check_self_correlation('T', threshold=-2); self.assertIs(r['passes_check'], False)
        f.hang.clear(); r = await d.check_self_correlation('T', threshold=2)
        self.assertEqual(r['max_correlation'], full['max_correlation'])

    async def test_13_tls_abort(self):
        d = tempfile.mkdtemp()
        from cryptography import x509; from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization as S; from cryptography.hazmat.primitives.asymmetric import ec
        import datetime as dt
        k = ec.generate_private_key(ec.SECP256R1()); n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'x')]); now = dt.datetime.now(dt.timezone.utc)
        crt = x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key()).serial_number(1).not_valid_before(now - dt.timedelta(1)).not_valid_after(now + dt.timedelta(2)).sign(k, hashes.SHA256())
        Path(d, 'c').write_bytes(crt.public_bytes(S.Encoding.PEM)); Path(d, 'k').write_bytes(k.private_bytes(S.Encoding.PEM, S.PrivateFormat.PKCS8, S.NoEncryption()))
        import urllib3; urllib3.disable_warnings()
        f = Fake(tls=(d + '/c', d + '/k')); f.hang.add(('GET', '/dead')); c = client(f, reads=(3600,)); c.session.verify = False
        await quick(c)
        for _ in range(4):
            ts = [asyncio.create_task(c._request('GET', f.url + '/dead')) for _ in range(8)]; await asyncio.sleep(0.4)
            for t in ts: t.cancel()
            await asyncio.gather(*ts, return_exceptions=True)
        await quick(c); await asyncio.sleep(0.5); self.assertEqual(c.transport.snapshot()['lanes']['general']['threads_busy'], 0)

    async def test_14_server_with_clients_that_hang_up(self):
        f = Fake(); f.hang.add(('GET', '/dead'))
        code = ("import main,time,uuid\nb=main.brain_client\nb.base_url=%r\nb.auth_credentials={'email':uuid.uuid4().hex+'@example.com','password':'x'}\n"
                "b.session.cookies.set('t','tok1',domain='127.0.0.1',path='/')\nb._auth_validated_until=time.time()+999\n"
                "main.mcp.run(transport='streamable-http',host='127.0.0.1',port=18000,streamable_http_path='/mcp')\n" % f.url)
        env = {**os.environ, 'API_SETTINGS_TIMEOUT': '3600' if OLD else '180'}
        p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env); self.addCleanup(p.kill)
        H = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}; U = 'http://127.0.0.1:18000'
        for _ in range(60):
            try: requests.get(U + '/health', timeout=1); break
            except Exception: await asyncio.sleep(0.5)
        def rpc(s, method, params, id=None, timeout=10):
            return s.post(U + '/mcp', json={'jsonrpc': '2.0', 'method': method, 'params': params, **({'id': id} if id else {})}, timeout=timeout)
        def session():
            s = requests.Session(); s.headers.update(H)
            r = rpc(s, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}, 1)
            if r.headers.get('mcp-session-id'): s.headers['mcp-session-id'] = r.headers['mcp-session-id']
            rpc(s, 'notifications/initialized', {}); return s
        def leave(i):
            s = session()
            try: rpc(s, 'tools/call', {'name': 'lookINTO_SimError_message', 'arguments': {'locations': ['/dead']}}, 7, timeout=1)
            except requests.RequestException: pass
            rpc(s, 'notifications/cancelled', {'requestId': 7, 'reason': 'timeout'})
        for _ in range(5):          # waves, like clients that time out and ask again
            await asyncio.gather(*(asyncio.to_thread(leave, i) for i in range(8)))
        await asyncio.sleep(1); t = time.time()
        r = await asyncio.to_thread(lambda: rpc(session(), 'tools/call', {'name': 'lookINTO_SimError_message', 'arguments': {'locations': ['/fine']}}, 9))
        self.assertIn('/fine', r.text); self.assertLess(time.time() - t, 3)


    async def test_15_writes_with_unknown_outcome(self):
        from osmosis_spc_functions import OsmosisSpcClient
        f = Fake(); f.pool = ['A', 'B']; f.points = {'A': 9000}; c = client(f); o = OsmosisSpcClient(c); move = {'A': None, 'B': 9000}
        P = lambda a: f.hits[('PATCH', f'/alphas/{a}')]
        f.lost_after['A'] = 1                                   # done, reply lost: read back, go on, never resent
        r = await o.osmosis_set_points(move, dry_run=False); self.assertTrue(r['all_ok'], r); self.assertEqual((P('A'), P('B')), (1, 1))
        f.points = {'A': 9000}; f.drop[('PATCH', '/alphas/A')] = 1   # never arrived: stop before the increase
        r = await o.osmosis_set_points(move, dry_run=False); self.assertFalse(r['all_ok']); self.assertEqual(r['not_applied'], ['B'])
        self.assertEqual(f.points, {'A': 9000}); self.assertEqual((P('A'), P('B')), (2, 1)); self.assertEqual(c.recent_writes[-1]['state'], 'incomplete')
        f.page_delay = 0.5                                      # the caller leaves between the two halves
        t = asyncio.create_task(o.osmosis_set_points(move, dry_run=False))
        while P('A') < 3: await asyncio.sleep(0.02)
        t.cancel(); await asyncio.gather(t, return_exceptions=True); await asyncio.sleep(2)
        self.assertEqual(f.points, {'A': None, 'B': 9000}); self.assertEqual(c.recent_writes[-1]['state'], 'done')
        n = P('A') + P('B'); r = await o.osmosis_set_points(move, dry_run=False); self.assertTrue(r['all_ok']); self.assertEqual(P('A') + P('B'), n)

    async def test_16_production_patience(self):
        f = Fake(); f.hang_once[('GET', '/operators')] = 1; c = client(f); del c.__dict__['_lane_policy']
        self.assertEqual(c._lane_policy('GET', f.url + '/operators'), ('general', [25.0, 60.0, 180.0]))
        self.assertEqual(c._lane_policy('POST', f.url + '/simulations'), ('general', [180.0]))
        t = await quick(c, 40); self.assertTrue(24 < t < 30, t)

    async def test_17_self_correlation_scope(self):
        PP, REG = 'POWER_POOL:POWER_POOL_ELIGIBLE', 'REGULAR:REGULAR'
        f = Fake(); f.pool = [f'P{i}' for i in range(250)]                # three pages
        full = await client(f, wait=60).get_self_correlation('T', 'all'); order = [r['id'] for r in full['records']]
        self.assertEqual((full['pool_size'], full['region_members']), (250, 250))
        top, second, third = order[:3]
        # The closest alphas sit in another universe, and one of them is Power Pool only.
        f.meta = {top: {'universe': 'TOP3000', 'cls': [PP]}, second: {'universe': 'TOPDIV3000', 'cls': [PP, REG]}, third: {'type': 'SUPER', 'cls': [PP]}}
        c = client(f, wait=60); r = await c.check_self_correlation('T'); d = r['correlation_data']
        self.assertEqual([x['id'] for x in d['records'][:2]], [second, third]); self.assertEqual(d['records'][0]['universe'], 'TOPDIV3000')
        self.assertEqual((d['members_in_scope'], d['pool_size'], d['power_pool_only_excluded']), (249, 249, 1))
        self.assertAlmostEqual(d['max_incl_power_pool'], full['max']); self.assertEqual(d['members_by_universe'], {'MINVOL1M': 248, 'TOPDIV3000': 1})
        self.assertEqual({x['id'] for x in (await c.get_self_correlation('T', 'powerpool'))['records']}, {top, second})
        self.assertAlmostEqual((await c.get_self_correlation('T', 'all'))['max'], full['max'])
        slim = main._slim_check_correlation(r); self.assertIn('every universe', slim['scope']); self.assertEqual(slim['region_members'], 250)
        # A target that is itself submitted is not compared with itself.
        own = (await c.get_self_correlation(second))['records']; self.assertNotIn(second, [x['id'] for x in own])

    async def test_18_short_listing_is_not_a_pass(self):
        f = Fake(); f.pool = [f'P{i}' for i in range(130)]; f.hide = 3; c = client(f, wait=60)
        r = await c.check_self_correlation('T', threshold=2); self.assertEqual(r['status'], 'incomplete'); self.assertIsNone(r['passes_check'])
        f.hide = 0; r = await c.check_self_correlation('T', threshold=2); self.assertTrue(r['passes_check']); self.assertEqual(r['correlation_data']['pool_size'], 130)

    async def test_19_old_caches_seed_the_region_pool(self):
        import pandas as pd
        f = Fake(); f.pool = ['A', 'B', 'C']; c = client(f, wait=20); idx = pd.date_range('2026-09-01', periods=5)
        pd.DataFrame({'A': range(5), 'GONE': range(5)}, index=idx).to_pickle(c.root / 'os_pnl_pool_equity_glb_top3000_delay1.pkl')
        pd.DataFrame({'B': range(5)}, index=idx).to_pickle(c.root / 'os_pnl_pool_equity_glb_minvol1m_delay1.pkl')
        pool = await c.sync_os_pnl_pool('EQUITY', 'GLB'); self.assertEqual(sorted(pool.columns), ['A', 'B', 'C'])
        self.assertEqual([k[1] for k in f.hits if 'recordsets' in str(k)], ['/alphas/C/recordsets/pnl'])

    async def test_20_field_sweep_outlives_the_caller(self):
        f = Fake(); f.pages = 12; f.page_delay = 0.1; c = client(f, wait=0.4); u = uuid.uuid4().hex[:6]
        ask = lambda s=None: c.get_datafields_joined('EQUITY', 'GLB', 1, u, 'false', None, '', s, False)
        r = await ask('confidence bucket'); self.assertEqual(r['status'], 'pending'); self.assertIn('fields', r['message'])
        t = asyncio.create_task(ask()); await asyncio.sleep(0.05); t.cancel(); await asyncio.gather(t, return_exceptions=True)  # gives up
        for _ in range(60):
            r = await ask('confidence bucket')
            if r.get('status') != 'pending': break
        self.assertEqual([x['id'] for x in r['results']], ['f7'])
        self.assertEqual((await ask())['count'], 600)
        self.assertEqual({n for k, n in f.hits.items() if k[0] == 'field_page'}, {1}); self.assertEqual(c._datafield_pages, {})

    async def test_21_submission_outcome_is_read_back(self):
        f = Fake(); f.ends = dict(GONE='gone', LATE='late', VLATE='very_late', LOST='lost', REF='refused', BUSY='busy_once', DONE='gone'); f.live.add('DONE')
        c = client(f); c._submit_verify_waits = (0, 0.3, 0.5, 0.5); c._submit_retry_seconds = 0.2
        async def run(a):
            c.start_submission(a); await c._submission_tasks[a]; return c._submission_states[a]
        P = lambda a: f.hits[('POST', f'/alphas/{a}/submit')]
        for a in ('GONE', 'LATE'):                              # 201, then 404 once done: the case of 2026-12-26
            s = await run(a); self.assertEqual((s['status'], P(a)), ('SUCCESS', 1), s)
        s = await run('DONE'); self.assertEqual((s['status'], P('DONE')), ('SUCCESS', 1))          # 403: submitted earlier
        s = await run('BUSY'); self.assertEqual((s['status'], P('BUSY')), ('SUCCESS', 2))          # not accepted: sent again
        s = await run('REF'); self.assertEqual((s['status'], P('REF')), ('FAILED', 1)); self.assertEqual(s['result']['failed_checks'][0]['name'], 'LOW_SHARPE')
        self.assertEqual((await c.get_submission_status('REF'))['status'], 'FAILED')
        s = await run('LOST'); self.assertEqual((s['status'], P('LOST')), ('ERROR', 1)); self.assertIn('NOT sent again', s['result']['message'])
        self.assertEqual((await c.get_submission_status('LOST'))['status'], 'ERROR')
        s = await run('VLATE'); self.assertEqual((s['status'], P('VLATE')), ('ERROR', 1)); await asyncio.sleep(1.8)
        r = await c.get_submission_status('VLATE'); self.assertEqual((r['status'], r['done'], r['corrected_from']['status']), ('SUCCESS', True, 'ERROR'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
