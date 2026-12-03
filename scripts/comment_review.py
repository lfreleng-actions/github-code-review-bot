# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Turn an antagonistic session into a check, then a check into a COMMENT review.

The antagonistic mode's applier. ``check`` runs offline against the
session artefact and writes the typed ``check.json`` the workflow
gates its write token on. ``comment`` re-reads the pull request live,
applies the gates, and is the only place the mode writes: one review
whose event is always ``COMMENT``, carrying the agent's findings
inline. It never approves and never requests changes, so the human
review the organisation requires stays required. A gate refusal is a
typed ``refused`` result and exit 0; a GitHub failure is exit 1.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import bot_evidence as evidence
import bot_github as github
import comment_body as body
import pull_changes
import pull_reads
import review_comments as comments
import review_files as files
import review_recovery as recovery
import selection_rules as rules
from selection_inputs import bot_identity
from selection_rules import live_author_reason, reviewed_by, rounds_by

SCHEMA = 1
# The only review event this mode sends. GitHub also accepts APPROVE
# and REQUEST_CHANGES; neither appears in this module.
EVENT = "COMMENT"
SOURCE = "comment_review"
UNPROCESSABLE = 422
OPENING = body.OPENING
DISCLAIMER = body.DISCLAIMER


def run_check(args: argparse.Namespace) -> None:
    """Offline check: verdict, target and the anchor of every comment."""
    selection = files.load_json(
        args.selection, evidence.MAX_EVIDENCE_BYTES, "selection"
    )
    files.require_mode(selection, comments.MODE, "selection")
    entry = files.find_entry(selection, args.key)
    verdict: dict[str, Any] | None = None
    failure: str | None = str(args.failure) if args.failure else None
    # Whether the final message of a session whose agent step succeeded
    # was read; a refusal of one is settled (see comments.check). The
    # artifact uploads after a timeout or a CLI failure too, so a
    # summary alone does not show the session completed, and a blank
    # one is a session that left no message.
    read = False
    if failure is None:
        text, failure = files.read_summary(args.session_dir)
        if text is not None:
            read = args.agent_outcome == "success" and bool(text.strip())
            verdict, failure = files.parse_verdict(text, comments.extract_verdict)
    if failure is not None:
        files.note(
            SOURCE, f"no usable verdict: {github.safe_message(ValueError(failure))}"
        )
    check = comments.check(
        entry,
        verdict,
        failure=failure,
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


def handback_due(
    check: dict[str, Any],
    state: dict[str, Any],
    selection: dict[str, Any],
    round_number: int,
) -> bool:
    """Whether this review should go back to its authoring bot for a round.

    Only with something to act on, a finding on a line or a defect the
    summary names, only to a bot that can revise (the hand-back
    authors), and never from the cap's last round (with no cap, any
    round may): after it, a maintainer decides what happens next. A
    human author is never handed back: the maintainer reads and acts.
    """
    actionable = body.finding_count(check) > 0 or check.get("summary_finding") is True
    cap = rules.max_rounds_of(selection)
    if not actionable or rules.cap_reached(round_number, cap):
        return False
    authors = cast("list[Any]", selection.get("handback_authors") or [])
    author = cast("dict[str, Any]", state.get("author") or {})
    login = author.get("login")
    return (
        author.get("is_bot") is True
        and isinstance(login, str)
        and bot_identity(login) in [str(name) for name in authors]
    )


def gate_reasons(
    check: dict[str, Any],
    state: dict[str, Any],
    history: list[dict[str, Any]],
    selection: dict[str, Any],
) -> list[str]:
    """Reasons the live pull request may no longer take this review.

    No CI or approval gate: nothing here approves, so neither can be
    relied on. The author must still be a listed bot, or with the
    human author opt-in an OWNER or MEMBER human, and the bot must
    not have reviewed this head already; ``history`` is every review,
    not the state query's last 100, so an old one is not missed.
    """
    reasons: list[str] = []
    if state.get("state") != "OPEN":
        reasons.append(f"pull request is {state.get('state')}")
    if state.get("is_draft"):
        reasons.append("pull request is a draft")
    reasons.extend(files.comparison_reasons(check, state))
    author = live_author_reason(state, selection)
    if author is not None:
        reasons.append(author)
    bot_login = selection.get("bot_login")
    max_rounds = rules.max_rounds_of(selection)
    if (
        isinstance(bot_login, str)
        and bot_login
        and reviewed_by(history, bot_login, check["head_sha"])
    ):
        reasons.append("this head already carries an antagonistic review")
    elif (
        isinstance(bot_login, str)
        and bot_login
        and rules.cap_reached(rounds_by(history, bot_login), max_rounds)
    ):
        reasons.append(
            f"the round cap of {rules.cap_of(max_rounds)} is reached;"
            " a maintainer takes it from here"
        )
    return reasons


def post(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Send one review, refusing any event but COMMENT before it leaves.

    The one place this module writes. The check runs at the call, so
    a payload built some other way still cannot approve or request
    changes through this applier.
    """
    if payload.get("event") != EVENT:
        raise ValueError("the antagonistic applier posts COMMENT reviews alone")
    return github.api_write("POST", endpoint, payload)


def earlier_review(
    check: dict[str, Any], selection: dict[str, Any], run_id: int
) -> tuple[dict[str, Any], re.Match[str]] | None:
    """This App's review of the checked head that names this run, or None."""
    bot_login = selection.get("bot_login")
    return recovery.own_review(
        str(check["repository"]),
        int(check["number"]),
        bot_login if isinstance(bot_login, str) else None,
        str(check["head_sha"]),
        run_id,
        recovery.ANTAGONISTIC_RE,
    )


def submit(
    check: dict[str, Any],
    selection: dict[str, Any],
    run_url: str,
    run_id: int,
    note: str = "",
    marker: str = "",
) -> tuple[dict[str, Any], bool]:
    """Post the one COMMENT review; return the reply and whether it went inline.

    GitHub refuses the whole review with 422 when it cannot place one
    comment, and creates nothing; the comments then travel in the
    body, so a stale anchor costs its placement and not the review.
    A transient failure is ambiguous instead: the review is looked for
    by the marker that names this run, taken as the reply when found,
    and never sent again.
    """
    repository, number = str(check["repository"]), int(check["number"])
    endpoint = f"repos/{repository}/pulls/{number}/reviews"

    def landed() -> dict[str, Any] | None:
        found = earlier_review(check, selection, run_id)
        return found[0] if found is not None else None

    def send(payload: dict[str, Any]) -> dict[str, Any]:
        return recovery.post_once(
            lambda: post(endpoint, payload),
            landed,
            f"review of {repository}#{number}",
        )

    found = body.findings_of(check, "comments")
    unplaced = body.findings_of(check, "unplaced")
    payload: dict[str, Any] = {
        "commit_id": check["head_sha"],
        "event": EVENT,
        "body": body.review_body(
            check, selection, run_url, folded=unplaced, note=note, marker=marker
        ),
    }
    if found:
        org = repository.partition("/")[0]
        payload["comments"] = [body.inline(comment, org) for comment in found]
    try:
        return send(payload), bool(found)
    except github.GitHubError as exc:
        if exc.status != UNPROCESSABLE or not found:
            raise
        files.note(
            SOURCE,
            "GitHub could not place the inline comments; folding them into the body",
        )
    payload = {
        "commit_id": check["head_sha"],
        "event": EVENT,
        "body": body.review_body(
            check,
            selection,
            run_url,
            folded=[*found, *unplaced],
            note=note,
            marker=marker,
        ),
    }
    return send(payload), False


def review_url_of(reply: dict[str, Any]) -> str | None:
    """The review's link from a reply or a read-back, when it carries one."""
    url = reply.get("html_url")
    return url if isinstance(url, str) else None


def comment_live(
    args: argparse.Namespace,
    check: dict[str, Any],
    selection: dict[str, Any],
    result: dict[str, Any],
) -> None:
    """Re-read the pull request, then post the review or record why not.

    A re-run after an ambiguous write looks first for an earlier
    attempt's review that names this run, and records that review as
    this run's outcome instead of posting a second one.
    """
    repository, number = str(check["repository"]), int(check["number"])
    reasons = cast("list[str]", result["reasons"])
    state = pull_reads.pull_state(repository, number)
    history = pull_changes.pull_reviews(repository, number)
    bot_login = selection.get("bot_login")
    own = bot_login if isinstance(bot_login, str) and bot_login else None
    earlier = (
        earlier_review(check, selection, args.run_id)
        if not args.dry_run and own and reviewed_by(history, own, check["head_sha"])
        else None
    )
    if earlier is not None:
        review, marker = earlier
        result["review_url"] = review_url_of(review)
        result["round"] = int(marker.group("round"))
        result["verdict"] = "commented"
        result["handback"] = marker.group("kind") == "handback"
        return
    reasons.extend(gate_reasons(check, state, history, selection))
    round_number = 1 + (rounds_by(history, own) if own else 0)
    handing_back = bool(args.handback) and handback_due(
        check, state, selection, round_number
    )
    result["round"] = round_number
    if reasons:
        result["verdict"] = "refused"
    elif args.dry_run:
        result["verdict"] = "would-comment"
    else:
        head = str(check["head_sha"])
        reply, placed = submit(
            check,
            selection,
            args.run_url,
            args.run_id,
            body.round_note(round_number, handing_back, rules.max_rounds_of(selection)),
            body.handback_marker(round_number, head, args.run_id)
            if handing_back
            else body.review_marker(round_number, head, args.run_id),
        )
        result["review_url"] = review_url_of(reply)
        result["inline"] = placed
        result["verdict"] = "commented"
        result["handback"] = handing_back


def run_comment(args: argparse.Namespace) -> None:
    """Gate the live pull request, then comment or record why not."""
    check = validated_check(args.check)
    selection = files.load_json(
        args.selection, evidence.MAX_EVIDENCE_BYTES, "selection"
    )
    files.require_mode(selection, comments.MODE, "selection")
    repository, number = str(check["repository"]), int(check["number"])
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "key": check.get("key"),
        "repository": repository,
        "number": number,
        "url": check.get("url"),
        "title": check.get("title"),
        "head_sha": check["head_sha"],
        "verdict": "refused",
        "tier": None,
        "reasons": list(cast("list[str]", check.get("reasons") or [])),
        "summary": check.get("summary"),
        "findings": [],
        "comment_count": body.finding_count(check),
        "dropped_count": len(cast("list[Any]", check.get("dropped") or [])),
        "capped_count": check["capped"],
        "inline": None,
        "injection_attempts": check.get("injection_attempts") or [],
        "review_url": None,
        "round": None,
        "handback": False,
        "settled": False,
        "dry_run": bool(args.dry_run),
        "run_attempt": args.run_attempt,
        "premium_requests": check.get("premium_requests"),
        "agent_seconds": check.get("agent_seconds"),
        "usage": check.get("usage"),
    }
    reasons = cast("list[str]", result["reasons"])
    if check.get("commentable") is True:
        comment_live(args, check, selection, result)
    elif not reasons:
        reasons.append("check found no usable verdict")
    if check.get("commentable") is not True:
        result["settled"] = check.get("settled") is True
    files.write_json(args.output, result)
    review_url = result["review_url"] or "-"
    print(f"comment: {result['verdict']} {repository}#{number} review={review_url}")


def build_parser() -> argparse.ArgumentParser:
    """Describe the check and comment commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="offline verdict and anchor check")
    check.add_argument("--selection", type=Path, required=True)
    check.add_argument("--key", required=True)
    check.add_argument("--session-dir", type=Path, required=True)
    check.add_argument("--failure", default=None)
    check.add_argument("--agent-outcome", default=None)
    check.add_argument("--output", type=Path, required=True)
    check.add_argument("--summary", type=Path, required=True)
    check.set_defaults(handler=run_check)

    comment = commands.add_parser("comment", help="gate live state and comment")
    comment.add_argument("--check", type=Path, required=True)
    comment.add_argument("--selection", type=Path, required=True)
    comment.add_argument("--output", type=Path, required=True)
    comment.add_argument("--run-url", required=True)
    comment.add_argument("--run-id", type=int, required=True)
    comment.add_argument("--run-attempt", type=int, required=True)
    comment.add_argument("--dry-run", action="store_true")
    comment.add_argument("--handback", action="store_true")
    comment.set_defaults(handler=run_comment)
    return parser


def main(argv: list[str] | None = None) -> None:
    """Dispatch a command, keeping operational failures on the error path."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "comment" and args.run_id <= 0:
        parser.error("--run-id must be a positive integer")
    handler = cast("Callable[[argparse.Namespace], None]", args.handler)
    try:
        handler(args)
    except (OSError, ValueError, github.GitHubError) as exc:
        parser.exit(1, f"comment_review: {github.safe_message(exc)}\n")


if __name__ == "__main__":
    main()
