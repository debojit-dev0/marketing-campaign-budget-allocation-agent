"""Deterministic evidence engine: cutoff-safe metrics + constrained allocation."""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

from .data import Dataset


def r2(x: float | None, nd: int = 2):
    """Round like the reference outputs (Python round on the float quotient)."""
    if x is None:
        return None
    v = round(float(x), nd)
    return int(v) if v == int(v) and nd == 0 else v


def num(v):
    v = float(v)
    return int(v) if v == int(v) else v


def wilson(k: int, n: int, z: float = 1.96):
    if not n:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


@dataclass
class DeliveryEvidence:
    delivery: dict
    outcome: dict | None = None          # chosen outcome report row (<= as_of)
    outcome_status: str = "unavailable"  # confirmed | pending | unavailable
    outcome_count: int | None = None
    funnel: dict = field(default_factory=dict)
    secondary: dict | None = None
    sec_status: str = "unavailable"
    sec_num: int | None = None
    sec_den: int | None = None
    pending_secondary: dict | None = None  # report visible at cutoff that settles later


def pick_latest(rows: list[dict], as_of: str) -> dict | None:
    vis = [r for r in rows if r["reported_on"] <= as_of]
    if not vis:
        return None
    # latest report date; prefer settled (non-null) over pending on same day
    vis.sort(key=lambda r: (r["reported_on"], r.get("settles_on") is None))
    return vis[-1]


