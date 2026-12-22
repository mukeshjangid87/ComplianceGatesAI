"""End-to-end compliance orchestrator connecting extraction, ERP tools, policy, and HITL."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Optional

from src.agent.tools import ComplianceTools
from src.guardrails.policy_engine import PolicyEngine, PolicyResult
from src.hitl.store import HITLStore
from src.ingestion.extractor import extract_invoice_with_retry
from src.ingestion.schemas import Invoice


@dataclass
class CheckoutOutcome:
    """Result of processing a single invoice through ComplianceGate AI."""

    invoice_id: str
    status: str  # "AUTO_POSTED", "PENDING_HITL", or "ALREADY_POSTED"
    policy: PolicyResult
    erp_response: Optional[dict] = None


class ComplianceOrchestrator:
    """Coordinates invoice extraction, legacy ERP lookups, policy gates, and HITL pauses."""

    def __init__(
        self,
        tools: ComplianceTools,
        policy_engine: PolicyEngine,
        hitl_store: HITLStore,
    ):
        self.tools = tools
        self.policy_engine = policy_engine
        self.hitl_store = hitl_store

    def process_invoice_text(
        self,
        raw_text: str,
        llm_call: Callable[[str], str],
        recent_vendor_invoices: Optional[list[dict]] = None,
    ) -> CheckoutOutcome:
        """Extract, verify, evaluate policy, and either post to ERP or enqueue for HITL."""
        recent_invoices = recent_vendor_invoices or []

        # 1. Extract structured invoice and reconcile subtotal + tax == total.
        invoice: Invoice = extract_invoice_with_retry(raw_text, llm_call=llm_call)

        # 2. Query legacy ERP/AML tools before making any approval decision.
        po_record = self.tools.lookup_po(invoice.po_number or "")
        aml_watchlist = self.tools.fetch_aml_watchlist()

        # 3. Evaluate deterministic guardrails (PO cap, >$5k limit, AML, split fraud).
        policy = self.policy_engine.evaluate(
            invoice=invoice,
            po_record=po_record,
            aml_watchlist=aml_watchlist,
            recent_vendor_invoices=recent_invoices,
        )

        # 4. Route high-risk or policy-violating invoices to SQLite HITL queue.
        if policy.decision != "AUTO_APPROVE":
            payload = {
                "invoice_id": invoice.invoice_id,
                "vendor_name": invoice.vendor_name,
                "po_number": invoice.po_number,
                "total": str(invoice.total),
                "po_record": po_record,
            }
            self.hitl_store.enqueue(
                invoice_id=invoice.invoice_id,
                payload=payload,
                violations=policy.violations,
            )
            return CheckoutOutcome(
                invoice_id=invoice.invoice_id,
                status="PENDING_HITL",
                policy=policy,
            )

        # 5. Post low-risk invoices idempotently so 503 retries cannot double-pay.
        idempotency_key = f"idem-{invoice.invoice_id}-{invoice.po_number or 'NO_PO'}"
        erp_resp = self.tools.post_approval(
            invoice_id=invoice.invoice_id,
            amount=invoice.total,
            idempotency_key=idempotency_key,
        )
        action = (
            "ALREADY_POSTED"
            if erp_resp.get("status") == "ALREADY_POSTED"
            else "AUTO_APPROVED_AND_POSTED"
        )
        self.hitl_store.append_audit(
            invoice_id=invoice.invoice_id,
            actor="SYSTEM",
            action=action,
            reason_code="POLICY_PASS",
            details=erp_resp,
        )

        status = "ALREADY_POSTED" if action == "ALREADY_POSTED" else "AUTO_POSTED"
        return CheckoutOutcome(
            invoice_id=invoice.invoice_id,
            status=status,
            policy=policy,
            erp_response=erp_resp,
        )

    def resume_after_hitl(
        self,
        invoice_id: str,
        reviewer: str,
        decision: str,
        reason_code: str,
        amount: Decimal,
        po_number: Optional[str] = None,
    ) -> Optional[dict]:
        """Record a human HITL decision and, if approved, post idempotently to ERP."""
        normalized_decision = decision.strip().upper()
        cleaned_reason = reason_code.strip()
        if not cleaned_reason:
            raise ValueError("reason_code is required to resolve a HITL item.")

        # Persist human decision + mandatory reason code to queue and audit log.
        self.hitl_store.resolve(
            invoice_id=invoice_id,
            reviewer=reviewer.strip(),
            decision=normalized_decision,
            reason_code=cleaned_reason,
        )

        if normalized_decision != "APPROVED":
            return None

        idempotency_key = f"hitl-{invoice_id}-{po_number or 'NO_PO'}"
        erp_resp = self.tools.post_approval(
            invoice_id=invoice_id,
            amount=amount,
            idempotency_key=idempotency_key,
        )
        action = (
            "HITL_ALREADY_POSTED"
            if erp_resp.get("status") == "ALREADY_POSTED"
            else "HITL_ERP_POSTED"
        )
        self.hitl_store.append_audit(
            invoice_id=invoice_id,
            actor=reviewer.strip(),
            action=action,
            reason_code=cleaned_reason,
            details=erp_resp,
        )
        return erp_resp