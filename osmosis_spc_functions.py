#!/usr/bin/env python3
"""
Osmosis point allocation and SPC (Systematic Predictions Challenge) submission management.

Both are read straight from the platform API (never from the local alpha cache, which
keeps osmosisPoints and status for up to 7 days).

Osmosis platform rules (verified against the platform, 2026-09 .. 2026-12):
- A scope is (region, delay). Every allocated scope holds exactly 100,000 points on
  at least 10 alphas. Points lock every Sunday 23:59 US Eastern and drive the daily
  combination from the Monday eight days later; changes during the week are free.
- Points are written with PATCH /alphas/{id} {"osmosisPoints": n}. 0 is rejected:
  null clears an alpha's points.
- The alpha listing refuses offsets past ~1000, so listings are paged per region.

SPC platform rules:
- After creation only the weight can change (PATCH). There is no DELETE: weight 0
  withdraws a submission (it stops running). Prompt, model and frequency are immutable.

Every write defaults to dry_run=True and returns the plan; pass dry_run=False to write.
"""
import asyncio
import hashlib
import json
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCOPE_POINTS = 100_000
SCOPE_MIN_ALPHAS = 10
OS_REGIONS = ("USA", "GLB", "EUR", "ASI", "CHN", "KOR", "TWN", "HKG", "JPN", "AMR", "IND", "DEU", "GBR", "MEA")
LIST_PAGE = 100
LIST_OFFSET_CAP = 1000


# ---------------------------------------------------------------- pure helpers (unit tested)

def normalize_points(value: Any) -> Optional[int]:
    """None / 0 / negative -> None (clear); otherwise a positive int."""
    if value is None:
        return None
    try:
        v = int(round(float(value)))
    except (TypeError, ValueError):
        raise ValueError(f"points must be a number or null, got {value!r}")
    return v if v > 0 else None


