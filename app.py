"""Shared workspace for run_offline.py and run_online.py."""
import os
from datetime import datetime
from inspect import signature

import streamlit as st

from src.answer_validation import SubmissionError, submit_supplier_answer
from src.launcher import MODE_ENV
from src.procurement_views import (STATUSES, catalog_path, catalog_sources, hospital_options,
                                   render_catalog_page, request_groups, supplier_catalog)
from src.storage import STATE_PATH, PendingQuestionError, StateStore, pending_failures


@st.cache_resource
def get_store(demo=False):
    return StateStore(STATE_PATH.with_name("demo_state.json") if demo else STATE_PATH)


@st.cache_resource(show_spinner=False)
def cached_agent(demo):
    if demo:
        from src.demo import demo_agent
        return demo_agent(get_store(True))
    # Keep history and catalog browsing independent of the model credentials.
    from src.agent import ProductMatchingAgent
    return ProductMatchingAgent(store=get_store(False), search_service=validation_catalog(False))


def is_demo():
    mode = os.getenv(MODE_ENV)
    return mode in (None, "offline")


def get_agent():
    return cached_agent(is_demo())


@st.cache_data(show_spinner=False)
def get_hospital_options(demo):
    return hospital_options(demo)


@st.cache_data(show_spinner=False)
def get_catalog(demo):
    return supplier_catalog(demo)


def local_time(value):
    return datetime.fromisoformat(value).astimezone().strftime("%d %b %Y · %H:%M")


def show_answer(record):
    if record.get("answer"):
        st.text(record["answer"])
    else:
        st.caption("No answer text is stored.")
    if record.get("answered_at"):
        st.caption(f"Answered {local_time(record['answered_at'])}")


@st.cache_data(show_spinner=False)
def get_sources(demo):
    return catalog_sources(demo)


@st.cache_data(show_spinner=False, max_entries=32)
def page_image(path, number, modified_ns):
    # Include the file version in the cache key when a supplier replaces a PDF.
    return render_catalog_page(path, number)


def original_catalog(product, request_id):
    pid = product["product_id"]
    key = f"catalog_{request_id}_{pid}"
    # Older Streamlit versions cannot report whether an expander is open.
    lazy = "on_change" in signature(st.expander).parameters
    options = {"key": key, "on_change": "rerun"} if lazy else {}
    panel = st.expander("View original catalog", **options)
    with panel:
        if lazy and not panel.open:
            return
        try:
            identity = (pid, product["supplier"], str(product["article_number"]))
            filename, pages = get_sources(is_demo()).get(identity, (None, None))
            if not filename:
                st.info("No source catalog is recorded for this product.")
                return
            st.text(filename)
            if not isinstance(pages, list) or not pages:
                st.info("No PDF pages are recorded for this product.")
                return
            st.caption("PDF pages · " + ", ".join(map(str, pages)))
            if not lazy and not st.checkbox("Load PDF pages", key=key):
                return
            path = catalog_path(filename)
            modified = path.stat().st_mtime_ns
        except (OSError, ValueError, KeyError, RuntimeError):
            st.warning("The source catalog is unavailable. Check the file in suppliers_data.")
            return
        for number in pages:
            try:
                if type(number) is not int or number < 1:
                    raise ValueError("Invalid page")
                image = page_image(path, number, modified)
            except Exception:
                st.warning(f"Could not display PDF page {number}. Check the page number and catalog file.")
                continue
            st.image(image, caption=f"{filename} · PDF page {number}")


