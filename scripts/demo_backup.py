"""Real-time local smoke test for ComplianceGate AI (mock LLM or live Anthropic API).

1. Clean invoice → retries past a simulated 503, auto-approves, posts idempotently.

2. Split-invoice / high-risk invoice → pauses in PENDING_HITL in SQLite.

3. Human HITL review & resume → approves with a mandatory reason_code, posts to ERP, and verifies the audit trail.
"""

import json
import os
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 1. Load the environment variables (only instantiate Anthropic client when key is set)
load_dotenv()
model = os.getenv("CLAUDE_MODEL", "claude-haiku-4-5")
client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY")) if os.getenv("ANTHROPIC_API_KEY") else None

from src.agent.orchestrator import ComplianceOrchestrator
from src.agent.tools import ComplianceTools
from src.guardrails.policy_engine import PolicyEngine
from src.hitl.cli import cmd_audit, cmd_list, cmd_review
from src.hitl.store import HITLStore
from src.legacy_erp.mock_erp import MockLegacyERP


def make_llm_callable(payload: dict):
    """Use live Claude API if ANTHROPIC_API_KEY is set; otherwise return deterministic JSON."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raw = json.dumps(payload)
        return lambda _prompt: raw

    # Optional real-API path (install `anthropic` if using this branch)
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)

    def _call(prompt: str) -> str:
        msg = client.messages.create(
            model=os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6"),
            max_tokens=1024,
            system="Return ONLY valid JSON matching the requested invoice schema.",
            messages=[{"role": "user", "content": prompt}],
        )
        return msg.content[0].text

    return _call


def main() -> None:
    db_path = "demo_compliancegate.db"
    if Path(db_path).exists():
        Path(db_path).unlink()

    # Inject 1 transient 503 so you can observe retry recovery in real time.
    erp = MockLegacyERP(fail_first_n_calls=1)
    tools = ComplianceTools(erp)
    store = HITLStore(db_path=db_path)
    orchestrator = ComplianceOrchestrator(tools=tools, policy_engine=PolicyEngine(), hitl_store=store)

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

    # 2. Split-invoice fraud -> PENDING_HITL
    risky_payload = {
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
    res_risky = orchestrator.process_invoice_text(
        raw_text="INV-202 Acme Cloud Corp PO-1001 total 3000",
        llm_call=make_llm_callable(risky_payload),
        recent_vendor_invoices=[{"vendor_name": "Acme Cloud Corp", "total": 2500.00}],
    )
    print("Risky outcome:", res_risky.status, res_risky.policy.violations)

    # 3. Inspect queue, resolve via HITL, and print audit log
    print("\n--- Pending HITL Queue ---")
    cmd_list(store)

    print("\n--- Resolving INV-202 ---")
    cmd_review(
        orchestrator=orchestrator,
        invoice_id="INV-202",
        reviewer="finance.lead",
        decision="APPROVED",
        reason_code="CFO_SPLIT_WAIVER",
    )

    print("\n--- Audit Log for INV-202 ---")
    cmd_audit(store, invoice_id="INV-202")


if __name__ == "__main__":
    main()
