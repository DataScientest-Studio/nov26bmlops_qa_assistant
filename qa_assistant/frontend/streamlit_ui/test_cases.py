from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from streamlit_ui.api import API_URL, api_get, api_patch, api_post


def test_cases_page():
    if st.session_state.pop("reset_manual_test_case_selection", False):
        st.session_state["manual-test-case-selection"] = None
    st.header("Test Case Review")
    notice = st.session_state.pop("manual_test_case_notice", None)
    if notice:
        st.success(notice)
    st.caption(
        "Review and edit each draft, then approve or reject it. Test generation waits "
        "until every draft of the ticket has a decision."
    )

    approved = api_get("/test-cases?status=approved")
    drafts = api_get("/test-cases?status=draft")
    generations = api_get("/test-cases/generations")
    if (
        not isinstance(approved, list)
        or not isinstance(drafts, list)
        or not isinstance(generations, list)
    ):
        return

    with st.expander("Recent generations"):
        if not generations:
            st.info("No Test cases generated yet.")
        for job in generations:
            ticket_id = (
                job.get("ticket_id") or f"Unknown ticket (card {job['card_id']})"
            )
            generated_at = _format_timestamp(job["created_at"])
            outcome = job.get("generation_outcome")
            if outcome == "already_covered":
                summary = "all criteria already covered; no new cases"
            elif outcome == "validation_failed":
                summary = "no valid cases"
            elif outcome == "missing_specification":
                summary = "no referenced specification available"
            elif outcome == "generation_error":
                summary = "generation failed"
            elif outcome == "generated_with_warnings":
                summary = f"{job['case_count']} case(s); review warnings"
            else:
                summary = f"{job['case_count']} case(s)"
            st.markdown(
                f"**{ticket_id}** · {generated_at} · `{job['state']}` · {summary}"
            )
            if outcome in {
                "already_covered",
                "validation_failed",
                "missing_specification",
                "generation_error",
                "generated_with_warnings",
            }:
                if job.get("comment"):
                    st.caption(job["comment"])
            if job.get("warnings"):
                st.write("All generation warnings:")
                for warning in job["warnings"]:
                    st.text(warning)
            if job.get("error_type"):
                if job["state"] == "uncertain":
                    st.warning(
                        f"Trello update outcome is uncertain ({job['error_type']}). "
                        "Inspect the card before retrying to avoid a duplicate comment."
                    )
                else:
                    st.warning(
                        f"Generation stopped with {job['error_type']}. "
                        "Check assistant logs, then move the card from To Do to In Progress again."
                    )
            if job["case_count"] == 0:
                for question in job["questions"]:
                    st.write(f"- {question}")

    st.subheader("Approved cases")
    if approved:
        approved_table = pd.DataFrame(
            [
                {
                    "Case ID": item["case_id"],
                    "Title": item["case"]["title"],
                    "Linked tickets": ", ".join(
                        dict.fromkeys(
                            [
                                item["ticket_id"],
                                *(
                                    link["ticket_id"]
                                    for link in item.get("linked_tickets", [])
                                ),
                            ]
                        )
                    ),
                    "Status": item["index_state"],
                    "Index Error": item.get("index_error_type") or "",
                }
                for item in approved
            ]
        )
        st.dataframe(
            approved_table.style.map(
                lambda _: "color: #15803d; font-weight: bold;",
                subset=["Case ID"],
            ),
            hide_index=True,
            use_container_width=True,
        )
        for item in approved:
            if item["index_state"] == "failed" and st.button(
                f"Retry indexing {item['case_id']}",
                key=f"retry-index-{item['case_id']}",
            ):
                result = api_post(
                    API_URL,
                    f"/test-cases/{item['case_id']}/retry-index",
                    {},
                    authenticated=True,
                )
                if result is not None:
                    st.session_state.manual_test_case_notice = "Indexing retry queued."
                    st.rerun()
    else:
        st.info("No cases have been approved yet.")

    st.divider()
    st.subheader("Test Cases Awaiting Review")
    if not drafts:
        st.info("There are no draft cases awaiting review.")
        return

    labels = {
        item["case_id"]: f"{item['ticket_id']} · {item['case']['title']}"
        for item in drafts
    }
    selected_id = st.selectbox(
        "Draft case",
        options=list(labels),
        index=None,
        placeholder="Select a draft to review",
        format_func=labels.get,
        key="manual-test-case-selection",
    )
    if selected_id is None:
        return

    draft = next(item for item in drafts if item["case_id"] == selected_id)
    case = draft["case"]
    st.caption(
        f"Ticket: {draft['ticket_id']} · Revision: {draft['revision']} · "
        f"Generated: {_format_timestamp(draft['created_at'])}"
    )
    if draft["questions"]:
        with st.expander("Open questions from generation"):
            for question in draft["questions"]:
                st.write(f"- {question}")

    updated = _case_editor(
        case,
        form_key=f"edit-test-case-{selected_id}",
        badge_text=f"{draft['case_id']} · Draft",
        badge_color="orange",
        submit_label="Save edits",
    )
    if updated is not None:
        response = api_patch(
            API_URL,
            f"/test-cases/{selected_id}",
            {"revision": draft["revision"], "case": updated},
            authenticated=True,
        )
        if response is not None:
            st.session_state.manual_test_case_notice = "Edits saved."
            st.rerun()

    st.caption("Saving as a new case approves it and queues it for RAG indexing.")
    if st.button("Save as a new case", key=f"approve-case-{selected_id}"):
        result = api_post(
            API_URL,
            f"/test-cases/{selected_id}/approve",
            {"revision": draft["revision"]},
            authenticated=True,
        )
        if result is not None:
            st.session_state.manual_test_case_notice = (
                "Case approved as a new case. Indexing has been queued automatically."
            )
            st.session_state["reset_manual_test_case_selection"] = True
            st.rerun()

    if st.button("Reject draft", key=f"reject-case-{selected_id}"):
        result = api_post(
            API_URL,
            f"/test-cases/{selected_id}/reject",
            {"revision": draft["revision"]},
            authenticated=True,
        )
        if result is not None:
            st.session_state.manual_test_case_notice = "Draft rejected."
            st.session_state["reset_manual_test_case_selection"] = True
            st.rerun()


