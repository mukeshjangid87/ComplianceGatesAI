"""SQLite-backed HITL review queue and append-only audit log."""

from decimal import Decimal
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any


def _json_default(value: Any) -> Any:
    """Serialize Decimal values as exact strings for JSON storage."""
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


class HITLStore:
    """Persists paused invoices for human review and records every state transition."""

    def __init__(self, db_path: str = "compliancegate.db"):
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        """Create queue and audit tables if they do not already exist."""
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS hitl_queue (
                invoice_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                violations_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                details_json TEXT NOT NULL,
                timestamp TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self.conn.close()

    def enqueue(self, invoice_id: str, payload: dict, violations: list[str]) -> None:
        """Pause an invoice in PENDING_HITL and log the initial exception."""
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO hitl_queue (invoice_id, payload_json, violations_json, status, created_at)
            VALUES (?, ?, ?, 'PENDING_HITL', ?)
            """,
            (
                invoice_id,
                json.dumps(payload, default=_json_default),
                json.dumps(violations, default=_json_default),
                now,
            ),
        )
        self.append_audit(
            invoice_id, "SYSTEM", "PAUSED_FOR_HITL", "POLICY_FLAG", {"violations": violations}
        )
        self.conn.commit()

    def resolve(self, invoice_id: str, reviewer: str, decision: str, reason_code: str) -> None:
        """Resume a queued invoice with an explicit approval/rejection and reason code."""
        if decision not in {"APPROVED", "REJECTED"}:
            raise ValueError("Decision must be APPROVED or REJECTED")
        if not reason_code.strip():
            raise ValueError("Mandatory reason_code is required")
        self.conn.execute(
            "UPDATE hitl_queue SET status = ? WHERE invoice_id = ?",
            (decision, invoice_id),
        )
        self.append_audit(invoice_id, reviewer, decision, reason_code, {"source": "HITL_CLI"})
        self.conn.commit()

    def append_audit(
        self, invoice_id: str, actor: str, action: str, reason_code: str, details: dict
    ) -> None:
        """Append an immutable audit record in UTC ISO-8601 format."""
        self.conn.execute(
            """
            INSERT INTO audit_log (invoice_id, actor, action, reason_code, details_json, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                invoice_id,
                actor,
                action,
                reason_code,
                json.dumps(details, default=_json_default),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.conn.commit()