def product_card(product, request_id):
    with st.container(border=True):
        st.markdown("**" + (product.get("product_name") or "Product name unavailable") + "**")
        st.caption(f"{product['supplier']}  ·  Article {product['article_number']}  ·  "
                   f"Product ID {product['product_id']}")
        st.text(product["summary"])
        if product.get("new_answers"):
            st.warning("New supplier information · Reassessment required")
            for answer in product["new_answers"]:
                st.text(answer["question"])
                show_answer(answer)
        if product["status"] in ("MATCH", "NEED_CLARIFICATION"):
            original_catalog(product, request_id)
        if product["hospital_clarification"]:
            st.warning("The hospital request needs more detail before compatibility can be assessed.")
        for item in product["unresolved"]:
            saved = item["stored"]
            if not saved:
                label = "Unresolved requirement"
            elif saved["status"] == "PENDING":
                label = "Waiting for supplier response"
            elif saved["question_id"] in product["answer_ids"]:
                label = "Supplier response evaluated — insufficient evidence"
            else:
                label = "Supplier response received — reassessment required"
            st.markdown(f"**{label}**")
            st.text(item["attribute"])
            if saved and saved not in product["new_answers"]:
                st.caption(f"Supplier question · {saved['status']} · Stored locally")
                st.text(saved["question"])
                if saved["status"] == "ANSWERED":
                    show_answer(saved)
            elif not saved and item["proposal"]:
                st.caption("Proposed supplier question · Not saved")
                st.text(item["proposal"])
        if product["assessments"]:
            with st.expander("Requirement evidence"):
                for check in product["assessments"]:
                    st.markdown(f"**Requirement {check['status'].lower()}**")
                    st.text(check["required_characteristic"])
                    if check.get("available_characteristic"):
                        st.text("Documented: " + check["available_characteristic"])
                    st.text(check["evidence"])


def assessment_timeline(request, questions):
    previous = {}
    with st.expander("Assessment history and supplier answers"):
        for i, entry in enumerate(request["assessment_history"], 1):
            outcome = entry["result"].get("completeness", "complete")
            st.markdown(f"**Review {i}** · {local_time(entry['created_at'])} · {outcome}")
            for group in entry["result"]["products"].values():
                for p in group:
                    pid = p["product_id"]
                    before = previous.get(pid)
                    change = f"{before} → {p['status']}" if before else p["status"]
                    st.text(f"{p['supplier']} · {p['article_number']} · {p['product_name']} · {change}")
                    st.caption(p["summary"])
                    previous[pid] = p["status"]
            st.json(entry["result"], expanded=False)
        for q in questions:
            if request["request_id"] in q["request_ids"]:
                st.text(f"{q['supplier_id']} · {q['article_number']} · {q['attribute']} · {q['status']}")
                st.text(q["question"])
                if q["status"] == "ANSWERED":
                    show_answer(q)
                    used = [str(i) for i, e in enumerate(request["assessment_history"], 1)
                            if q["question_id"] in e.get("answer_ids", [])]
                    st.caption("Included in reviews " + ", ".join(used) if used else "Awaiting review")


def reassess_products(request_id, ids=None):
    try:
        with st.spinner("Assessing products…"):
            if ids is None:
                get_agent().retry_failed_products(request_id)
            else:
                get_agent().reassess(request_id, ids)
    except Exception as exc:
        st.error(f"Reassessment failed ({type(exc).__name__}). Previous reviews and answers are saved. Please retry.")
    else:
        st.rerun()


