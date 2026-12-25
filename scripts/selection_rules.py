# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The skip rules a pull request's state is judged by, in table order.

Kept apart from ``select_pulls``, which reads and orders, so the rules
read as one table (docs/DESIGN.md section 5) and so the antagonistic
applier can re-check the author rule live without loading the
selection flow.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import ledger
import pull_reads as reads
import review_verdict as verdicts
from selection_inputs import bot_identity

SKIP_REASONS = (
    "repository",
    "governing_repository",
    "bot_author",
    "human_author",
    "untrusted_author",
    "no_agent",
    "closed",
    "draft",
    "conflicting",
    "changes_requested",
    "already_approved",
    "copilot_pending",
    "copilot_feedback",
    "reviewer_feedback",
    "round_cap",
    "already_reviewed",
    "copilot_unreviewed",
    "copilot_findings",
    "ci_pending",
    "ci_failing",
    "ci_none",
    "already_assessed",
    "too_large",
    "moved",
    "cap",
)
# The author associations the approve mode reviews: an approval from
# this App counts toward the required review, so it must never stand in
# for the human read an outside author's change needs. A collaborator,
# a contributor or a missing association is untrusted; fork status is
# no part of it, since members open pull requests from their own forks.
# The antagonistic mode's thread rule counts a person's thread by the
# same two associations.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER"})
NO_AGENT_LABEL = "no-agent"
# The CI rule: the rollup states that keep the approve mode waiting.
CI_SKIPS = {"pending": "ci_pending", "failure": "ci_failing", "none": "ci_none"}
# A pending review was never submitted and a dismissed one no longer
# stands, so neither shows that its author read the head.
INERT_REVIEW_STATES = frozenset({"PENDING", "DISMISSED"})
# Antagonistic reviews one pull request takes, across all its heads,
# before a maintainer must take over: the review and Code Monkey's
# revision can feed each other, and this bounds the loop. A dispatch
# naming pull requests may raise or lift it with ``max_rounds``.
MAX_ROUNDS = 3


def cap_of(max_rounds: int | None) -> int | None:
    """The round cap in effect: the default, a dispatch's, or None for none."""
    if max_rounds is None:
        return MAX_ROUNDS
    return None if max_rounds == 0 else max_rounds


def cap_reached(rounds: int, max_rounds: int | None) -> bool:
    """Whether ``rounds`` reviews leave no room under the cap in effect."""
    cap = cap_of(max_rounds)
    return cap is not None and rounds >= cap


def max_rounds_of(selection: dict[str, Any]) -> int | None:
    """The dispatch's round cap a selection records, checked.

    None keeps the default cap, 0 lifts it, 1 to 999 sets it. The
    applier reads it from the digest-verified selection alone, so no
    result or flag can raise it.
    """
    value = selection.get("max_rounds")
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 999:
        raise ValueError("selection max_rounds is not empty, 0 or 1-999")
    return value


class Skips:
    """The pull requests a run left out: a count per reason and one row each."""

    def __init__(self) -> None:
        """Start every reason at zero so the output names them all."""
        self.counts: dict[str, int] = dict.fromkeys(SKIP_REASONS, 0)
        self.rows: list[dict[str, Any]] = []

    def add(self, candidate: dict[str, Any], reason: str) -> None:
        """Record one skipped pull request.

        ``head_sha`` is the head the state read returned, or None for a
        candidate skipped before that read.
        """
        self.counts[reason] += 1
        self.rows.append(
            {
                "repository": candidate["repository"],
                "number": candidate["number"],
                "url": candidate["url"],
                "title": candidate.get("title"),
                "head_sha": candidate.get("head_sha"),
                "reason": reason,
            }
        )


@dataclass(frozen=True)
class Rules:
    """What the rules need beyond the pull request: the mode and the memory.

    ``history`` reads a pull request's full review history; the
    antagonistic rules call it last, so a pull request an earlier rule
    skips costs no paginated read. ``governing`` holds the folded
    names of the repositories the approve mode never reviews.
    ``human_authors`` is the antagonistic opt-in that keeps a named
    pull request by an OWNER or MEMBER human. ``max_rounds`` is a
    dispatch's round cap: None for the default, 0 for none. ``named``
    is set when the dispatch named the pull requests, which in the
    antagonistic mode lifts the review feedback rules.
    """

    mode: str
    governing: frozenset[str] = frozenset()
    bot_authors: list[str] = field(default_factory=list[str])
    prior: dict[str, Any] = field(default_factory=ledger.empty_ledger)
    dry_run: bool = False
    reassess: bool = False
    bot_login: str | None = None
    human_authors: bool = False
    history: Callable[[str, int], list[dict[str, Any]]] | None = None
    max_rounds: int | None = None
    named: bool = False


