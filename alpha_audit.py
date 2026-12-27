"""Robustness audit: evidence an alpha must earn before it may enter the pool.

Why this exists
---------------
The pool gates used to be point checks: one Sharpe, one production correlation.
Robustness lived in a free-text note written by whoever added the alpha. That
let vR1XEj9r in: "7/8 neighbours pass" was true for Sharpe, but production
correlation passed only at one narrow setting and its gate carried no return
information. A note cannot be checked, so the evidence is now machine-made and
bound to the exact expression and settings.

Design
------
Every numeric literal is found by parsing the expression, so none can be skipped.
Perturbations and placebos are generated, simulated, and judged by the fixed
rules in ``judge``. Rule thresholds are constants so they cannot be tuned per
alpha. Unknown evidence never passes: the outcome is then INCOMPLETE.

This module holds the pure logic. ``scripts/robustness_audit.py`` runs the sims.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Rule constants. Changing one changes what "robust" means for every alpha.
# --------------------------------------------------------------------------- #
MAX_SPIKE = 0.15            # base Sharpe minus median neighbour Sharpe
MEDIUM_SHARPE_RATIO = 0.85  # medium neighbours may sit this far below the gate
MIN_GATE_GAP = 0.30         # gated Sharpe minus complement-gate Sharpe
MAX_FILTER_DROP = 0.50      # gated Sharpe minus true-filter Sharpe
MAX_FLIP_RATIO = 0.70       # opposite leg must earn less than this share of base
MIN_LAG1_RATIO = 0.60       # Sharpe kept when the signal is one day older
MIN_OTHER_NEUT_RATIO = 0.60 # best other neutralization relative to base
PC_LIMIT = 0.70
PC_CHECK_ABOVE = 0.60       # below this, production correlation has real headroom
MAX_P_SHARPE_BELOW_1 = 0.10 # block-bootstrap probability
MIN_DROP_YEAR_RATIO = 0.70  # Sharpe without the best year relative to base
MIN_HALF_RATIO = 0.40       # weaker half-sample Sharpe relative to the stronger
MIN_RATIONALE_CHARS = 15
REPORT_MAX_AGE_DAYS = 30

# Windows with a calendar meaning (user rule, 2026-12-27): day, week, month, quarter,
# one to four years. Any other window fails unless it is explained and its test result
# is written down (see window_evidence_key).
MEANINGFUL_WINDOWS = {1, 5, 22, 66, 252, 504, 756, 1008}
# Neighbours to simulate. The points between meaningful windows (10, 44, 126, 1260) only
# test the surroundings: a better score there is no reason to choose them. 1 is left out:
# a one-day mean, rank or z-score is no window at all.
WINDOW_LADDER = [5, 10, 22, 44, 66, 126, 252, 504, 756, 1008, 1260]
DECAY_LADDER = [0, 1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30]
NEUTRALIZATIONS = ["MARKET", "SECTOR", "INDUSTRY", "SUBINDUSTRY", "STATISTICAL", "CROWDING",
                   "REVERSION_AND_MOMENTUM", "SLOW", "FAST", "SLOW_AND_FAST"]
# Operators whose first positional number is a lookback window.
_NON_WINDOW_TS = {"ts_step"}
_WINDOW_FUNCS = {"kth_element", "days_from_last_change", "last_diff_value", "inst_tvr"}
_WINDOW_ARG_NAMES = {"d", "days", "window", "lookback"}


class ParseError(ValueError):
    pass


# --------------------------------------------------------------------------- #
# Expression parsing
# --------------------------------------------------------------------------- #
_TOKEN = re.compile(r"\s*(?:(\d+\.\d*|\.\d+|\d+)|([A-Za-z_][A-Za-z_0-9.]*)|(>=|<=|==|!=|&&|\|\||[><+\-*/?:=(),;]))")


@dataclass
class Tok:
    kind: str
    text: str
    start: int
    end: int


@dataclass
class Node:
    kind: str                      # num | name | call | cmp | bin | neg | cond
    start: int
    end: int
    value: str = ""
    args: List["Node"] = field(default_factory=list)
    arg_names: List[Optional[str]] = field(default_factory=list)


def _tokenize(src: str) -> List[Tok]:
    out: List[Tok] = []
    pos = 0
    while pos < len(src):
        if src[pos:].strip() == "":
            break
        m = _TOKEN.match(src, pos)
        if not m:
            raise ParseError(f"unexpected character at {pos}: {src[pos:pos + 12]!r}")
        for kind, grp in (("num", 1), ("name", 2), ("op", 3)):
            if m.group(grp) is not None:
                out.append(Tok(kind, m.group(grp), m.start(grp), m.end(grp)))
        pos = m.end()
    return out


class _Parser:
    def __init__(self, toks: List[Tok]):
        self.t = toks
        self.i = 0

    def peek(self) -> Optional[Tok]:
        return self.t[self.i] if self.i < len(self.t) else None

    def accept(self, *ops: str) -> Optional[Tok]:
        p = self.peek()
        if p and p.kind == "op" and p.text in ops:
            self.i += 1
            return p
        return None

    def expect(self, op: str) -> Tok:
        got = self.accept(op)
        if not got:
            raise ParseError(f"expected {op!r}, got {self.peek()}")
        return got

    def cond(self) -> Node:
        c = self.binary(0)
        if self.accept("?"):
            a = self.cond()
            self.expect(":")
            b = self.cond()
            return Node("cond", c.start, b.end, args=[c, a, b], arg_names=[None] * 3)
        return c

    LEVELS = [("||",), ("&&",), (">=", "<=", "==", "!=", ">", "<"), ("+", "-"), ("*", "/")]

    def binary(self, level: int) -> Node:
        if level >= len(self.LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while True:
            op = self.accept(*self.LEVELS[level])
            if not op:
                return left
            right = self.binary(level + 1)
            kind = "cmp" if level == 2 else "bin"
            left = Node(kind, left.start, right.end, value=op.text, args=[left, right],
                        arg_names=[None, None])

    def unary(self) -> Node:
        m = self.accept("-")
        if m:
            inner = self.unary()
            return Node("neg", m.start, inner.end, args=[inner], arg_names=[None])
        return self.primary()

    def primary(self) -> Node:
        p = self.peek()
        if p is None:
            raise ParseError("unexpected end of expression")
        if self.accept("("):
            inner = self.cond()
            self.expect(")")
            return inner
        if p.kind == "num":
            self.i += 1
            return Node("num", p.start, p.end, value=p.text)
        if p.kind == "name":
            self.i += 1
            if self.accept("("):
                args: List[Node] = []
                names: List[Optional[str]] = []
                end = p.end
                if not self.accept(")"):
                    while True:
                        name = None
                        nxt = self.peek()
                        after = self.t[self.i + 1] if self.i + 1 < len(self.t) else None
                        if nxt and nxt.kind == "name" and after and after.text == "=":
                            name = nxt.text
                            self.i += 2
                        args.append(self.cond())
                        names.append(name)
                        if self.accept(","):
                            continue
                        end = self.expect(")").end
                        break
                else:
                    end = self.t[self.i - 1].end
                return Node("call", p.start, end, value=p.text, args=args, arg_names=names)
            return Node("name", p.start, p.end, value=p.text)
        raise ParseError(f"unexpected token {p.text!r}")


def parse(src: str) -> List[Node]:
    """Parse ``a = expr; b = expr; final`` into statement expression nodes."""
    toks = _tokenize(src)
    if not toks:
        raise ParseError("empty expression")
    p = _Parser(toks)
    stmts: List[Node] = []
    while p.peek() is not None:
        nxt = p.peek()
        after = p.t[p.i + 1] if p.i + 1 < len(p.t) else None
        if nxt.kind == "name" and after and after.text == "=":
            p.i += 2
        stmts.append(p.cond())
        if not p.accept(";") and p.peek() is not None:
            raise ParseError(f"unexpected token {p.peek().text!r}")
    return stmts


def walk(node: Node) -> List[Node]:
    out = [node]
    for a in node.args:
        out.extend(walk(a))
    return out


def operator_kinds(src: str) -> List[str]:
    kinds = set()
    for stmt in parse(src):
        for n in walk(stmt):
            if n.kind == "call":
                kinds.add(n.value)
            elif n.kind in ("cmp", "bin"):
                kinds.add(n.value)
    return sorted(kinds)


@dataclass
class Param:
    key: str
    role: str       # threshold | window | constant
    text: str
    start: int
    end: int
    context: str
    also: List[Tuple[int, int]] = field(default_factory=list)
    lo: float = 0                  # kth_element needs k <= d, so each bounds the other
    hi: float = math.inf

    @property
    def value(self) -> float:
        return float(self.text)


def extract_params(src: str) -> List[Param]:
    """Every tunable numeric literal. 0, 1 and -1 used as flags are structural."""
    found: List[Tuple[str, Node, Node]] = []

    def visit(n: Node, parent: Optional[Node]) -> None:
        # Later positional numbers are options (lag, return type, factor), not windows.
        first_num = next((i for i, a in enumerate(n.args) if i >= 1 and a.kind == "num"
                          and (i >= len(n.arg_names) or n.arg_names[i] is None)), None)
        kth_k = None               # kth_element(x, d, k): k counts days back as well
        if n.kind == "call" and n.value == "kth_element":
            kth_k = next((i for i, a in enumerate(n.args) if a.kind == "num" and (
                n.arg_names[i] == "k" or (n.arg_names[i] is None and i == 2))), None)
        for i, a in enumerate(n.args):
            if a.kind == "num":
                name = n.arg_names[i] if i < len(n.arg_names) else None
                role = "constant"
                if n.kind == "cmp":
                    role = "threshold"
                elif n.kind == "call":
                    is_ts = n.value.startswith("ts_") and n.value not in _NON_WINDOW_TS
                    if (is_ts or n.value in _WINDOW_FUNCS) and (i == first_num or name in _WINDOW_ARG_NAMES):
                        role = "window"
                    elif i == kth_k and float(a.value) != 1:      # k=1 is just "latest value"
                        role = "window"
                if role == "constant" and float(a.value) in (0.0, 1.0):
                    continue
                found.append((role, a, n))
            elif a.kind == "neg":
                continue      # trade_when(..., -1) and friends are structural flags
            else:
                visit(a, n)

    for stmt in parse(src):
        visit(stmt, None)

    # A subexpression written twice is one choice, so its copies move together.
    params: List[Param] = []
    index: Dict[Tuple[str, str, str], Param] = {}
    for role, node, parent in sorted(found, key=lambda f: f[1].start):
        context = src[parent.start:parent.end]
        tag = (role, node.value, context)
        if tag in index:
            index[tag].also.append((node.start, node.end))
            continue
        index[tag] = Param(f"p{len(params)}", role, node.value, node.start, node.end, context)
        if role == "window" and parent.kind == "call" and parent.value == "kth_element":
            nums = [(name == "k" or i == 2 and name is None, a)
                    for i, (a, name) in enumerate(zip(parent.args, parent.arg_names)) if a.kind == "num"]
            is_k = next(k for k, a in nums if a is node)
            for k, a in nums:
                if is_k and not k:
                    index[tag].hi = float(a.value)
                elif k and not is_k:
                    index[tag].lo = float(a.value)
        params.append(index[tag])
    return params


def splice(src: str, p: Param, new: Any) -> str:
    for start, end in sorted([(p.start, p.end)] + p.also, reverse=True):
        src = src[:start] + str(new) + src[end:]
    return src


def _fmt(x: float) -> str:
    return f"{x:.4f}".rstrip("0").rstrip(".")


def _lagged(code: str, k: int) -> str:
    """Signal k days older. Multi-statement code (`r = ...; expr`) delays only the
    final statement, which is the alpha value; single-statement code is unchanged
    from the old ts_delay(code, k)."""
    parts = [s for s in code.strip().rstrip(";").split(";")]
    if len(parts) == 1:
        return f"ts_delay({code}, {k})"
    head, last = parts[:-1], parts[-1].strip()
    return "; ".join([s.strip() for s in head] + [f"ts_delay({last}, {k})"])


def _neighbours(p: Param) -> List[Tuple[str, str]]:
    """(tier, new literal) pairs. Fine moves must not change the verdict at all."""
    v = p.value
    out: List[Tuple[str, str]] = []
    if p.role == "threshold" and 0 < v < 1:
        for tier, d in (("fine", 0.03), ("medium", 0.05), ("wide", 0.10)):
            for s in (-1, 1):
                q = round(v + s * d, 4)
                if 0 < q < 1:
                    out.append((tier, _fmt(q)))
    elif p.role == "window":
        lower = [w for w in WINDOW_LADDER if p.lo <= w < v]
        upper = [w for w in WINDOW_LADDER if v < w <= p.hi]
        if lower:
            out.append(("medium", str(lower[-1])))
        if upper:
            out.append(("medium", str(upper[0])))
        if len(lower) > 1:
            out.append(("wide", str(lower[-2])))
        if len(upper) > 1:
            out.append(("wide", str(upper[1])))
    else:
        integral = "." not in p.text
        for tier, f in (("medium", 0.8), ("medium", 1.2), ("wide", 0.5), ("wide", 1.5)):
            nv = v * f
            nv = int(round(nv)) if integral else round(nv, 4)
            if nv != v and nv > 0:
                out.append((tier, str(nv) if integral else _fmt(nv)))
    seen, uniq = set(), []
    for item in out:
        if item[1] not in seen:
            seen.add(item[1])
            uniq.append(item)
    return uniq


def _gate_structure(src: str) -> Optional[Dict[str, str]]:
    """Parts of a final ``trade_when(gate, leg, -1)``, if that is the alpha's shape."""
    stmts = parse(src)
    if len(stmts) != 1:
        return None
    top = stmts[0]
    if top.kind != "call" or top.value != "trade_when" or len(top.args) != 3:
        return None
    gate, leg, ext = top.args
    if ext.kind != "neg":
        return None
    out = {"gate": src[gate.start:gate.end], "leg": src[leg.start:leg.end]}
    if gate.kind == "cmp":
        inverse = {">=": "<", ">": "<=", "<=": ">", "<": ">="}.get(gate.value)
        if inverse:
            lhs, rhs = gate.args
            out["complement"] = f"{src[lhs.start:lhs.end]} {inverse} {src[rhs.start:rhs.end]}"
    return out


