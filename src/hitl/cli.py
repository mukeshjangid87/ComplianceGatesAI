"""Interactive CLI for inspecting PENDING_HITL invoices, resolving them, and viewing audits.

Operator sequence: inspect pending items (`list`), check `audit_log` (`audit`)
before any replay, then resolve with a non-empty `reason_code` (`review`).
"""

import argparse
from decimal import Decimal, InvalidOperation
import json
from typing import Optional

from src.agent.orchestrator import ComplianceOrchestrator
from src.agent.tools import ComplianceTools
from src.guardrails.policy_engine import PolicyEngine
from src.hitl.store import HITLStore
from src.legacy_erp.mock_erp import MockLegacyERP

ALLOWED_DECISIONS = frozenset({"APPROVED", "REJECTED"})


def _build_orchestrator(db_path: str, fail_first_n: int = 0) -> ComplianceOrchestrator:
    """Wire default mock ERP, tools, policy engine, and SQLite HITL store."""
    erp = MockLegacyERP(fail_first_n_calls=fail_first_n)
    tools = ComplianceTools(erp)
    policy = PolicyEngine()
    store = HITLStore(db_path=db_path)
    return ComplianceOrchestrator(tools=tools, policy_engine=policy, hitl_store=store)


def _require_non_empty(value: str, field_name: str) -> str:
    """Validate and normalize required non-empty CLI/API string fields."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} is required and must be non-empty.")
    return cleaned


def _parse_amount(raw_total: object) -> Decimal:
    """Parse monetary totals with Decimal to avoid float precision drift."""
    try:
        return Decimal(str(raw_total if raw_total is not None else "0"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid invoice total in payload_json: {raw_total!r}") from exc


def cmd_list(store: HITLStore) -> None:
    """Print all invoices currently awaiting human review."""
    rows = store.conn.execute(
        """
        SELECT invoice_id, violations_json, status, created_at
        FROM hitl_queue
        WHERE status = 'PENDING_HITL'
        ORDER BY created_at ASC
        """
    ).fetchall()

    if not rows:
        print("No invoices pending HITL review.")
        return

    for invoice_id, violations_json, status, created_at in rows:
        violations = json.loads(violations_json)
        print(f"[{status}] {invoice_id} (queued {created_at}) -> {', '.join(violations)}")


def cmd_review(
    orchestrator: ComplianceOrchestrator,
    invoice_id: str,
    reviewer: str,
    decision: str,
    reason_code: str,
) -> None:
    """Approve or reject a queued invoice with a mandatory reason code and resume."""
    clean_invoice_id = _require_non_empty(invoice_id, "invoice_id")
    clean_reviewer = _require_non_empty(reviewer, "reviewer")
    clean_reason_code = _require_non_empty(reason_code, "reason_code")
    clean_decision = _require_non_empty(decision, "decision").upper()
    if clean_decision not in ALLOWED_DECISIONS:
        raise ValueError(f"Unsupported HITL decision: {decision!r}")

    row = orchestrator.hitl_store.conn.execute(
        "SELECT payload_json, status FROM hitl_queue WHERE invoice_id = ?",
        (clean_invoice_id,),
    ).fetchone()
    if not row:
        raise SystemExit(f"Invoice {clean_invoice_id} not found in hitl_queue.")

    payload_json, status = row
    if status != "PENDING_HITL":
        raise SystemExit(
            f"Invoice {clean_invoice_id} is in state {status}; expected PENDING_HITL."
        )

    payload = json.loads(payload_json)
    amount = _parse_amount(payload.get("total", "0"))
    erp_resp = orchestrator.resume_after_hitl(
        invoice_id=clean_invoice_id,
        reviewer=clean_reviewer,
        decision=clean_decision,
        reason_code=clean_reason_code,
        amount=amount,
        po_number=payload.get("po_number"),
    )
    print(f"Resolved {clean_invoice_id} as {clean_decision} (reason={clean_reason_code}).")
    if erp_resp:
        print(f"ERP response: {erp_resp}")


def cmd_audit(store: HITLStore, invoice_id: Optional[str] = None) -> None:
    """Display immutable audit log entries, optionally filtered by invoice ID."""
    if invoice_id is not None:
        clean_invoice_id = _require_non_empty(invoice_id, "invoice_id")
        rows = store.conn.execute(
            """
            SELECT timestamp, invoice_id, actor, action, reason_code, details_json
            FROM audit_log
            WHERE invoice_id = ?
            ORDER BY id ASC
            """,
            (clean_invoice_id,),
        ).fetchall()
    else:
        rows = store.conn.execute(
            """
            SELECT timestamp, invoice_id, actor, action, reason_code, details_json
            FROM audit_log
            ORDER BY id ASC
            """
        ).fetchall()

    for ts, inv_id, actor, action, reason, details in rows:
        print(f"{ts} | {inv_id} | {actor} | {action} | {reason} | {details}")


def _close_store_quietly(store: Optional[HITLStore]) -> None:
    """Close SQLite connection if the store exposes one."""
    if store is None:
        return
    close_fn = getattr(store, "close", None)
    if callable(close_fn):
        close_fn()
        return
    conn = getattr(store, "conn", None)
    if conn is not None:
        conn.close()


def main() -> None:
    """Parse CLI subcommands for HITL queue management."""
    parser = argparse.ArgumentParser(description="ComplianceGate AI HITL Review CLI")
    parser.add_argument("--db", default="compliancegate.db", help="Path to SQLite DB")

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="List PENDING_HITL invoices")

    review_p = subparsers.add_parser("review", help="Approve or reject a queued invoice")
    review_p.add_argument("--invoice-id", required=True)
    review_p.add_argument("--reviewer", required=True)
    review_p.add_argument("--decision", required=True, choices=["APPROVED", "REJECTED"])
    review_p.add_argument("--reason-code", required=True)

    audit_p = subparsers.add_parser("audit", help="Show immutable audit log entries")
    audit_p.add_argument("--invoice-id", default=None)

    args = parser.parse_args()
    store: Optional[HITLStore] = None
    orchestrator: Optional[ComplianceOrchestrator] = None

    try:
        if args.command == "list":
            store = HITLStore(db_path=args.db)
            cmd_list(store)
        elif args.command == "review":
            orchestrator = _build_orchestrator(db_path=args.db)
            cmd_review(
                orchestrator=orchestrator,
                invoice_id=args.invoice_id,
                reviewer=args.reviewer,
                decision=args.decision,
                reason_code=args.reason_code,
            )
        elif args.command == "audit":
            store = HITLStore(db_path=args.db)
            cmd_audit(store=store, invoice_id=args.invoice_id)
    finally:
        if orchestrator is not None:
            _close_store_quietly(orchestrator.hitl_store)
        _close_store_quietly(store)


if __name__ == "__main__":
    main()