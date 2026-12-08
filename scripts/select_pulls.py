# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Choose the pull requests a run will review and write the trusted selection.

Runs in the trusted select job with a read token. Scans the open
pull requests of an organisation, or reads the ones named on the
command line, drops every one a skip rule catches, orders the rest
oldest-updated first and caps the list. For each survivor it records
the head SHA the review job will check out, the reviews and checks
the apply job will re-verify, the bounded diff the agent reads and
the base repository's own ``AGENTS.md`` at the base SHA.

The mode decides whose pull requests qualify. ``approve`` reviews
human authors alone and skips every bot. ``antagonistic`` inverts
that: it reviews the bots the author file lists and skips humans and
every other bot. CI state gates the approve mode alone, since only an
approval relies on it; a listed commit status waiting longer than
``--stale-status-minutes`` is stale and does not hold CI at pending.

Named pull requests bypass the exclusion list, the search and, in the
antagonistic mode, the feedback rules; every other rule applies to them.
When both pull requests and repositories are named, the pull requests
win and the repository scope is recorded but not searched.

Outputs in ``--output-dir``: ``selection.json``, ``matrix.json``,
``excluded-repos.txt`` and ``selection-summary.md``. The prior ledger
is read, never written.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import bot_github as github
import ledger
import pull_changes as changes
import pull_guidance as guidance
import pull_reads as reads
import pull_rounds as rounds
from pull_checks import StalePolicy
from pull_reads import SelectionError
from selection_inputs import (
    load_bot_authors,
    load_exclusions,
    load_governing_repos,
    load_stale_statuses,
    named_candidates,
    parse_approve_tiers,
    parse_human_authors,
    parse_max_ai_credits,
    parse_max_pull_requests,
    parse_max_rounds,
    parse_mode,
    parse_pull_requests,
    parse_reasoning_effort,
    parse_repositories,
    parse_stale_status_minutes,
)
from selection_outputs import write_outputs
from selection_rules import Rules, Skips, author_skip, first_skip, governing_skip

SCHEMA = 1
# GitHub expands at most 256 jobs from one matrix; a larger selection
# would fail at the review job rather than run.
MATRIX_LIMIT = 256
# The verifier refuses a selection.json over 16 MiB. Bodies and
# patches are bounded per pull request, but 256 of them could still
# exceed that, so the cumulative serialised size stops the selection
# first, with headroom for the header fields and indentation.
MAX_SELECTION_BYTES = 12 * 1024 * 1024


def searched_candidates(
    org: str,
    repositories: list[str],
    *,
    exclusions: set[str],
    rules: Rules,
    skips: Skips,
) -> tuple[list[dict[str, Any]], int]:
    """Search the organisation and apply the rules the payload alone answers.

    Returns the surviving candidates and how many the search returned.
    """
    pulls = reads.search_open_pulls(org, repositories)
    kept: list[dict[str, Any]] = []
    for pull in pulls:
        repo_data = reads.require_object(pull.get("repository"), "search repository")
        full = github.require_str(repo_data, "nameWithOwner", "search repository")
        owner, _, name = full.partition("/")
        candidate = {
            "repository": full,
            "number": github.require_int(pull, "number", "search pull request"),
            "url": github.require_str(pull, "url", "search pull request"),
            "title": reads.optional_str(pull.get("title"), "search pull request"),
        }
        if owner.lower() != org.lower() or name.lower() in exclusions:
            skips.add(candidate, "repository")
            continue
        author = pull.get("author")
        reason = governing_skip(name, rules) or author_skip(
            reads.require_object(author, "search author")
            if author is not None
            else None,
            mode=rules.mode,
            bot_authors=rules.bot_authors,
            # A scan never selects a human; the opt-in needs named pulls.
            human_authors=False,
        )
        if reason is not None:
            skips.add(candidate, reason)
            continue
        kept.append(candidate)
    return kept, len(pulls)


def read_state(
    candidate: dict[str, Any], *, named: bool, stale: StalePolicy
) -> dict[str, Any]:
    """Read one candidate's state, treating an unreadable named one as operator error.

    The stale status rule judges age at the read itself, so a status
    that crosses the bound while earlier candidates are read counts.
    """
    policy = replace(stale, now=datetime.now(UTC))
    try:
        return reads.pull_state(candidate["repository"], candidate["number"], policy)
    except github.GitHubError as exc:
        if not named:
            raise
        raise SelectionError(
            f"named pull request {candidate['repository']}#{candidate['number']} "
            f"cannot be read: {exc}"
        ) from exc


