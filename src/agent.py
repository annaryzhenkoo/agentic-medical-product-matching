import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import Annotated

from dotenv import load_dotenv
from langchain.tools import ToolRuntime
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from pydantic import Field, StrictInt

from .product_assessment import ProductAssessment, assessment_trace, product_identity
from .product_search import ProductSearchService
from .storage import StateStore, pending_failures
from .supplier_communication import Question, SupplierCommunication, latest_products

ROOT = Path(__file__).resolve().parents[1]
RETRIEVAL_LIMIT = 10
DEFAULT_MODEL = "deepseek-ai/DeepSeek-V4-Pro-0813"
PROMPT = ROOT / "prompts/agent_prompt.md"
logger = logging.getLogger(__name__)
TRACE_ROOT = ROOT / "generated" / "traces"


_CREDENTIAL = re.compile(
    r"(?i)\b(?:[\w-]*api[_-]?key|authorization|password|access[_-]?token|refresh[_-]?token|client[_-]?secret|credentials?)\b"
)


def _redact(value):
    if isinstance(value, dict):
        return {k: "[REDACTED]" if _CREDENTIAL.fullmatch(k) else _redact(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        for key in ("NEBIUS_API_KEY", "OPENAI_API_KEY"):
            secret = os.getenv(key)
            if secret:
                value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"(?i)\b(?:bearer|basic)\s+[\w.+/=-]+", "[REDACTED]", value)
        # Tool messages in the next model input contain JSON encoded as text.
        if _CREDENTIAL.search(value):
            try:
                parsed = json.loads(value)
            except ValueError:
                return "[REDACTED]"
            if isinstance(parsed, (dict, list)):
                return json.dumps(_redact(parsed), ensure_ascii=False)
            return "[REDACTED]"
    return value


def _message(message):
    # Allowlist message fields. Never serialize model configuration or HTTP headers.
    data = message.model_dump(mode="json", include={
        "type", "content", "name", "tool_calls", "invalid_tool_calls", "tool_call_id",
    }, exclude_none=True)
    return data


class AgentTrace(BaseCallbackHandler):
    """One chronological trace per invocation, including parallel tool callbacks."""

    def __init__(self, hospital_query=""):
        self.hospital_query = hospital_query
        self.request_id = None
        self.started = perf_counter()
        self._starts = {}
        while True:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            directory = TRACE_ROOT / stamp
            try:
                directory.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                continue
        self.path = directory / "agent_trace.json"
        self.events = []
        self._lock = Lock()
        self._errors = []

    def _record(self, kind, **data):
        with self._lock:
            self.events.append({"type": kind, "timestamp": datetime.now(timezone.utc).isoformat(),
                                **data})

    def save(self, status):
        data = {"request_id": self.request_id, "status": status, "duration_seconds": perf_counter() - self.started,
                "hospital_query": _redact(self.hospital_query), "events": _redact(self.events)}
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logger.info("Agent %s. Trace: %s", status, self.path)

    def on_chat_model_start(self, serialized, messages, **kwargs):
        run_id = kwargs["run_id"]
        self._starts[run_id] = perf_counter()
        role = "assessment" if "assessment" in (kwargs.get("tags") or []) else "main"
        for batch in messages:
            self._record("model_input", role=role, run_id=str(run_id),
                         model=(kwargs.get("metadata") or {}).get("ls_model_name"),
                         messages=[_message(m) for m in batch])

    def on_llm_end(self, response, **kwargs):
        run_id = kwargs["run_id"]
        duration = perf_counter() - self._starts.pop(run_id)
        role = "assessment" if "assessment" in (kwargs.get("tags") or []) else "main"
        for generations in response.generations:
            for generation in generations:
                message = generation.message
                self._record("model_output", role=role, run_id=str(run_id),
                             duration_seconds=duration, message=_message(message),
                             token_usage=message.usage_metadata or message.response_metadata.get("token_usage"))
                for call in message.tool_calls:
                    self._record("tool_call", name=call["name"], tool_call_id=call["id"],
                                 arguments=call["args"])
                for call in message.invalid_tool_calls:
                    self._record("error", source="model", message="Malformed tool call",
                                 tool_call_id=call.get("id"))

    def on_tool_start(self, serialized, input_str, **kwargs):
        self._starts[kwargs["run_id"]] = perf_counter()
        logger.info("Executing %s", serialized["name"])

    def on_tool_end(self, output, **kwargs):
        content = getattr(output, "content", output)
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                pass
        start = self._starts.pop(kwargs.get("run_id"), None)
        self._record("tool_result", name=getattr(output, "name", None) or kwargs.get("name"),
                     duration_seconds=perf_counter() - start if start is not None else None,
                     tool_call_id=getattr(output, "tool_call_id", None), result=content)
        if getattr(output, "status", None) == "error":
            self._record("error", source="tool", tool_call_id=output.tool_call_id, message=content)

    def error(self, source, error, **details):
        if any(exc is error for exc in self._errors):
            return
        self._errors.append(error)
        self._record("error", source=source, exception=type(error).__name__, message=str(error), **details)

    def on_llm_error(self, error, **kwargs):
        self.error("model", error)

    def on_tool_error(self, error, **kwargs):
        self.error("tool", error, tool_call_id=kwargs.get("tool_call_id"))


def _chat_model(model):
    load_dotenv(ROOT / ".env")
    return ChatOpenAI(model=model, base_url="https://api.tokenfactory.nebius.com/v1/",
                      api_key=os.environ["NEBIUS_API_KEY"], temperature=0,
                      timeout=300, max_retries=0)


def _search_tool(service, default_top_k=RETRIEVAL_LIMIT):
    @tool
    def search_products(runtime: ToolRuntime[AgentTrace],
                        top_k: Annotated[StrictInt, Field(ge=1, le=RETRIEVAL_LIMIT)] = default_top_k) -> list[dict]:
        """Search using the original hospital request automatically. Optionally specify the candidate count."""
        hits = service.search_products(hospital_query=runtime.context.hospital_query, top_k=top_k)
        runtime.context._record("bm25_results", tool_call_id=runtime.tool_call_id, results=hits)
        return [{**product_identity(hit["product_id"], hit["product"]),
                 "rank": hit["rank"], "score": hit["score"]} for hit in hits]

    return search_products


def _assessment_tool(assessor):
    @tool
    def assess_products(product_ids: list[StrictInt], runtime: ToolRuntime[AgentTrace]) -> dict:
        """Pass every distinct retrieved product ID in one tool call, in search order.

        Never filter by product names, BM25 ranks, or relevance scores. The specialized
        assessment model checks compatibility against the original hospital request.
        Batching is internal. Supply only product_ids.
        """
        token = assessment_trace.set(runtime.context._record)
        try:
            return assessor.assess_products(runtime.context.hospital_query, product_ids,
                                            request_id=runtime.context.request_id)
        finally:
            assessment_trace.reset(token)

    return assess_products


def _supplier_tool(service, store):
    @tool
    def create_supplier_request(supplier: str, questions: list[Question],
                                runtime: ToolRuntime[AgentTrace]) -> dict:
        """Save one supplier's assessed clarification questions locally. Does not send messages."""
        context = runtime.context
        communication = SupplierCommunication(store, service, context.request_id)
        try:
            result = communication.create_supplier_request(supplier, questions)
        except ValueError as exc:
            result = {"persisted": False, "reason": str(exc)}
        context._record("supplier_request", tool_call_id=runtime.tool_call_id,
                        request_id=context.request_id, result=result)
        return result

    return create_supplier_request


class ProductMatchingAgent:
    def __init__(self, *, model=DEFAULT_MODEL, assessment_model=DEFAULT_MODEL,
                 llm=None, assessment_llm=None, search_service=None, default_top_k=RETRIEVAL_LIMIT, store=None,
                 batch_size=5, max_workers=2, timeout=120, max_attempts=3):
        from langchain.agents import create_agent

        if type(default_top_k) is not int or not 1 <= default_top_k <= RETRIEVAL_LIMIT:
            raise ValueError(f"default_top_k must be between 1 and {RETRIEVAL_LIMIT}")
        service = search_service if search_service is not None else ProductSearchService()
        service.build_index()
        self.store = store if store is not None else StateStore()
        self.assessor = ProductAssessment(
            service, assessment_llm if assessment_llm is not None else _chat_model(assessment_model),
            self.store, batch_size=batch_size, max_workers=max_workers,
            timeout=timeout, max_attempts=max_attempts)
        tools = [_search_tool(service, default_top_k), _assessment_tool(self.assessor),
                 _supplier_tool(service, self.store)]
        self._agent = create_agent(
            model=llm if llm is not None else _chat_model(model),
            tools=tools,
            context_schema=AgentTrace,
            system_prompt=PROMPT.read_text(encoding="utf-8"),
        )

    def reassess(self, request_id, product_ids=None):
        request = self.store.request(self.store.read(), request_id)
        return self._review(request, product_ids)

    def retry_failed_products(self, request_id):
        request = self.store.request(self.store.read(), request_id)
        ids = list(pending_failures(request))
        if ids:
            return self._review(request, ids)

    def _review(self, request, product_ids):
        request_id = request["request_id"]
        latest = latest_products(request)
        ids = list(latest) if product_ids is None else product_ids
        failed = pending_failures(request)
        if any(pid not in latest and pid not in failed for pid in ids):
            raise ValueError("Only previously assessed products can be reviewed.")
        history = request["assessment_history"]
        # Prefer the selected products' previous definitions. If older reviews
        # disagree, use the original request's first definition for all batches.
        prior = [history[i]["result"] for i in {latest[pid][0] for pid in ids if pid in latest}]
        keys = ("mandatory_requirements", "preferences_and_references")
        if prior and "mandatory_requirements" in prior[0] and all(
                result.get(key) == prior[0].get(key) for result in prior[1:] for key in keys):
            original = prior[0]
        else:
            original = next((entry["result"] for entry in history
                             if "mandatory_requirements" in entry["result"]), None)
        definitions = None
        if original is not None:
            definitions = {"mandatory_requirements": original["mandatory_requirements"],
                           "preferences_and_references": original.get("preferences_and_references", [])}
        trace = AgentTrace(request["hospital_query"])
        trace.request_id = request_id
        token = assessment_trace.set(trace._record)
        status = "failed"
        try:
            result = self.assessor.assess_products(
                request["hospital_query"], ids, request_id=request_id,
                previous={pid: latest[pid][1] for pid in ids if pid in latest},
                expected_version=len(history), definitions=definitions)
            status = result["completeness"]
            return result
        except Exception as exc:
            trace.error("reassessment", exc)
            raise
        finally:
            assessment_trace.reset(token)
            trace.save(status)

    def run(self, hospital_query: str) -> str:
        _, response = self.run_with_request_id(hospital_query)
        return response

    def run_with_request_id(self, hospital_query: str) -> tuple[str, str]:
        """Return this invocation's ID so concurrent clients can open the correct assessment."""
        trace = AgentTrace(hospital_query)
        status = "failed"
        try:
            if not isinstance(hospital_query, str) or not hospital_query.strip():
                raise ValueError("Provide a nonempty hospital request")
            trace.request_id = self.store.create_hospital_request(hospital_query)
            state = self._agent.invoke(
                {"messages": [{"role": "user", "content": hospital_query}]},
                config={"callbacks": [trace]},
                context=trace,
            )
            final = state["messages"][-1]
            if final.invalid_tool_calls or not final.text.strip():
                raise RuntimeError("The model returned an invalid tool call or empty final response")
            status = "completed"
            content = final.text
            request = self.store.request(self.store.read(), trace.request_id)
            failed = pending_failures(request)
            if failed:
                # Do not let a generated conclusion overstate partial coverage.
                latest = latest_products(request)
                status = "partial" if latest else "failed"
                lines = [f"Assessment {status}. {len(latest)} of {len(set(latest) | set(failed))} "
                         "products evaluated. Retry failed products before drawing a conclusion."]
                for pid, (_, product) in latest.items():
                    lines.append(f"{product['status']} · {pid} · {product['supplier']} · "
                                 f"{product['article_number']} · {product['summary']}")
                lines.extend(f"Unevaluated · {pid} · {error['reason']}" for pid, error in failed.items())
                content = "\n".join(lines)
            trace._record("final_response", content=content)
            return trace.request_id, content
        except BaseException as exc:
            trace.error("agent", exc)
            raise
        finally:
            trace.save(status)
