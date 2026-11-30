"""Persistent report snapshots and delivery progress in the existing SQLite database."""
import json
import sqlite3
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS report_delivery (
    kind TEXT NOT NULL, period TEXT NOT NULL, chat_id INTEGER NOT NULL,
    parts TEXT NOT NULL, next_part INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(kind, period, chat_id)
)
"""


def latest_monthly_time(now: datetime) -> datetime:
    due = now.replace(day=1, hour=10, minute=0, second=0, microsecond=0)
    return due if due <= now else (due - timedelta(days=1)).replace(day=1)


class ReportDelivery:
    def __init__(self, path):
        self.path = path
        with sqlite3.connect(path) as db:
            db.execute(SCHEMA)

    def get(self, kind, period, chat_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT parts, next_part FROM report_delivery "
                             "WHERE kind=? AND period=? AND chat_id=?",
                             (kind, period, chat_id)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def save(self, kind, period, chat_id, parts):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT OR IGNORE INTO report_delivery(kind, period, chat_id, parts) "
                       "VALUES (?, ?, ?, ?)", (kind, period, chat_id, json.dumps(parts, ensure_ascii=False)))

    def advance(self, kind, period, chat_id, index):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE report_delivery SET next_part=? WHERE kind=? AND period=? "
                       "AND chat_id=? AND next_part=?", (index + 1, kind, period, chat_id, index))
