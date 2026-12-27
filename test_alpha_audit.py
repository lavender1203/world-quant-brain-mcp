"""Regression tests for the robustness audit.

The calibration block is based on values measured on BRAIN on 2026-11-09. The audit
exists because vR1XEj9r got into the pool, so it must fail. Its Sharpe values and
the p0=0.47 production correlation are measured; the other +-0.03 correlations are
stand-ins, and the 9qx5qzro and rKRarmqE cases fill unmeasured
neighbours with a constant so that only their measured gate results decide.
Run with: python test_alpha_audit.py
"""

import asyncio
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import alpha_audit as aa
import candidate_pool as cp

FAIL = []


def check(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else f"   <-- {extra}"))
    if not cond:
        FAIL.append(label)


VR1X = ("trade_when(rank(vec_norm(rsk59_short_momentum)) >= 0.5, "
        "rank(vec_norm(rsk59_crowded_score)) <= 0.25, -1)")
SET = {"decay": 4, "truncation": 0.08, "neutralization": "STATISTICAL", "maxTrade": "OFF"}
GOOD_PNL = {"yearly": {"2021": 1.1, "2022": 2.6, "2023": 3.0}, "half1": 1.8, "half2": 1.7,
            "drop_best_year": "2022", "drop_best_year_sharpe": 1.6, "drop_top20_days_sharpe": 1.3,
            "boot_p05": 1.3, "boot_p95": 2.2, "p_sharpe_below_1": 0.01}


def rationale(code):
    return {k: "a reason long enough, Sharpe 1.80 against 1.72" for k in aa.required_rationale_keys(code)}


def run_judge(code, base, results, own_pc=0.5, neighbour_pc=None, pnl=GOOD_PNL, settings=SET, gate=1.58, why=None, check_pc=True):
    return aa.judge(code, settings, {"sharpe": base}, results,
                    variants=aa.build_variants(code, settings), sharpe_gate=gate, prod_corr=own_pc,
                    neighbour_pc=neighbour_pc or {}, pnl=pnl, rationale=why if why is not None else rationale(code),
                    check_pc=check_pc)


def fill(code, value, **overrides):
    """Every variant measured at ``value`` unless overridden."""
    out = {}
    for v in aa.build_variants(code, SET):
        s = overrides.get(v.vid, value if v.tier in ("fine", "medium", "wide", "maxtrade", "neut", "lag") else None)
        if s is not None:
            out[v.vid] = {"sharpe": s}
    return out


def test_parser():
    print("\n[1] parsing finds every number")
    ps = aa.extract_params(VR1X)
    check("two thresholds", [(p.role, p.text) for p in ps] == [("threshold", "0.5"), ("threshold", "0.25")], ps)
    ps = aa.extract_params("rank(ts_mean(ts_backfill(mdl25_vr_81v, 66), 22)) >= 0.8")
    check("windows and threshold", [(p.role, p.text) for p in ps] ==
          [("window", "66"), ("window", "22"), ("threshold", "0.8")], ps)
    ps = aa.extract_params("if_else(rank(x) > 0.75, 1, 0)")
    check("if_else flags are structural", [p.text for p in ps] == ["0.75"], ps)
    ps = aa.extract_params("signed_power(rank(x), 0.33)")
    check("exponent is a constant", [(p.role, p.text) for p in ps] == [("constant", "0.33")], ps)
    ps = aa.extract_params("ts_target_tvr_decay(arc_tan(ts_zscore(x, 126)), lambda_min=0, lambda_max=1, target_tvr=0.1)")
    check("named constants are found", ("constant", "0.1") in [(p.role, p.text) for p in ps], ps)
    ps = aa.extract_params("a = ts_mean(x, 22); rank(a) > 0.9")
    check("assignments are parsed", [p.text for p in ps] == ["22", "0.9"], ps)
    check("operator kinds counted", aa.operator_kinds(VR1X) == ["<=", ">=", "rank", "trade_when", "vec_norm"],
          aa.operator_kinds(VR1X))
    twice = "if_else(rank(ts_zscore(x, 252)) > 0.9, 1, if_else(rank(ts_zscore(x, 252)) > 0.1, 0, -1))"
    ps = aa.extract_params(twice)
    check("repeated subexpression is one parameter", [p.text for p in ps] == ["252", "0.9", "0.1"], ps)
    check("copies move together", aa.splice(twice, ps[0], 126).count("126") == 2, aa.splice(twice, ps[0], 126))
    try:
        aa.parse("rank(x")
        check("unbalanced input is refused", False)
    except aa.ParseError:
        check("unbalanced input is refused", True)


