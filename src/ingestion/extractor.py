"""LLM-backed invoice extractor with validation-guided retry prompts."""

import json
import re
from typing import Callable
from pydantic import ValidationError
from src.ingestion.schemas import Invoice

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _normalize_json_text(raw_text: str) -> str:
    """Strip optional markdown code fences and whitespace before JSON parsing."""
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = _FENCE_RE.sub("", cleaned).strip()
    return cleaned


def extract_invoice_with_retry(
    raw_text: str,
    llm_call: Callable[[str], str],
    max_retries: int = 2,
) -> Invoice:
    """Extract an Invoice from messy text, feeding Pydantic errors back on retry.

    Args:
        raw_text: OCR output, plain text, or invoice notes.
        llm_call: Callable accepting a prompt string and returning a JSON string.
        max_retries: Number of corrective retries after the initial extraction attempt.

    Raises:
        ValueError: If JSON parsing or reconciliation still fails after retries.
    """
    base_prompt = (
        "Extract this invoice into strict JSON matching keys: "
        "invoice_id, vendor_name, po_number, invoice_date, subtotal, tax, total, "
        "line_items[{description, qty, unit_price, line_total}], handwritten_notes.\n\n"
        f"INVOICE TEXT:\n{raw_text}"
    )

    last_error = ""
    for attempt in range(max_retries + 1):
        # On retries, attach the exact validation failure so the model can self-correct.
        prompt = (
            base_prompt
            if attempt == 0
            else (
                f"{base_prompt}\n\nPREVIOUS ATTEMPT FAILED VALIDATION:\n{last_error}\n"
                "Re-read handwritten notes and line items carefully and fix the totals."
            )
        )
        raw_json = llm_call(prompt)
        try:
            normalized = _normalize_json_text(raw_json)
            if not normalized:
                raise json.JSONDecodeError("Empty LLM response", raw_json or "", 0)
            payload = json.loads(normalized)
            return Invoice.model_validate(payload)
        except (json.JSONDecodeError, ValidationError) as exc:
            last_error = str(exc)

    raise ValueError(f"Extraction failed after {max_retries + 1} attempts: {last_error}")
