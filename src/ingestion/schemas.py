"""Pydantic v2 schemas and reconciliation rules for extracted invoices."""

from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel, Field, model_validator


class LineItem(BaseModel):
    """Represents a single line item on a vendor invoice."""

    description: str
    qty: int = Field(gt=0, description="Quantity must be strictly positive")
    unit_price: Decimal = Field(ge=0, description="Unit price in invoice currency")
    line_total: Decimal = Field(ge=0, description="Extended line amount")


class Invoice(BaseModel):
    """Validated invoice payload with deterministic subtotal + tax reconciliation."""

    invoice_id: str
    vendor_name: str
    po_number: Optional[str] = None
    invoice_date: str
    subtotal: Decimal = Field(ge=0)
    tax: Decimal = Field(ge=0)
    total: Decimal = Field(ge=0)
    line_items: List[LineItem] = Field(default_factory=list)
    handwritten_notes: Optional[str] = None

    @model_validator(mode="after")
    def verify_reconciliation(self) -> "Invoice":
        """Reject payloads where subtotal + tax does not match total to the cent."""
        expected = (self.subtotal + self.tax).quantize(Decimal("0.01"))
        actual = self.total.quantize(Decimal("0.01"))
        if expected != actual:
            raise ValueError(
                f"Reconciliation failed: subtotal ({self.subtotal}) + tax ({self.tax}) "
                f"= {expected}, but total is {actual}"
            )
        return self
