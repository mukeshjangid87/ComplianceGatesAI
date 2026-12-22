# DECISIONS.md — Architecture Decision Record

**Title:** Deterministic Schema Validation, In-Process Tool Boundaries, and Eval-Driven Guardrails  
**Status:** Accepted  
**Date:** 2026-12-21  
**Author:** Mukesh Jangid  

## Context
ComplianceGate AI validates invoices and expenses before they mutate an ERP. In finance workflows, silent schema drift, unreviewed mutations, or ambiguous retry state can cause duplicate payments, policy bypasses, or incomplete audit trails.

## Decisions

### 1. Enforce Pydantic v2 Schema & Decimal Reconciliation
- **Decision:** Validate extracted payloads with Pydantic v2 (`Invoice`, `LineItem` in `src/ingestion/schemas.py`) and deterministic `Decimal` reconciliation (`subtotal + tax == total`) before routing or posting, paired with retry prompts in `extract_invoice_with_retry`.
- **Why:** Prompt instructions alone do not prevent missing keys, type drift, floating-point rounding bugs, or arithmetic mismatches.
- **Caveats & Status:** Provider-level `strict: true` / grammar-constrained tool flags are **not** used in this codebase and are not claimed as implemented; evaluating constrained decoding remains future work.

### 2. Isolate Lookups & Screening from ERP Mutations (No MCP)
- **Decision:** Keep PO lookups (`lookup_po`) and AML watchlist reads (`fetch_aml_watchlist`) separate from approval writes (`post_approval`) inside in-process `ComplianceTools` (`src/agent/tools.py`) over `MockLegacyERP` (`src/legacy_erp/mock_erp.py`). MCP is not used.
- **Why:** Separating read/screening calls from idempotent ERP writes limits blast radius during `503` retries and keeps human sign-off (`APPROVED`) distinct from downstream execution (`HITL_ERP_POSTED`) in `audit_log`.
- **Trade-offs & Caveats:** Adds extra orchestration steps and explicit HITL resume handling; `hitl_queue` uses `INSERT OR REPLACE` on `enqueue`, so concurrent writes require DB-level locking/transactions in production.

### 3. Eval-Driven Verification & Early Runtime Issues
- **Observed failures & drift:**
  1. **Module / packaging resolution:** Running without editable install (`pip install -e .`) or `PYTHONPATH=.` caused import errors; `RUN.md` also references a non-existent `src.evals.run_evals` module instead of `src.evals.evals`.
  2. **Environment & SDK startup coupling:** Malformed `.env` lines trigger `python-dotenv` warnings, and `scripts/demo_realtime.py` initializes `Anthropic()` at module load prior to checking mock vs. live mode.
  3. **Documentation & scorecard drift:** `README.md` had an unclosed code fence, malformed clone URL, and repeated scorecard appends from `src/evals/evals.py`.
- **Mitigations & verification:** Verified `src/evals/evals.py` (`N=3` deterministic golden cases: 100.0% extraction/reconciliation, 100.0% PO-before-decision ordering, 2/2 policy violations caught). In this sandbox, `pytest` and `anthropic` were not installed, so `tests/test_compliancegate.py` and `scripts/demo_realtime.py` require local `.venv` execution to confirm.

## Consequences
- **Positive:** Accurate ADR reflecting actual code boundaries, clear audit-event separation (`PAUSED_FOR_HITL`, `APPROVED`, `HITL_ERP_POSTED`), and repeatable offline eval checks.
- **Production gaps:** Replace SQLite/mock ERP with transactional Postgres + outbox, add auth/RBAC and immutable/WORM audit export, decouple SDK client instantiation in `demo_realtime.py`, make scorecard updates idempotent, and expand evals beyond `N=3` (OCR noise, FX, adversarial cases).
