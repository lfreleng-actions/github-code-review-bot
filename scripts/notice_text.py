# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The fixed text of a review notice: its reasons, sentences and marker.

Kept apart from ``review_notice``, which reads and writes, so every
word a notice can carry reads as one table, and so each skip reason
of ``selection_rules`` is classified here as notifying or silent.
"""

from __future__ import annotations

import re

from pull_reads import MAX_DIFF_BYTES, MAX_FILES
from review_files import SESSION_FAILURES
from session_usage import usage_model

ASK_AGAIN = (
    "To ask again, dispatch `code-review-antagonistic.yaml` in `{workflow}`"
    " naming this pull request, with `reassess` on."
)
ASK_AGAIN_MODEL = (
    "To ask again, dispatch `code-review-antagonistic.yaml` in `{workflow}`"
    " naming this pull request, with `reassess` on and another `model`,"
    " or change the default."
)
# Each reason a notice gives: its sentence, and whether the ask-again
# sentence follows it. The notice's own reasons include selected-head
# outcomes; every other key is a skip reason of selection_rules.
SENTENCES: dict[str, tuple[str, bool]] = {
    "no_review": (
        "The run selected this head and ended without posting a review: a"
        " session or a step failed, the base branch moved during the session,"
        " or the session gave nothing the bot could post. The run's summary"
        " says which.",
        True,
    ),
    "selection_failed": (
        "The run failed while selecting pull requests, before any session started.",
        True,
    ),
    "model_unavailable": (
        "The review session could not start because model `{model}` is not"
        " available to the review bot's Copilot account.",
        True,
    ),
    "session_failed": (
        "The review session failed before it produced a review.",
        True,
    ),
    "moved": ("The pull request changed while the bot was reading it.", True),
    "cap": (
        "The run was asked for more than it reviews at once, and this one was"
        " left out.",
        True,
    ),
    "already_assessed": (
        "The bot's ledger holds an earlier run's verdict on this head, so this"
        " run did not review it again.",
        True,
    ),
    "bot_author": (
        "Its author is not a bot this mode reviews"
        " (`config/antagonistic-authors.txt`).",
        False,
    ),
    "human_author": (
        "A person opened this pull request, and this mode reviews a person's"
        " pull request only when the dispatch sets `review_human_authors`.",
        False,
    ),
    "untrusted_author": (
        "Its author is not an OWNER or MEMBER of the organisation, so this mode"
        " does not review it.",
        False,
    ),
    "closed": ("The pull request is not open.", False),
    "draft": ("The pull request is a draft, and this mode reviews none.", False),
    "conflicting": ("The head conflicts with its base branch.", False),
    "already_approved": (
        "A reviewer has already approved this head, and this mode leaves an"
        " approved head alone.",
        False,
    ),
    "already_reviewed": (
        "This bot has already reviewed this head, and it reviews each head"
        " once; a new push gets a new review.",
        False,
    ),
    "round_cap": (
        "This pull request has had every antagonistic review its round cap"
        " allows; a maintainer takes it from here. To allow more, dispatch"
        " Code Monkey's revision of this pull request with"
        " `antagonistic_rounds`, or dispatch `code-review-antagonistic.yaml`"
        " naming it with `max_rounds`.",
        False,
    ),
    "too_large": (
        "The change is larger than this mode reads: over"
        f" {MAX_FILES} files or {MAX_DIFF_BYTES // 1024} KiB of patch.",
        False,
    ),
}
SESSION_FAILURE_NOTICE_REASONS = SESSION_FAILURES - {"session_missing"}
OWN_REASONS = (
    frozenset({"no_review", "selection_failed"}) | SESSION_FAILURE_NOTICE_REASONS
)
SELECTED_HEAD_REASONS = frozenset({"no_review"}) | SESSION_FAILURE_NOTICE_REASONS
# The skip reasons that earn a notice when a named run meets them.
NOTIFYING = frozenset(SENTENCES) - OWN_REASONS
# The skip reasons that never do: a repository that is archived,
# outside the organisation or without a head repository, where a
# comment is impossible or misplaced; the review feedback rules, which
# hold back a scan alone and so never meet a named pull request; the
# maintainer opt-out; and the reasons the approve mode alone records.
SILENT = frozenset(
    {
        "repository",
        "no_agent",
        "changes_requested",
        "copilot_pending",
        "copilot_feedback",
        "reviewer_feedback",
        "copilot_unreviewed",
        "copilot_findings",
        "governing_repository",
        "ci_pending",
        "ci_failing",
        "ci_none",
    }
)
MARKER_RE = re.compile(
    r"<!-- antagonistic-notice reason=(?P<reason>[a-z_]+)"
    r"(?: model=(?P<model>[a-z0-9.-]{1,100}))?"
    r" head=(?P<head>[0-9a-f]{40}) run=(?P<run>[1-9][0-9]*) -->\Z"
)


def notice_body(
    reason: str,
    head: str,
    bot_login: str,
    run_url: str,
    run_id: int,
    workflow: str,
    model: str | None = None,
) -> str:
    """The comment, ending with a marker for its reason, head, run and model."""
    sentence, ask = SENTENCES[reason]
    if reason == "model_unavailable":
        if not usage_model(model):
            raise ValueError("model_unavailable notice requires a valid model")
        sentence = sentence.format(model=model)
    if ask:
        ask_again = ASK_AGAIN_MODEL if reason == "model_unavailable" else ASK_AGAIN
        sentence += " " + ask_again.format(workflow=workflow)
    model_marker = f" model={model}" if reason == "model_unavailable" else ""
    return "\n".join(
        [
            f"🤖 Antagonistic review bot: this run posted no review of head"
            f" `{head[:12]}`.",
            "",
            sentence,
            "",
            "---",
            f"Automated notice by `{bot_login}`; see the [run]({run_url}). This"
            " is not a review, and the notice counts as none of the pull"
            " request's antagonistic rounds.",
            "",
            f"<!-- antagonistic-notice reason={reason}{model_marker}"
            f" head={head} run={run_id} -->",
        ]
    )
