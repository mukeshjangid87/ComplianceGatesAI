"""Deterministic unit and integration tests for ComplianceGate AI."""

import json
from decimal import Decimal
import pytest
from pydantic import ValidationError

from src.agent.orchestrator import ComplianceOrchestrator
from src.agent.tools import ComplianceTools
from src.guardrails.policy_engine import PolicyEngine
from src.hitl.cli import _require_non_empty
from src.hitl.store import HITLStore
from src.ingestion.extractor import extract_invoice_with_retry
from src.ingestion.schemas import Invoice
from src.legacy_erp.mock_erp import MockLegacyERP


def _make_invoice(
    total: str = "1000.00",
    vendor: str = "Acme Cloud Corp",
    po: str = "PO-1001",
    invoice_id: str = "INV-001",
) -> Invoice:
    """Helper to build a reconciled Invoice fixture."""
    amt = Decimal(total)
    return Invoice(
        invoice_id=invoice_id,
        vendor_name=vendor,
        po_number=po,
        invoice_date="2026-12-10",
        subtotal=amt,
        tax=Decimal("0.00"),
        total=amt,
    )


def test_extractor_retries_on_math_mismatch():
    """Verify the extractor feeds reconciliation errors back and succeeds on retry."""
    responses = iter(
        [
            json.dumps(
                {
                    "invoice_id": "INV-9",
                    "vendor_name": "Acme Cloud Corp",
                    "po_number": "PO-1001",
                    "invoice_date": "2026-12-01",
                    "subtotal": "100.00",
                    "tax": "10.00",
                    "total": "150.00",  # Intentionally wrong
                }
            ),
            json.dumps(
                {
                    "invoice_id": "INV-9",
                    "vendor_name": "Acme Cloud Corp",
                    "po_number": "PO-1001",
                    "invoice_date": "2026-12-01",
                    "subtotal": "100.00",
                    "tax": "10.00",
                    "total": "110.00",
                }
            ),
        ]
    )

    inv = extract_invoice_with_retry("raw", lambda _prompt: next(responses), max_retries=1)
    assert inv.total == Decimal("110.00")


def test_extractor_strips_markdown_fences_and_retries_empty_response():
    """Verify fence stripping and empty-response retry recovery."""
    fenced_valid = "```json\n" + json.dumps(
        {
            "invoice_id": "INV-FENCE",
            "vendor_name": "Acme Cloud Corp",
            "po_number": "PO-1001",
            "invoice_date": "2026-12-01",
            "subtotal": "100.00",
            "tax": "10.00",
            "total": "110.00",
        }
    ) + "\n```"
    responses = iter(["   ", fenced_valid])

    inv = extract_invoice_with_retry("raw", lambda _prompt: next(responses), max_retries=1)
    assert inv.invoice_id == "INV-FENCE"
    assert inv.total == Decimal("110.00")


def test_extractor_raises_after_retry_exhaustion():
    """Confirm ValueError is raised when all retry attempts remain invalid."""
    with pytest.raises(ValueError, match="Extraction failed after 2 attempts"):
        extract_invoice_with_retry("raw", lambda _prompt: "", max_retries=1)


def test_invoice_validator_rejects_unreconciled_totals():
    """Confirm direct Invoice construction rejects subtotal + tax != total."""
    with pytest.raises(ValidationError):
        Invoice(
            invoice_id="INV-BAD",
            vendor_name="Acme Cloud Corp",
            po_number="PO-1001",
            invoice_date="2026-12-01",
            subtotal=Decimal("50.00"),
            tax=Decimal("5.00"),
            total=Decimal("60.00"),
        )


def test_tools_retry_503_and_enforce_idempotency():
    """Verify backoff recovers from 503s and duplicate idempotency keys do not double-post."""
    erp = MockLegacyERP(fail_first_n_calls=2)
    tools = ComplianceTools(erp)

    po = tools.lookup_po("PO-1001")
    assert po["status"] == "OPEN"

    first_post = tools.post_approval("INV-001", Decimal("1000.00"), "idem-inv-001")
    second_post = tools.post_approval("INV-001", Decimal("1000.00"), "idem-inv-001")

    assert first_post["status"] == "POSTED"
    assert first_post["amount"] == "1000.00"
    assert second_post["status"] == "ALREADY_POSTED"
    assert first_post["erp_ref"] == second_post["erp_ref"]


def test_policy_engine_catches_high_value_split_fraud_and_sanctions():
    """Verify deterministic rules catch >$5k, split-invoice fraud, and fuzzy AML matches."""
    engine = PolicyEngine()
    watchlist = ["Baltic Shadow Trading LLC"]
    open_po = {"status": "OPEN", "max_amt": "20000.00"}

    high_res = engine.evaluate(_make_invoice(total="6000.00"), open_po, watchlist, [])
    assert high_res.decision == "HITL_REVIEW"

    split_res = engine.evaluate(
        _make_invoice(total="2500.00"),
        open_po,
        watchlist,
        [{"vendor_name": "Acme Cloud Corp", "total": "3000.00"}],
    )
    assert split_res.decision == "HITL_REVIEW"

    aml_res = engine.evaluate(
        _make_invoice(total="500.00", vendor="Baltic Shadow Tradng LLC"),
        open_po,
        watchlist,
        [],
    )
    assert aml_res.decision == "HITL_REVIEW"


