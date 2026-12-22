"""Deterministic compliance guardrails for PO matching, spend caps, AML, and split fraud."""

from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher
from src.ingestion.schemas import Invoice


@dataclass
class PolicyResult:
    """Outcome of deterministic policy evaluation."""

    decision: str  # "AUTO_APPROVE" or "HITL_REVIEW"
    risk_score: float
    violations: list[str] = field(default_factory=list)


class PolicyEngine:
    """Evaluates invoices against finance thresholds and sanctions rules."""

    AUTO_APPROVE_LIMIT = Decimal("5000.00")
    FUZZY_SANCTION_THRESHOLD = 0.78

    def evaluate(
        self,
        invoice: Invoice,
        po_record: dict,
        aml_watchlist: list[str],
        recent_vendor_invoices: list[dict],
    ) -> PolicyResult:
        """Return AUTO_APPROVE only when all PO, spend, AML, and fraud checks pass."""
        violations: list[str] = []

        # 1. Verify PO exists, is open, and covers the invoice total.
        if po_record.get("status") != "OPEN":
            violations.append(f"INVALID_PO: {invoice.po_number} is {po_record.get('status')}")
        elif Decimal(po_record["max_amt"]) < invoice.total:
            violations.append(
                f"PO_EXCEEDED: Invoice {invoice.total} > PO max {po_record['max_amt']}"
            )

        # 2. Route invoices above the $5,000 auto-approval cap to human review.
        if invoice.total > self.AUTO_APPROVE_LIMIT:
            violations.append(f"HIGH_VALUE: {invoice.total} exceeds ${self.AUTO_APPROVE_LIMIT}")

        # 3. Screen vendor names with fuzzy matching to catch typos/aliases.
        for sanctioned_name in aml_watchlist:
            ratio = SequenceMatcher(
                None, invoice.vendor_name.lower(), sanctioned_name.lower()
            ).ratio()
            if ratio >= self.FUZZY_SANCTION_THRESHOLD:
                violations.append(
                    f"SANCTIONS_MATCH: '{invoice.vendor_name}' ~ '{sanctioned_name}' ({ratio:.2f})"
                )

        # 4. Flag split-invoice patterns where prior + current invoices breach $5,000.
        recent_total = sum(
            Decimal(str(r["total"]))
            for r in recent_vendor_invoices
            if r["vendor_name"].lower() == invoice.vendor_name.lower()
        )
        if recent_vendor_invoices and (recent_total + invoice.total) > self.AUTO_APPROVE_LIMIT:
            if invoice.total <= self.AUTO_APPROVE_LIMIT:
                violations.append(
                    f"SPLIT_INVOICE_FRAUD: cumulative {recent_total + invoice.total} "
                    f"> ${self.AUTO_APPROVE_LIMIT}"
                )

        if violations:
            return PolicyResult(
                decision="HITL_REVIEW",
                risk_score=min(1.0, 0.4 + 0.3 * len(violations)),
                violations=violations,
            )
        return PolicyResult(decision="AUTO_APPROVE", risk_score=0.0, violations=[])
