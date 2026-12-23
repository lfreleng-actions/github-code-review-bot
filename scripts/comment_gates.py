# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Live gates for antagonistic comments and author hand-backs."""

from __future__ import annotations

from typing import Any, cast

import comment_body as body
import review_comments as comments
import review_files as files
import selection_rules as rules
from selection_inputs import bot_identity
from selection_rules import live_author_reason, reviewed_by, rounds_by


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
    if selection.get("mode") == comments.MODE and rules.has_no_agent_label(state):
        reasons.append("pull request carries the no-agent opt-out label")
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