def test_variants():
    print("\n[2] variants")
    ids = {v.vid: v for v in aa.build_variants(VR1X, SET)}
    check("threshold steps", {"p0=0.47", "p0=0.53", "p1=0.22", "p1=0.28"} <= set(ids), sorted(ids))
    check("gate placebos built", {"gate_complement", "gate_true_filter", "gate_volume_placebo", "ungated", "leg_flip"} <= set(ids))
    check("complement inverts operator", "rsk59_short_momentum)) < 0.5" in ids["gate_complement"].expr, ids["gate_complement"].expr)
    check("true filter exits when gate is off", ids["gate_true_filter"].expr.endswith("< 0.5)"), ids["gate_true_filter"].expr)
    check("flip takes the opposite tail", ">= 0.75" in ids["leg_flip"].expr, ids["leg_flip"].expr)
    check("all other neutralizations", sum(1 for v in ids.values() if v.tier == "neut") == 9)
    check("wrapper swap gets a pc check", ids["vec_norm->vec_avg"].pc_candidate)
    check("fine neighbours get a pc check", ids["p1=0.22"].pc_candidate and ids["p0=0.47"].pc_candidate)
    check("window neighbours stay on the ladder",
          {v.vid for v in aa.build_variants("rank(ts_mean(x, 22))", SET) if v.group == "p0"} == {"p0=10", "p0=44", "p0=5", "p0=66"})
    for v in aa.build_variants(VR1X, SET):
        aa.parse(v.expr)      # raises if a variant is malformed


def test_calibration():
    print("\n[3] calibration on measured alphas")
    # vR1XEj9r: see the module docstring for what is measured.
    measured = {"p0=0.47": 1.67, "p0=0.53": 1.75, "p0=0.45": 1.62, "p0=0.55": 1.72, "p0=0.4": 1.64, "p0=0.6": 1.72,
                "p1=0.22": 1.52, "p1=0.28": 1.66, "p1=0.2": 1.46, "p1=0.3": 1.71, "p1=0.15": 1.39, "p1=0.35": 1.66,
                "decay=3": 1.77, "decay=5": 1.73, "decay=2": 1.78, "decay=6": 1.71,
                "truncation=0.04": 1.75, "truncation=0.16": 1.75, "maxTrade=ON": 1.42,
                "neut=MARKET": 1.02, "neut=SECTOR": 1.24, "neut=INDUSTRY": 1.28, "neut=SUBINDUSTRY": 1.37,
                "neut=CROWDING": 1.25, "neut=REVERSION_AND_MOMENTUM": 1.18, "neut=SLOW": 0.90, "neut=FAST": 1.14,
                "neut=SLOW_AND_FAST": 0.86, "lag=1": 1.73, "lag=2": 1.57, "lag=5": 1.44,
                "gate_complement": 1.79, "gate_true_filter": 0.72, "gate_volume_placebo": 1.80, "ungated": 1.92,
                "leg_flip": -0.43, "vec_norm->vec_avg": 1.82}
    res = {k: {"sharpe": v} for k, v in measured.items()}
    out = run_judge(VR1X, 1.75, res, own_pc=0.6924,
                    neighbour_pc={"p0=0.47": 0.7503, "p0=0.53": 0.68, "p1=0.22": 0.69, "p1=0.28": 0.69, "vec_norm->vec_avg": 0.7922})
    check("vR1XEj9r FAILS", out["verdict"] == "FAIL", out["failed"])
    for r in ("no_cliff_fine", "pc_not_knife_edge", "gate_informative", "gate_is_a_filter"):
        check(f"vR1XEj9r caught by {r}", r in out["failed"], out["failed"])
    check("real parts still pass: lag", "survives_lag" not in out["failed"])
    check("real parts still pass: leg direction", "leg_direction" not in out["failed"])
    check("single-neutralization warning raised", any("only STATISTICAL" in w for w in out["warnings"]), out["warnings"])

    # 9qx5qzro: the lift disappears when the gate actually filters.
    code = "trade_when(rank(mdl110_growth) <= 0.5, rank(mdl110_score) >= 0.7, -1)"
    res = fill(code, 1.65, **{"gate_complement": 1.01, "gate_true_filter": 1.01, "gate_volume_placebo": 1.40,
                              "ungated": 1.34, "leg_flip": 0.3})
    out = run_judge(code, 1.71, res, own_pc=0.55)
    check("9qx5qzro FAILS on gate_is_a_filter", out["failed"] == ["gate_is_a_filter"], out["failed"])

    # rKRarmqE: a real gate on a plateau.
    code = "trade_when(rank(vec_avg(oth193_wolfe_shield_global_mktcap)) <= 0.5, rank(vec_avg(oth193_shield2)) >= 0.6, -1)"
    res = fill(code, 1.95, **{"gate_complement": 1.18, "gate_true_filter": 2.07, "gate_volume_placebo": 1.15,
                              "ungated": 0.01, "leg_flip": 0.2})
    out = run_judge(code, 2.03, res, own_pc=0.55)
    check("rKRarmqE PASSES", out["verdict"] == "PASS", (out["failed"], out["unknown"]))


