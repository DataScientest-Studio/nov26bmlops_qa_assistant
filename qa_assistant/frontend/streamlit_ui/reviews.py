import uuid

import streamlit as st

from streamlit_ui.api import API_URL, api_get, api_post


def review_page():
    st.header("Ticket review")
    st.caption(
        "Simulated tracker: tickets come from the catalogue files. "
        "Model assessments, when enabled, require human review."
    )

    tickets = api_get("/tickets")
    if not isinstance(tickets, list):
        return
    with st.expander("Tickets in the catalogue"):
        st.table(
            [
                {"Ticket": item["id"], "Title": item["title"], "Status": item["status"]}
                for item in tickets
            ]
        )

    ticket_id = st.text_input("Ticket id", value="TX-101").strip().upper()
    pending = st.session_state.get("review_pending", False)
    st.button(
        "Request review",
        type="primary",
        disabled=pending,
        on_click=st.session_state.__setitem__,
        args=("review_pending", True),
    )
    if pending:
        st.session_state.pop("review", None)
        try:
            with st.spinner("Reviewing ticket..."):
                review = api_post(
                    API_URL,
                    "/reviews",
                    {"ticket_id": ticket_id},
                    authenticated=True,
                )
            if review is not None:
                st.session_state.review = review
        finally:
            st.session_state.review_pending = False
        st.rerun()

    review = st.session_state.get("review")
    if review:
        show_review(review)


def show_review(review: dict):
    report = review.get("report") or {}
    st.divider()
    title = report.get("title")
    st.subheader(f"{review['ticket_id']}: {title}" if title else review["ticket_id"])
    st.markdown(f"**Status:** `{review['status']}` · **Mode:** {report.get('mode')}")
    if review["status"] == "blocked":
        st.error(report.get("summary"))
    else:
        st.info(report.get("summary"))

    for item in report.get("criteria", []):
        with st.container(border=True):
            if report.get("mode") == "llm":
                st.markdown(f"**{item['criterion_id']}**")
            else:
                st.markdown(f"**{item['criterion_id']}** · `{item['status']}`")
            st.write(item["text"])
            if item.get("question"):
                st.warning(item["question"])
            if report.get("mode") != "llm":
                st.caption(f"{item['rationale']} Next: {item['next_action']}")

    assessment = report.get("ticket_assessment")
    if assessment:
        st.subheader("Ticket review findings")
        st.info(assessment["summary"])
        for finding in assessment["findings"]:
            with st.container(border=True):
                target = finding.get("criterion_id") or "Ticket"
                st.markdown(f"**{target}** · `{finding['category']}`")
                st.write(finding["explanation"])
                st.warning(finding["question"])
                for passage in finding.get("spec_evidence", []):
                    with st.expander(
                        f"Specification: {passage['source']} {passage.get('section') or ''}"
                    ):
                        st.caption(
                            f"Version: {passage['version']} · "
                            f"Line: {passage.get('line') or 'unknown'} · "
                            f"Hash: {passage['content_hash']}"
                        )
                        st.code(passage["excerpt"])
                        if passage.get("truncated"):
                            st.caption("Excerpt truncated.")

    for citation in report.get("citations", []):
        title = (
            f"Specification {citation['section']} (revision {citation['revision']}): "
            f"{citation['heading']}"
        )
        with st.expander(title):
            st.caption(citation["reason"])
            st.markdown(citation["text"])

    scope = report.get("scope") or {}
    if scope.get("test_files"):
        with st.expander("Inspected scope"):
            st.caption(f"Commit: {scope.get('sut_revision') or 'not configured'}")
            st.table(
                [
                    {"File": file["path"], "Test": test["name"], "Line": test["line"]}
                    for file in scope["test_files"]
                    for test in file["tests"]
                ]
            )
    for note in report.get("notes", []):
        st.caption(f"Note: {note}")