class CaseEvidence:
    def __init__(self, ds: Dataset, req: dict):
        self.ds, self.req = ds, req
        self.as_of = req["as_of"]
        self.case_id = req["case_id"]
        self.scopes = {s["scope_id"]: s for s in ds.scopes(self.case_id)}
        dl = ds.deliveries(list(self.scopes))
        self.deliveries = [d for d in dl if d["delivery_date"] <= self.as_of]
        self.future_deliveries = [d for d in dl if d["delivery_date"] > self.as_of]
        ids = [d["delivery_id"] for d in self.deliveries]
        outs = defaultdict(list)
        for o in ds.outcome_reports(ids):
            outs[o["delivery_id"]].append(o)
        secs = defaultdict(list)
        for s in ds.secondary_reports(ids):
            secs[s["delivery_id"]].append(s)
        self._secs = secs
        self.ads = {a["ad_id"]: a for a in ds.ads_for_campaign(req["campaign_id"])}
        ev = {}
        for d in self.deliveries:
            e = DeliveryEvidence(delivery=d)
            rows = outs.get(d["delivery_id"], [])
            for r in rows:
                if r["stage"] == "funnel" and r["reported_on"] <= self.as_of:
                    e.funnel[r["event"]] = r["count"]
            succ = [r for r in rows if r["event"] == req["success_event"]]
            pick = pick_latest(succ, self.as_of)
            if pick:
                e.outcome = pick
                if pick["count"] is None:
                    e.outcome_status = "pending"
                else:
                    e.outcome_status, e.outcome_count = "confirmed", pick["count"]
            srows = [r for r in secs.get(d["delivery_id"], []) if r["metric"] == req["secondary_metric"]]
            sp = pick_latest(srows, self.as_of)
            if sp:
                e.secondary = sp
                if sp["numerator"] is None:
                    e.sec_status = "pending"
                    e.pending_secondary = sp
                else:
                    e.sec_status, e.sec_num, e.sec_den = "confirmed", sp["numerator"], sp["denominator"]
            ev[d["delivery_id"]] = e
        self.ev = ev
        self.limits = self._current_limits()

    # ---- ad-level limits visible at cutoff ---------------------------
    def _current_limits(self) -> dict[tuple[str, str], dict]:
        by = defaultdict(list)
        for l in self.ds.ad_limits(list(self.scopes)):
            if l["reported_on"] <= self.as_of and l["effective_on"] <= self.as_of:
                by[(l["scope_id"], l["ad_id"])].append(l)
        out = {}
        for k, rows in by.items():
            rows.sort(key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))
            out[k] = rows[-1]
        return out

    # ---- pooled per (ad, scope) -------------------------------------
    def cells(self) -> dict[tuple[str, str], dict]:
        cells: dict[tuple[str, str], dict] = {}
        for e in self.ev.values():
            d = e.delivery
            c = cells.setdefault((d["ad_id"], d["scope_id"]), {"ad_id": d["ad_id"], "scope_id": d["scope_id"], "evs": []})
            c["evs"].append(e)
        for c in cells.values():
            evs = c["evs"]
            c["spend"] = sum(e.delivery["spend_usd"] for e in evs)
            c["impressions"] = sum(e.delivery["impressions"] for e in evs)
            c["clicks"] = sum(e.delivery["clicks"] for e in evs)
            if evs and all(e.outcome_status == "confirmed" for e in evs):
                c["out_status"], c["outcomes"] = "confirmed", sum(e.outcome_count for e in evs)
            elif any(e.outcome_status == "pending" for e in evs):
                c["out_status"], c["outcomes"] = "pending", None
            else:
                c["out_status"], c["outcomes"] = "unavailable", None
            if evs and all(e.sec_status == "confirmed" for e in evs):
                n = sum(e.sec_num for e in evs)
                dn = sum(e.sec_den for e in evs)
                c["sec_status"], c["sec_num"], c["sec_den"] = "confirmed", n, dn
                c["sec_value"] = (n / dn * 100) if dn else None
                if not dn:
                    c["sec_status"] = "unavailable"
            elif any(e.sec_status == "pending" for e in evs):
                c["sec_status"], c["sec_value"], c["sec_num"], c["sec_den"] = "pending", None, None, None
            else:
                c["sec_status"], c["sec_value"], c["sec_num"], c["sec_den"] = "unavailable", None, None, None
            c["cpo"] = (c["spend"] / c["outcomes"]) if c["outcomes"] else None
            c["ad_source"] = (self.ads.get(c["ad_id"]) or {}).get("ad_source")
        return cells

    def meets(self, c: dict) -> bool | None:
        if c["sec_status"] != "confirmed" or c["sec_value"] is None:
            return None
        lim = float(self.req["secondary_limit_pct"])
        op = self.req["secondary_operator"]
        v = c["sec_value"]
        return v <= lim + 1e-9 if op == "<=" else v >= lim - 1e-9

    def zero_gate(self, c: dict, metric: str) -> bool | None:
        """True if every delivery in the cell has a settled zero count for ``metric``.

        None when any delivery lacks a settled report at the cutoff.
        """
        res = True
        for e in c["evs"]:
            rows = [r for r in self._secs.get(e.delivery["delivery_id"], []) if r["metric"] == metric]
            pick = pick_latest(rows, self.as_of)
            if pick is None or pick["numerator"] is None:
                return None
            if pick["numerator"] != 0:
                res = False
        return res

    def cap_for(self, ad_id: str, scope_id: str) -> float | None:
        s = self.scopes[scope_id]
        caps = []
        if s.get("max_spend_usd") is not None:
            caps.append(float(s["max_spend_usd"]))
        l = self.limits.get((scope_id, ad_id))
        if l and l.get("max_spend_usd") is not None:
            caps.append(float(l["max_spend_usd"]))
        return min(caps) if caps else None


def greedy_allocate(budget: float, candidates: list[dict], scope_caps: dict[str, float | None]):
    """Rank by value-per-dollar (descending) and fill up to cell/scope caps.

    For separable linear value-per-dollar objectives with box constraints and
    one budget row this greedy fill is the exact LP optimum.
    """
    remaining = round(budget, 2)
    scope_left = {k: (None if v is None else float(v)) for k, v in scope_caps.items()}
    allocs = []
    for c in sorted(candidates, key=lambda x: (-x["score"], x["ad_id"], x["scope_id"])):
        if remaining <= 0:
            break
        room = remaining
        if c["cap"] is not None:
            room = min(room, c["cap"])
        sl = scope_left.get(c["scope_id"])
        if sl is not None:
            room = min(room, sl)
        room = math.floor(room * 100 + 1e-6) / 100
        if room <= 0:
            continue
        allocs.append({"ad_id": c["ad_id"], "scope_id": c["scope_id"], "amount": room, "cell": c.get("cell", c)})
        remaining = round(remaining - room, 2)
        if sl is not None:
            scope_left[c["scope_id"]] = round(sl - room, 2)
    return allocs, remaining
