"""Real-time local smoke test for ComplianceGate AI (mock LLM or live Anthropic API).

1. Clean invoice -> retries past a simulated 503, auto-approves, posts idempotently.
2. Split-invoice fraud -> pauses in PENDING_HITL, approves with reason_code, posts to ERP.
3. Fuzzy sanctions match -> pauses in PENDING_HITL, rejects with reason_code, skips ERP post.
4. Missing PO (PO-9999) -> pauses in PENDING_HITL, inspects queue & audit trail.
"""

import json
import os
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

from src.agent.orchestrator import ComplianceOrchestrator
from src.agent.tools import ComplianceTools
from src.guardrails.policy_engine import PolicyEngine
from src.hitl.cli import cmd_audit, cmd_list, cmd_review
from src.hitl.store import HITLStore
from src.legacy_erp.mock_erp import MockLegacyERP

DEFAULT_MODEL = "claude-haiku-4-5"


def make_llm_callable(payload: dict) -> Callable[[str], str]:
    """Use live Claude API if ANTHROPIC_API_KEY is set; otherwise return deterministic JSON."""
    api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if not api_key:
        raw = json.dumps(payload)
        return lambda _prompt: raw

    # Lazy import so offline/mock runs work even if `anthropic` is not installed.
    from anthropic import Anthropic

    model = os.getenv("CLAUDE_MODEL", DEFAULT_MODEL)
    client = Anthropic(api_key=api_key)

    def _call(prompt: str) -> str:
        msg = client.messages.create(
            model=model,
            max_tokens=1024,
            system="Return ONLY valid JSON matching the requested invoice schema.",
            messages=[{"role": "user", "content": prompt}],
        )
        text_parts = [
            block.text
            for block in getattr(msg, "content", [])
            if getattr(block, "type", None) == "text"
        ]
        return "\n".join(text_parts).strip()

    return _call


def main() -> None:
    load_dotenv()

    db_path = "demo_compliancegate.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()

    # Inject 1 transient 503 so you can observe retry recovery in real time.
    erp = MockLegacyERP(fail_first_n_calls=1)
    tools = ComplianceTools(erp)
    store = HITLStore(db_path=db_path)
    orchestrator = ComplianceOrchestrator(
        tools=tools,
        policy_engine=PolicyEngine(),
        hitl_store=store,
    )

    try:
        # 1. Clean invoice -> AUTO_POSTED
        clean_payload = {
            "invoice_id": "INV-201",
            "vendor_name": "Acme Cloud Corp",
            "po_number": "PO-1001",
            "invoice_date": "2026-12-21",
            "subtotal": "2000.00",
            "tax": "200.00",
            "total": "2200.00",
            "line_items": [],
            "handwritten_notes": None,
        }
        res_clean = orchestrator.process_invoice_text(
            raw_text="INV-201 Acme Cloud Corp PO-1001 subtotal 2000 tax 200 total 2200",
            llm_call=make_llm_callable(clean_payload),
        )
        print("Clean outcome:", res_clean.status, res_clean.erp_response)

        # 2. Split-invoice fraud -> PENDING_HITL -> APPROVED + ERP post
        split_payload = {
            "invoice_id": "INV-202",
            "vendor_name": "Acme Cloud Corp",
            "po_number": "PO-1001",
            "invoice_date": "2026-12-21",
            "subtotal": "3000.00",
            "tax": "0.00",
            "total": "3000.00",
            "line_items": [],
            "handwritten_notes": "Split bill #2",
        }
        res_split = orchestrator.process_invoice_text(
            raw_text="INV-202 Acme Cloud Corp PO-1001 total 3000",
            llm_call=make_llm_callable(split_payload),
            recent_vendor_invoices=[{"vendor_name": "Acme Cloud Corp", "total": "2500.00"}],
        )
        print("Split outcome:", res_split.status, res_split.policy.violations)

        print("\n--- Resolving INV-202 (APPROVED) ---")
        cmd_review(
            orchestrator=orchestrator,
            invoice_id="INV-202",
            reviewer="finance.lead",
            decision="APPROVED",
            reason_code="CFO_SPLIT_WAIVER",
        )
        print("\n--- Audit Log for INV-202 ---")
        cmd_audit(store, invoice_id="INV-202")

        # 3. Fuzzy sanctions match -> PENDING_HITL -> REJECTED (no ERP post)
        sanctions_payload = {
            "invoice_id": "INV-203",
            "vendor_name": "Baltic Shadow Tradng LLC",
            "po_number": "PO-1002",
            "invoice_date": "2026-12-21",
            "subtotal": "1000.00",
            "tax": "0.00",
            "total": "1000.00",
            "line_items": [],
            "handwritten_notes": None,
        }
        res_sanctions = orchestrator.process_invoice_text(
            raw_text="INV-203 Baltic Shadow Tradng LLC PO-1002 total 1000",
            llm_call=make_llm_callable(sanctions_payload),
        )
        print("\nSanctions outcome:", res_sanctions.status, res_sanctions.policy.violations)

        print("\n--- Resolving INV-203 (REJECTED) ---")
        cmd_review(
            orchestrator=orchestrator,
            invoice_id="INV-203",
            reviewer="compliance.officer",
            decision="REJECTED",
            reason_code="SANCTIONS_NEAR_MATCH",
        )
        print("\n--- Audit Log for INV-203 ---")
        cmd_audit(store, invoice_id="INV-203")

        # 4. Missing PO -> PENDING_HITL (left queued for CLI inspection)
        missing_po_payload = {
            "invoice_id": "INV-204",
            "vendor_name": "Acme Cloud Corp",
            "po_number": "PO-9999",
            "invoice_date": "2026-12-21",
            "subtotal": "500.00",
            "tax": "50.00",
            "total": "550.00",
            "line_items": [],
            "handwritten_notes": None,
        }
        res_missing_po = orchestrator.process_invoice_text(
            raw_text="INV-204 Acme Cloud Corp PO-9999 subtotal 500 tax 50 total 550",
            llm_call=make_llm_callable(missing_po_payload),
        )
        print("\nMissing PO outcome:", res_missing_po.status, res_missing_po.policy.violations)

        print("\n--- Pending HITL Queue ---")
        cmd_list(store)

        print("\n--- Audit Log for INV-204 ---")
        cmd_audit(store, invoice_id="INV-204")
    finally:
        store.close()

if __name__ == "__main__":
    main()