def test_rules():
    print("\n[4] rules fail closed")
    code = "rank(ts_mean(x, 22)) >= 0.8"
    res = fill(code, 1.8, leg_flip=0.1)
    check("clean alpha passes", run_judge(code, 1.85, res)["verdict"] == "PASS", run_judge(code, 1.85, res)["rules"])
    spiky = fill(code, 1.6, leg_flip=0.1)
    check("spike is caught", "no_spike" in run_judge(code, 2.2, spiky)["failed"])
    plain = run_judge(code, 1.85, res, own_pc=None, check_pc=False)
    check("without --with-pc an unknown pc is not asked for", plain["verdict"] == "PASS" and "pc_not_knife_edge" not in plain["rules"], plain["rules"])
    missing = {k: v for k, v in res.items() if k != "p1=0.77"}
    check("missing neighbour is INCOMPLETE", run_judge(code, 1.85, missing)["verdict"] == "INCOMPLETE")
    check("unknown own pc is not a pass", run_judge(code, 1.85, res, own_pc=None)["verdict"] == "INCOMPLETE")
    check("own pc over limit fails", "pc_not_knife_edge" in run_judge(code, 1.85, res, own_pc=0.71)["failed"])
    check("thin headroom needs neighbour pc", run_judge(code, 1.85, res, own_pc=0.65)["verdict"] == "INCOMPLETE")
    check("no PnL is not a pass", run_judge(code, 1.85, res, pnl=None)["verdict"] == "INCOMPLETE")
    bad_year = dict(GOOD_PNL, yearly={"2021": 1.1, "2022": -0.1, "2023": 3.0})
    check("recent negative year fails", "recent_years_positive" in run_judge(code, 1.85, res, pnl=bad_year)["failed"])
    check("missing reason fails", "every_number_justified" in run_judge(code, 1.85, res, why={})["failed"])
    short = dict(rationale(code), p0="ok")
    check("one-word reason fails", "every_number_justified" in run_judge(code, 1.85, res, why=short)["failed"])


