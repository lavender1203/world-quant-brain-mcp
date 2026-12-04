"""Six-dimension (genius) ranking of the consultant board, computed locally.

Source of the method: the browser extension WebDataScope 1.8.0 (src/content/platform/genius/genius.js), read 2026-12-03.
The platform publishes every user's six dimensions on /consultant/boards/genius?date=<quarter start>&aggregate=user but
not the rank inside each level tier; the extension (and this module) rebuild it:

  * a level tier is the users that meet its base criteria (signals, pyramids, and - the "combine" rule - at least one of
    the four combined performances at the level's threshold);
  * inside a tier each dimension is ranked competition-style (1 + number of users strictly better): operatorCount,
    fieldCount, communityActivity, maxSimulationStreak higher is better; operatorAvg, fieldAvg lower is better;
  * the total rank is the SUM of the six dimension ranks (lower is better) and the tier position is ordered by it;
  * level quotas: grandmaster min(75, 2%), master min(250, 8%), expert min(675, 20%) of the users with at least
    `base_alpha_count` signals (extension default 40). These quota numbers are the extension's reading of the
    rules, not an API value: treat the cut-off as an estimate.

The extension also sums a `completedReferrals` rank; the board carries no such field (2026-12-03), so it is left out.
"""
from typing import Any, Dict, List, Optional

LEVELS = {
    "expert": {"alphaCount": 20, "pyramidCount": 10, "combined": 0.5},
    "master": {"alphaCount": 120, "pyramidCount": 30, "combined": 1.0},
    "grandmaster": {"alphaCount": 220, "pyramidCount": 60, "combined": 2.0},
}
QUOTA = {"grandmaster": (75, 0.02), "master": (250, 0.08), "expert": (675, 0.20)}
HIGHER = ("operatorCount", "fieldCount", "communityActivity", "maxSimulationStreak")
LOWER = ("operatorAvg", "fieldAvg")
DIMS = HIGHER + LOWER
COMBINED = ("combinedAlphaPerformance", "combinedSelectedAlphaPerformance",
            "combinedPowerPoolAlphaPerformance", "combinedOsmosisPerformance")


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def max_combined(u: Dict[str, Any]) -> float:
    return max(_num(u.get(k)) for k in COMBINED)


def eligible(u: Dict[str, Any], level: str, combine_rule: bool = True) -> bool:
    c = LEVELS[level]
    if _num(u.get("alphaCount")) < c["alphaCount"] or _num(u.get("pyramidCount")) < c["pyramidCount"]:
        return False
    return (not combine_rule) or max_combined(u) >= c["combined"]


def _dim_rank(values: List[float], mine: float, higher: bool) -> int:
    return 1 + sum(1 for v in values if (v > mine if higher else v < mine))


class Tier:
    """Precomputed ranks of a pool WITHOUT `me`; positions for any version of `me` in O(n) (O(log n) per dimension)."""

    def __init__(self, pool: List[Dict[str, Any]], me_id: Optional[str]):
        import bisect
        self._b = bisect
        self.others = [u for u in pool if u.get("user") != me_id]
        self.cols = {d: [_num(u.get(d)) for u in self.others] for d in DIMS}
        self.sorted = {d: sorted(v) for d, v in self.cols.items()}
        # rank of each other user among the others only
        self.base_rank = {d: [self._strict_better(d, v) + 1 for v in self.cols[d]] for d in DIMS}

    def _strict_better(self, d: str, v: float) -> int:
        s = self.sorted[d]
        return len(s) - self._b.bisect_right(s, v) if d in HIGHER else self._b.bisect_left(s, v)

    def place(self, me: Dict[str, Any]) -> Dict[str, Any]:
        mv = {d: _num(me.get(d)) for d in DIMS}
        dims = {d: {"value": me.get(d), "rank": self._strict_better(d, mv[d]) + 1} for d in DIMS}
        mine = sum(x["rank"] for x in dims.values())
        n = len(self.others); ahead = 0; totals = []
        for i in range(n):
            t = 0
            for d in DIMS:
                v = self.cols[d][i]
                t += self.base_rank[d][i] + (1 if (mv[d] > v if d in HIGHER else mv[d] < v) else 0)
            totals.append(t)
            if t < mine: ahead += 1
        return {"dims": dims, "total_rank_sum": mine, "position": ahead + 1, "tier_size": n + 1, "_totals": totals}


def rank_in(pool: List[Dict[str, Any]], me: Dict[str, Any]) -> Dict[str, Any]:
    return Tier(pool, me.get("user")).place(me)


