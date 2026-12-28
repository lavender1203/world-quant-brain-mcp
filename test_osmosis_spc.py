"""Offline tests for osmosis_spc_functions (no platform calls)."""
import asyncio
import json

import pytest

import osmosis_spc_functions as M


def test_normalize_points():
    assert M.normalize_points(None) is None
    assert M.normalize_points(0) is None
    assert M.normalize_points(-5) is None
    assert M.normalize_points("8000") == 8000
    with pytest.raises(ValueError):
        M.normalize_points("abc")


def test_order_changes_decreases_first():
    ch = [{"alpha_id": "a", "old": 1000, "new": 5000}, {"alpha_id": "b", "old": 9000, "new": None},
          {"alpha_id": "c", "old": 8000, "new": 7000}]
    assert [c["alpha_id"] for c in M.order_changes(ch)] == ["b", "c", "a"]


def test_scale_to_total_exact():
    pts = {f"a{i}": v for i, v in enumerate([10000, 9000, 9000, 8000, 7000, 7000, 7000, 6000, 6000, 5000, 3])}
    out = M.scale_to_total(pts)
    assert sum(out.values()) == M.SCOPE_POINTS
    assert all(v >= 1 for v in out.values())
    assert out["a0"] > out["a9"] > 0


def test_scope_report_flags():
    rows = [{"region": "USA", "delay": 1, "osmosisPoints": 10000} for _ in range(10)]
    rows += [{"region": "EUR", "delay": 1, "osmosisPoints": 50000} for _ in range(2)]
    rep = M.scope_report(rows)
    assert rep["USA/D1"]["valid"] is True
    assert rep["EUR/D1"]["valid"] is False and len(rep["EUR/D1"]["problems"]) == 1


class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._b = body
        self.text = json.dumps(body)
        self.headers = {}

    def json(self):
        return self._b


class FakeClient:
    """Mimics the parts of BrainApiClient the module uses."""
    _tool_wait_seconds = 5
    _bg_tasks: dict = {}

    @property
    def recent_writes(self):
        return self.__dict__.setdefault("_writes", [])

    async def _join_background(self, key, factory, wait):
        return await factory()

    base_url = "https://x"

    def __init__(self, alphas, spc=None):
        self.alphas = alphas            # id -> dict(osmosisPoints, status, settings)
        self.spc = spc or []
        self.patches = []
        self._auth_validated_until = 0

    async def ensure_authenticated(self):
        return True

    def _retry_wait_seconds(self, r, a):
        return 0

    async def _request_json_with_retries(self, method, url, op_name, params=None, **kw):
        path = url[len(self.base_url):]
        if path.startswith("/alphas/"):
            a = self.alphas[path.split("/")[2]]
            return dict(a, id=path.split("/")[2])
        if path == "/users/self/alphas":
            reg = params["settings.region"]
            rows = [dict(a, id=i) for i, a in self.alphas.items() if a["settings"]["region"] == reg]
            rows.sort(key=lambda r: -(r.get("osmosisPoints") or 0))
            off = params["offset"]
            return {"count": len(rows), "results": rows[off:off + params["limit"]]}
        if path == "/competitions/spc/submissions":
            return {"count": len(self.spc), "results": self.spc[params["offset"]:params["offset"] + params["limit"]]}
        raise AssertionError(path)

    async def _request(self, method, url, json=None, **kw):
        path = url[len(self.base_url):]
        self.patches.append((path, json))
        if path.startswith("/alphas/"):
            self.alphas[path.split("/")[2]].update(json)
        else:
            sid = path.rsplit("/", 1)[1]
            for s in self.spc:
                if s["id"] == sid:
                    s["weight"] = json["weight"]
        return FakeResp(200, {})


def _scope(n=10, pts=10000, region="USA"):
    return {f"{region}{i}": {"osmosisPoints": pts, "status": "ACTIVE", "settings": {"region": region, "delay": 1}} for i in range(n)}


def run(c):
    return asyncio.run(c)


def test_set_points_dry_run_writes_nothing_and_projects():
    fc = FakeClient({**_scope(), "NEW": {"osmosisPoints": None, "status": "ACTIVE", "settings": {"region": "USA", "delay": 1}}})
    cl = M.OsmosisSpcClient(fc)
    res = run(cl.osmosis_set_points({"NEW": 5000, "USA0": 5000}))
    assert res["dry_run"] and not fc.patches
    assert [c["alpha_id"] for c in res["changes"]] == ["USA0", "NEW"]          # decrease first
    assert res["projected_scopes"]["USA/D1"]["points"] == 100000 and res["projected_scopes"]["USA/D1"]["alphas"] == 11