def assess(
    candidates: list[dict[str, Any]],
    *,
    named: bool,
    rules: Rules,
    skips: Skips,
    stale: StalePolicy,
) -> list[dict[str, Any]]:
    """Read each candidate and keep the ones no skip rule catches.

    Each survivor carries its state plus the files and commits the
    entry needs, the base repository's guidance, and in the
    antagonistic mode this App's earlier rounds; the diff and the
    rounds are read last because they are the costly part.
    """
    survivors: list[dict[str, Any]] = []
    for candidate in candidates:
        state = read_state(candidate, named=named, stale=stale)
        read = ("repository", "url", "title", "head_sha")
        current = {**candidate, **{k: state[k] for k in read}}
        reason = first_skip(state, rules)
        if reason is not None:
            skips.add(current, reason)
            continue
        files, diff_bytes, too_large, commits = changes.pull_comparison(
            state["repository"], state["base_sha"], state["head_sha"]
        )
        if too_large:
            skips.add(current, "too_large")
            continue
        if moved(state):
            skips.add(current, "moved")
            continue
        survivors.append(
            {
                **state,
                "files": files,
                "diff_bytes": diff_bytes,
                "commits": commits,
                "guidance": guidance.base_guidance(
                    state["repository"], state["base_sha"]
                ),
                **earlier_rounds(state, rules),
            }
        )
    return survivors


def earlier_rounds(state: dict[str, Any], rules: Rules) -> dict[str, Any]:
    """This App's earlier reviews and findings on the pull request.

    Empty, at no read, in the approve mode and on a first round: only
    a full review history holding a submitted review by this App
    sends the selection to read the review threads.
    """
    rounds_read: dict[str, Any] = {
        "earlier_reviews": [],
        "earlier_findings": [],
        "earlier_findings_truncated": False,
    }
    if rules.mode != "antagonistic" or not rules.bot_login or rules.history is None:
        return rounds_read
    repository, number = str(state["repository"]), int(state["number"])
    reviews = rounds.earlier_reviews(rules.history(repository, number), rules.bot_login)
    if not reviews:
        return rounds_read
    findings, truncated = rounds.earlier_findings(
        repository, number, rules.bot_login, state["author"]
    )
    return {
        "earlier_reviews": reviews,
        "earlier_findings": findings,
        "earlier_findings_truncated": truncated,
    }


def moved(state: dict[str, Any]) -> bool:
    """Whether the pull request moved off the comparison the entry records.

    The files and commits are read by SHA, so they always belong to the
    recorded comparison; a pull request that has since moved would only
    be refused at apply, so it is skipped now and the next run reads
    the new comparison.
    """
    live = reads.pull_identity(state["repository"], state["number"])
    return any(live[key] != state[key] for key in reads.IDENTITY_KEYS)


def build_entry(state: dict[str, Any]) -> dict[str, Any]:
    """The per-pull-request entry the later jobs consume."""
    return {
        "key": f"{state['repo_name']}-{state['number']}",
        "repository": state["repository"],
        "repo_name": state["repo_name"],
        "number": state["number"],
        "url": state["url"],
        "title": state["title"],
        "body": state["body"],
        "author": state["author"]["login"],
        "author_association": state["author_association"],
        "head_sha": state["head_sha"],
        "head_repository": state["head_repository"],
        "head_ref": state["head_ref"],
        "base_ref": state["base_ref"],
        "base_sha": state["base_sha"],
        "is_fork": state["is_fork"],
        "labels": state["labels"],
        "created_at": state["created_at"],
        "updated_at": state["updated_at"],
        "ci": state["ci"],
        "checks": state["checks"],
        "stale_statuses": state["stale_statuses"],
        "reviews": state["reviews"],
        "commits": state["commits"],
        "files": state["files"],
        "diff_bytes": state["diff_bytes"],
        "guidance": state["guidance"],
        "earlier_reviews": state["earlier_reviews"],
        "earlier_findings": state["earlier_findings"],
        "earlier_findings_truncated": state["earlier_findings_truncated"],
    }


def order_key(state: dict[str, Any]) -> tuple[str, str, int]:
    """Oldest update first, then a stable name for determinism."""
    return (str(state["updated_at"]), str(state["repository"]), int(state["number"]))


def choose(
    survivors: list[dict[str, Any]], *, max_pull_requests: int, skips: Skips
) -> list[dict[str, Any]]:
    """Cap the survivors by count and by serialised size, then build the entries."""
    cap = min(max_pull_requests, MATRIX_LIMIT) if max_pull_requests else MATRIX_LIMIT
    used_bytes = 0
    chosen: list[dict[str, Any]] = []
    for state in sorted(survivors, key=order_key):
        entry = build_entry(state)
        size = len(json.dumps(entry, indent=2).encode("utf-8"))
        if len(chosen) >= cap or used_bytes + size > MAX_SELECTION_BYTES:
            skips.add(state, "cap")
            continue
        used_bytes += size
        chosen.append(entry)
    return sorted(
        chosen, key=lambda entry: (str(entry["repository"]), int(entry["number"]))
    )