def test_policy_engine_po_edge_cases_and_exact_thresholds():
    """Verify missing/closed POs, PO cap breach, and exact $5,000.00 boundary."""
    engine = PolicyEngine()
    watchlist: list[str] = []

    assert engine.evaluate(_make_invoice(total="100.00"), {"status": "NOT_FOUND"}, watchlist, []).decision == "HITL_REVIEW"
    assert engine.evaluate(_make_invoice(total="100.00"), {"status": "CLOSED", "max_amt": "5000.00"}, watchlist, []).decision == "HITL_REVIEW"
    assert engine.evaluate(_make_invoice(total="4600.00"), {"status": "OPEN", "max_amt": "4500.00"}, watchlist, []).decision == "HITL_REVIEW"

    # Exactly at $5,000.00 auto-approves; $5,000.01 routes to HITL
    assert engine.evaluate(_make_invoice(total="5000.00"), {"status": "OPEN", "max_amt": "5000.00"}, watchlist, []).decision == "AUTO_APPROVE"
    assert engine.evaluate(_make_invoice(total="5000.01"), {"status": "OPEN", "max_amt": "6000.00"}, watchlist, []).decision == "HITL_REVIEW"


def test_hitl_enqueue_requires_reason_code_and_logs_audit(tmp_path):
    """Verify HITL resolution requires a reason code and appends to audit_log."""
    db_file = tmp_path / "hitl.db"
    store = HITLStore(str(db_file))
    try:
        store.enqueue("INV-500", {"total": Decimal("7500.00")}, ["HIGH_VALUE"])

        with pytest.raises(ValueError, match="reason_code"):
            store.resolve("INV-500", "jane.finance", "APPROVED", "   ")

        store.resolve("INV-500", "jane.finance", "APPROVED", "PO_AMENDED_BY_CFO")

        rows = store.conn.execute(
            "SELECT action, reason_code FROM audit_log WHERE invoice_id = 'INV-500' ORDER BY id"
        ).fetchall()
        assert [r[0] for r in rows] == ["PAUSED_FOR_HITL", "APPROVED"]
        assert rows[-1][1] == "PO_AMENDED_BY_CFO"
    finally:
        store.close()


def test_orchestrator_rejected_hitl_does_not_post_and_resume_is_idempotent(tmp_path):
    """Verify REJECTED skips ERP posting and APPROVED replay returns ALREADY_POSTED."""
    db_file = tmp_path / "orch.db"
    erp = MockLegacyERP(fail_first_n_calls=0)
    tools = ComplianceTools(erp)
    store = HITLStore(str(db_file))
    orchestrator = ComplianceOrchestrator(tools=tools, policy_engine=PolicyEngine(), hitl_store=store)

    try:
        store.enqueue("INV-REJ", {"total": "6000.00", "po_number": "PO-1002"}, ["HIGH_VALUE"])
        rej_resp = orchestrator.resume_after_hitl(
            invoice_id="INV-REJ",
            reviewer="finance.lead",
            decision="REJECTED",
            reason_code="DUPLICATE_VENDOR_BILL",
            amount=Decimal("6000.00"),
            po_number="PO-1002",
        )
        assert rej_resp is None
        assert "post_approval:INV-REJ" not in tools.tool_call_log

        store.enqueue("INV-APP", {"total": "6000.00", "po_number": "PO-1002"}, ["HIGH_VALUE"])
        first = orchestrator.resume_after_hitl(
            invoice_id="INV-APP",
            reviewer="finance.lead",
            decision="APPROVED",
            reason_code="CFO_APPROVED",
            amount=Decimal("6000.00"),
            po_number="PO-1002",
        )
        second = orchestrator.resume_after_hitl(
            invoice_id="INV-APP",
            reviewer="finance.lead",
            decision="APPROVED",
            reason_code="CFO_REPLAY",
            amount=Decimal("6000.00"),
            po_number="PO-1002",
        )
        assert first is not None and first["status"] == "POSTED"
        assert second is not None and second["status"] == "ALREADY_POSTED"
    finally:
        store.close()


def test_cli_require_non_empty_rejects_blank():
    """Confirm CLI helper rejects empty or whitespace-only identifiers."""
    with pytest.raises(ValueError, match="reviewer"):
        _require_non_empty("   ", "reviewer")
    assert _require_non_empty("  alice  ", "reviewer") == "alice"