def governing_skip(repo_name: str, rules: Rules) -> str | None:
    """The governing rule: the approve mode skips the repositories that govern it.

    An approval counts toward the required review, so it must never
    land on this bot's own code, its template or the policy it obeys.
    The antagonistic mode approves nothing and keeps reviewing there.
    """
    if rules.mode == "approve" and repo_name.lower() in rules.governing:
        return "governing_repository"
    return None


def author_skip(
    author: dict[str, Any] | None,
    *,
    mode: str,
    bot_authors: list[str],
    human_authors: bool = False,
    association: object = None,
) -> str | None:
    """The author rule's skip reason for this mode, or None to keep the pull request.

    The approve mode keeps humans alone. The antagonistic mode keeps
    the listed bots alone; an author that cannot be read is no listed
    bot, so it is a bot to skip in either mode. With ``human_authors``
    set, the antagonistic mode also keeps a human whose
    ``association`` is OWNER or MEMBER, and skips any other human as
    untrusted.
    """
    if mode == "approve":
        return "bot_author" if reads.is_bot_author(author) else None
    if author is None:
        return "bot_author"
    if not reads.is_bot_author(author):
        if not human_authors:
            return "human_author"
        return None if trusted_association(association) else "untrusted_author"
    login = author.get("login")
    if isinstance(login, str) and bot_identity(login) in bot_authors:
        return None
    return "bot_author"


def live_author_reason(state: dict[str, Any], selection: dict[str, Any]) -> str | None:
    """Why the live author may no longer take an antagonistic review, if so.

    The comment gate's author rule: the selection's bot list and its
    human author opt-in, applied to the author the gate reads.
    """
    authors = [
        str(login)
        for login in cast("list[Any]", selection.get("bot_authors") or [])
        if isinstance(login, str)
    ]
    humans = selection.get("review_human_authors") is True
    skip = author_skip(
        cast("dict[str, Any] | None", state.get("author")),
        mode="antagonistic",
        bot_authors=authors,
        human_authors=humans,
        association=state.get("author_association"),
    )
    if skip is None:
        return None
    if humans:
        return "the author is neither a listed bot nor an OWNER or MEMBER"
    return "the author is no longer a listed bot"


def trusted_association(association: object) -> bool:
    """Whether a pull request's ``author_association`` is OWNER or MEMBER."""
    return isinstance(association, str) and association in TRUSTED_ASSOCIATIONS


def reviewer_thread(opener: dict[str, Any], bot_login: str | None) -> bool:
    """Whether an unresolved thread's opener holds the antagonistic review.

    A maintainer counts: a ``User`` whose association on the opening
    comment is OWNER or MEMBER. So does this App: a ``Bot`` whose login
    folds to ``bot_login``. Anyone can open a thread on a public
    repository, so nobody else's holds it, and the account type keeps
    a human named like the App from standing in for it.
    """
    login = opener.get("login")
    if not isinstance(login, str):
        return False
    if opener.get("type") == "User":
        return trusted_association(opener.get("association"))
    return (
        opener.get("type") == "Bot"
        and bot_login is not None
        and bot_identity(login) == bot_identity(bot_login)
    )


def submitted_bot_reviews(reviews: list[dict[str, Any]], head_sha: str) -> list[str]:
    """The folded logins of every bot that submitted a review of this head.

    Folding drops the ``[bot]`` suffix, after which an App and a human
    account with the same name would match; only reviews GitHub marks
    as a bot's count, so a human can never stand in for an App.
    """
    return [
        bot_identity(str(review["author"]))
        for review in reviews
        if isinstance(review.get("author"), str)
        and review.get("is_bot") is True
        and review.get("commit") == head_sha
        and review.get("state") not in INERT_REVIEW_STATES
    ]


def reviewed_by(reviews: list[dict[str, Any]], login: str, head_sha: str) -> bool:
    """Whether the bot ``login`` has submitted a review of this head.

    GitHub keeps the review, so this outlives any ledger: a head this
    App already reviewed is never worth another session.
    """
    return bot_identity(login) in submitted_bot_reviews(reviews, head_sha)


def latest_copilot_review(
    reviews: list[dict[str, Any]], head_sha: str
) -> dict[str, Any] | None:
    """Copilot's newest submitted review of this head itself, or None.

    Newest by submission time; on a tie the later entry wins, since
    the history arrives oldest first. A review of an earlier head
    never counts, however clean.
    """
    latest: dict[str, Any] | None = None
    for review in reviews:
        author = review.get("author")
        if (
            isinstance(author, str)
            and review.get("is_bot") is True
            and reads.is_copilot(bot_identity(author))
            and review.get("commit") == head_sha
            and review.get("state") not in INERT_REVIEW_STATES
            and (
                latest is None
                or str(review.get("submitted_at") or "")
                >= str(latest.get("submitted_at") or "")
            )
        ):
            latest = review
    return latest