def build_selection(args: argparse.Namespace) -> dict[str, Any]:
    """Run the whole selection and return it."""
    mode = parse_mode(args.mode)
    targets = parse_pull_requests(args.pull_requests, args.org)
    explicit = parse_repositories(args.repositories)
    exclusions = set(load_exclusions(args.exclude_file, args.exclude_repos))
    max_pull_requests = parse_max_pull_requests(args.max_pull_requests)
    approve_tiers = parse_approve_tiers(args.approve_tiers)
    reasoning_effort = parse_reasoning_effort(args.reasoning_effort)
    max_ai_credits = parse_max_ai_credits(args.max_ai_credits)
    stale_minutes = parse_stale_status_minutes(args.stale_status_minutes)
    stale_contexts = load_stale_statuses(args.stale_statuses_file)
    stale = StalePolicy(
        contexts=frozenset(stale_contexts),
        minutes=stale_minutes,
        now=datetime.now(UTC),
    )
    bot_authors: list[str] = []
    handback_authors: list[str] = []
    if mode == "antagonistic":
        # The antagonistic mode can never approve: a tier here is a
        # misconfigured caller, refused rather than ignored.
        if approve_tiers:
            raise SelectionError("the antagonistic mode approves nothing; pass none")
        bot_authors = load_bot_authors(args.bot_authors_file)
        handback_authors = load_bot_authors(args.handback_authors_file)
        if not bot_authors:
            raise SelectionError("the antagonistic mode needs a bot author list")
    histories: dict[tuple[str, int], list[dict[str, Any]]] = {}

    def history(repository: str, number: int) -> list[dict[str, Any]]:
        """The full review history, read once per pull request."""
        key = (repository, number)
        if key not in histories:
            histories[key] = changes.pull_reviews(
                repository, number, reads.bot_login(args.bot_slug)
            )
        return histories[key]

    rules = Rules(
        mode=mode,
        human_authors=parse_human_authors(
            bool(args.review_human_authors), mode, targets
        ),
        governing=frozenset(load_governing_repos(args.governing_repos_file, mode)),
        bot_authors=bot_authors,
        prior=ledger.load_ledger(args.ledger),
        dry_run=bool(args.dry_run),
        reassess=bool(args.reassess),
        bot_login=reads.bot_login(args.bot_slug),
        history=history if mode == "antagonistic" else None,
        max_rounds=parse_max_rounds(args.max_rounds, mode, targets),
        named=bool(targets),
    )
    skips = Skips()
    if targets:
        candidates = named_candidates(args.org, targets)
        seen = len(candidates)
    else:
        candidates, seen = searched_candidates(
            args.org, explicit, exclusions=exclusions, rules=rules, skips=skips
        )
    survivors = assess(
        candidates, named=bool(targets), rules=rules, skips=skips, stale=stale
    )
    chosen = choose(survivors, max_pull_requests=max_pull_requests, skips=skips)
    return {
        "schema": SCHEMA,
        "org": args.org,
        "mode": mode,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dry_run": bool(args.dry_run),
        "model": args.model,
        "reasoning_effort": reasoning_effort,
        "max_ai_credits": max_ai_credits,
        "approve_tiers": approve_tiers,
        "stale_status_contexts": stale_contexts,
        "stale_status_minutes": stale_minutes,
        "bot_authors": bot_authors,
        "handback_authors": handback_authors,
        "review_human_authors": rules.human_authors,
        "max_rounds": rules.max_rounds,
        "bot_login": reads.bot_login(args.bot_slug),
        "explicit_pull_requests": [
            f"{args.org}/{name}#{number}" for name, number in targets
        ],
        "explicit_repositories": explicit,
        "exclusions": sorted(exclusions),
        "governing_repositories": sorted(rules.governing),
        "candidates_seen": seen,
        "skip_counts": skips.counts,
        "skipped": skips.rows,
        "pull_requests": chosen,
    }


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", required=True)
    parser.add_argument("--mode", default="approve")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--approve-tiers", required=True)
    parser.add_argument("--reasoning-effort", default="")
    parser.add_argument("--max-ai-credits", default="")
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--reassess", action="store_true")
    parser.add_argument("--review-human-authors", action="store_true")
    parser.add_argument("--max-rounds", default="")
    parser.add_argument("--pull-requests", default="")
    parser.add_argument("--repositories", default="")
    parser.add_argument("--exclude-file", type=Path)
    parser.add_argument("--exclude-repos", default="")
    parser.add_argument("--governing-repos-file", type=Path)
    parser.add_argument("--bot-authors-file", type=Path)
    parser.add_argument("--handback-authors-file", type=Path)
    parser.add_argument("--max-pull-requests", default="10")
    parser.add_argument("--stale-statuses-file", type=Path)
    parser.add_argument("--stale-status-minutes", default="0")
    parser.add_argument("--bot-slug", default="")
    return parser


def main(argv: list[str] | None = None) -> None:
    """Run the selection and write its outputs."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        selection = build_selection(args)
        write_outputs(args.output_dir, selection)
    except (
        OSError,
        ValueError,
        SelectionError,
        github.GitHubError,
        ledger.LedgerError,
    ) as exc:
        parser.exit(1, f"select pulls: {github.safe_message(exc)}\n")
    print(
        f"Selected {len(selection['pull_requests'])} pull request(s) from "
        f"{selection['candidates_seen']} open; skipped {selection['skip_counts']}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
