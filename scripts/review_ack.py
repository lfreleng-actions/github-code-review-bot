# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Tell a pull request that a live antagonistic run took it for review.

``post`` runs once per selected pull request, before the review job's
session starts, with a token that can write that one repository's
pull requests. It re-reads the pull request and posts one issue
comment, never a review: a review would count as one of the pull
request's rounds and mark the head reviewed before any session read
it.

The comment holds fixed text and values this script validated: the
head, the run URL and the bot login. Nothing from the pull request, a
session or a result reaches it. It ends with a hidden marker naming
the head and the run, which keeps a re-run of the job from posting a
second acknowledgement, and recovers a write whose reply was lost.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any, cast

import bot_github as github
import pull_reads
import review_recovery as recovery
from review_notice import COMMENTS_RE, NAME_RE, in_org
from selection_inputs import BOT_LOGIN_RE, bot_identity

SOURCE = "review_ack"
MARKER_RE = re.compile(
    r"<!-- antagonistic-ack head=(?P<head>[0-9a-f]{40}) run=(?P<run>[1-9][0-9]*) -->\Z"
)


def ack_body(head: str, bot_login: str, run_url: str, run_id: int) -> str:
    """The comment, ending with the marker that names head and run."""
    return "\n".join(
        [
            f"🤖 Antagonistic review bot: took head `{head[:12]}` for review in"
            f" [this run]({run_url}).",
            "",
            "The review posts as a comment review when the session ends. If it"
            " does not, a notice here says why.",
            "",
            "---",
            f"Automated notice by `{bot_login}`. This is not a review, and it"
            " counts as none of the pull request's antagonistic rounds.",
            "",
            f"<!-- antagonistic-ack head={head} run={run_id} -->",
        ]
    )


def own_ack(
    repository: str, number: int, bot_login: str, head: str, run_id: int
) -> dict[str, Any] | None:
    """This App's acknowledgement of ``head`` in run ``run_id``, or None.

    Only a comment GitHub types as a bot's, whose login folds to this
    App's and whose body ends with the marker, counts: a human who
    copies the marker suppresses nothing. A failed read raises.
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
            and found.group("head") == head
            and found.group("run") == str(run_id)
        ):
            return comment
    return None


def why_not(args: argparse.Namespace, bot_login: str) -> str | None:
    """The first condition the live pull request fails, or None to post."""
    repository, number, head = args.repository, args.number, args.head
    state = pull_reads.pull_author_state(repository, number)
    if state["state"] != "OPEN":
        return f"the pull request is {str(state['state']).lower()}"
    if state["head_sha"] != head:
        return f"its head moved from {head[:12]} to {str(state['head_sha'])[:12]}"
    if own_ack(repository, number, bot_login, head, args.run_id) is not None:
        return f"head {head[:12]} is already acknowledged for run {args.run_id}"
    return None


def post(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Send one issue comment, refusing any other endpoint before it leaves.

    The one place this module writes, so a call built some other way
    still cannot review, approve or label through it.
    """
    if not COMMENTS_RE.fullmatch(endpoint):
        raise ValueError("an acknowledgement posts an issue comment alone")
    return github.api_write("POST", endpoint, payload)


def run_post(args: argparse.Namespace) -> str:
    """Post the acknowledgement, or say why not; return the line that records it."""
    bot_login = f"{args.bot_slug}[bot]"
    ref = f"{args.repository}#{args.number}"
    reason = why_not(args, bot_login)
    if reason is not None:
        return f"{SOURCE}: no acknowledgement on {ref}: {reason}"
    payload = {"body": ack_body(args.head, bot_login, args.run_url, args.run_id)}
    endpoint = f"repos/{args.repository}/issues/{args.number}/comments"
    recovery.post_once(
        lambda: post(endpoint, payload),
        lambda: own_ack(
            args.repository, args.number, bot_login, args.head, args.run_id
        ),
        f"acknowledgement on {ref}",
    )
    return f"{SOURCE}: acknowledged {ref} at head {args.head[:12]}"


def build_parser() -> argparse.ArgumentParser:
    """Describe the post command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    posting = commands.add_parser(
        "post", help="post one acknowledgement or say why not"
    )
    posting.add_argument("--repository", required=True)
    posting.add_argument("--number", type=int, required=True)
    posting.add_argument("--head", required=True)
    posting.add_argument("--bot-slug", required=True)
    posting.add_argument("--run-id", type=int, required=True)
    posting.add_argument("--run-url", required=True)
    posting.add_argument("--workflow-repository", required=True)
    posting.add_argument("--org", required=True)
    posting.add_argument("--summary", type=Path)
    return parser


def usage_error(args: argparse.Namespace) -> str | None:
    """What makes the command line unusable, or None."""
    if not NAME_RE.fullmatch(args.org):
        return "--org must be an owner name"
    if not in_org(args.repository, args.org):
        return "--repository must be OWNER/REPO in --org"
    if args.number <= 0 or args.run_id <= 0:
        return "--number and --run-id must be positive integers"
    if not github.SHA_RE.fullmatch(args.head):
        return "--head must be a commit SHA"
    if not BOT_LOGIN_RE.fullmatch(args.bot_slug):
        return "--bot-slug must be an App slug"
    workflow = args.workflow_repository
    if not in_org(workflow, workflow.partition("/")[0]):
        return "--workflow-repository must be OWNER/REPO"
    expected = f"https://github.com/{workflow}/actions/runs/{args.run_id}"
    if args.run_url != expected:
        return f"--run-url must be {expected}"
    return None


def main(argv: list[str] | None = None) -> None:
    """Run ``post``; a GitHub or input failure exits 1."""
    parser = build_parser()
    args = parser.parse_args(argv)
    problem = usage_error(args)
    if problem is not None:
        parser.error(problem)
    try:
        line = run_post(args)
        print(line)
        if args.summary is not None:
            with args.summary.open("a", encoding="utf-8") as summary:
                summary.write(line + "\n")
    except (OSError, ValueError, github.GitHubError) as exc:
        parser.exit(1, f"{SOURCE}: {github.safe_message(exc)}\n")


if __name__ == "__main__":
    main()
