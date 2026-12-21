import json
import os
from math import isfinite
from pathlib import Path
from typing import Literal

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field

from .normalization_common import get_client

DEFAULT_MODEL = "Qwen/Qwen3-30B-A3B-Instruct-2507"
PROMPT = Path(__file__).resolve().parents[1] / "prompts/supplier_answer_validation.md"


class ValidationResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    status: Literal["VALID", "AMBIGUOUS", "IRRELEVANT", "INSUFFICIENT", "CONFLICT"]
    reason: str = Field(min_length=1, max_length=1000)
    feedback: str = Field(min_length=1, max_length=500)


class SubmissionError(Exception):
    """Safe message for a supplier whose submission cannot proceed."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate validation fields")
    return fields


def demo_polarity(question, answer):
    """Only for the positively phrased binary and connector questions in the fixtures."""
    text = answer.strip().casefold()
    if " or " in question.casefold():
        return {"luer-lock": True, "luer-slip": False, "luer-ansatz": False}.get(text)
    return {"yes": True, "no": False}.get(text)


def _demo_validation(question, answer):
    if demo_polarity(question["question"], answer) is not None:
        return ValidationResult(status="VALID", reason="Explicit demo response.",
                                feedback="Thank you for the clear response.")
    if " or " in question["question"].casefold():
        return ValidationResult(status="AMBIGUOUS", reason="No connector selected.",
                                feedback="Please enter Luer-Lock, Luer-Slip or Luer-Ansatz.")
    return ValidationResult(status="INSUFFICIENT", reason="Missing demo confirmation.",
                            feedback="Please enter Yes or No for this demo question.")


def validate_supplier_answer(question, answer, product, *, demo=False, model=None, timeout=None):
    """Validate a proposed answer. The product may include accepted supplier_answers."""
    if demo:
        return _demo_validation(question, answer)
    client = get_client()  # Loads the project's .env and disables automatic SDK retries.
    model = model or os.getenv("SUPPLIER_VALIDATION_MODEL", DEFAULT_MODEL)
    timeout = float(os.getenv("SUPPLIER_VALIDATION_TIMEOUT", "30") if timeout is None else timeout)
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid supplier validation timeout")
    payload = {"question": question["question"], "characteristic": question["attribute"],
               "proposed_answer": answer, "product": product}
    response = client.chat.completions.create(
        model=model, timeout=timeout, temperature=0,
        messages=[{"role": "system", "content": PROMPT.read_text(encoding="utf-8")},
                  {"role": "user", "content": json.dumps(payload, ensure_ascii=False, allow_nan=False)}],
    )
    choice, = response.choices
    if choice.finish_reason != "stop" or not choice.message.content:
        raise ValueError("Incomplete validation response")
    data = json.loads(choice.message.content, object_pairs_hook=_unique_fields)
    return ValidationResult.model_validate(data)


def submit_supplier_answer(store, catalog, supplier_id, question_id, answer, *, demo=False):
    """Serialize submissions per product without locking application state during inference."""
    if not isinstance(answer, str) or not answer.strip():
        raise SubmissionError("Enter a nonempty answer.")
    answer = answer.strip()
    question = store.pending_question(store.read(), supplier_id, question_id)
    pid = question["product_id"]
    lock = FileLock(f"{store.path}.product-{int(pid)}.lock", timeout=0)
    try:
        with lock:
            question = store.pending_question(store.read(), supplier_id, question_id)
            product = catalog.get_products_by_ids([pid])[pid]
            if product["supplier"] != supplier_id or product["article_number"] != question["article_number"]:
                raise SubmissionError("The catalog identity has changed. Refresh the supplier questions.")
            accepted = store.product_answers({pid: product}).get(pid, [])
            result = validate_supplier_answer(question, answer, {**product, "supplier_answers": accepted},
                                              demo=demo)
            if result.status == "VALID":
                store.answer_question(supplier_id, question_id, answer)
            else:
                store.record_rejection(supplier_id, question_id, answer, result.model_dump(), demo)
            return result
    except Timeout as exc:
        raise SubmissionError("A response for this product is being processed. Refresh and retry.") from exc
