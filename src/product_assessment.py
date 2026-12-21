import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from math import isfinite
from pathlib import Path
from time import perf_counter, sleep
from typing import Annotated, Literal

import httpx
import openai
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints

PROMPT = Path(__file__).resolve().parents[1] / "prompts/product_assessment_prompt.md"
assessment_trace = ContextVar("assessment_trace", default=None)
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Requirement(Record):
    requirement_id: Text
    characteristic: Text


class Check(Record):
    requirement_id: Text
    available_characteristic: Text | None
    status: Literal["CONFIRMED", "CONTRADICTED", "UNKNOWN"]
    evidence: Text
    clarification_question: Text | None = None


class Candidate(Record):
    product_id: StrictInt
    assessments: list[Check]
    summary: Text


class Assessment(Record):
    mandatory_requirements: list[Requirement]
    preferences_and_references: list[Text] = Field(default_factory=list)
    products: list[Candidate]


def product_identity(pid, record):
    name = record.get("product_name") or next(
        (obs["product_name"] for obs in record.get("extracted_data", [])
         if obs.get("product_name") and obs.get("status") != "INVALID"), None
    )
    return {"product_id": pid, "article_number": record["article_number"],
            "supplier": record["supplier"], "product_name": name}


def _unique(items, field):
    indexed = {getattr(item, field): item for item in items}
    if len(indexed) != len(items):
        raise ValueError(f"Duplicate {field} in assessment")
    return indexed


def _requirements(result):
    requirements = _unique(result.mandatory_requirements, "requirement_id")
    if len({r.characteristic.casefold() for r in requirements.values()}) != len(requirements):
        raise ValueError("Duplicate mandatory characteristic")
    return requirements


def validate_assessment(content, records):
    result = Assessment.model_validate_json(content)
    requirements = _requirements(result)
    products = _unique(result.products, "product_id")
    if products.keys() != records.keys():
        raise ValueError("Assessment must cover exactly the requested product IDs")

    groups = {"MATCH": [], "NEED_CLARIFICATION": [], "NO_MATCH": []}
    for pid, original in records.items():
        product = products[pid]
        checks = _unique(product.assessments, "requirement_id")
        if checks.keys() != requirements.keys():
            raise ValueError(f"Product {pid}: incomplete or unknown requirements")
        counts = Counter(check.status for check in checks.values())
        if counts["CONTRADICTED"]:
            status = "NO_MATCH"
        elif counts["UNKNOWN"] or not requirements:
            status = "NEED_CLARIFICATION"
        else:
            status = "MATCH"

        questions = []
        details = []
        for rid, requirement in requirements.items():
            check = checks[rid]
            if check.status != "UNKNOWN" and not check.available_characteristic:
                raise ValueError(f"Product {pid}, {rid}: missing documented characteristic")
            needs_question = status == "NEED_CLARIFICATION" and check.status == "UNKNOWN"
            if bool(check.clarification_question) != needs_question:
                raise ValueError(f"Product {pid}, {rid}: missing or inappropriate question")
            if needs_question:
                questions.append({"requirement_id": rid, "question": check.clarification_question})
            details.append({"required_characteristic": requirement.characteristic,
                            **check.model_dump(exclude={"clarification_question"})})
        groups[status].append({
            **product_identity(pid, original), "status": status, "summary": product.summary,
            "assessments": details, "total_mandatory_requirements": len(requirements),
            "confirmed": counts["CONFIRMED"], "contradicted": counts["CONTRADICTED"],
            "unknown": counts["UNKNOWN"], "clarification_questions": questions,
        })
    return {
        "mandatory_requirements": [r.model_dump() for r in requirements.values()],
        "preferences_and_references": result.preferences_and_references,
        "total_mandatory_requirements": len(requirements),
        "hospital_clarification_required": not requirements,
        "evaluated_candidates": len(products), "products": groups,
    }


