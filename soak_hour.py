"""One real hour: a correlation that takes 60 minutes, one that sits silent for 30, and a bad network."""
import asyncio, random, sys, time
import test_stall_recovery as T, main
from fake_platform import Fake

async def go(total):
    f = Fake(); f.drop_rate = 0.05; f.corr.update(HOUR=total, MUTE=total / 2); f.corr_silent['MUTE'] = 1
    c = T.client(f, wait=200); del c.__dict__['_lane_policy']           # production timeouts
    c._brain_correlation_min_interval_seconds = 180
    f.hang.add(('GET', '/dead')); t0 = time.time(); lat = []; bad = []; got = {}
    async def ask(a):
        while a not in got:
            try:
                r = await asyncio.wait_for(c.get_production_correlation(a), 290)
                if r.get('max') is not None: got[a] = round(time.time() - t0); print('ANSWER', a, got[a], 's', flush=True)
                elif r['status'] != 'pending': bad.append((a, r['status']))
            except Exception as e: bad.append((a, repr(e)[:150]))
            await asyncio.sleep(20)
    async def clients():
        while len(got) < 3:
            t = time.time()
            try: await asyncio.wait_for(c._request('GET', f.url + '/operators'), 20); lat.append(time.time() - t)
            except Exception as e: bad.append(('query', repr(e)[:150]))
            d = asyncio.create_task(c._request('GET', f.url + '/dead')); await asyncio.sleep(random.uniform(1, 4)); d.cancel()
    async def report():
        while len(got) < 3:
            await asyncio.sleep(600); n = c.transport.snapshot(); print(round(time.time() - t0), 'lanes', n['lanes'], n['counters'], c.corr_jobs.snapshot()['running'], 'bad', bad[-3:], flush=True)
    r = asyncio.create_task(report())
    await asyncio.wait_for(asyncio.gather(*(ask(a) for a in ('HOUR', 'MUTE', 'QUICK')), *(clients() for _ in range(4))), total + 1500)
    r.cancel(); lat.sort()
    print('DONE answers', got, 'queries', len(lat), 'p50 %.2fs p99 %.2fs max %.2fs' % (lat[len(lat) // 2], lat[int(len(lat) * .99)], lat[-1]), 'failures', bad, c.transport.snapshot()['lanes'], flush=True)
asyncio.run(go(int(sys.argv[1])))
