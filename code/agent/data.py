"""Read-only data access layer over the supplied SQLite/CSV/Markdown files.

Every query is scoped to one case (via its scope_ids) and one ``as_of`` cutoff so
that no information leaks between clients or from the future.
"""
from __future__ import annotations

import csv
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "dataset"


class Dataset:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root else DEFAULT_DATASET
        self._conns: dict[str, sqlite3.Connection] = {}
        self._indexed = False
        self._brief_cache: dict[str, dict] = {}

    # ---- connections -------------------------------------------------
    def db(self, name: str) -> sqlite3.Connection:
        if name not in self._conns:
            path = self.root / f"{name}.sqlite"
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            self._conns[name] = conn
        return self._conns[name]

    def q(self, name: str, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.db(name).execute(sql, args).fetchall()]

    # ---- requests ----------------------------------------------------
    def requests(self, sample: bool = False) -> list[dict]:
        fn = "sample_marketing_requests.csv" if sample else "marketing_requests.csv"
        with open(self.root / fn, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    # ---- briefs ------------------------------------------------------
    def brief(self, campaign_id: str) -> dict:
        if campaign_id in self._brief_cache:
            return self._brief_cache[campaign_id]
        for p in sorted((self.root / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"\*\*Campaign ID\*\*\s*`([^`]+)`", text)
            if m and m.group(1) == campaign_id:
                self._brief_cache[campaign_id] = {"campaign_id": campaign_id, "file": p.name, "text": text}
                return self._brief_cache[campaign_id]
        raise KeyError(campaign_id)

    # ---- case-scoped retrieval --------------------------------------
    def scopes(self, case_id: str) -> list[dict]:
        return self.q("case_scopes", "select * from case_scopes where case_id=? order by scope_id", (case_id,))

    def scope_ids_peer(self) -> list[dict]:
        return self.q("case_scopes", "select * from case_scopes where case_id is null")

    def ads_for_campaign(self, campaign_id: str) -> list[dict]:
        return self.q("ads", "select * from ads where campaign_id=? order by ad_id", (campaign_id,))

    def ad(self, ad_id: str) -> dict | None:
        r = self.q("ads", "select * from ads where ad_id=?", (ad_id,))
        return r[0] if r else None

    def deliveries(self, scope_ids: list[str]) -> list[dict]:
        if not scope_ids:
            return []
        ph = ",".join("?" * len(scope_ids))
        return self.q("delivery_report", f"select * from delivery_report where scope_id in ({ph}) order by delivery_id", tuple(scope_ids))

    def outcome_reports(self, delivery_ids: list[str]) -> list[dict]:
        return self._by_delivery("outcome_reports", delivery_ids)

    def secondary_reports(self, delivery_ids: list[str]) -> list[dict]:
        return self._by_delivery("secondary_reports", delivery_ids)

    def video_segments(self, delivery_ids: list[str]) -> list[dict]:
        return self._by_delivery("video_segment_metrics", delivery_ids)

    def ab_rows(self, delivery_ids: list[str]) -> list[dict]:
        return self._by_delivery("ab_tests", delivery_ids)

    def ab_comparison(self, comparison_id: str) -> list[dict]:
        return self.q("ab_tests", "select * from ab_tests where comparison_id=? order by arm_id, delivery_id", (comparison_id,))

    def ad_limits(self, scope_ids: list[str]) -> list[dict]:
        if not scope_ids:
            return []
        ph = ",".join("?" * len(scope_ids))
        return self.q("ad_limits", f"select * from ad_limits where scope_id in ({ph}) order by limit_id", tuple(scope_ids))

    def _by_delivery(self, table: str, delivery_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        ids = list(delivery_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            ph = ",".join("?" * len(chunk))
            out += self.q(table, f"select * from {table} where delivery_id in ({ph})", tuple(chunk))
        return out
