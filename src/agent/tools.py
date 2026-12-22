"""Resilient tool wrappers around MockLegacyERP with exponential backoff and XML parsing."""

import time
import xml.etree.ElementTree as ET
from decimal import Decimal
from typing import Callable, TypeVar
from src.legacy_erp.mock_erp import MockLegacyERP, ServiceUnavailableError

T = TypeVar("T")


def _with_retry(fn: Callable[[], T], retries: int = 3, base_delay: float = 0.05) -> T:
    """Retry transient 503 errors with exponential backoff before surfacing."""
    for attempt in range(retries):
        try:
            return fn()
        except ServiceUnavailableError:
            if attempt == retries - 1:
                raise
            time.sleep(base_delay * (2**attempt))
    raise RuntimeError("Unreachable retry state")


class ComplianceTools:
    """Agent-facing tools that record execution order for tool-call precision evals."""

    def __init__(self, erp: MockLegacyERP):
        self.erp = erp
        self.tool_call_log: list[str] = []

    def lookup_po(self, po_number: str) -> dict:
        """Fetch and parse a purchase order from XML into a flat dictionary."""
        self.tool_call_log.append(f"lookup_po:{po_number}")
        xml_str = _with_retry(lambda: self.erp.get_po_xml(po_number))
        root = ET.fromstring(xml_str)
        return {child.tag: child.text for child in root}

    def fetch_aml_watchlist(self) -> list[str]:
        """Retrieve the current AML sanctions watchlist."""
        self.tool_call_log.append("fetch_aml_watchlist")
        resp = _with_retry(self.erp.get_sanctions_watchlist)
        return resp["watchlist_entries"]

    def post_approval(self, invoice_id: str, amount: Decimal, idempotency_key: str) -> dict:
        """Submit an approved invoice using an idempotency key."""
        amount_dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        self.tool_call_log.append(f"post_approval:{invoice_id}")
        return _with_retry(
            lambda: self.erp.post_invoice_approval(invoice_id, amount_dec, idempotency_key)
        )