def show_history(store):
    state = store.read()
    requests = {r["request_id"]: r for r in reversed(state["hospital_requests"])}
    st.subheader("Request history")
    if not requests:
        st.info("No requests yet. Choose a product above to start a search.")
        return

    def label(rid):
        row = requests[rid]
        return f"{local_time(row['created_at'])} · {row['hospital_query']} · {rid[:8]}"

    selected = st.selectbox("Saved hospital request", list(requests), format_func=label,
                            key="history_id")
    request = requests[selected]
    st.caption(f"Request {selected}  ·  {len(request['assessment_history'])} assessment calls")
    if is_demo():
        from src.demo import scenarios
        fixture = scenarios().get(request["hospital_query"])
        if fixture:
            with st.expander("Recorded search and initial assessment"):
                initial = {pid: status for status, ids in fixture["initial_groups"].items() for pid in ids}
                st.dataframe([{**row, "initial_status": initial[row["product_id"]]}
                              for row in fixture["ranked"]], hide_index=True)
                st.caption("The latest review below includes any applicable simulated supplier evidence.")
    groups = request_groups(request, state["supplier_questions"])
    failures = pending_failures(request)
    if failures:
        assessed = {p["product_id"] for group in groups.values() for p in group}
        total = len(assessed | failures.keys())
        evaluated = len(assessed - failures.keys())
        notify = st.warning if evaluated else st.error
        title = "Assessment incomplete" if evaluated else "Assessment failed"
        details = {(failure["attempts"], failure["temporary"]) for failure in failures.values()}
        explanation = ""
        if len(details) == 1:
            attempts, temporary = details.pop()
            explanation = f" after {attempts} attempt{'s' if attempts != 1 else ''}"
            if temporary:
                explanation += " due to a temporary model error"
        notify(f"**{title}.** {evaluated} of {total} products were successfully evaluated. "
               f"{len(failures)} could not be assessed{explanation}.")
        for pid, failure in failures.items():
            label = "Previous result retained" if pid in assessed else "Unevaluated"
            attempts = failure["attempts"]
            reason = "Temporary model error · " if failure["temporary"] else ""
            st.text(f"{label} · Product {pid} · {reason}{failure['reason']} "
                    f"after {attempts} attempt{'s' if attempts != 1 else ''}")
        if st.button("Retry failed products", key=f"retry_{selected}"):
            reassess_products(selected)
    if not any(groups.values()):
        if failures:
            assessment_timeline(request, state["supplier_questions"])
            return
        st.info("No structured assessment was saved for this request.")
        if st.session_state.get("last_response_id") == selected:
            st.text(st.session_state["last_response"])
        return

    products = {p["product_id"]: p for group in groups.values() for p in group}
    affected = [pid for pid, product in products.items() if product["new_answers"]]
    if affected:
        count = sum(len(products[pid]["new_answers"]) for pid in affected)
        noun = "product" if len(affected) == 1 else "products"
        message = "1 new supplier answer has" if count == 1 else f"{count} new supplier answers have"
        st.warning(f"**New supplier information available**\n\n"
                   f"{message} been received for {len(affected)} {noun}. "
                   "The results below do not yet include this evidence.")
        if st.button(f"Reassess {len(affected)} updated {noun}", type="primary"):
            reassess_products(selected, affected)
    with st.expander("Advanced options · Manual reassessment"):
        ids = st.multiselect("Products to re-assess", list(products),
                             format_func=lambda pid: f"{products[pid]['supplier']} · {products[pid]['article_number']}",
                             key=f"review_{selected}")
        if st.button("Re-assess selected products", disabled=not ids):
            reassess_products(selected, ids)
    assessment_timeline(request, state["supplier_questions"])
    st.caption("Latest assessment per product. Preliminary procurement review only.")
    tabs = st.tabs([f"{status}  ({len(groups[status])})" for status in STATUSES])
    for status, tab in zip(STATUSES, tabs):
        with tab:
            if not groups[status]:
                st.caption("No products in this group.")
            for product in groups[status]:
                product_card(product, selected)


def buyer_view(store):
    st.title("Hospital Buyer")
    st.caption("Compare supplier alternatives against a hospital product description.")
    with st.container(border=True):
        demo = is_demo()
        source = st.radio("Description source", ["Hospital catalog"] if demo else ["Hospital catalog", "Custom description"],
                          horizontal=True, label_visibility="collapsed")
        query = ""
        if source == "Hospital catalog":
            try:
                options = get_hospital_options(is_demo())
                pid = st.selectbox("Hospital product", list(options),
                                   format_func=lambda key: f"{key} · {options[key]}")
                if pid is not None:
                    query = options[pid]
            except (OSError, KeyError, ValueError, ImportError):
                st.error("Cannot load the hospital spreadsheet. Check hospital_data or enter a custom description.")
        else:
            query = st.text_area("Hospital product description", height=110,
                                 placeholder="Include required characteristics, dimensions and units.")
        if not demo:
            st.caption("Search and re-assessment use the Nebius API and can incur charges.")
        submitted = st.button("Find alternatives", type="primary", disabled=not query.strip())
    if submitted:
        try:
            with st.spinner("Searching the catalog and reviewing supplier evidence…"):
                rid, response = get_agent().run_with_request_id(query)
            st.session_state["history_id"] = rid
            st.session_state["last_response_id"] = rid
            st.session_state["last_response"] = response
            if not pending_failures(store.request(store.read(), rid)):
                st.success("Request completed. Review the saved results below.")
        except Exception as exc:
            st.error(f"Search failed ({type(exc).__name__}). Check the agent trace. History may contain partial results.")
    show_history(store)


@st.cache_resource(show_spinner=False)
def validation_catalog(demo):
    if demo:
        from src.demo import DemoSearch
        return DemoSearch()
    from src.product_search import ProductSearchService
    catalog = ProductSearchService()
    catalog.build_index()
    return catalog


