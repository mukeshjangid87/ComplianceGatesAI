# ComplianceGate AI

Deterministic policy gates, interrupt-and-resume Human-in-the-Loop (HITL) review, and idempotent ERP posting for invoice and expense compliance workflows.

Built with Python 3.10+, Pydantic v2 (`Decimal` monetary reconciliation), SQLite checkpointing, an append-only audit log, and a mock legacy ERP that simulates transient `503` failures. **No MCP is used.**

## Architecture & Guarantees

* **Deterministic Guardrails Over Model Judgment:** Extraction and orchestration are separated from `PolicyEngine`, which enforces PO ceilings, split-invoice totals, and fuzzy sanctions matching.
* **Exact Monetary Math:** Invoices validate `subtotal + tax == total` using `Decimal`—never floating-point arithmetic.
* **Interrupt-and-Resume HITL:** Exceptions pause in `hitl_queue` (`PENDING_HITL`) in SQLite and require a non-empty `reason_code` before resolving.
* **Idempotent ERP Writes:** Approval posts carry a deterministic `idempotency_key` so retries after `503` responses cannot double-post.
* **Append-Only Audit Trail:** Every state transition, reviewer decision, and ERP attempt is recorded in `audit_log`.

## Repository Layout

```text
ComplianceGatesAI/
├── .github/workflows/ci.yml      # Multi-version CI, scorecard drift check, offline demo
├── scripts/
│   └── demo_realtime.py          # 4-invoice offline mock or live Anthropic smoke test
├── src/
│   ├── agent/                    # Orchestrator and ERP/watchlist tool wrappers
│   ├── evals/evals.py            # Golden-dataset runner & README scorecard updater
│   ├── guardrails/policy_engine.py
│   ├── ingestion/                # Pydantic v2 schemas & fence-safe retry extractor
│   ├── hitl/                     # SQLite store, audit log, and CLI helpers
│   └── legacy_erp/mock_erp.py    # Fault-injecting ERP mock (503 + idempotency)
├── .env.example
├── .gitignore
├── DECISIONS.md
├── LICENSE
└── pyproject.toml
```

## Quickstart

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

### Run Tests, Evals, and Offline Demo

```bash
# Unit & integration tests
python -m pytest -v

# Golden-dataset evaluation (updates the marked scorecard block below)
PYTHONPATH=. python -m src.evals.evals

# 4-invoice smoke test: clean auto-post, split approve, sanctions reject, missing PO
PYTHONPATH=. python scripts/demo_realtime.py
```

### Inspect HITL Queue & Audit Log

```bash
# List invoices waiting on human review
PYTHONPATH=. python -m src.hitl.cli --db demo_compliancegate.db list

# View immutable audit log (optionally filter by --invoice-id)
PYTHONPATH=. python -m src.hitl.cli --db demo_compliancegate.db audit
PYTHONPATH=. python -m src.hitl.cli --db demo_compliancegate.db audit --invoice-id INV-202

# Resolve a pending invoice with a mandatory reason code (e.g., INV-204)
PYTHONPATH=. python -m src.hitl.cli --db demo_compliancegate.db review \
  --invoice-id INV-202 \
  --invoice-id INV-204 \
  --reviewer finance.lead \
  --decision REJECTED \
  --reason-code PO_NOT_FOUND 

# Re-resolving an already-handled invoice (e.g., INV-202 in APPROVED) is blocked
PYTHONPATH=. python -m src.hitl.cli --db demo_compliancegate.db review \
  --invoice-id INV-202 \
  --reviewer finance.lead \
  --decision APPROVED \
  --reason-code CFO_SPLIT_WAIVER
```

To enable live Anthropic calls in `scripts/demo_realtime.py`, set `ANTHROPIC_API_KEY` in `.env` (optional `CLAUDE_MODEL`, defaulting to `claude-haiku-4-5`).

<!-- EVAL_SCORECARD_START -->
## ComplianceGate AI — Eval Scorecard

