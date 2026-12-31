# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Tell a pull request that the antagonistic review it was owed did not land.

``list`` runs in a trusted job whose token reads public repositories
and writes nothing. It names the pull requests a live run was asked to
review and left without a review of their head, and prints ``count=``,
``pages=`` and ``matrix=`` lines for the outputs; everything else goes
to stderr. One matrix runs at most 256 jobs, so the candidates the
run's input names are sorted and split into pages of 256 before any
live read, and ``--page`` picks one: a page holds the same candidates
however often it is listed, so the bound loses no notice owed.
``post`` runs once per matrix entry with a token that can write that
one repository's pull requests. It re-reads the pull request and posts
one issue comment, never a review: a review would count as one of the
pull request's rounds and mark the head reviewed, so the head could
never get the review it is still owed.

The comment holds fixed text and values this script validated: the
head, the run URL, the two repository names, the bot login, the
closed-set cause and (for an unavailable model) the model in the
verified selection. No session text reaches it. It ends with a hidden
marker naming the reason, the head and the run, plus the model for an
unavailable-model notice. The marker prevents a duplicate for the same
head, reason and model, and recovers a write whose reply was lost.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, cast

import bot_evidence as evidence
import bot_github as github
import pull_changes
import pull_reads
import review_files as files
import review_recovery as recovery
from notice_candidates import (
    from_names,
    from_selection,
    in_org,
    unique,
)
from notice_text import (
    MARKER_RE,
    SELECTED_HEAD_REASONS,
    SENTENCES,
    notice_body,
)
from pull_reads import SelectionError
from select_pulls import MATRIX_LIMIT as MATRIX_LIMIT
from selection_inputs import BOT_LOGIN_RE, bot_identity
from selection_rules import has_no_agent_label, reviewed_by
from session_usage import usage_model

MODE = "antagonistic"
SOURCE = "review_notice"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# The one endpoint this module writes to.
COMMENTS_RE = re.compile(
    r"repos/[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+/issues/[1-9][0-9]*/comments"
)


def own_notice(
    repository: str,
    number: int,
    bot_login: str,
    head: str,
    reason: str,
    run_id: int | None = None,
    model: str | None = None,
) -> dict[str, Any] | None:
    """This App's notice for ``head`` and ``reason``, or None.

    Only a comment GitHub types as a bot's, whose login folds to this
    App's and whose body ends with the marker, counts: a human who
    copies the marker suppresses nothing. A model-unavailable notice
    also matches the selection's model. With ``run_id`` the marker must
    name that run too. A failed read raises.
    """
    own = bot_identity(bot_login)
    for comment in github.api_list(
        f"repos/{repository}/issues/{number}/comments?per_page=100"
    ):
        user = comment.get("user")
        data = cast("dict[str, Any]", user) if isinstance(user, dict) else {}
        login, body = data.get("login"), comment.get("body")
        if not (
            data.get("type") == "Bot"
            and isinstance(login, str)
            and bot_identity(login) == own
            and isinstance(body, str)
        ):
            continue
        found = MARKER_RE.search(body.rstrip())
        if (
            found is not None
            and found.group("reason") == reason
            and found.group("head") == head
            and (run_id is None or found.group("run") == str(run_id))
            and (
                found.group("model") == model
                if reason == "model_unavailable"
                else found.group("model") is None
            )
        ):
            return comment
    return None


def why_not(args: argparse.Namespace, bot_login: str) -> str | None:
    """The first condition the live pull request fails, or None to post.

    A selected-head outcome lapses when the pull request closes or this
    App's review of the head lands. A refused selection or skipped
    request is owed its notice whatever its state or review history.
    The state read leaves out the base branch, which may be gone by now.
    """
    repository, number, head = args.repository, args.number, args.head
    state = pull_reads.pull_author_state(repository, number)
    if has_no_agent_label(state):
        return "pull request carries the no-agent opt-out label"
    selected = args.reason in SELECTED_HEAD_REASONS
    if selected and state["state"] != "OPEN":
        return f"the pull request is {str(state['state']).lower()}"
    if state["head_sha"] != head:
        return f"its head moved from {head[:12]} to {str(state['head_sha'])[:12]}"
    if selected and reviewed_by(
        pull_changes.pull_reviews(repository, number), bot_login, head
    ):
        return f"this App has reviewed head {head[:12]}"
    if (
        own_notice(
            repository, number, bot_login, head, args.reason, model=args.model or None
        )
        is not None
    ):
        return f"a {args.reason} notice for head {head[:12]} is already posted"
    return None