def _leg_flip(expr: str) -> Optional[str]:
    """Opposite tail of a ``rank(x) <= q`` style long leg."""
    stmts = parse(expr)
    if len(stmts) != 1 or stmts[0].kind != "cmp":
        return None
    n = stmts[0]
    if n.args[1].kind != "num" or n.value not in (">=", "<=", ">", "<"):
        return None
    q = float(n.args[1].value)
    if not 0 < q < 1:
        return None
    op = {">=": "<=", ">": "<", "<=": ">=", "<": ">"}[n.value]
    lhs = n.args[0]
    return f"{expr[lhs.start:lhs.end]} {op} {_fmt(round(1 - q, 4))}"


@dataclass
class Variant:
    vid: str
    tier: str
    group: str
    expr: str
    overrides: Dict[str, Any] = field(default_factory=dict)
    pc_candidate: bool = False


def build_variants(code: str, settings: Dict[str, Any]) -> List[Variant]:
    out: List[Variant] = []
    for p in extract_params(code):
        for tier, lit in _neighbours(p):
            out.append(Variant(f"{p.key}={lit}", tier, p.key, splice(code, p, lit),
                               pc_candidate=tier == "fine" or (tier == "medium" and p.role == "window")))

    decay = int(settings.get("decay") or 0)
    i = DECAY_LADDER.index(decay) if decay in DECAY_LADDER else None
    if i is None:
        below = [d for d in DECAY_LADDER if d < decay]
        above = [d for d in DECAY_LADDER if d > decay]
        near = (below[-1:] + above[:1])
    else:
        near = DECAY_LADDER[max(i - 1, 0):i] + DECAY_LADDER[i + 1:i + 2]
    for d in near:
        out.append(Variant(f"decay={d}", "fine", "decay", code, {"decay": d}))
    if i is not None:
        for d in DECAY_LADDER[max(i - 2, 0):max(i - 1, 0)] + DECAY_LADDER[i + 2:i + 3]:
            out.append(Variant(f"decay={d}", "medium", "decay", code, {"decay": d}))

    trunc = float(settings.get("truncation") or 0.08)
    for t in (round(trunc / 2, 4), round(trunc * 2, 4)):
        out.append(Variant(f"truncation={_fmt(t)}", "medium", "truncation", code, {"truncation": t}))

    flip = "ON" if str(settings.get("maxTrade") or "OFF").upper() == "OFF" else "OFF"
    out.append(Variant(f"maxTrade={flip}", "maxtrade", "maxTrade", code, {"maxTrade": flip}))

    for n in NEUTRALIZATIONS:
        if n != settings.get("neutralization"):
            out.append(Variant(f"neut={n}", "neut", "neutralization", code, {"neutralization": n}))

    for k in (1, 2, 5):
        out.append(Variant(f"lag={k}", "lag", "lag", _lagged(code, k)))

    g = _gate_structure(code)
    if g and g.get("complement"):
        out.append(Variant("gate_complement", "gate", "gate",
                           f"trade_when({g['complement']}, {g['leg']}, -1)"))
        out.append(Variant("gate_true_filter", "gate", "gate",
                           f"trade_when({g['gate']}, {g['leg']}, {g['complement']})"))
        out.append(Variant("gate_volume_placebo", "gate", "gate",
                           f"trade_when(rank(volume) >= 0.5, {g['leg']}, -1)"))
        out.append(Variant("ungated", "gate", "gate", g["leg"]))
        flipped = _leg_flip(g["leg"])
        if flipped:
            out.append(Variant("leg_flip", "placebo", "leg",
                               f"trade_when({g['gate']}, {flipped}, -1)"))
    else:
        flipped = _leg_flip(code)
        if flipped:
            out.append(Variant("leg_flip", "placebo", "leg", flipped))

    # Wrappers added for operator-coverage rules must not be what clears correlation.
    if "vec_norm(" in code:
        out.append(Variant("vec_norm->vec_avg", "wrapper", "wrapper",
                           code.replace("vec_norm(", "vec_avg("), pc_candidate=True))

    seen, uniq = set(), []
    for v in out:
        key = (v.expr, json.dumps(v.overrides, sort_keys=True))
        if key not in seen:
            seen.add(key)
            uniq.append(v)
    return uniq


