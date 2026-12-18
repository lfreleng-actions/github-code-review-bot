# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Build the bounded list of pull requests owed a review notice."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

import bot_github as github
import pull_changes
import pull_reads
import result_binding
import review_files as files
from notice_text import (
    NOTIFYING,
    SELECTED_HEAD_REASONS,
    SESSION_FAILURE_NOTICE_REASONS,
)
from select_pulls import MATRIX_LIMIT
from selection_inputs import parse_pull_requests
from selection_rules import reviewed_by
from session_usage import usage_model

MODE = "antagonistic"
SOURCE = "review_notice"


def warn(message: str) -> None:
    """A workflow warning on stderr, so stdout stays a clean list of outputs."""
    print(f"::warning::{SOURCE}: {message}", file=sys.stderr)


def in_org(repository: object, org: str) -> bool:
    """Whether ``repository`` is a well-formed ``owner/name`` in ``org``."""
    if not isinstance(repository, str) or not github.REPO_RE.fullmatch(repository):
        return False
    owner, _, name = repository.partition("/")
    return owner.lower() == org.lower() and name not in (".", "..")


def target(row: object, org: str) -> tuple[str, int, str] | None:
    """The repository, number and head of a selection row, or None."""
    if not isinstance(row, dict):
        return None
    data = cast("dict[str, Any]", row)
    repository, number, head = (
        data.get("repository"),
        data.get("number"),
        data.get("head_sha"),
    )
    if (
        not in_org(repository, org)
        or type(number) is not int
        or number <= 0
        or not isinstance(head, str)
        or not github.SHA_RE.fullmatch(head)
    ):
        return None
    return str(repository), number, head


def entry(
    repository: str,
    number: int,
    head: str,
    reason: str,
    model: str | None = None,
) -> dict[str, Any]:
    """One matrix entry, keyed as the selection keys its entries."""
    name = repository.partition("/")[2]
    item = {
        "key": f"{name}-{number}",
        "repository": repository,
        "repo_name": name,
        "number": number,
        "head_sha": head,
        "reason": reason,
    }
    if reason == "model_unavailable" and model is not None:
        item["model"] = model
    return item


def rows(value: object) -> list[Any]:
    """A selection list field, or empty when it is not a list."""
    return cast("list[Any]", value) if isinstance(value, list) else []


def page_count(total: int) -> int:
    """How many pages of ``MATRIX_LIMIT`` candidates ``total`` fills."""
    return -(-total // MATRIX_LIMIT)


def page_of(items: list[Any], page: int) -> list[Any]:
    """Page ``page`` of ``items``, empty past the last."""
    return items[page * MATRIX_LIMIT : (page + 1) * MATRIX_LIMIT]


def reviewed(item: dict[str, Any], bot_login: str) -> bool:
    """Whether this App reviewed the entry's head; an unreadable history says no."""
    repository, number = item["repository"], item["number"]
    try:
        history = pull_changes.pull_reviews(repository, number)
    except github.GitHubError as exc:
        warn(
            f"{repository}#{number} kept; its reviews could not be read:"
            f" {github.safe_message(exc)}"
        )
        return False
    return reviewed_by(history, bot_login, item["head_sha"])


def from_selection(
    selection: dict[str, Any],
    org: str,
    page: int,
    results_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The notices a succeeded selection owes on ``page``, and the page count.

    The candidates come from the selection alone, so paging holds the
    same ones each time. Verified apply results refine selected entries
    to session-failure causes; an unreadable history keeps an entry,
    since the selection vouches for it and ``post`` reads again. A named
    run's notifying skipped rows are owed their reason; a scan's are
    owed nothing, since nobody asked for them. Selection never both
    picks and skips one pull request. Selected-head outcomes are
    suppressed when this App has already reviewed that head.
    """
    files.require_mode(selection, MODE, "selection")
    if selection.get("dry_run") is not False:
        print(f"{SOURCE}: a dry run owes no notice", file=sys.stderr)
        return [], 0
    causes: dict[str, str] = {}
    if results_dir is not None:
        try:
            results, _, _ = result_binding.load_results(
                results_dir,
                selection,
                ("commented", "would-comment", "refused", "failed"),
            )
            causes = {
                str(result["key"]): str(result["session_failure"])
                for result in results
                if result.get("verified") is True
                and result.get("verdict") in {"refused", "failed"}
                and result.get("session_failure") in SESSION_FAILURE_NOTICE_REASONS
            }
        except (OSError, ValueError, RecursionError) as exc:
            warn(f"session failure causes unreadable; using no_review: {exc}")
    model = selection.get("model")
    candidates: list[dict[str, Any]] = []
    for row in rows(selection.get("pull_requests")):
        picked = target(row, org)
        if picked is not None:
            cause = causes.get(str(cast("dict[str, Any]", row).get("key")))
            if cause == "model_unavailable" and usage_model(model):
                candidates.append(entry(*picked, cause, str(model)))
            elif cause == "session_failed":
                candidates.append(entry(*picked, cause))
            else:
                candidates.append(entry(*picked, "no_review"))
    if rows(selection.get("explicit_pull_requests")):
        for row in rows(selection.get("skipped")):
            picked = target(row, org)
            reason = cast("dict[str, Any]", row).get("reason") if picked else None
            if picked is not None and reason in NOTIFYING:
                candidates.append(entry(*picked, str(reason)))
    candidates = unique(candidates)
    bot_login = selection.get("bot_login")
    own = bot_login if isinstance(bot_login, str) and bot_login else None
    found = [
        item
        for item in page_of(candidates, page)
        if (
            item["reason"] not in SELECTED_HEAD_REASONS
            or own is None
            or not reviewed(item, own)
        )
    ]
    return found, page_count(len(candidates))


def from_names(text: str, org: str, page: int) -> tuple[list[dict[str, Any]], int]:
    """The notices a failed selection owes the names on ``page``, and the page count.

    The names are sorted and paged before any read, so a page holds
    the same ones each time it is listed. Each on the page is read
    once, for its head: the listing job's token holds no check or
    status grant. Every name read is owed ``selection_failed`` at the
    head just read, whoever opened it and whatever its state, since a
    dispatch asked for it; one that cannot be read is left out with a
    warning.
    """
    names = sorted(parse_pull_requests(text, org))
    found: list[dict[str, Any]] = []
    for name, number in page_of(names, page):
        ref = f"{org}/{name}#{number}"
        try:
            state = pull_reads.pull_author_state(f"{org}/{name}", number)
        except github.GitHubError as exc:
            warn(f"{ref} left out; it could not be read: {github.safe_message(exc)}")
            continue
        found.append(
            entry(
                str(state["repository"]), number, state["head_sha"], "selection_failed"
            )
        )
    return found, page_count(len(names))


def unique(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per pull request, the first kept, sorted by repository and number."""
    kept: dict[tuple[str, int], dict[str, Any]] = {}
    for item in found:
        kept.setdefault((str(item["repository"]).lower(), int(item["number"])), item)
    return sorted(kept.values(), key=lambda item: (item["repository"], item["number"]))