| Metric | Score | Target |
| :--- | :---: | :---: |
| Field Extraction & Reconciliation Accuracy | 100.0% (6/6) | >= 98.0% |
| Tool Call Precision (PO queried before decision) | 100.0% (6/6) | 100.0% |
| Policy Violation Catch Rate (Split + Sanctions + PO) | 100.0% (4/4) | 100.0% |
<!-- EVAL_SCORECARD_END -->

## Failure Modes & Rollback

| Failure Mode | Trigger / Symptom | Guardrail / Behavior | Operator Recovery & Rollback |
| :--- | :--- | :--- | :--- |
| **Transient ERP Outage** | Legacy ERP returns `503` or times out during posting | Bounded retries with deterministic `idempotency_key` prevent duplicate ERP entries | Confirm status in `audit_log` before replaying; reconcile ambiguous timeouts by `idempotency_key` rather than issuing a second invoice |
| **Policy Exception / Split Fraud** | PO ceiling breach, split-invoice aggregation, or fuzzy sanctions match | Routes to `PENDING_HITL` in SQLite; blocks auto-posting | Inspect queue (`list`), resolve via `review` with a non-empty `reason_code`, and verify the transition in `audit_log` |
| **Extraction / Schema Drift** | Noisy OCR, malformed JSON, or `subtotal + tax != total` | Pydantic v2 validation + `Decimal` arithmetic rejects invalid payloads before ERP calls | Re-run with a corrected payload or route to manual intake; never coerce monetary fields to `float` |
| **Live LLM Outage / Quota** | Missing `ANTHROPIC_API_KEY`, rate limits, or model unavailability | `scripts/demo_realtime.py` falls back to deterministic mock JSON when unconfigured | Verify `ANTHROPIC_API_KEY` and `CLAUDE_MODEL`, then re-run offline verification first |
| **Scorecard / Doc Drift** | `README.md` scorecard diverges from `src/evals/evals.py` | CI runs `git diff --exit-code README.md` after evals | Run `PYTHONPATH=. python -m src.evals.evals` and commit the updated marker block |
| **Local DB Corruption / Dirty State** | Stale SQLite lock or leftover `-wal`/`-shm` sidecars after a crash | Local dev store isolates state per DB path | Stop active processes, archive the `.db` file if needed for audit evidence, remove `.db*` sidecars for local resets, and re-run `demo_realtime.py` |

### Safe Replay & Rollback Checklist

1. **Freeze automated retries** during ambiguous ERP incidents.
2. **Read `audit_log` first** for the affected `invoice_id` and `idempotency_key` before replaying.
3. **Resolve HITL items with a documented `reason_code`**; never bypass `PENDING_HITL` via ad-hoc row edits in production.
4. **Reset only local/demo databases** (`*.db`, `*.db-wal`, `*.db-shm`); treat production audit logs as append-only.

## Design Decisions & Scope

* **Decision Record:** See [Decisions](DECISIONS.md).
* **Sampling & Eval Expansion:** The golden suite (`N=6`) covers clean auto-approval, split fraud, fuzzy sanctions, missing PO, PO ceiling breach, and fenced OCR extraction. Treat it as a deterministic smoke baseline—not statistical proof. Expand toward stratified sets covering currency/FX rounding, closed POs, and adversarial prompt injection.
* **OCR Noise & Extraction Resilience:** Real scans introduce deskewing errors, transposed digits, currency symbols, merged line items, and markdown-wrapped LLM output. Mitigate with fence stripping, Pydantic `Decimal` reconciliation, and targeted OCR-perturbation fixtures before trusting auto-approval.
* **DB Concurrency & Locking:** SQLite WAL mode supports concurrent readers and single-writer bursts, but `INSERT OR REPLACE` in `enqueue` and unguarded read-then-resume flows in `cmd_review` can race under multi-worker contention (`SQLITE_BUSY`). In production, use transactional Postgres with row locking (`SELECT ... FOR UPDATE`), unique idempotency constraints, and an outbox table.
* **Production Gaps & Out of Scope:** MCP integration is intentionally out of scope for this repo; production deployments also require authentication/RBAC, WORM/immutable audit export, live ERP connectors, and multi-currency/FX normalization.

## License

MIT — see [LICENSE](LICENSE).