def failure_reason(exc):
    status = getattr(exc, "status_code", None)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, openai.APITimeoutError)):
        return "Model timeout", True
    if status is not None:
        temporary = status in (408, 409, 429) or 500 <= status < 600
        if getattr(exc, "code", None) == "insufficient_quota":
            temporary = False
        return f"Model API HTTP {status}", temporary
    if isinstance(exc, (openai.APIConnectionError, httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError)):
        return "Model connection error", True
    return type(exc).__name__, False


class ProductAssessment:
    def __init__(self, service, model, store=None, *, batch_size=5, max_workers=2,
                 timeout=120, max_attempts=3):
        if any(type(n) is not int or n < 1 for n in (batch_size, max_workers, max_attempts)):
            raise ValueError("batch_size, max_workers and max_attempts must be positive integers")
        if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.timeout = timeout
        self.max_attempts = max_attempts
        # Disable SDK retries on injected OpenAI clients without changing the main model.
        if isinstance(model, ChatOpenAI) and model.root_client and model.root_client.max_retries != 0:
            client = model.root_client.with_options(max_retries=0)
            model = model.model_copy(update={"root_client": client, "client": client.chat.completions,
                                              "max_retries": 0})
        self.batch_size = batch_size
        self.max_workers = max_workers
        self.store = store
        self.service = service
        self.model = model
        self.prompt = PROMPT.read_text(encoding="utf-8")

    def assess_products(self, hospital_query: str, product_ids: list[int], *,
                        request_id=None, previous=None, expected_version=None, definitions=None) -> dict:
        if not hospital_query.strip() or not product_ids:
            raise ValueError("Provide the original request and at least one product ID")
        if any(type(pid) is not int for pid in product_ids) or len(set(product_ids)) != len(product_ids):
            raise ValueError("Expected distinct integer product IDs")
        started = perf_counter()
        batches = [product_ids[i:i + self.batch_size] for i in range(0, len(product_ids), self.batch_size)]
        trace = assessment_trace.get()
        if trace:
            trace("assessment_start", batch_count=len(batches), batches=batches)
        try:
            result = self._evaluate(hospital_query, batches, product_ids, previous,
                                    request_id, expected_version, definitions)
        except Exception:
            if trace:
                trace("assessment_failed", duration_seconds=perf_counter() - started)
            raise
        if trace:
            trace("assessment_complete", completeness=result["completeness"],
                  duration_seconds=perf_counter() - started, result=result)
        return result

    def _evaluate(self, hospital_query, batches, product_ids, previous, request_id, expected_version, fixed):
        records = self.service.get_products_by_ids(product_ids)
        if set(records) != set(product_ids):
            raise ValueError("Incomplete catalog lookup")
        for pid, old in (previous or {}).items():
            if any(records[pid][key] != old[key] for key in ("supplier", "article_number")):
                raise ValueError(f"Catalog identity changed for product {pid}")
        answers = self.store.product_answers(records) if self.store else {}
        for pid, rows in answers.items():
            records[pid] = {**records[pid], "supplier_answers": rows}
        failures = []
        if fixed is None and len(batches) > 1:
            payload = {
                "hospital_query": hospital_query, "products": [],
                "response_format": "Perform only requirement extraction from the hospital query. "
                                   "Return only JSON matching the schema with products set to [].",
                "schema": Assessment.model_json_schema(),
            }

            def extract(content):
                definitions = Assessment.model_validate_json(content)
                _requirements(definitions)
                if definitions.products:
                    raise ValueError("Unexpected products during requirement extraction")
                return definitions.model_dump(exclude={"products"})

            fixed, failure = self._attempts(payload, "requirements", product_ids, extract)
            if failure:
                failures.append(failure)

        def run(index, ids):
            return self._batch(hospital_query, {pid: records[pid] for pid in ids}, fixed, index,
                               isolate_errors=len(batches) > 1)

        outcomes = []
        if not failures:
            if len(batches) == 1:
                outcomes = [run(1, batches[0])]
            else:
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    # Each worker needs its own copy of LangChain's callback context.
                    futures = [pool.submit(copy_context().run, run, i, ids)
                               for i, ids in enumerate(batches, 1)]
                    outcomes = [future.result() for future in futures]

        parts = [part for part, error in outcomes if part is not None]
        failures.extend(error for part, error in outcomes if error)
        result = parts[0].copy() if parts else dict(fixed or {})
        result["products"] = {
            status: [row for part in parts for row in part["products"][status]]
            for status in ("MATCH", "NEED_CLARIFICATION", "NO_MATCH")
        }
        failed = [pid for failure in failures for pid in failure["product_ids"]]
        result.update(requested_candidates=len(product_ids),
                      evaluated_candidates=sum(part["evaluated_candidates"] for part in parts),
                      failed_product_ids=failed, failures=failures,
                      completeness="failed" if not parts else "partial" if failed else "complete")
        if request_id is not None:
            used = {pid: rows for pid, rows in answers.items() if pid not in failed}
            self.store.save_assessment(request_id, result, used, expected_version)
        return result

    def _batch(self, hospital_query, records, fixed, index, *, isolate_errors):
        payload = {
            "hospital_query": hospital_query,
            "products": [{"product_id": pid, "product": record} for pid, record in records.items()],
            "response_format": (
                "Return only JSON matching the schema below. Supply one row per product, "
                "even if the mandatory list is empty. Include a clarification_question on each "
                "UNKNOWN check only for potentially suitable products. The application adds "
                "catalog identities, counts, final statuses and grouping from your checks."
            ),
            "schema": Assessment.model_json_schema(),
        }
        if fixed is not None:
            payload.update(fixed)
            payload["response_format"] += (
                " Requirement extraction is complete. Copy mandatory_requirements and "
                "preferences_and_references exactly as supplied, in order. Evaluate only "
                "these requirements using their supplied IDs."
            )

        def validate(content):
            result = validate_assessment(content, records)
            if fixed is not None and any(result[key] != value for key, value in fixed.items()):
                raise ValueError(f"Batch {index} changed the shared requirements")
            return result

        return self._attempts(payload, index, list(records), validate, isolate_errors=isolate_errors)

    def _attempts(self, payload, index, ids, validate, *, isolate_errors=False):
        trace = assessment_trace.get()
        started = perf_counter()
        messages = [("system", self.prompt), ("human", json.dumps(payload, ensure_ascii=False, allow_nan=False))]
        info = {"batch": index, "product_ids": ids}
        success = False
        try:
            for attempt in range(1, self.max_attempts + 1):
                start = perf_counter()
                usage = error = None
                try:
                    response = self.model.invoke(messages, config={"tags": ["assessment"]}, timeout=self.timeout)
                    usage = getattr(response, "usage_metadata", None) or response.response_metadata.get("token_usage")
                    result = validate(self._complete_text(response))
                    success = True
                    return result, None
                except Exception as exc:
                    reason, temporary = failure_reason(exc)
                    error = {"reason": reason, "exception": type(exc).__name__, "temporary": temporary}
                    if not temporary or attempt == self.max_attempts:
                        # Preserve standalone validation exceptions without losing sibling batches.
                        api_error = temporary or isinstance(exc, (httpx.HTTPError, openai.OpenAIError))
                        if not isolate_errors and not api_error:
                            raise
                        return None, {**info, **error, "attempts": attempt}
                finally:
                    if trace:
                        trace("assessment_attempt", **info, attempt=attempt, timeout=self.timeout,
                              duration_seconds=perf_counter() - start, token_usage=usage, error=error)
                sleep(0.5 * 2 ** (attempt - 1))
        finally:
            if trace:
                trace("assessment_requirements" if index == "requirements" else "assessment_batch",
                      **info, success=success, status="complete" if success else "failed",
                      attempts=attempt, duration_seconds=perf_counter() - started, token_usage=usage,
                      error=error)

    @staticmethod
    def _complete_text(response):
        if response.response_metadata.get("finish_reason") not in (None, "stop"):
            raise RuntimeError("Incomplete assessment model response")
        return response.text