def test_windows():
    print("\n[4b] only meaningful windows pass without proof")
    check("the user's windows", aa.MEANINGFUL_WINDOWS == {1, 5, 22, 66, 252, 504, 756, 1008}, aa.MEANINGFUL_WINDOWS)
    check("every meaningful window but 1 is on the test ladder", aa.MEANINGFUL_WINDOWS - {1} <= set(aa.WINDOW_LADDER), aa.WINDOW_LADDER)
    check("test-only points are not meaningful", not {10, 44, 126, 1260} & aa.MEANINGFUL_WINDOWS)
    check("medium limit is unchanged", aa.MEDIUM_SHARPE_RATIO == 0.85)
    for w in list(range(2, 1400)):      # the demanded evidence must always be among the variants
        code = f"ts_mean(x, {w})"
        r = run_judge(code, 1.85, fill(code, 1.8))["rules"]["windows_meaningful"]
        if r["pass"] is not True:
            check(f"window {w}: evidence can be supplied", False, r)

    def go(w, why=None, drop=(), arg="{}"):
        code = f"rank(ts_mean(x, {arg.format(w)})) >= 0.8"
        res = {k: v for k, v in fill(code, 1.8, leg_flip=0.1).items() if k not in drop}
        return run_judge(code, 1.85, res, why=dict(rationale(code), **(why or {})))

    for w in (1, 5, 22, 66, 252, 504, 756, 1008):
        out = go(w)
        check(f"window {w} passes", out["verdict"] == "PASS" and not any("window" in x for x in out["warnings"]), out["failed"])
    for w in (2, 10, 20, 44, 60, 120, 126, 250, 1260, 2000):
        out = go(w, {"p0": "", "p0_evidence": ""})
        check(f"window {w} without proof FAILS", out["verdict"] == "FAIL" and "windows_meaningful" in out["failed"], out["failed"])
    check("explanation alone is not enough", "windows_meaningful" in go(126, {"p0_evidence": ""})["failed"])
    check("numbers alone are not enough", "windows_meaningful" in go(126, {"p0": ""})["failed"])
    check("evidence without a result is not enough",
          "windows_meaningful" in go(126, {"p0_evidence": "it was tested and is clearly better"})["failed"])
    check("explained and tested window passes", go(126)["verdict"] == "PASS", go(126)["rules"]["windows_meaningful"])
    check("it still asks for a human look", any("window 126" in w for w in go(126)["warnings"]))
    out = go(126, drop=("p0=66",))
    check("unmeasured adjacent window is INCOMPLETE", out["verdict"] == "INCOMPLETE" and "windows_meaningful" in out["unknown"], out["unknown"])
    check("evidence key is listed up front", "p0_evidence" in aa.required_rationale_keys("ts_mean(x, 126)")
          and "p0_evidence" not in aa.required_rationale_keys("ts_mean(x, 66)"))
    check("named window cannot slip through", "windows_meaningful" in go(126, {"p0_evidence": ""}, arg="d={}")["failed"])
    check("fractional window is not rounded to a good one", "windows_meaningful" in go("22.5", {"p0_evidence": ""})["failed"])

    roles = lambda src: [(p.role, p.text) for p in aa.extract_params(src)]
    check("regression options are not windows", roles("ts_regression(y, x, 252, 0, 2)") == [("window", "252"), ("constant", "2")],
          roles("ts_regression(y, x, 252, 0, 2)"))
    check("decay factor is not a window", roles("ts_decay_exp_window(x, 22, 0.5)") == [("window", "22"), ("constant", "0.5")],
          roles("ts_decay_exp_window(x, 22, 0.5)"))
    k = "rank(kth_element(x, 504, k=126)) >= 0.8"
    check("k of kth_element is a window, named or not", roles("kth_element(x, 504, k=126)") == roles("kth_element(x, 504, 126)")
          == [("window", "504"), ("window", "126")], roles("kth_element(x, 504, 126)"))
    out = run_judge(k, 1.85, fill(k, 1.8, leg_flip=0.1), why=dict(rationale(k), p1_evidence=""))
    check("k=126 without proof FAILS", "windows_meaningful" in out["failed"], out["rules"]["windows_meaningful"])
    out = run_judge(k, 1.85, fill(k, 1.8, leg_flip=0.1))
    check("k=126 with proof passes", out["verdict"] == "PASS", out["rules"]["windows_meaningful"])
    check("k=22 needs no proof", not aa.off_ladder_windows("kth_element(x, 66, k=22)"))
    check("k=1 stays a plain option", roles("kth_element(x, 66, k=1)") == [("window", "66")], roles("kth_element(x, 66, k=1)"))
    vids = {v.vid for v in aa.build_variants("kth_element(x, 66, k=44)", SET) if v.group in ("p0", "p1")}
    check("k never exceeds the window in a variant", vids == {"p0=44", "p0=126", "p0=252", "p1=22", "p1=10", "p1=66"}, vids)
    check("k of other operators is left alone", roles("ts_moment(x, 22, k=3)") == [("window", "22"), ("constant", "3")])
    check("nested windows are each found", roles("ts_mean(ts_backfill(x, 66), 10)") == [("window", "66"), ("window", "10")])


def test_pnl():
    print("\n[5] PnL statistics")
    import numpy as np
    rng = np.random.default_rng(1)
    days = [f"{y}-{m:02d}-{d:02d}" for y in range(2018, 2024) for m in range(1, 13) for d in range(1, 22)]
    ret = rng.normal(800, 8000, len(days))
    rec = [[d, float(c)] for d, c in zip(days, np.cumsum(ret))]
    s = aa.pnl_stats(rec)
    check("yearly covers every year", sorted(s["yearly"]) == [str(y) for y in range(2018, 2024)], s["yearly"])
    check("bootstrap range brackets Sharpe", s["boot_p05"] < s["sharpe"] < s["boot_p95"], s)
    check("flat pnl is an error", "error" in aa.pnl_stats([["2020-01-01", 0], ["2020-01-02", 0]]))