def _case_editor(
    case: dict,
    *,
    form_key: str,
    badge_text: str,
    badge_color: str,
    submit_label: str,
) -> dict | None:
    with st.form(form_key):
        st.markdown(
            """
            <style>
            .st-key-test-case-id-row .stMarkdownBadge {
                box-sizing: border-box;
                height: 36px;
                min-height: 36px;
                display: inline-flex !important;
                align-items: center !important;
            }
            </style>
            """,
            unsafe_allow_html=True,
        )
        with st.container(
            key="test-case-id-row",
            horizontal=True,
            vertical_alignment="bottom",
            gap="small",
        ):
            st.badge(badge_text, color=badge_color)
            title = st.text_input("Title", value=case["title"], key=f"{form_key}-title")
        level = st.selectbox(
            "Level",
            options=("integration", "e2e"),
            index=("integration", "e2e").index(case["level"]),
            key=f"{form_key}-level",
        )
        criterion_id = st.text_input(
            "Criterion ID (optional)",
            value=case.get("criterion_id") or "",
            key=f"{form_key}-criterion-id",
        )
        criterion = st.text_area(
            "Criterion", value=case["criterion"], key=f"{form_key}-criterion"
        )
        preconditions = st.text_area(
            "Preconditions (one per line)",
            value="\n".join(case["preconditions"]),
            key=f"{form_key}-preconditions",
        )
        steps = st.text_area(
            "Steps (one per line)",
            value="\n".join(case["steps"]),
            key=f"{form_key}-steps",
        )
        expected = st.text_area(
            "Expected result", value=case["expected"], key=f"{form_key}-expected"
        )
        basis = st.text_area(
            "Basis / source", value=case["basis"], key=f"{form_key}-basis"
        )
        save = st.form_submit_button(submit_label)
    if not save:
        return None
    return {
        "title": title,
        "level": level,
        "criterion_id": criterion_id.strip() or None,
        "criterion": criterion,
        "preconditions": _lines(preconditions),
        "steps": _lines(steps),
        "expected": expected,
        "basis": basis,
    }


def _lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def _format_timestamp(value: str) -> str:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return timestamp.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