def order_changes(changes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Decreases and clears first, then increases, so a scope never transiently exceeds its total."""
    def key(c):
        old = c.get("old") or 0
        new = c.get("new") or 0
        return (0 if new < old else 1, new - old)
    return sorted(changes, key=key)


def scale_to_total(points: Dict[str, int], total: int = SCOPE_POINTS) -> Dict[str, int]:
    """Rescale positive points proportionally to sum to exactly `total` (largest remainder)."""
    pos = {k: v for k, v in points.items() if v and v > 0}
    s = sum(pos.values())
    if not pos or s <= 0:
        return {}
    raw = {k: v * total / s for k, v in pos.items()}
    out = {k: int(r) for k, r in raw.items()}
    rest = total - sum(out.values())
    for k in sorted(raw, key=lambda k: (raw[k] - out[k], k), reverse=True)[:rest]:
        out[k] += 1
    for k in [k for k, v in out.items() if v <= 0]:        # a tiny member rounded to 0 keeps 1 point
        out[k] = 1
    over = sum(out.values()) - total
    for k in sorted(out, key=lambda k: out[k], reverse=True):
        if over <= 0:
            break
        take = min(over, out[k] - 1)
        out[k] -= take
        over -= take
    return out


def scope_report(rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Group alpha rows (id, region, delay, osmosisPoints) by scope; flag scopes that break the platform rule."""
    scopes: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        pts = r.get("osmosisPoints") or 0
        if pts <= 0:
            continue
        key = f"{r.get('region')}/D{r.get('delay')}"
        s = scopes.setdefault(key, {"region": r.get("region"), "delay": r.get("delay"), "points": 0, "alphas": 0})
        s["points"] += pts
        s["alphas"] += 1
    for s in scopes.values():
        problems = []
        if s["points"] != SCOPE_POINTS:
            problems.append(f"points {s['points']} != {SCOPE_POINTS}")
        if s["alphas"] < SCOPE_MIN_ALPHAS:
            problems.append(f"{s['alphas']} alphas < {SCOPE_MIN_ALPHAS}")
        s["valid"] = not problems
        s["problems"] = problems
    return dict(sorted(scopes.items()))


def _weight(s: Dict[str, Any]) -> float:
    """SPC weights come back as strings ("1.00")."""
    try:
        return float(s.get("weight") or 0)
    except (TypeError, ValueError):
        return 0.0


def _row(a: Dict[str, Any]) -> Dict[str, Any]:
    st = a.get("settings") or {}
    return {
        "id": a.get("id"),
        "name": a.get("name"),
        "type": a.get("type"),
        "status": a.get("status"),
        "region": st.get("region"),
        "delay": st.get("delay"),
        "universe": st.get("universe"),
        "osmosisPoints": a.get("osmosisPoints"),
        "dateSubmitted": a.get("dateSubmitted"),
    }


# ---------------------------------------------------------------- client

class OsmosisSpcClient:
    """Uses the authenticated brain_client session from main.py (rate limiting and retries included)."""

    def __init__(self, brain_client):
        self.c = brain_client

    async def _get(self, path: str, op: str, **kw) -> Dict[str, Any]:
        await self.c.ensure_authenticated()
        return await self.c._request_json_with_retries("GET", f"{self.c.base_url}{path}", op_name=op, **kw)

    async def _patch(self, path: str, body: Dict[str, Any], op: str) -> Tuple[int, Any]:
        await self.c.ensure_authenticated()
        for attempt in range(6):
            try:
                r = await self.c._request("PATCH", f"{self.c.base_url}{path}", json=body)
            except (TimeoutError, ConnectionError) as e:
                # The reply is lost, the write may have happened. It is not sent
                # again; the caller reads the value back to find out.
                return 0, {"error": f"{op}: no reply ({e}); not sent again"}
            if r.status_code == 401:
                self.c._auth_validated_until = 0.0
                await self.c.ensure_authenticated()
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                await asyncio.sleep(self.c._retry_wait_seconds(r, attempt))
                continue
            try:
                payload = r.json() if (r.text or "").strip() else {}
            except Exception:
                payload = {"text": (r.text or "")[:500]}
            return r.status_code, payload
        return 429, {"error": f"{op}: gave up after retries"}

    # ------------------------------------------------------------ Osmosis: query

    async def osmosis_summary(self) -> Dict[str, Any]:
        """Allowed scopes and the platform's own per-scope totals."""
        return await self._get("/users/self/osmosis/summary", "osmosis summary")

    async def osmosis_get(self, alpha_id: str) -> Dict[str, Any]:
        a = await self._get(f"/alphas/{alpha_id}", f"alpha {alpha_id}")
        return _row(a)

    async def osmosis_list(self, region: Optional[str] = None, delay: Optional[int] = None,
                           with_points_only: bool = True) -> Dict[str, Any]:
        """Submitted (OS) alphas with their points, paged per region, plus a per-scope validity report."""
        regions = [region.upper()] if region else list(OS_REGIONS)
        rows, seen, warnings = [], set(), []
        for reg in regions:
            offset = 0
            while offset < LIST_OFFSET_CAP:
                params = {"stage": "OS", "limit": LIST_PAGE, "offset": offset, "order": "-osmosisPoints", "settings.region": reg}
                if delay is not None:
                    params["settings.delay"] = int(delay)
                d = await self._get("/users/self/alphas", f"osmosis list {reg}", params=params)
                got = d.get("results") or []
                total = d.get("count")
                if offset == 0 and total and total > LIST_OFFSET_CAP:
                    warnings.append(f"{reg}: {total} OS alphas, only the first {LIST_OFFSET_CAP} are listable")
                stop = False
                for a in got:
                    if a.get("id") in seen:
                        continue
                    seen.add(a.get("id"))
                    row = _row(a)
                    if with_points_only and not (row["osmosisPoints"] or 0) > 0:
                        stop = True                    # ordered by points descending: the rest have none
                        continue
                    rows.append(row)
                offset += LIST_PAGE
                if stop or not got or (total is not None and offset >= total):
                    break
        if delay is not None:
            rows = [r for r in rows if r.get("delay") == int(delay)]
        return {"count": len(rows), "scopes": scope_report(rows), "alphas": rows, "warnings": warnings}

    # ------------------------------------------------------------ Osmosis: write

    async def osmosis_set_points(self, points: Dict[str, Any], dry_run: bool = True,
                                 check_scopes: bool = True) -> Dict[str, Any]:
        """Add / update / remove points: {alpha_id: n} sets n, {alpha_id: null or 0} clears.

        Reads every alpha's current points from the platform, applies decreases before
        increases, verifies each write by reading it back, and (check_scopes) projects
        the resulting scope totals so a scope that would break 100,000 / 10 alphas is flagged.
        """
        if not points:
            return {"error": "points is empty"}
        target = {aid: normalize_points(v) for aid, v in points.items()}
        changes, errors = [], []
        for aid, new in target.items():
            try:
                cur = await self.osmosis_get(aid)
            except Exception as e:
                errors.append({"alpha_id": aid, "error": f"read failed: {e}"})
                continue
            old = cur.get("osmosisPoints") or None
            if (old or None) == new:
                continue
            if new is not None and cur.get("status") not in (None, "ACTIVE"):
                errors.append({"alpha_id": aid, "error": f"status {cur.get('status')}: only ACTIVE alphas take points"})
                continue
            changes.append({"alpha_id": aid, "region": cur.get("region"), "delay": cur.get("delay"), "old": old, "new": new})
        changes = order_changes(changes)

        projection = None
        if check_scopes and changes:
            projection = {}
            for reg, dl in sorted({(c["region"], c["delay"]) for c in changes}):
                cur = await self.osmosis_list(region=reg, delay=dl)
                pts = {r["id"]: r["osmosisPoints"] for r in cur["alphas"]}
                for c in changes:
                    if (c["region"], c["delay"]) == (reg, dl):
                        if c["new"] is None:
                            pts.pop(c["alpha_id"], None)
                        else:
                            pts[c["alpha_id"]] = c["new"]
                rows = [{"region": reg, "delay": dl, "osmosisPoints": v} for v in pts.values()]
                projection.update(scope_report(rows) or {f"{reg}/D{dl}": {"region": reg, "delay": dl, "points": 0, "alphas": 0,
                                                                          "valid": True, "problems": ["scope emptied"]}})

        result: Dict[str, Any] = {"dry_run": dry_run, "changes": changes, "skipped_errors": errors,
                                  "projected_scopes": projection,
                                  "note": "points lock Sunday 23:59 US Eastern and take effect the Monday eight days later"}
        if dry_run:
            return result
        if not changes:
            return dict(result, applied=[], all_ok=not errors, note="already as requested")

        # A move is a decrease on one alpha and an increase on another. The server
        # finishes it even if the caller gives up in between.
        digest = hashlib.sha1(json.dumps(target, sort_keys=True).encode()).hexdigest()[:12]
        record = {"write": "osmosis_points", "target": target, "started_at": time.time(),
                  "state": "running", "applied": []}
        key = f"osmosis:{digest}"
        if key not in self.c._bg_tasks:
            self.c.recent_writes.append(record)
        try:
            result.update(await self.c._join_background(
                key, lambda: self._apply_points(changes, record), self.c._tool_wait_seconds))
        except Exception as e:
            if type(e).__name__ != "StillRunning":
                raise
            result.update(status="pending", all_ok=None, message=(
                "The write goes on in the server. See recent_writes in get_api_traffic_status, or read the "
                "points back. Calling again with the same points is safe: it only sends what still differs."))
        return result

    async def _apply_points(self, changes: List[Dict[str, Any]], record: Dict[str, Any]) -> Dict[str, Any]:
        applied = record["applied"]
        try:
            for c in changes:
                status, resp = await self._patch(f"/alphas/{c['alpha_id']}", {"osmosisPoints": c["new"]}, f"points {c['alpha_id']}")
                verified = True
                try:
                    back = (await self.osmosis_get(c["alpha_id"])).get("osmosisPoints") or None
                except Exception as e:
                    verified, back = False, f"verify read failed: {e}"
                # What the platform now holds decides, not whether its reply arrived.
                ok = verified and back == c["new"] and (status == 0 or status < 300)
                applied.append(dict(c, http=status, verified=back, ok=ok,
                                    response=None if 0 < status < 300 else resp))
                if not ok:
                    break                               # stop on the first write not proven done
        except BaseException as e:
            record["state"] = f"interrupted: {type(e).__name__}: {e}"
            raise
        all_ok = len(applied) == len(changes) and all(a["ok"] for a in applied)
        record["state"] = "done" if all_ok else "incomplete"
        record["finished_at"] = time.time()
        out: Dict[str, Any] = {"applied": applied, "all_ok": all_ok}
        if not all_ok:
            out["not_applied"] = [c["alpha_id"] for c in changes[len(applied):]]
            out["message"] = "Stopped at a write that is not proven done; read the points back before going on."
        return out

    async def osmosis_clear(self, alpha_ids: Optional[List[str]] = None, region: Optional[str] = None,
                            delay: Optional[int] = None, all_scopes: bool = False, dry_run: bool = True) -> Dict[str, Any]:
        """Clear points (set null) on given alphas, on a whole scope (region [+ delay]), or on every scope (all_scopes=True)."""
        if alpha_ids:
            ids = list(alpha_ids)
        elif region or all_scopes:
            cur = await self.osmosis_list(region=region, delay=delay)
            ids = [r["id"] for r in cur["alphas"]]
        else:
            return {"error": "give alpha_ids, region (optionally with delay), or all_scopes=True"}
        if not ids:
            return {"dry_run": dry_run, "changes": [], "note": "nothing holds points in that selection"}
        return await self.osmosis_set_points({i: None for i in ids}, dry_run=dry_run, check_scopes=not all_scopes)

    async def osmosis_scale_scope(self, region: str, delay: int = 1, dry_run: bool = True) -> Dict[str, Any]:
        """Rescale one scope proportionally to exactly 100,000 points (the platform's 'Osmosis Scale')."""
        cur = await self.osmosis_list(region=region, delay=delay)
        pts = {r["id"]: r["osmosisPoints"] for r in cur["alphas"]}
        if not pts:
            return {"error": f"{region}/D{delay} holds no points"}
        new = scale_to_total(pts)
        res = await self.osmosis_set_points(new, dry_run=dry_run, check_scopes=True)
        res["before_total"] = sum(pts.values())
        return res

    # ------------------------------------------------------------ tags only

    async def set_tags(self, alpha_id: str, add: Optional[List[str]] = None, remove: Optional[List[str]] = None,
                       dry_run: bool = True) -> Dict[str, Any]:
        """Add / remove tags on one alpha. The PATCH holds only `tags`: name, color and descriptions stay as they are.

        Tags not named are kept. Adding PowerPoolSelected passes the server's Power Pool gate; a refusal
        stops the whole change. Removing it is allowed here because the caller names it. Verified by reading back.
        """
        add, remove = list(dict.fromkeys(add or [])), list(dict.fromkeys(remove or []))
        if not add and not remove:
            return {"error": "give at least one tag in add or remove"}
        if any(not isinstance(t, str) or not t.strip() for t in add + remove):
            return {"error": "tags must be non-empty strings"}
        if set(add) & set(remove):
            return {"error": f"in both add and remove: {sorted(set(add) & set(remove))}"}
        path = f"/alphas/{alpha_id}"
        before = list((await self._get(path, f"alpha {alpha_id}")).get("tags") or [])
        after = [t for t in before if t not in remove] + [t for t in add if t not in before]
        result: Dict[str, Any] = {"alpha_id": alpha_id, "dry_run": dry_run, "before": before, "after": after}
        pp = self.c.PP_TAG
        if pp in add and pp not in before:
            allowed, gate = await self.c._apply_powerpool_tag_policy(alpha_id, after)
            if gate:
                result["powerpool_gate"] = gate
            if pp not in allowed:
                return dict(result, after=before, ok=False, error=f"{pp} refused by the Power Pool gate; nothing was changed")
        if after == before:
            return dict(result, ok=True, note="already as requested")
        if dry_run:
            return result
        record = {"write": "tags", "alpha_id": alpha_id, "before": before, "after": after, "started_at": time.time(), "state": "running"}
        self.c.recent_writes.append(record)
        try:
            status, resp = await self._patch(path, {"tags": after}, f"tags {alpha_id}")
            try:
                # Also replaces the stored copy, which would show the old tags for up to 7 days.
                live = list((await self.c.get_alpha_details(alpha_id, force_refresh=True)).get("tags") or [])
            except Exception as e:
                record["state"] = "unverified"
                return dict(result, http=status, ok=False, error=f"the write may have happened; read-back failed: {e}")
        except BaseException as e:
            record["state"] = f"interrupted: {type(e).__name__}: {e}"
            raise
        ok = sorted(live) == sorted(after) and (status == 0 or status < 300)
        record.update(state="done" if ok else "incomplete", finished_at=time.time())
        out = dict(result, http=status, verified=live, ok=ok)
        return out if ok else dict(out, error=f"tags are not as requested after the write (http {status})", response=resp)

    # ------------------------------------------------------------ SPC

    async def spc_list_all(self) -> List[Dict[str, Any]]:
        out, offset = [], 0
        while True:
            d = await self._get("/competitions/spc/submissions", "spc list", params={"limit": 100, "offset": offset})
            got = d.get("results") or []
            out.extend(got)
            offset += 100
            if not got or offset >= (d.get("count") or 0):
                return out

    async def spc_get(self, submission_id: str) -> Dict[str, Any]:
        for s in await self.spc_list_all():
            if str(s.get("id")) == str(submission_id):
                return s
        return {"error": f"SPC submission {submission_id} not found"}

    async def spc_withdraw(self, submission_ids: List[str], dry_run: bool = True) -> Dict[str, Any]:
        """'Delete' = weight 0 (the platform has no DELETE; a weight-0 prompt stops running)."""
        subs = {str(s.get("id")): s for s in await self.spc_list_all()}
        plan, missing = [], []
        for sid in submission_ids:
            s = subs.get(str(sid))
            if not s:
                missing.append(sid)
            elif _weight(s) > 0:
                plan.append({"id": sid, "name": s.get("name"), "old_weight": s.get("weight"), "new_weight": 0})
        res: Dict[str, Any] = {"dry_run": dry_run, "changes": plan, "not_found": missing}
        if dry_run:
            return res
        res["applied"] = []
        for p in plan:
            status, resp = await self._patch(f"/competitions/spc/submissions/{p['id']}", {"weight": 0}, f"spc {p['id']}")
            res["applied"].append(dict(p, http=status, ok=status < 300, response=None if status < 300 else resp))
        return res

    async def spc_clear(self, dry_run: bool = True) -> Dict[str, Any]:
        """Withdraw every SPC submission that still has a weight above 0."""
        ids = [str(s.get("id")) for s in await self.spc_list_all() if _weight(s) > 0]
        if not ids:
            return {"dry_run": dry_run, "changes": [], "note": "no SPC submission has a weight above 0"}
        return await self.spc_withdraw(ids, dry_run=dry_run)
