# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Parse the select job's command-line inputs.

Kept apart from the selection flow so the accepted spellings of a
repository list, a pull request list, the review mode, the approval
tiers, the bot author list, the human author opt-in, the stale status
rule and the session tuning read as one contract, and so the flow in
``select_pulls`` stays short enough to follow.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pull_reads import SelectionError

REPO_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
# The five accepted spellings of one pull request. A URL must carry an
# owner, so the owner and the URL prefix share one optional group.
PULL_RE = re.compile(
    r"(?:(?:https://github\.com/)?(?P<owner>[A-Za-z0-9][A-Za-z0-9._-]*)/)?"
    r"(?P<repo>[A-Za-z0-9_.-]+)(?:/pull/|#)(?P<number>[0-9]+)/?"
)
APPROVABLE_TIERS = frozenset({"trivial", "low-risk"})
# ``approve`` reviews human pull requests and may approve them;
# ``antagonistic`` reviews listed bots' pull requests and may comment.
MODES = ("approve", "antagonistic")
# The Copilot CLI's --reasoning-effort levels; empty keeps the model's.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
BOT_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
# A commit status context name: printable, without the comment marker.
STATUS_CONTEXT_RE = re.compile(r"[^\x00-\x1f\x7f#]{1,255}")
# Read from the assets the select job runs from, beside ``scripts/``,
# so no caller can leave the list out.
GOVERNING_REPOS_FILE = (
    Path(__file__).resolve().parents[1] / "config/governing-repos.txt"
)


def is_repository_name(name: str) -> bool:
    """Whether ``name`` is a repository name GitHub can hold.

    A name may start with a dot, as ``.github`` does; ``.`` and ``..``
    are path segments and never a repository.
    """
    return REPO_NAME_RE.fullmatch(name) is not None and name not in (".", "..")


def parse_repositories(text: str) -> list[str]:
    """Split a repository list on commas and whitespace, in given order."""
    names: list[str] = []
    for token in re.split(r"[,\s]+", text.strip()):
        if not token:
            continue
        if not is_repository_name(token):
            raise SelectionError(f"invalid repository name {token!r}")
        lowered = token.lower()
        if lowered not in names:
            names.append(lowered)
    return names


def parse_pull_requests(text: str, org: str) -> list[tuple[str, int]]:
    """Resolve named pull requests to ``(repo_name, number)`` pairs, in order.

    Accepts ``repo#N``, ``owner/repo#N``, ``repo/pull/N``,
    ``owner/repo/pull/N`` and the GitHub URL. An owner other than the
    organisation is refused: the run holds a token for one
    organisation, and a typo must not quietly review a stranger's
    pull request.
    """
    targets: list[tuple[str, int]] = []
    for token in re.split(r"[,\s]+", text.strip()):
        if not token:
            continue
        found = PULL_RE.fullmatch(token)
        if found is None:
            raise SelectionError(f"invalid pull request reference {token!r}")
        owner = found.group("owner")
        if owner is not None and owner.lower() != org.lower():
            raise SelectionError(f"pull request {token!r} is not in {org}")
        repo = found.group("repo").lower()
        number = int(found.group("number"))
        if repo in (".", "..") or number <= 0:
            raise SelectionError(f"invalid pull request reference {token!r}")
        if (repo, number) not in targets:
            targets.append((repo, number))
    return targets


def named_candidates(org: str, targets: list[tuple[str, int]]) -> list[dict[str, Any]]:
    """Candidates for the pull requests named on the command line."""
    return [
        {
            "repository": f"{org}/{name}",
            "number": number,
            "url": f"https://github.com/{org}/{name}/pull/{number}",
            "title": None,
        }
        for name, number in targets
    ]


def parse_max_pull_requests(text: str) -> int:
    """Accept a non-negative integer; zero lifts the cap."""
    if not re.fullmatch(r"\d+", text.strip()):
        raise SelectionError(
            f"max_pull_requests must be a non-negative integer, got {text!r}"
        )
    return int(text)


def parse_stale_status_minutes(text: str) -> int:
    """Accept a non-negative integer; zero disables the stale status rule."""
    if not re.fullmatch(r"\d+", text.strip()):
        raise SelectionError(
            f"stale_status_minutes must be a non-negative integer, got {text!r}"
        )
    return int(text)


def parse_reasoning_effort(text: str) -> str | None:
    """Accept an empty value, meaning the model's default, or one CLI level."""
    if not text:
        return None
    if text not in REASONING_EFFORTS:
        raise SelectionError(
            f"reasoning_effort must be empty or one of "
            f"{', '.join(REASONING_EFFORTS)}, got {text!r}"
        )
    return text


def parse_max_ai_credits(text: str) -> int | None:
    """Accept an empty value, meaning no cap, or a positive integer."""
    if not text:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", text):
        raise SelectionError(
            f"max_ai_credits must be empty or a positive integer, got {text!r}"
        )
    return int(text)