def quotas(board: List[Dict[str, Any]], base_alpha_count: int = 40) -> Dict[str, int]:
    base = sum(1 for u in board if _num(u.get("alphaCount")) >= base_alpha_count)
    out = {lvl: min(cap, round(base * share)) for lvl, (cap, share) in QUOTA.items()}
    out["base_count"] = base
    return out


def analyse(board: List[Dict[str, Any]], user_id: str, overrides: Optional[Dict[str, float]] = None,
            base_alpha_count: int = 40, combine_rule: bool = True, top_n: int = 0) -> Dict[str, Any]:
    me0 = next((u for u in board if u.get("user") == user_id), None)
    if me0 is None:
        return {"error": f"user {user_id} is not on the genius board of this season", "board_size": len(board)}
    me = dict(me0)
    if overrides:
        me.update({k: v for k, v in overrides.items() if k in DIMS})
    q = quotas(board, base_alpha_count)
    out: Dict[str, Any] = {
        "user": user_id, "board_size": len(board), "quotas_estimated": q,
        "me": {k: me.get(k) for k in ("geniusLevel", "bestLevel", "alphaCount", "pyramidCount") + COMBINED + DIMS},
        "max_combined": max_combined(me), "overrides": overrides or {}, "tiers": {},
    }
    for lvl in ("grandmaster", "master", "expert"):
        pool = [u for u in board if eligible(u, lvl, combine_rule)]
        T = Tier(pool, user_id)
        r = T.place(me)
        cut = q[lvl]
        totals = sorted(r.pop("_totals") + [r["total_rank_sum"]])
        t = {**r, "eligible_now": eligible(me, lvl, combine_rule), "quota": cut,
             "inside_quota": eligible(me, lvl, combine_rule) and r["position"] <= cut,
             "positions_to_spare": cut - r["position"],
             "cutoff_total_rank_sum": totals[cut - 1] if 0 < cut <= len(totals) else None}
        if cut > 0 and T.others:
            # the users inside the quota (ranked among the others, me excluded): median of each dimension = the bar
            ot = [sum(T.base_rank[d][i] for d in DIMS) for i in range(len(T.others))]
            order = sorted(range(len(T.others)), key=ot.__getitem__)
            inside = order[:cut]
            t["median_inside_quota"] = {d: sorted(T.cols[d][i] for i in inside)[len(inside) // 2] for d in DIMS}
            t["gain_per_dimension"] = _gain(T, me, cut) if t["eligible_now"] else {
                "not_eligible": "base criteria not met (signals / pyramids / combined); the dimensions do not count yet",
                "missing": {k: v for k, v in (("alphaCount", LEVELS[lvl]["alphaCount"] - _num(me.get("alphaCount"))),
                                               ("pyramidCount", LEVELS[lvl]["pyramidCount"] - _num(me.get("pyramidCount"))),
                                               ("max_combined", round(LEVELS[lvl]["combined"] - max_combined(me), 2))) if v > 0}}
            if top_n:
                t["top"] = [{"user": T.others[i].get("user"), "total_rank_sum": ot[i], **{d: T.others[i].get(d) for d in DIMS}}
                            for i in order[:top_n]]
        out["tiers"][lvl] = t
    return out


def _gain(T: "Tier", me: Dict[str, Any], cut: int) -> Dict[str, Any]:
    """For each dimension alone: the least value (among values other users hold, beaten strictly) that brings `me`
    inside the quota. Position never worsens as one dimension improves, so a binary search over the candidates works.
    None = no single-dimension change is enough."""
    if T.place(me)["position"] <= cut:
        return {"already_inside": True}
    out = {}
    for d in DIMS:
        cur = _num(me.get(d)); hi = d in HIGHER
        cands = sorted({v for v in T.cols[d] if (v > cur if hi else v < cur)}, reverse=not hi)   # least change first
        eps = 1e-6 if hi else -1e-6
        ok = lambda v: T.place({**me, d: v + eps})["position"] <= cut
        if not cands or not ok(cands[-1]):
            out[d] = {"now": me.get(d), "needed_to_enter_quota": None}; continue
        lo, up = 0, len(cands) - 1
        while lo < up:
            mid = (lo + up) // 2
            if ok(cands[mid]): up = mid
            else: lo = mid + 1
        v = cands[lo]
        out[d] = {"now": me.get(d), "needed_to_enter_quota": v, "note": "beat users holding this value"}
    return out