class FakeClient:
    prod_calls = 0

    async def get_alpha_details(self, aid):
        return {"id": aid, "status": "UNSUBMITTED", "code": "rank(x) >= 0.8",
                "settings": {"instrumentType": "EQUITY", "region": "HKG", "universe": "TOP800", "delay": 1,
                             "neutralization": "STATISTICAL", "decay": 4, "truncation": 0.08, "maxTrade": "OFF"},
                "metrics": {"sharpe": 2.0, "fitness": 1.2, "turnover": 0.07, "margin": 0.002}}

    async def get_mutual_correlation(self, ids, threshold=0.5, years=4):
        return {"matrix": {a: {b: 0.1 for b in ids} for a in ids}, "missing_pnl": []}

    async def check_correlation(self, aid, ctype, thr):
        self.prod_calls += 1
        return {"checks": {"production": {"max_correlation": 0.5}}}

    async def check_self_correlation(self, aid, threshold=0.7, correlation_type="self"):
        return {"max_correlation": 0.1}


async def test_pool_gate():
    print("\n[6] the pool enforces the report")
    with tempfile.TemporaryDirectory() as tmp:
        pool_file = Path(tmp) / "pool.json"
        os.environ["CANDIDATE_POOL_FILE"] = str(pool_file)
        cl = FakeClient()
        fp = aa.fingerprint("rank(x) >= 0.8", 4, "STATISTICAL", 0.08, "OFF", "HKG", "TOP800", 1)
        now = datetime.now(timezone.utc)

        r = await cp.add_candidate(cl, "A")
        check("no report: refused", not r["added"] and any("no robustness audit" in x for x in r["reasons"]), r)
        r = await cp.add_candidate(cl, "A", force=True)
        check("force does not bypass", not r["added"], r)
        rep = await cp.evaluate_candidate(cl, "A", cp.load_pool())
        check("pool_check reports it too", any("no robustness audit" in b for b in rep["blockers"]), rep["blockers"])

        aa.write_report(pool_file, "A", {"fingerprint": fp, "verdict": "FAIL", "failed": ["no_spike"], "unknown": [],
                                         "audited_at": now.isoformat()})
        r = await cp.add_candidate(cl, "A", force=True)
        check("FAIL report: refused even with force", not r["added"] and any("no_spike" in x for x in r["reasons"]), r)

        aa.write_report(pool_file, "A", {"fingerprint": "other", "verdict": "PASS", "audited_at": now.isoformat()})
        r = await cp.add_candidate(cl, "A")
        check("report for other settings: refused", not r["added"] and any("different expression" in x for x in r["reasons"]), r)

        old = (now - timedelta(days=aa.REPORT_MAX_AGE_DAYS + 1)).isoformat()
        aa.write_report(pool_file, "A", {"fingerprint": fp, "verdict": "PASS", "audited_at": old})
        r = await cp.add_candidate(cl, "A")
        check("stale report: refused", not r["added"] and any("days old" in x for x in r["reasons"]), r)

        aa.write_report(pool_file, "A", {"fingerprint": fp, "verdict": "PASS", "audited_at": now.isoformat()})
        r = await cp.add_candidate(cl, "A")
        check("fresh PASS: admitted", r["added"], r)
        check("entry records the audit", r["entry"].get("robustness") == "PASS", r["entry"].get("robustness"))
        check("admission makes no production correlation call", cl.prod_calls == 0, cl.prod_calls)
        check("unmeasured pc stays unknown on the entry", r["entry"]["prod_corr"] is None, r["entry"]["prod_corr"])
        check("the warning points at pool_sync", any("pool_sync" in w for w in r["warnings"]), r["warnings"])

        os.environ["POOL_ROBUSTNESS_REGIONS"] = "KOR"
        r = await cp.add_candidate(cl, "B")
        check("region outside the gate is untouched", r["added"], r)
        os.environ.pop("POOL_ROBUSTNESS_REGIONS")
        os.environ.pop("CANDIDATE_POOL_FILE")


if __name__ == "__main__":
    test_parser()
    test_variants()
    test_calibration()
    test_rules()
    test_windows()
    test_pnl()
    asyncio.run(test_pool_gate())
    print(f"\n{'ALL PASSED' if not FAIL else 'FAILED: ' + json.dumps(FAIL, ensure_ascii=False)}")
    raise SystemExit(1 if FAIL else 0)