# --------------------------------------------------------------------------- #
# PnL statistics
# --------------------------------------------------------------------------- #
def pnl_stats(records: Sequence[Sequence[Any]], *, seed: int = 7, block: int = 22,
              n_boot: int = 2000) -> Dict[str, Any]:
    import numpy as np

    dates = [str(r[0]) for r in records]
    cum = np.array([float(r[1] or 0) for r in records])
    ret = np.diff(cum, prepend=cum[0])
    nz = np.nonzero(ret)[0]
    if len(nz) == 0:
        return {"error": "flat pnl"}
    dates, ret = dates[nz[0]:], ret[nz[0]:]

    def sh(x: Any) -> float:
        return float(x.mean() / x.std() * math.sqrt(252)) if x.std() > 0 else 0.0

    years = sorted({d[:4] for d in dates})
    mask = {y: np.array([d[:4] == y for d in dates]) for y in years}
    yearly = {y: round(sh(ret[mask[y]]), 2) for y in years}
    best = max(years, key=lambda y: ret[mask[y]].sum())
    n = len(ret)
    rng = np.random.default_rng(seed)
    boots = []
    for _ in range(n_boot):
        starts = rng.integers(0, max(n - block, 1), size=n // block + 1)
        boots.append(sh(np.concatenate([ret[s:s + block] for s in starts])[:n]))
    boots = np.array(boots)
    top20 = np.argsort(-ret)[:20]
    return {
        "sharpe": round(sh(ret), 2),
        "yearly": yearly,
        "half1": round(sh(ret[: n // 2]), 2),
        "half2": round(sh(ret[n // 2:]), 2),
        "drop_best_year": best,
        "drop_best_year_sharpe": round(sh(ret[~mask[best]]), 2),
        "drop_top20_days_sharpe": round(sh(np.delete(ret, top20)), 2),
        "boot_p05": round(float(np.percentile(boots, 5)), 2),
        "boot_p95": round(float(np.percentile(boots, 95)), 2),
        "p_sharpe_below_1": round(float((boots < 1).mean()), 3),
    }


# --------------------------------------------------------------------------- #
# Judgement
# --------------------------------------------------------------------------- #
def _sh(results: Dict[str, Dict[str, Any]], vid: str) -> Optional[float]:
    r = results.get(vid) or {}
    return r.get("sharpe")


def off_ladder_windows(code: str) -> List[Param]:
    return [p for p in extract_params(code) if p.role == "window" and p.value not in MEANINGFUL_WINDOWS]


def window_evidence_key(p: Param) -> str:
    """Rationale key for the measured results that support an unusual window."""
    return f"{p.key}_evidence"


def required_rationale_keys(code: str) -> List[str]:
    return ([p.key for p in extract_params(code)]
            + [window_evidence_key(p) for p in off_ladder_windows(code)]
            + ["decay", "truncation", "neutralization", "maxTrade"])


def judge(
    code: str,
    settings: Dict[str, Any],
    base: Dict[str, Any],
    results: Dict[str, Dict[str, Any]],
    *,
    variants: Sequence[Variant],
    sharpe_gate: float,
    prod_corr: Optional[float],
    neighbour_pc: Dict[str, Optional[float]],
    pnl: Optional[Dict[str, Any]],
    rationale: Dict[str, str],
    check_pc: bool = False,
) -> Dict[str, Any]:
    """Apply the fixed rules. Rules return True, False, or None (evidence missing)."""
    rules: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []
    base_sh = base["sharpe"]

    def rule(name: str, ok: Optional[bool], detail: str) -> None:
        rules[name] = {"pass": ok, "detail": detail}

    by_tier: Dict[str, List[Variant]] = {}
    for v in variants:
        by_tier.setdefault(v.tier, []).append(v)

    def collect(tier: str) -> Tuple[List[Tuple[str, float]], List[str]]:
        have, miss = [], []
        for v in by_tier.get(tier, []):
            s = _sh(results, v.vid)
            if s is None:
                miss.append(v.vid)
            else:
                have.append((v.vid, s))
        return have, miss

    fine, fine_miss = collect("fine")
    medium, med_miss = collect("medium")

    # A move too small to have economic meaning must not break the alpha.
    cliffs = [f"{k}:{s}" for k, s in fine if s < sharpe_gate]
    rule("no_cliff_fine", None if fine_miss else not cliffs,
         f"fine neighbours below {sharpe_gate}: {cliffs or 'none'}; missing {fine_miss or 'none'}")

    floor = round(sharpe_gate * MEDIUM_SHARPE_RATIO, 3)
    weak = [f"{k}:{s}" for k, s in medium if s < floor]
    rule("no_cliff_medium", None if med_miss else not weak,
         f"medium neighbours below {floor}: {weak or 'none'}; missing {med_miss or 'none'}")

    # The chosen value must sit on a plateau, not on top of its surroundings.
    near = [s for _, s in fine + medium]
    if near:
        spike = round(base_sh - median(near), 3)
        rule("no_spike", spike <= MAX_SPIKE,
             f"base {base_sh} minus median neighbour {median(near)} = {spike} (limit {MAX_SPIKE})")
    else:
        rule("no_spike", None, "no neighbours measured")

    if check_pc:
        # Optional (--with-pc): the slot is too slow to be part of normal admission.
        if prod_corr is None:
            rule("pc_not_knife_edge", None, "own production correlation unknown")
        elif prod_corr >= PC_LIMIT:
            rule("pc_not_knife_edge", False, f"own production correlation {prod_corr} >= {PC_LIMIT}")
        elif prod_corr < PC_CHECK_ABOVE:
            rule("pc_not_knife_edge", True,
                 f"own production correlation {prod_corr} < {PC_CHECK_ABOVE}; headroom makes neighbours moot")
        else:
            wanted = [v.vid for v in variants if v.pc_candidate]
            unknown = [k for k in wanted if neighbour_pc.get(k) is None]
            over = {k: neighbour_pc[k] for k in wanted
                    if neighbour_pc.get(k) is not None and neighbour_pc[k] >= PC_LIMIT}
            if over:
                rule("pc_not_knife_edge", False,
                     f"own {prod_corr}, but neighbours reach the limit: {over}")
            elif unknown:
                rule("pc_not_knife_edge", None, f"neighbour production correlation unknown: {unknown}")
            else:
                rule("pc_not_knife_edge", True, f"own {prod_corr}; neighbours {neighbour_pc}")

    # A gate has to carry information, and has to do what its name claims.
    if _gate_structure(code) and any(v.vid == "gate_complement" for v in variants):
        comp, filt = _sh(results, "gate_complement"), _sh(results, "gate_true_filter")
        if comp is None:
            rule("gate_informative", None, "complement gate not measured")
        else:
            gap = round(base_sh - comp, 3)
            rule("gate_informative", gap >= MIN_GATE_GAP,
                 f"base {base_sh} vs opposite gate {comp}: gap {gap} (need {MIN_GATE_GAP})")
        if filt is None:
            rule("gate_is_a_filter", None, "true filter not measured")
        else:
            drop = round(base_sh - filt, 3)
            rule("gate_is_a_filter", drop <= MAX_FILTER_DROP,
                 f"base {base_sh} vs exiting when gate is off {filt}: drop {drop} (limit {MAX_FILTER_DROP})")

    flip = _sh(results, "leg_flip")
    if any(v.vid == "leg_flip" for v in variants):
        limit = round(base_sh * MAX_FLIP_RATIO, 3)
        rule("leg_direction", None if flip is None else flip < limit,
             f"opposite leg {flip} must stay below {limit}")

    lag1 = _sh(results, "lag=1")
    rule("survives_lag", None if lag1 is None else lag1 >= base_sh * MIN_LAG1_RATIO,
         f"one-day-older signal {lag1} vs base {base_sh} (need {MIN_LAG1_RATIO:.0%})")

    neut, neut_miss = collect("neut")
    if neut:
        best_k, best = max(neut, key=lambda kv: kv[1])
        rule("not_single_neutralization", best >= base_sh * MIN_OTHER_NEUT_RATIO,
             f"best other {best_k}:{best} vs base {base_sh} (need {MIN_OTHER_NEUT_RATIO:.0%})")
        if best < sharpe_gate:
            warnings.append(f"only {settings.get('neutralization')} clears {sharpe_gate}; best other {best_k}:{best}")
    else:
        rule("not_single_neutralization", None, "no other neutralization measured")

    if pnl and not pnl.get("error"):
        yearly = pnl["yearly"]
        last3 = [yearly[y] for y in sorted(yearly)[-3:]]
        rule("recent_years_positive", all(v > 0 for v in last3), f"last three years {last3}")
        rule("bootstrap", pnl["p_sharpe_below_1"] <= MAX_P_SHARPE_BELOW_1,
             f"P(Sharpe<1) {pnl['p_sharpe_below_1']} (limit {MAX_P_SHARPE_BELOW_1}); "
             f"90% range {pnl['boot_p05']}..{pnl['boot_p95']}")
        rule("not_one_year", pnl["drop_best_year_sharpe"] >= base_sh * MIN_DROP_YEAR_RATIO,
             f"without {pnl['drop_best_year']}: {pnl['drop_best_year_sharpe']} (need {MIN_DROP_YEAR_RATIO:.0%} of base)")
        hi, lo = max(pnl["half1"], pnl["half2"]), min(pnl["half1"], pnl["half2"])
        rule("stable_halves", hi > 0 and lo / hi >= MIN_HALF_RATIO, f"half-sample Sharpe {pnl['half1']} / {pnl['half2']}")
    else:
        rule("pnl_analysis", None, "PnL unavailable")

    # Every number needs a stated reason; a value off the ladder needs one all the more.
    missing = [k for k in required_rationale_keys(code)
               if len(str(rationale.get(k) or "").strip()) < MIN_RATIONALE_CHARS]
    rule("every_number_justified", not missing,
         f"missing or too short (<{MIN_RATIONALE_CHARS} chars): {missing or 'none'}")

    # An unusual window needs an explanation, written test numbers, and the measured
    # Sharpe of the meaningful windows on both sides of it.
    unproven, unmeasured = [], []
    for p in off_ladder_windows(code):
        why = str(rationale.get(p.key) or "").strip()
        proof = str(rationale.get(window_evidence_key(p)) or "").strip()
        lacks = []
        if len(why) < MIN_RATIONALE_CHARS:
            lacks.append(f"explanation in {p.key}")
        if len(proof) < MIN_RATIONALE_CHARS or not re.search(r"\d+\.\d+", proof):
            lacks.append(f"measured numbers in {window_evidence_key(p)}")
        if lacks:
            unproven.append(f"{p.key}: window {p.text} lacks {' and '.join(lacks)}")
        tested = [w for w in WINDOW_LADDER if w in MEANINGFUL_WINDOWS and p.lo <= w <= p.hi]
        sides = [w for w in tested if w < p.value][-1:] + [w for w in tested if w > p.value][:1]
        unmeasured += [f"{p.key}={lit}" for lit in sides if _sh(results, f"{p.key}={lit}") is None]
        warnings.append(f"{p.key}: window {p.text} has no calendar meaning; check the written evidence by hand")
    rule("windows_meaningful", False if unproven else (None if unmeasured else True),
         f"allowed {sorted(MEANINGFUL_WINDOWS)}; unproven {unproven or 'none'}; "
         f"adjacent windows not measured {unmeasured or 'none'}")

    table = []
    for p in extract_params(code):
        vals = sorted([(float(v.vid.split('=')[1]), results[v.vid]["sharpe"]) for v in variants
                       if v.group == p.key and results.get(v.vid, {}).get("sharpe") is not None]
                      + [(p.value, base_sh)])
        table.append({"key": p.key, "role": p.role, "value": p.text, "context": p.context,
                      "reason": rationale.get(p.key), "scan": vals})

    failed = [k for k, r in rules.items() if r["pass"] is False]
    unknown = [k for k, r in rules.items() if r["pass"] is None]
    verdict = "FAIL" if failed else ("INCOMPLETE" if unknown else "PASS")
    return {"verdict": verdict, "failed": failed, "unknown": unknown, "rules": rules,
            "warnings": warnings, "numbers": table}


# --------------------------------------------------------------------------- #
# Reports: the only thing the pool trusts
# --------------------------------------------------------------------------- #
def fingerprint(code: Any, decay: Any, neutralization: Any, truncation: Any, max_trade: Any,
                region: Any, universe: Any, delay: Any) -> str:
    blob = json.dumps({"code": str(code or "").strip(), "decay": int(decay or 0),
                       "neutralization": neutralization, "truncation": float(truncation or 0),
                       "max_trade": str(max_trade or "OFF").upper(), "region": region,
                       "universe": universe, "delay": delay}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def report_dir(pool_file: Path) -> Path:
    return Path(pool_file).parent / "robustness"


def gated_regions() -> List[str]:
    raw = os.environ.get("POOL_ROBUSTNESS_REGIONS", "HKG")
    return [r.strip().upper() for r in raw.split(",") if r.strip()]


def write_report(pool_file: Path, alpha_id: str, report: Dict[str, Any]) -> Path:
    directory = report_dir(pool_file)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{alpha_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=1, ensure_ascii=False))
    os.replace(tmp, path)
    return path


def check_report(pool_file: Path, alpha_id: str, summary: Dict[str, Any],
                 now: Optional[datetime] = None) -> Optional[str]:
    """None if the alpha may enter; otherwise why not."""
    path = report_dir(pool_file) / f"{alpha_id}.json"
    if not path.exists():
        return f"no robustness audit on file; run scripts/robustness_audit.py {alpha_id}"
    try:
        rep = json.loads(path.read_text())
    except ValueError:
        return "robustness audit file is unreadable; rerun the audit"
    want = fingerprint(summary.get("code"), summary.get("decay"), summary.get("neutralization"),
                       summary.get("truncation"), summary.get("max_trade"), summary.get("region"),
                       summary.get("universe"), summary.get("delay"))
    if rep.get("fingerprint") != want:
        return "robustness audit was run on a different expression or settings; rerun it"
    if rep.get("verdict") != "PASS":
        return (f"robustness audit verdict {rep.get('verdict')}: "
                f"failed {rep.get('failed')}, unknown {rep.get('unknown')}")
    try:
        at = datetime.fromisoformat(rep["audited_at"])
    except (KeyError, ValueError):
        return "robustness audit has no valid date; rerun it"
    age = ((now or datetime.now(timezone.utc)) - at).days
    if age > REPORT_MAX_AGE_DAYS:
        return f"robustness audit is {age} days old (limit {REPORT_MAX_AGE_DAYS}); rerun it"
    return None