def test_set_points_execute_and_verify():
    fc = FakeClient(_scope())
    cl = M.OsmosisSpcClient(fc)
    res = run(cl.osmosis_set_points({"USA0": None, "USA1": 20000}, dry_run=False))
    assert res["all_ok"]
    assert fc.patches[0] == ("/alphas/USA0", {"osmosisPoints": None})        # null, never 0
    assert fc.alphas["USA1"]["osmosisPoints"] == 20000


def test_set_points_refuses_inactive():
    fc = FakeClient({"D": {"osmosisPoints": None, "status": "DECOMMISSIONED", "settings": {"region": "USA", "delay": 1}}})
    res = run(M.OsmosisSpcClient(fc).osmosis_set_points({"D": 100}))
    assert not res["changes"] and res["skipped_errors"]


def test_clear_scope_and_scale():
    fc = FakeClient({**_scope(), **_scope(region="EUR", pts=9000)})
    cl = M.OsmosisSpcClient(fc)
    plan = run(cl.osmosis_clear(region="EUR"))
    assert len(plan["changes"]) == 10 and not fc.patches
    sc = run(cl.osmosis_scale_scope("EUR", 1, dry_run=False))
    assert sc["all_ok"] and sum(a["osmosisPoints"] for a in fc.alphas.values() if a["settings"]["region"] == "EUR") == 100000


def test_spc_get_withdraw_clear():
    fc = FakeClient({}, spc=[{"id": "s1", "name": "a", "weight": "0.50"}, {"id": "s2", "name": "b", "weight": "0.00"},
                             {"id": "s3", "name": "c", "weight": 1.0}])
    cl = M.OsmosisSpcClient(fc)
    assert run(cl.spc_get("s3"))["name"] == "c"
    assert "error" in run(cl.spc_get("zz"))
    plan = run(cl.spc_clear())
    assert [c["id"] for c in plan["changes"]] == ["s1", "s3"] and not fc.patches
    res = run(cl.spc_withdraw(["s1"], dry_run=False))
    assert res["applied"][0]["ok"] and fc.spc[0]["weight"] == 0


class TagClient(FakeClient):
    PP_TAG = "PowerPoolSelected"
    gate_ok, lose_write = True, False

    async def get_alpha_details(self, alpha_id, force_refresh=False):
        assert force_refresh
        return dict(self.alphas[alpha_id], id=alpha_id)

    async def _apply_powerpool_tag_policy(self, alpha_id, tags):
        return (tags, {"action": "added"}) if self.gate_ok else ([t for t in tags if t != self.PP_TAG], {"action": "rejected"})

    async def _request(self, method, url, json=None, **kw):
        if self.lose_write:
            self.patches.append((url, json))
            return FakeResp(200, {})
        return await super()._request(method, url, json=json, **kw)


def _tags(*tags):
    fc = TagClient({"A": {"tags": list(tags), "name": "n", "settings": {"region": "USA", "delay": 1}}})
    return fc, M.OsmosisSpcClient(fc)


def test_set_tags_dry_run_is_default():
    fc, cl = _tags("x", "PowerPoolSelected")
    res = run(cl.set_tags("A", remove=["PowerPoolSelected"]))
    assert res["dry_run"] and res["after"] == ["x"] and not fc.patches and not fc.recent_writes


def test_set_tags_sends_only_tags_and_keeps_the_others():
    fc, cl = _tags("x", "PowerPoolSelected")
    res = run(cl.set_tags("A", add=["y"], remove=["PowerPoolSelected"], dry_run=False))
    assert res["ok"] and res["verified"] == ["x", "y"]
    assert fc.patches == [("/alphas/A", {"tags": ["x", "y"]})] and fc.alphas["A"]["name"] == "n"


def test_set_tags_gate_refusal_changes_nothing():
    fc, cl = _tags("x")
    fc.gate_ok = False
    res = run(cl.set_tags("A", add=["PowerPoolSelected"], remove=["x"], dry_run=False))
    assert not res["ok"] and res["error"] and not fc.patches
    fc.gate_ok = True
    assert run(cl.set_tags("A", add=["PowerPoolSelected"], dry_run=False))["ok"]


def test_set_tags_reports_a_write_that_did_not_stick_and_noop():
    fc, cl = _tags("x")
    fc.lose_write = True
    assert run(cl.set_tags("A", remove=["x"], dry_run=False))["error"]
    n = len(fc.patches)
    assert run(cl.set_tags("A", add=["x"], dry_run=False))["ok"] and len(fc.patches) == n


def test_set_tags_bad_input():
    fc, cl = _tags("x")
    for kw in ({}, {"add": [""]}, {"add": ["x"], "remove": ["x"]}):
        assert run(cl.set_tags("A", dry_run=False, **kw))["error"]
    assert not fc.patches
