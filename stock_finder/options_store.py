"""Isolated SQLite store for Options Decision Intelligence and Expert Performance tracking."""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS expert_calls (
    call_uid TEXT PRIMARY KEY,
    discovered_day TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    published_at TEXT NOT NULL,
    publisher TEXT NOT NULL,
    expert TEXT NOT NULL,
    source_url TEXT NOT NULL,
    underlying TEXT NOT NULL,
    opt_type TEXT NOT NULL,
    strike REAL NOT NULL,
    expiry TEXT NOT NULL,
    entry_price REAL NOT NULL,
    target REAL NOT NULL,
    stop_loss REAL NOT NULL,
    rationale TEXT NOT NULL,
    scope TEXT NOT NULL,
    action_verdict TEXT NOT NULL,
    quant_filter_status TEXT NOT NULL,
    quant_regime TEXT,
    quant_score REAL,
    planned_risk_inr REAL,
    max_possible_loss_inr REAL,
    lot_size INTEGER,
    filter_reasons TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rejected_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    publisher TEXT NOT NULL,
    source_url TEXT NOT NULL,
    title TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quant_recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    group_name TEXT NOT NULL,
    underlying TEXT NOT NULL,
    opt_type TEXT,
    strike REAL,
    expiry TEXT,
    instrument_key TEXT,
    verdict TEXT NOT NULL,
    regime TEXT NOT NULL,
    score REAL NOT NULL,
    entry_price REAL,
    target REAL,
    stop_loss REAL,
    lot_size INTEGER,
    planned_risk_inr REAL,
    max_possible_loss_inr REAL,
    rationale TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS call_outcomes (
    outcome_key TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    group_name TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    expert TEXT NOT NULL,
    underlying TEXT NOT NULL,
    opt_type TEXT NOT NULL,
    strike REAL NOT NULL,
    expiry TEXT NOT NULL,
    regime TEXT NOT NULL,
    actionable INTEGER NOT NULL,
    entry_reachable INTEGER NOT NULL,
    planned_entry REAL,
    exit_price REAL,
    outcome_status TEXT NOT NULL,
    lot_size INTEGER NOT NULL,
    gross_pnl_inr REAL NOT NULL,
    charges_inr REAL NOT NULL,
    net_pnl_inr REAL NOT NULL,
    evaluated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS options_report_delivery (
    kind TEXT NOT NULL,
    day TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    parts TEXT NOT NULL,
    next_part INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, day, chat_id)
);
"""


def make_call_uid(
    publisher: str,
    underlying: str,
    expiry: str,
    strike: float,
    opt_type: str,
    published_day: str,
) -> str:
    """Stable deduplication key for an expert option recommendation."""
    raw = f"{publisher.strip().lower()}|{underlying.upper()}|{expiry}|{strike:.2f}|{opt_type.upper()}|{published_day}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class ExpertPerformanceRow:
    expert: str
    regime: str
    total_calls: int
    reachable_calls: int
    wins: int
    losses: int
    net_pnl_inr: float
    expectancy_inr: float
    profit_factor: float | None
    reliability_label: str


@dataclass(frozen=True)
class GroupComparisonRow:
    group_name: str
    total_evaluated: int
    reachable_count: int
    wins: int
    losses: int
    gross_pnl_inr: float
    net_pnl_inr: float
    expectancy_inr: float
    profit_factor: float | None


class OptionsIntelStore:
    """Separate SQLite repository for options discovery, quant evaluations, and 3-group outcomes."""

    def __init__(self, path: str) -> None:
        self.path = path
        with sqlite3.connect(self.path) as db:
            db.executescript(SCHEMA)

    def daily_realized_loss_inr(self, day: date) -> float:
        """Sum of negative net P&L realized on `day` for actionable NIFTY outcomes."""
        with sqlite3.connect(self.path) as db:
            row = db.execute(
                """SELECT COALESCE(SUM(CASE WHEN net_pnl_inr < 0 THEN -net_pnl_inr ELSE 0 END), 0.0)
                   FROM call_outcomes
                   WHERE day=? AND actionable=1 AND underlying='NIFTY'""",
                (day.isoformat(),),
            ).fetchone()
        return float(row[0] if row else 0.0)

    def record_expert_call(self, row: dict) -> bool:
        """Insert a unique validated expert call. Returns True if newly inserted."""
        with sqlite3.connect(self.path) as db:
            cur = db.execute(
                """INSERT OR IGNORE INTO expert_calls (
                    call_uid, discovered_day, discovered_at, published_at, publisher, expert,
                    source_url, underlying, opt_type, strike, expiry, entry_price, target,
                    stop_loss, rationale, scope, action_verdict, quant_filter_status,
                    quant_regime, quant_score, planned_risk_inr, max_possible_loss_inr,
                    lot_size, filter_reasons
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    row["call_uid"],
                    row["discovered_day"],
                    row["discovered_at"],
                    row["published_at"],
                    row["publisher"],
                    row["expert"],
                    row["source_url"],
                    row["underlying"],
                    row["opt_type"],
                    row["strike"],
                    row["expiry"],
                    row["entry_price"],
                    row["target"],
                    row["stop_loss"],
                    row["rationale"],
                    row["scope"],
                    row["action_verdict"],
                    row["quant_filter_status"],
                    row.get("quant_regime"),
                    row.get("quant_score"),
                    row.get("planned_risk_inr"),
                    row.get("max_possible_loss_inr"),
                    row.get("lot_size"),
                    row.get("filter_reasons", ""),
                ),
            )
            return cur.rowcount > 0

    def record_rejection(
        self, day: date, checked_at: datetime, publisher: str, source_url: str, title: str, reason: str
    ) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO rejected_calls (day, checked_at, publisher, source_url, title, reason) "
                "VALUES (?,?,?,?,?,?)",
                (day.isoformat(), checked_at.isoformat(), publisher, source_url, title[:300], reason),
            )

    def record_quant_recommendation(self, row: dict) -> int:
        with sqlite3.connect(self.path) as db:
            cur = db.execute(
                """INSERT INTO quant_recommendations (
                    day, created_at, group_name, underlying, opt_type, strike, expiry,
                    instrument_key, verdict, regime, score, entry_price, target, stop_loss,
                    lot_size, planned_risk_inr, max_possible_loss_inr, rationale
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    row["day"],
                    row["created_at"],
                    row["group_name"],
                    row["underlying"],
                    row.get("opt_type"),
                    row.get("strike"),
                    row.get("expiry"),
                    row.get("instrument_key"),
                    row["verdict"],
                    row["regime"],
                    row["score"],
                    row.get("entry_price"),
                    row.get("target"),
                    row.get("stop_loss"),
                    row.get("lot_size"),
                    row.get("planned_risk_inr"),
                    row.get("max_possible_loss_inr"),
                    row["rationale"],
                ),
            )
            return int(cur.lastrowid)

    def record_outcome(self, row: dict) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute(
                """INSERT OR REPLACE INTO call_outcomes (
                    outcome_key, day, group_name, ref_id, expert, underlying, opt_type, strike,
                    expiry, regime, actionable, entry_reachable, planned_entry, exit_price,
                    outcome_status, lot_size, gross_pnl_inr, charges_inr, net_pnl_inr, evaluated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    row["outcome_key"],
                    row["day"],
                    row["group_name"],
                    row["ref_id"],
                    row["expert"],
                    row["underlying"],
                    row["opt_type"],
                    row["strike"],
                    row["expiry"],
                    row["regime"],
                    int(bool(row["actionable"])),
                    int(bool(row["entry_reachable"])),
                    row.get("planned_entry"),
                    row.get("exit_price"),
                    row["outcome_status"],
                    int(row["lot_size"]),
                    float(row["gross_pnl_inr"]),
                    float(row["charges_inr"]),
                    float(row["net_pnl_inr"]),
                    row["evaluated_at"],
                ),
            )

    def calls_for_day(self, day: date) -> list[dict]:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM expert_calls WHERE discovered_day=? ORDER BY published_at, call_uid",
                (day.isoformat(),),
            ).fetchall()
        return [dict(r) for r in rows]

    def quant_for_day(self, day: date) -> list[dict]:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM quant_recommendations WHERE day=? ORDER BY id",
                (day.isoformat(),),
            ).fetchall()
        return [dict(r) for r in rows]

    def rejection_counts(self, day: date) -> dict[str, int]:
        with sqlite3.connect(self.path) as db:
            rows = db.execute(
                "SELECT reason, COUNT(*) FROM rejected_calls WHERE day=? GROUP BY reason ORDER BY COUNT(*) DESC",
                (day.isoformat(),),
            ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def expert_reliability_rankings(self, regime: str | None = None, min_sample: int = 5) -> list[ExpertPerformanceRow]:
        """Rank experts solely by observed historical outcomes; label small samples UNESTABLISHED."""
        where = "WHERE group_name='EXPERT_ORIGINAL'" + (" AND regime=?" if regime else "")
        params = (regime,) if regime else ()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                f"SELECT expert, regime, entry_reachable, net_pnl_inr FROM call_outcomes {where}",
                params,
            ).fetchall()
        grouped: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for r in rows:
            key = (str(r["expert"]), str(r["regime"]) if regime else "ALL")
            grouped.setdefault(key, []).append(r)

        out: list[ExpertPerformanceRow] = []
        for (exp, reg), items in grouped.items():
            reach = [float(x["net_pnl_inr"]) for x in items if x["entry_reachable"]]
            wins = sum(1 for p in reach if p > 0)
            losses = sum(1 for p in reach if p <= 0)
            gw = sum(p for p in reach if p > 0)
            gl = abs(sum(p for p in reach if p <= 0))
            pf = (gw / gl) if gl > 0 else (None if gw == 0 else float("inf"))
            net = sum(reach)
            exp_val = (net / len(reach)) if reach else 0.0
            if len(reach) < min_sample:
                label = f"UNESTABLISHED ({len(reach)}/{min_sample} sample)"
            elif exp_val > 0 and (pf or 0.0) >= 1.5:
                label = "OUTPERFORMING"
            elif exp_val > 0:
                label = "MARGINAL_POSITIVE"
            else:
                label = "NEGATIVE_EXPECTANCY"
            out.append(
                ExpertPerformanceRow(
                    expert=exp,
                    regime=reg,
                    total_calls=len(items),
                    reachable_calls=len(reach),
                    wins=wins,
                    losses=losses,
                    net_pnl_inr=round(net, 2),
                    expectancy_inr=round(exp_val, 2),
                    profit_factor=round(pf, 2) if pf is not None and pf != float("inf") else pf,
                    reliability_label=label,
                )
            )
        out.sort(key=lambda r: (-(r.reachable_calls >= min_sample), -r.expectancy_inr, r.expert))
        return out

    def compare_three_groups(self, day: date | None = None) -> list[GroupComparisonRow]:
        """Compare EXPERT_ORIGINAL vs STOCK_PICKER_FILTERED vs INDEPENDENT_QUANT outcomes."""
        where = "WHERE day=?" if day else ""
        params = (day.isoformat(),) if day else ()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                f"SELECT group_name, entry_reachable, gross_pnl_inr, net_pnl_inr FROM call_outcomes {where}",
                params,
            ).fetchall()
        by_group: dict[str, list[sqlite3.Row]] = {
            "EXPERT_ORIGINAL": [],
            "STOCK_PICKER_FILTERED": [],
            "INDEPENDENT_QUANT": [],
        }
        for r in rows:
            by_group.setdefault(str(r["group_name"]), []).append(r)

        out: list[GroupComparisonRow] = []
        for gname in ("EXPERT_ORIGINAL", "STOCK_PICKER_FILTERED", "INDEPENDENT_QUANT"):
            items = by_group.get(gname, [])
            reach = [x for x in items if x["entry_reachable"]]
            nets = [float(x["net_pnl_inr"]) for x in reach]
            gross = sum(float(x["gross_pnl_inr"]) for x in reach)
            wins = sum(1 for p in nets if p > 0)
            losses = sum(1 for p in nets if p <= 0)
            gw = sum(p for p in nets if p > 0)
            gl = abs(sum(p for p in nets if p <= 0))
            pf = round(gw / gl, 2) if gl > 0 else (None if gw == 0 else float("inf"))
            net = sum(nets)
            out.append(
                GroupComparisonRow(
                    group_name=gname,
                    total_evaluated=len(items),
                    reachable_count=len(reach),
                    wins=wins,
                    losses=losses,
                    gross_pnl_inr=round(gross, 2),
                    net_pnl_inr=round(net, 2),
                    expectancy_inr=round(net / len(reach), 2) if reach else 0.0,
                    profit_factor=pf,
                )
            )
        return out