def copilot_clean(review: dict[str, Any], unresolved_threads: int) -> bool:
    """Whether Copilot's review, with its open threads, reads as clean.

    The classifier is Code Monkey's, vendored unchanged: a yellow
    assessment, a suppressed or previously missed finding, no
    recognised assessment, or a body it cannot read is never clean.
    """
    body = review.get("body")
    text = body if isinstance(body, str) else None
    return verdicts.classify(text, unresolved_threads).verdict == "clean"


def rounds_by(reviews: list[dict[str, Any]], login: str) -> int:
    """How many reviews the bot ``login`` has submitted, on any head."""
    own = bot_identity(login)
    return sum(
        1
        for review in reviews
        if isinstance(review.get("author"), str)
        and review.get("is_bot") is True
        and bot_identity(str(review["author"])) == own
        and review.get("state") not in INERT_REVIEW_STATES
    )


def waits_on_feedback(rules: Rules) -> bool:
    """Whether open review feedback holds the pull request back.

    The approve mode always waits: an approval must not land over a
    request for changes or an open thread. So does an antagonistic
    scan, which reads the heads Code Monkey would have nominated once
    its own review cycle ended clean. A dispatch naming the pull
    request is an explicit request for the second read, and is never
    turned down for feedback still open on it.
    """
    return not (rules.mode == "antagonistic" and rules.named)


def mode_skip(state: dict[str, Any], rules: Rules) -> str | None:
    """The rules one mode applies and the other does not.

    The approve mode waits for green CI, which an approval relies on.
    The antagonistic mode reviews a head once, and in a scan only after
    Copilot has reviewed it clean: a review of an earlier head, or none,
    does not count, and neither does one whose body still reports
    findings. It reads the full review history, since the state query's
    last 100 reviews can miss an old one of this head.
    """
    if rules.mode == "approve":
        return CI_SKIPS.get(str(state["ci"]))
    reviews = (
        rules.history(str(state["repository"]), int(state["number"]))
        if rules.history is not None
        else cast("list[dict[str, Any]]", state["reviews"])
    )
    if rules.bot_login and cap_reached(
        rounds_by(reviews, rules.bot_login), rules.max_rounds
    ):
        return "round_cap"
    if rules.bot_login and reviewed_by(reviews, rules.bot_login, state["head_sha"]):
        return "already_reviewed"
    if not waits_on_feedback(rules):
        return None
    copilot = latest_copilot_review(reviews, state["head_sha"])
    if copilot is None:
        return "copilot_unreviewed"
    if not copilot_clean(copilot, int(state["unresolved_copilot_threads"])):
        return "copilot_findings"
    return None


def has_no_agent_label(state: dict[str, Any]) -> bool:
    """Whether the pull request carries the case-insensitive opt-out label."""
    return any(
        str(label).casefold() == NO_AGENT_LABEL for label in state.get("labels", [])
    )


def first_skip(state: dict[str, Any], rules: Rules) -> str | None:
    """The first skip rule the pull request's state trips, in table order."""
    if state["repository_archived"] or state["head_repository"] is None:
        return "repository"
    governing = governing_skip(str(state["repository"]).partition("/")[2], rules)
    if governing is not None:
        return governing
    author = author_skip(
        state["author"],
        mode=rules.mode,
        bot_authors=rules.bot_authors,
        human_authors=rules.human_authors,
        association=state.get("author_association"),
    )
    if author is not None:
        return author
    if rules.mode == "approve" and not trusted_association(
        state.get("author_association")
    ):
        return "untrusted_author"
    if rules.mode == "antagonistic" and has_no_agent_label(state):
        return "no_agent"
    if state["state"] != "OPEN":
        return "closed"
    if state["is_draft"]:
        return "draft"
    if state["mergeable"] == "CONFLICTING":
        return "conflicting"
    feedback = waits_on_feedback(rules)
    if feedback and state["changes_requested"]:
        return "changes_requested"
    if state["approved_by"]:
        return "already_approved"
    if feedback and any(reads.is_copilot(login) for login in state["review_requests"]):
        return "copilot_pending"
    if feedback and state["unresolved_copilot_threads"]:
        return "copilot_feedback"
    if (
        feedback
        and rules.mode == "antagonistic"
        and any(
            reviewer_thread(opener, rules.bot_login)
            for opener in state["unresolved_thread_authors"]
        )
    ):
        return "reviewer_feedback"
    by_mode = mode_skip(state, rules)
    if by_mode is not None:
        return by_mode
    if not rules.reassess and ledger.already_assessed(
        rules.prior,
        state["repository"],
        state["number"],
        state["head_sha"],
        dry_run=rules.dry_run,
    ):
        return "already_assessed"
    return None
