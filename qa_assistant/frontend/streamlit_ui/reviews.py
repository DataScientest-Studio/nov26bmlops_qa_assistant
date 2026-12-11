import uuid

import streamlit as st

from streamlit_ui.api import API_URL, api_get, api_post


def review_page():
    st.header("Ticket review")
    st.caption(
        "Simulated tracker: tickets come from the catalogue files. "
        "Coverage is not assessed yet."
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
    if st.button("Request review", type="primary"):
        st.session_state.pop("review", None)
        review = api_post(
            API_URL,
            "/reviews",
            {"ticket_id": ticket_id},
            authenticated=True,
        )
        if review is not None:
            st.session_state.review = review

    review = st.session_state.get("review")
    if review:
        show_review(review)


def show_review(review: dict):
    report = review.get("report") or {}
    st.divider()
    st.subheader(f"{review['ticket_id']}: {report.get('title') or 'no ticket found'}")
    st.markdown(f"**Status:** `{review['status']}` · **Mode:** {report.get('mode')}")
    if review["status"] == "blocked":
        st.error(report.get("summary"))
    else:
        st.info(report.get("summary"))

    for item in report.get("criteria", []):
        with st.container(border=True):
            st.markdown(f"**{item['criterion_id']}** · `{item['status']}`")
            st.write(item["text"])
            if item.get("question"):
                st.warning(item["question"])
            st.caption(f"{item['rationale']} Next: {item['next_action']}")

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