def supplier_question(store, supplier, question, pending):
    with st.container(border=True):
        st.markdown(f"**{question['product_name']}**")
        st.caption(f"Article {question['article_number']}  ·  Product ID {question['product_id']}  ·  "
                   f"Created {local_time(question['created_at'])}")
        st.text(question["attribute"])
        st.text(question["question"])
        if pending:
            answer = st.text_area("Answer draft", key=f"answer_{question['question_id']}",
                                  placeholder="Enter the documented product information here.")
            if st.button("Submit answer", key=f"submit_{question['question_id']}", disabled=not answer.strip()):
                try:
                    demo = is_demo()
                    with st.spinner("Simulating validation…" if demo else "Validating your answer…"):
                        result = submit_supplier_answer(store, validation_catalog(demo), supplier,
                                                        question["question_id"], answer, demo=demo)
                except (PendingQuestionError, SubmissionError) as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Could not validate or save your answer. Your draft is still here. Please retry.")
                else:
                    if result.status == "VALID":
                        st.session_state["submitted_answer"] = (demo, supplier)
                        st.rerun()
                    else:
                        st.warning(f"Please clarify your answer · {result.status}")
                        st.text(result.feedback)
        else:
            show_answer(question)


def supplier_view(store):
    st.title("Supplier Product Manager")
    st.caption("Review the supplier catalog and product-specific clarification questions.")
    demo = is_demo()
    if demo:
        st.caption("Simulated validation · Use Yes or No for binary questions. For alternatives enter Luer-Lock, Luer-Slip or Luer-Ansatz.")
    else:
        st.caption("AI validation checks clarity and consistency with available evidence. "
                   "It cannot verify factual accuracy.")
    catalog = get_catalog(is_demo())
    questions = store.read()["supplier_questions"]
    names = sorted(set(catalog) | {q["supplier_id"] for q in questions})
    if not names:
        st.info("No suppliers are available.")
        return
    supplier = st.selectbox("Supplier", names)
    if st.session_state.pop("submitted_answer", None) == (demo, supplier):
        st.success("Answer accepted and saved. You can find it in Answered.")
    products = catalog.get(supplier, [])
    selected = [q for q in questions if q["supplier_id"] == supplier]
    pending = [q for q in selected if q["status"] == "PENDING"]
    answered = [q for q in selected if q["status"] == "ANSWERED"]
    inbox, archive, items = st.tabs([f"Pending ({len(pending)})", f"Answered ({len(answered)})",
                                     f"Products ({len(products)})"])
    with inbox:
        if not pending:
            st.caption("No pending questions for this supplier.")
        for question in reversed(pending):
            supplier_question(store, supplier, question, True)
    with archive:
        if not answered:
            st.caption("No answered questions for this supplier.")
        for question in reversed(answered):
            supplier_question(store, supplier, question, False)
    with items:
        if products:
            st.dataframe(products, hide_index=True, width="stretch")
        else:
            st.caption("No current catalog products for this supplier.")


def main():
    st.set_page_config(page_title="Sanovio | Procurement", page_icon=":material/inventory_2:",
                       layout="centered")
    with st.sidebar:
        st.title("Sanovio")
        st.caption("MEDICAL PROCUREMENT")
        mode = os.getenv(MODE_ENV, "offline")
        if mode not in ("offline", "online"):
            st.error(f"Invalid {MODE_ENV}. Choose offline or online.")
            return
        else:
            st.info("Offline Demo · Locked" if is_demo() else "Online · Locked")
        demo = is_demo()
        if demo:
            st.warning("Recorded search and initial assessments. Supplier validation and reassessment are simulated. Demo records are separate.")
        st.divider()
        view = st.radio("Workspace", ["Hospital Buyer", "Supplier Product Manager"])
        st.button("Refresh saved data", help="Reload requests and questions from local storage.")
        st.divider()
        st.caption("Local workspace · No authentication")
        st.caption("For procurement review only. No clinical approval or automatic substitution.")
    try:
        if not demo:
            validation_catalog(False)
        store = get_store(demo)
        if view == "Hospital Buyer":
            buyer_view(store)
        else:
            supplier_view(store)
    except Exception as exc:
        filename = "demo_state.json" if demo else "app_state.json"
        st.error(f"Unable to display local records ({type(exc).__name__}). Check the catalog, "
                 f"spreadsheet and generated/{filename}. Verify file permissions before refreshing.")


if __name__ == "__main__":
    main()
