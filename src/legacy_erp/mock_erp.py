"""Simulated legacy ERP/AML backend with XML responses, 503 faults, and idempotency."""

from decimal import Decimal


class ServiceUnavailableError(RuntimeError):
    """Raised when the simulated legacy ERP/AML service returns HTTP 503."""


class MockLegacyERP:
    """In-memory mock of a legacy finance system for local testing and evals."""

    def __init__(self, fail_first_n_calls: int = 0):
        self._call_count = 0
        self._fail_first_n = fail_first_n_calls
        # Tracks idempotency_key -> erp_ref to prevent duplicate ERP postings.
        self._posted_idempotency_keys: dict[str, str] = {}

        # Legacy ERP returns purchase orders as XML strings.
        self._po_xml = {
            "PO-1001": (
                "<po><po_num>PO-1001</po_num><vendor_name>Acme Cloud Corp</vendor_name>"
                "<max_amt>4500.00</max_amt><status>OPEN</status></po>"
            ),
            "PO-1002": (
                "<po><po_num>PO-1002</po_num><vendor_name>Northstar Logistics</vendor_name>"
                "<max_amt>12000.00</max_amt><status>OPEN</status></po>"
            ),
        }
        self._sanctions_list = [
            "Baltic Shadow Trading LLC",
            "Orion Restricted Freight",
            "RedSun Holdings Ltd",
        ]

    def _maybe_fail(self) -> None:
        """Inject transient 503 failures for the first N calls to test retry logic."""
        self._call_count += 1
        if self._call_count <= self._fail_first_n:
            raise ServiceUnavailableError("HTTP 503: Legacy ERP timeout")

    def get_po_xml(self, po_number: str) -> str:
        """Return XML PO record or a NOT_FOUND XML stub."""
        self._maybe_fail()
        return self._po_xml.get(
            po_number,
            f"<po><po_num>{po_number}</po_num><status>NOT_FOUND</status></po>",
        )

    def get_sanctions_watchlist(self) -> dict:
        """Return snake_case watchlist payload mimicking a legacy AML endpoint."""
        self._maybe_fail()
        return {"watchlist_entries": self._sanctions_list}

    def post_invoice_approval(
        self, invoice_id: str, amount: Decimal, idempotency_key: str
    ) -> dict:
        """Idempotently post an approved invoice to the ERP ledger."""
        self._maybe_fail()
        amount_dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        if idempotency_key in self._posted_idempotency_keys:
            return {
                "status": "ALREADY_POSTED",
                "erp_ref": self._posted_idempotency_keys[idempotency_key],
                "idempotency_key": idempotency_key,
            }
        erp_ref = f"ERP-{invoice_id}"
        self._posted_idempotency_keys[idempotency_key] = erp_ref
        return {"status": "POSTED", "erp_ref": erp_ref, "amount": str(amount_dec)}