def load_stale_statuses(file: Path | None) -> list[str]:
    """Read the commit status contexts that may go stale, in order.

    One context per line, compared exactly as GitHub names it; ``#``
    starts a comment and surrounding whitespace is dropped.
    """
    if file is None:
        return []
    if not file.is_file():
        raise SelectionError(f"stale status file {file} is not a regular file")
    names: list[str] = []
    for line in file.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if not STATUS_CONTEXT_RE.fullmatch(stripped):
            raise SelectionError(f"invalid status context {stripped!r} in {file}")
        if stripped not in names:
            names.append(stripped)
    return names


def parse_approve_tiers(text: str) -> list[str]:
    """Resolve the tiers the run may approve, sorted.

    ``none`` and an empty value both mean the run approves nothing;
    ``none`` alongside a tier is a contradiction and is refused.
    """
    tokens = [token for token in re.split(r"[,\s]+", text.strip()) if token]
    if tokens == ["none"]:
        return []
    tiers: set[str] = set()
    for token in tokens:
        if token not in APPROVABLE_TIERS:
            raise SelectionError(f"unknown approve tier {token!r}")
        tiers.add(token)
    return sorted(tiers)


def parse_mode(text: str) -> str:
    """Accept one of the review modes, exactly as spelt."""
    if text not in MODES:
        raise SelectionError(f"mode must be one of {', '.join(MODES)}, got {text!r}")
    return text


def parse_human_authors(
    enabled: bool, mode: str, targets: list[tuple[str, int]]
) -> bool:
    """Accept the human author opt-in: antagonistic, on named pull requests."""
    if enabled and mode != "antagonistic":
        raise SelectionError(
            "review_human_authors applies to the antagonistic mode alone"
        )
    if enabled and not targets:
        raise SelectionError("review_human_authors needs named pull requests")
    return enabled


def parse_max_rounds(
    text: str, mode: str, targets: list[tuple[str, int]]
) -> int | None:
    """Accept a dispatch's round cap: antagonistic, on named pull requests.

    Empty keeps the default cap (None), ``0`` lifts it, and 1 to 999
    sets it; a scan never runs with any of them.
    """
    if not text:
        return None
    if not re.fullmatch(r"0|[1-9][0-9]{0,2}", text):
        raise SelectionError(f"max_rounds must be empty, 0 or 1-999, got {text!r}")
    if mode != "antagonistic":
        raise SelectionError("max_rounds applies to the antagonistic mode alone")
    if not targets:
        raise SelectionError("max_rounds needs named pull requests")
    return int(text)


def bot_identity(login: str) -> str:
    """Fold a bot login to one comparable form.

    GraphQL names an App ``slug`` and REST or search ``slug[bot]``;
    logins compare without case on GitHub.
    """
    return login.removesuffix("[bot]").lower()


def load_bot_authors(file: Path | None) -> list[str]:
    """Read the bot logins the antagonistic mode reviews, folded and in order."""
    if file is None:
        return []
    if not file.is_file():
        raise SelectionError(f"bot author file {file} is not a regular file")
    names: list[str] = []
    for line in file.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        login = stripped.removesuffix("[bot]")
        if not BOT_LOGIN_RE.fullmatch(login):
            raise SelectionError(f"invalid bot login {stripped!r} in {file}")
        if bot_identity(login) not in names:
            names.append(bot_identity(login))
    return names


def load_exclusions(file: Path | None, override: str) -> list[str]:
    """Resolve the exclusion list: an explicit override beats the bundled file."""
    if override.strip():
        return parse_repositories(override)
    if file is None:
        return []
    if not file.is_file():
        raise SelectionError(f"exclusion file {file} is not a regular file")
    return read_repository_list(file)


def load_governing_repos(file: Path | None, mode: str) -> list[str]:
    """Read the repositories the approve mode never reviews, folded and sorted.

    ``None`` reads the bundled list; a path replaces it for tests. The
    antagonistic mode approves nothing and reads none. In the approve
    mode the list has no empty default: a file that is missing or
    unreadable fails the selection rather than approving what governs
    this bot.
    """
    if mode != "approve":
        return []
    file = file or GOVERNING_REPOS_FILE
    if not file.is_file():
        raise SelectionError(f"governing repository file {file} is not a regular file")
    try:
        return sorted(set(read_repository_list(file)))
    except (OSError, UnicodeDecodeError) as exc:
        raise SelectionError(
            f"governing repository file {file} cannot be read: {exc}"
        ) from exc


def read_repository_list(file: Path) -> list[str]:
    """Parse one repository name per line, ``#`` starting a comment."""
    names: list[str] = []
    for line in file.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            names.extend(parse_repositories(stripped))
    return names