def post(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Send one issue comment, refusing any other endpoint before it leaves.

    The one place this module writes, so a call built some other way
    still cannot review, approve or label through it.
    """
    if not COMMENTS_RE.fullmatch(endpoint):
        raise ValueError("a review notice posts an issue comment alone")
    return github.api_write("POST", endpoint, payload)


def run_post(args: argparse.Namespace) -> str:
    """Post the notice, or say why not; return the line that records it."""
    bot_login = f"{args.bot_slug}[bot]"
    ref = f"{args.repository}#{args.number}"
    reason = why_not(args, bot_login)
    if reason is not None:
        return f"{SOURCE}: no notice on {ref}: {reason}"
    payload = {
        "body": notice_body(
            args.reason,
            args.head,
            bot_login,
            args.run_url,
            args.run_id,
            args.workflow_repository,
            args.model or None,
        )
    }
    endpoint = f"repos/{args.repository}/issues/{args.number}/comments"
    recovery.post_once(
        lambda: post(endpoint, payload),
        lambda: own_notice(
            args.repository,
            args.number,
            bot_login,
            args.head,
            args.reason,
            args.run_id,
            args.model or None,
        ),
        f"notice on {ref}",
    )
    return f"{SOURCE}: posted a {args.reason} notice on {ref} for head {args.head[:12]}"


def run_list(args: argparse.Namespace) -> None:
    """Print the ``count=``, ``pages=`` and ``matrix=`` lines of one page owed."""
    if args.selection is not None:
        selection = files.load_json(
            args.selection, evidence.MAX_EVIDENCE_BYTES, "selection"
        )
        found, pages = from_selection(selection, args.org, args.page, args.results)
    else:
        found, pages = from_names(args.pull_requests, args.org, args.page)
    owed = unique(found)
    print(f"count={len(owed)}")
    print(f"pages={pages}")
    print(f"matrix={json.dumps({'include': owed}, separators=(',', ':'))}")
    print(
        f"{SOURCE}: {len(owed)} pull request(s) owed a notice on page"
        f" {args.page} of {pages}",
        file=sys.stderr,
    )


# A notice no longer depends on the author, so the bot author list goes
# unread; the option stays so the workflow's existing call still parses.
UNUSED_AUTHORS = "accepted and ignored: a notice is owed whoever the author"


def build_parser() -> argparse.ArgumentParser:
    """Describe the list and post commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="the pull requests owed a notice")
    listing.add_argument("--org", required=True)
    listing.add_argument("--bot-authors-file", type=Path, help=UNUSED_AUTHORS)
    source = listing.add_mutually_exclusive_group(required=True)
    source.add_argument("--selection", type=Path)
    source.add_argument("--pull-requests")
    listing.add_argument("--page", type=int, default=0)
    listing.add_argument("--results", type=Path)
    posting = commands.add_parser("post", help="post one notice or say why not")
    posting.add_argument("--repository", required=True)
    posting.add_argument("--number", type=int, required=True)
    posting.add_argument("--head", required=True)
    posting.add_argument("--reason", required=True)
    posting.add_argument("--model", default="")
    posting.add_argument("--bot-slug", required=True)
    posting.add_argument("--bot-authors-file", type=Path, help=UNUSED_AUTHORS)
    posting.add_argument("--run-id", type=int, required=True)
    posting.add_argument("--run-url", required=True)
    posting.add_argument("--workflow-repository", required=True)
    posting.add_argument("--summary", type=Path)
    return parser


def usage_error(args: argparse.Namespace) -> str | None:
    """What makes the command line unusable, or None."""
    if args.command == "list":
        if not NAME_RE.fullmatch(args.org):
            return "--org must be an owner name"
        return None if args.page >= 0 else "--page must be zero or more"
    if not in_org(args.repository, args.repository.partition("/")[0]):
        return "--repository must be OWNER/REPO"
    if not in_org(args.workflow_repository, args.workflow_repository.partition("/")[0]):
        return "--workflow-repository must be OWNER/REPO"
    if args.number <= 0 or args.run_id <= 0:
        return "--number and --run-id must be positive integers"
    if not github.SHA_RE.fullmatch(args.head):
        return "--head must be a commit SHA"
    if args.reason not in SENTENCES:
        return f"--reason must be one of {', '.join(sorted(SENTENCES))}"
    if args.reason == "model_unavailable" and not usage_model(args.model):
        return "--model must be a valid selected model for model_unavailable"
    if not BOT_LOGIN_RE.fullmatch(args.bot_slug):
        return "--bot-slug must be an App slug"
    expected = (
        f"https://github.com/{args.workflow_repository}/actions/runs/{args.run_id}"
    )
    if args.run_url != expected:
        return f"--run-url must be {expected}"
    return None


def main(argv: list[str] | None = None) -> None:
    """Dispatch a command; a GitHub or input failure exits 1."""
    parser = build_parser()
    args = parser.parse_args(argv)
    problem = usage_error(args)
    if problem is not None:
        parser.error(problem)
    try:
        if args.command == "list":
            run_list(args)
            return
        line = run_post(args)
        print(line)
        if args.summary is not None:
            with args.summary.open("a", encoding="utf-8") as summary:
                summary.write(line + "\n")
    except (OSError, ValueError, SelectionError, github.GitHubError) as exc:
        parser.exit(1, f"{SOURCE}: {github.safe_message(exc)}\n")


if __name__ == "__main__":
    main()
