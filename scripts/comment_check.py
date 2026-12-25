# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Build and validate the offline check for an antagonistic review."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any, cast

import bot_evidence as evidence
import bot_github as github
import comment_body as body
import review_comments as comments
import review_files as files
from review_files import SESSION_FAILURES
from session_usage import usage_model

SCHEMA = 1
SOURCE = "comment_review"
MODEL_UNAVAILABLE_RE = re.compile(
    r'^Execution failed: Model "([a-z0-9.-]+)" is not available\.$'
)
FAILED_AGENT_OUTCOMES = frozenset({"failure", "cancelled", "timed_out"})


def model_unavailable(text: str, model: object) -> bool:
    """Whether an Error section names the selected model as unavailable."""
    if not usage_model(model):
        return False
    in_error = False
    for line in text.splitlines():
        if re.match(r"^#{1,6}\s", line):
            in_error = line == "### Error"
            continue
        if in_error:
            match = MODEL_UNAVAILABLE_RE.fullmatch(line)
            if match is not None and match.group(1) == model:
                return True
    return False


def session_failure_reason(cause: str, model: object) -> str:
    """A fixed explanation for a failed session, using only trusted model data."""
    if cause == "model_unavailable":
        return (
            f"the review session failed: model {model} is not available "
            "to the review account"
        )
    return "the review session failed before it produced a review"


def run_check(args: argparse.Namespace) -> None:
    """Offline check: verdict, target and the anchor of every comment."""
    selection = files.load_json(
        args.selection, evidence.MAX_EVIDENCE_BYTES, "selection"
    )
    files.require_mode(selection, comments.MODE, "selection")
    entry = files.find_entry(selection, args.key)
    verdict: dict[str, Any] | None = None
    failure: str | None = str(args.failure) if args.failure else None
    session_failure: str | None = None
    # Whether the final message of a session whose agent step succeeded
    # was read; a refusal of one is settled (see comments.check). The
    # artifact uploads after a timeout or a CLI failure too, so a
    # summary alone does not show the session completed, and a blank
    # one is a session that left no message.
    read = False
    if failure is not None:
        session_failure = "session_missing"
    else:
        text, failure = files.read_summary(args.session_dir)
        if text is None:
            session_failure = "session_missing"
        else:
            verdict, failure = files.parse_verdict(text, comments.extract_verdict)
            read = args.agent_outcome == "success" and bool(text.strip())
            if verdict is None and args.agent_outcome in FAILED_AGENT_OUTCOMES:
                session_failure = (
                    "model_unavailable"
                    if model_unavailable(text, selection.get("model"))
                    else "session_failed"
                )
                failure = session_failure_reason(
                    session_failure, selection.get("model")
                )
    if failure is not None:
        files.note(
            SOURCE, f"no usable verdict: {github.safe_message(ValueError(failure))}"
        )
    check = comments.check(
        entry,
        verdict,
        failure=failure,
        session_failure=session_failure,
        usage=files.read_usage(args.session_dir, SOURCE),
        read=read,
    )
    files.write_json(args.output, check)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(body.summary_markdown(check), encoding="utf-8")
    print(f"commentable={'true' if check['commentable'] else 'false'}")
    print(f"comments={body.finding_count(check)}")


def validated_check(path: Path) -> dict[str, Any]:
    """Load check.json and confirm the fields the comment command acts on."""
    check = files.load_json(path, files.MAX_CHECK_BYTES, "check")
    if check.get("schema") != SCHEMA:
        raise ValueError("check.json has an unknown schema")
    files.require_mode(check, comments.MODE, "check.json")
    repository = github.require_str(check, "repository", "check.json")
    if not github.REPO_RE.fullmatch(repository):
        raise ValueError("check.json repository is malformed")
    github.require_int(check, "number", "check.json")
    files.require_comparison(check, "check.json")
    capped = check.get("capped")
    if type(capped) is not int or capped < 0:
        raise ValueError("check.json capped is not a count")
    if not isinstance(check.get("summary_finding"), bool):
        raise ValueError("check.json summary_finding is not a boolean")
    session_failure = check.get("session_failure")
    if session_failure is not None and (
        not isinstance(session_failure, str) or session_failure not in SESSION_FAILURES
    ):
        raise ValueError("check.json session_failure is unknown")
    for key in ("comments", "unplaced"):
        raw = check.get(key)
        if not isinstance(raw, list):
            raise ValueError(f"check.json {key} is not a list")
        for item in cast("list[Any]", raw):
            if not isinstance(item, dict):
                raise ValueError("check.json carries a malformed comment")
            comment = cast("dict[str, Any]", item)
            github.require_str(comment, "path", "check.json comment")
            github.require_int(comment, "line", "check.json comment")
            start = comment.get("start_line")
            if start is not None and (
                type(start) is not int or not 0 < start < int(comment["line"])
            ):
                raise ValueError("check.json comment has an invalid start_line")
            github.require_str(comment, "body", "check.json comment")
            if comment.get("severity") not in comments.SEVERITIES:
                raise ValueError("check.json comment has an unknown severity")
    return check
