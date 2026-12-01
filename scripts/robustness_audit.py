#!/usr/bin/env python
"""Run the robustness audit for one alpha and store the report the pool requires.

    python scripts/robustness_audit.py ALPHA_ID --list-params
    python scripts/robustness_audit.py ALPHA_ID --rationale rationale.json

``rationale.json`` maps every key from --list-params to the reason for that value.
Sims go through multi-simulation in eights. Production correlation is left out
because the shared slot is too slow for admission; --with-pc adds the knife-edge rule.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.chdir(Path(__file__).resolve().parent.parent)

import alpha_audit as aa                   # noqa: E402
import candidate_pool as cpool             # noqa: E402
from main import brain_client              # noqa: E402

API = "https://api.worldquantbrain.com"
BATCH = 8


def request(method: Any, *args: Any, **kwargs: Any) -> Any:
    """A dropped connection costs a retry, not an audit that has already spent sims."""
    wait = 5
    for attempt in range(8):
        try:
            return method(*args, **kwargs)
        except requests.exceptions.RequestException:
            if attempt == 7:
                raise
            time.sleep(wait)
            wait = min(wait * 2, 120)


def http_get(session: Any, url: str, tries: int = 60) -> Optional[Dict[str, Any]]:
    for _ in range(tries):
        r = request(session.get, url, timeout=60)
        retry = float(r.headers.get("Retry-After", 0) or 0)
        if r.status_code == 200 and r.text.strip() and retry == 0:
            return r.json()
        if r.status_code == 404:
            return None
        time.sleep(retry or 3)
    return None


def sim_body(expr: str, base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    keep = ("instrumentType", "region", "universe", "delay", "decay", "neutralization", "truncation",
            "pasteurization", "unitHandling", "nanHandling", "maxTrade", "language")
    settings = {k: base.get(k) for k in keep}
    settings.update(over)
    settings.update({"visualization": False, "testPeriod": "P0Y0M"})
    return {"type": "REGULAR", "settings": settings, "regular": expr}


async def run_batch(session: Any, bodies: List[Dict[str, Any]]) -> List[Any]:
    """One result per body: an alpha id, or {'error': msg}. CANCELLED means retry."""
    loc = None
    while loc is None:
        r = request(session.post, f"{API}/simulations", json=bodies, timeout=60)
        if r.status_code == 201:
            loc = r.headers["Location"]
        elif r.status_code == 429 and "DAILY" in r.text:
            raise RuntimeError("daily simulation quota reached; rerun the audit after it resets")
        elif r.status_code in (401, 403):
            await brain_client.ensure_authenticated()
        elif r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 30) or 30))
        else:
            raise RuntimeError(f"simulation rejected ({r.status_code}): {r.text[:300]}")
    while True:
        r = request(session.get, loc, timeout=60)
        if r.status_code == 200 and float(r.headers.get("Retry-After", 0) or 0) == 0:
            break
        time.sleep(max(float(r.headers.get("Retry-After", 5) or 5), 5))
    out: List[Any] = []
    for child in r.json().get("children", []):
        c = http_get(session, f"{API}/simulations/{child}") or {}
        if c.get("alpha"):
            out.append(c["alpha"])
        else:
            out.append({"error": str(c.get("message") or c.get("status") or "unknown")[:200]})
    return out


def metrics_of(session: Any, alpha_id: str) -> Optional[Dict[str, Any]]:
    a = http_get(session, f"{API}/alphas/{alpha_id}")
    if not a:
        return None
    checks = {c["name"]: c for c in a["is"].get("checks", [])}
    return {"alpha_id": alpha_id, "sharpe": a["is"].get("sharpe"), "fitness": a["is"].get("fitness"),
            "turnover": a["is"].get("turnover"), "margin": a["is"].get("margin"),
            "two_year_sharpe": (checks.get("LOW_2Y_SHARPE") or {}).get("value"),
            "failed": [k for k, c in checks.items() if c.get("result") == "FAIL"]}


async def simulate_all(session: Any, base: Dict[str, Any], variants: List[aa.Variant],
                       checkpoint: Path, fingerprint: str) -> Dict[str, Dict[str, Any]]:
    results: Dict[str, Dict[str, Any]] = {}
    if checkpoint.exists():
        saved = json.loads(checkpoint.read_text())
        if saved.get("fingerprint") == fingerprint:
            results = saved["results"]
            print(f"resuming with {len(results)} variants already simulated", flush=True)
    queue = [v for v in variants if "sharpe" not in results.get(v.vid, {})]
    filler = aa.Variant("_filler", "filler", "filler", "rank(close)")
    while queue:
        chunk, queue = queue[:BATCH], queue[BATCH:]
        padded = chunk if len(chunk) >= 2 else chunk + [filler]
        ids = await run_batch(session, [sim_body(v.expr, base, v.overrides) for v in padded])
        retry: List[aa.Variant] = []
        for v, got in zip(padded, ids):
            if v.vid == "_filler":
                continue
            if isinstance(got, str):
                results[v.vid] = metrics_of(session, got) or {"error": "metrics unavailable"}
                print(f"  {v.vid:32s} {results[v.vid].get('sharpe')}", flush=True)
            elif "CANCELLED" in got["error"].upper():
                retry.append(v)      # one bad sibling cancels the whole multi-sim
            else:
                results[v.vid] = got
                print(f"  {v.vid:32s} ERROR {got['error']}", flush=True)
        if retry and any(isinstance(x, dict) and "CANCELLED" not in x["error"].upper() for x in ids):
            queue = retry + queue
        elif retry:
            for v in retry:
                results[v.vid] = {"error": "cancelled twice"}
        checkpoint.write_text(json.dumps({"fingerprint": fingerprint, "results": results}))
    return results


async def production_corr(alpha_id: str) -> Optional[float]:
    for _ in range(90):
        got = await cpool.fetch_production_correlation(brain_client, alpha_id)
        if got.get("value") is not None:
            return got["value"]
        time.sleep(int(got.get("retry_after") or 40) + 5)
    return None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("alpha_id")
    ap.add_argument("--rationale")
    ap.add_argument("--list-params", action="store_true")
    ap.add_argument("--with-pc", action="store_true")
    args = ap.parse_args()

    await brain_client.ensure_authenticated()
    session = brain_client.session
    alpha = http_get(session, f"{API}/alphas/{args.alpha_id}")
    if not alpha:
        print("alpha not found")
        return 2
    code = alpha["regular"]["code"]
    settings = alpha["settings"]

    if args.list_params:
        for p in aa.extract_params(code):
            print(f"{p.key}\t{p.role}\t{p.text}\t{p.context}")
        for k in ("decay", "truncation", "neutralization", "maxTrade"):
            print(f"{k}\tsetting\t{settings.get(k)}")
        print("operator kinds:", aa.operator_kinds(code))
        return 0

    rationale = json.loads(Path(args.rationale).read_text()) if args.rationale else {}
    missing = [k for k in aa.required_rationale_keys(code)
               if len(str(rationale.get(k) or "").strip()) < aa.MIN_RATIONALE_CHARS]
    if missing:
        print(f"rationale missing for {missing}: state the reason before spending simulations")
        return 2

    checks = {c["name"]: c for c in alpha["is"].get("checks", [])}
    sharpe_gate = (checks.get("LOW_SHARPE") or {}).get("limit") or 1.25
    base = {"sharpe": alpha["is"]["sharpe"], "fitness": alpha["is"]["fitness"],
            "turnover": alpha["is"]["turnover"], "margin": alpha["is"]["margin"]}

    variants = aa.build_variants(code, settings)
    print(f"{args.alpha_id}: {code}\n{len(variants)} variants, Sharpe gate {sharpe_gate}", flush=True)
    fp = aa.fingerprint(code, settings.get("decay"), settings.get("neutralization"),
                        settings.get("truncation"), settings.get("maxTrade"),
                        settings.get("region"), settings.get("universe"), settings.get("delay"))
    directory = aa.report_dir(cpool.pool_path())
    directory.mkdir(parents=True, exist_ok=True)
    checkpoint = directory / f"{args.alpha_id}.partial"
    results = await simulate_all(session, settings, variants, checkpoint, fp)

    measured = {k: v for k, v in results.items() if "sharpe" in v}
    pnl_raw = http_get(session, f"{API}/alphas/{args.alpha_id}/recordsets/pnl")
    pnl = aa.pnl_stats(pnl_raw["records"]) if pnl_raw else None

    # The correlation slot is shared and can take half an hour per check, so an
    # alpha that has already failed on returns does not queue for it.
    early = aa.judge(code, settings, base, measured, variants=variants, sharpe_gate=sharpe_gate,
                     prod_corr=None, neighbour_pc={}, pnl=pnl, rationale=rationale)
    own_pc: Optional[float] = None
    neighbour_pc: Dict[str, Optional[float]] = {}
    if not args.with_pc:
        pass
    elif early["failed"]:
        print(f"failed {early['failed']} before production correlation; skipping those checks", flush=True)
    else:
        own_pc = await production_corr(args.alpha_id)
        if own_pc is not None and aa.PC_CHECK_ABOVE <= own_pc < aa.PC_LIMIT:
            for v in variants:
                if not v.pc_candidate:
                    continue
                aid = (results.get(v.vid) or {}).get("alpha_id")
                neighbour_pc[v.vid] = await production_corr(aid) if aid else None
                print(f"  pc {v.vid:29s} {neighbour_pc[v.vid]}", flush=True)
                if (neighbour_pc[v.vid] or 0) >= aa.PC_LIMIT:
                    break        # the rule has already failed

    outcome = aa.judge(code, settings, base, measured,
                       variants=variants, sharpe_gate=sharpe_gate, prod_corr=own_pc,
                       neighbour_pc=neighbour_pc, pnl=pnl, rationale=rationale, check_pc=args.with_pc)
    report = {
        "alpha_id": args.alpha_id,
        "audited_at": datetime.now(timezone.utc).isoformat(),
        "fingerprint": fp,
        "code": code, "settings": settings, "base": base, "sharpe_gate": sharpe_gate,
        "prod_corr": own_pc, "neighbour_pc": neighbour_pc, "pnl": pnl,
        "variants": results, "rationale": rationale, **outcome,
    }
    path = aa.write_report(cpool.pool_path(), args.alpha_id, report)
    checkpoint.unlink(missing_ok=True)
    print(json.dumps({"verdict": outcome["verdict"], "failed": outcome["failed"], "unknown": outcome["unknown"],
                      "warnings": outcome["warnings"],
                      "rules": {k: f"{r['pass']}: {r['detail']}" for k, r in outcome["rules"].items()},
                      "numbers": outcome["numbers"], "report": str(path)}, indent=1, ensure_ascii=False))
    return 0 if outcome["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
