# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Render the markdown view of a code-review run report."""

from __future__ import annotations

import re
from typing import Any, cast

from result_binding import rows_of
from review_files import SESSION_FAILURES
from review_policy import defuse
from session_usage import USAGE_COUNTS

LINE_LIMIT = 120
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# C0/C1 controls and Unicode line separators can break a table row or
# smuggle a workflow command into a log.
WHITESPACE_RE = re.compile(r"\s+")
LINK_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._/#?=&%-]+$")


def one_line(text: object, limit: int = LINE_LIMIT) -> str:
    """Render untrusted text as one bounded markdown table cell.

    ``::`` and ``##[`` are workflow command syntax should the file ever
    be echoed to a log; mentions and references are defused so a
    summary can never mention or cross-reference anything; ``|`` would
    end the cell.
    """
    folded = CONTROL_RE.sub(" ", "" if text is None else str(text))
    escaped = WHITESPACE_RE.sub(" ", folded).strip()
    # One pass leaves ":::" holding "::"; repeat until none remains.
    while "::" in escaped:
        escaped = escaped.replace("::", ": :")
    escaped = defuse(escaped.replace("##[", "# #["))
    escaped = escaped.replace("|", "\\|")
    if len(escaped) > limit:
        return escaped[: limit - 3].rstrip() + "..."
    return escaped


def link(label: str, url: object) -> str:
    """A markdown link to a GitHub URL, or the bare label when there is none."""
    if isinstance(url, str) and LINK_RE.fullmatch(url):
        return f"[{one_line(label)}]({url})"
    return one_line(label)


def pull_label(data: dict[str, Any]) -> str:
    """The ``owner/repo#N`` name of a result or skipped row."""
    return f"{data.get('repository', '?')}#{data.get('number', '?')}"


def detail_of(result: dict[str, Any]) -> str:
    """The review link, else the first reason, else the summary."""
    review_url = result.get("review_url")
    if isinstance(review_url, str) and LINK_RE.fullmatch(review_url):
        return f"[review]({review_url})"
    reasons = result.get("reasons")
    if isinstance(reasons, list) and cast("list[Any]", reasons):
        detail = one_line(cast("list[Any]", reasons)[0])
        cause = result.get("session_failure")
        if isinstance(cause, str) and cause in SESSION_FAILURES:
            return f"{cause}: {detail}"
        return detail
    return one_line(result.get("summary"))


def assessment_of(result: dict[str, Any], mode: str) -> str:
    """The approve mode's tier, or the antagonistic mode's comment count."""
    if mode == "approve":
        return one_line(result.get("tier") or "?")
    count = result.get("comment_count")
    return str(count) if type(count) is int and count >= 0 else "?"


def table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """Markdown table lines, or ``None.`` when there are no rows."""
    if not rows:
        return ["None."]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return lines


def stale_section(report: dict[str, Any]) -> list[str]:
    """The report section naming stale statuses CI left out, or nothing."""
    rows = [
        [
            link(pull_label(row), row.get("url")),
            ", ".join(one_line(name, 60) for name in row["contexts"]),
        ]
        for row in cast("list[dict[str, Any]]", report.get("stale_statuses") or [])
    ]
    if not rows:
        return []
    return [
        "",
        "## Stale statuses",
        "",
        "CI was judged without these listed commit statuses, pending past the bound.",
        "",
        *table(["PR", "Stale status"], rows),
    ]


def usage_section(report: dict[str, Any]) -> list[str]:
    """The Spend section's token usage table, one row per model."""
    rows = [
        [
            one_line(total["model"]),
            str(total["sessions"]),
            str(total["requests"]),
            str(total["premium_requests"]),
            *(str(total[field]) for field, _ in USAGE_COUNTS[1:]),
        ]
        for total in cast("list[dict[str, Any]]", report.get("usage") or [])
    ]
    if not rows:
        return ["Token usage: none recorded."]
    headers = [
        "Model",
        "Sessions",
        USAGE_COUNTS[0][1],
        "Premium requests",
        *(heading for _, heading in USAGE_COUNTS[1:]),
    ]
    return ["Token usage by model:", "", *table(headers, rows)]


def render_markdown(
    report: dict[str, Any],
    selection: dict[str, Any],
    unreadable: list[str],
    notes: tuple[str, ...] | list[str] = (),
) -> str:
    """The step-summary view of the report."""
    authors = {
        entry["key"]: entry.get("author")
        for entry in rows_of(selection.get("pull_requests"))
        if isinstance(entry.get("key"), str)
    }
    counts = cast("dict[str, int]", report["counts"])
    mode = str(report["mode"])
    effort = one_line(selection.get("reasoning_effort") or "default")
    cap = one_line(selection.get("max_ai_credits") or "none")
    opted = "yes" if selection.get("review_human_authors") is True else "no"
    humans = f"; human authors: {opted}" if mode == "antagonistic" else ""
    lines = [
        "# Code review run",
        "",
        f"Mode: {mode}{humans}; dry run: {'yes' if report['dry_run'] else 'no'}; "
        f"reasoning effort: {effort}; AI credit cap: {cap}",
        "",
        f"Model: {one_line(selection.get('model') or '?')}",
        "",
        ", ".join(
            f"{name.replace('_', ' ')}: {count}" for name, count in counts.items()
        ),
    ]
    if unreadable:
        names = ", ".join(one_line(name, 60) for name in unreadable)
        lines.extend(["", f"{len(unreadable)} result file(s) unreadable: {names}"])
    unverified = [
        pull_label(result)
        for result in cast("list[dict[str, Any]]", report["results"])
        if result.get("verified") is not True
    ]
    if unverified:
        names = ", ".join(one_line(name, 60) for name in unverified)
        lines.extend(
            [
                "",
                f"{len(unverified)} result(s) unverified, kept out of the ledger:"
                f" {names}",
            ]
        )
    if notes:
        lines.extend(["", "Left out while gathering:", ""])
        lines.extend(f"- {one_line(note, 200)}" for note in notes)
    result_rows = [
        [
            link(pull_label(result), result.get("url")),
            one_line(result.get("title")),
            one_line(authors.get(result["key"]) or "?"),
            assessment_of(result, mode),
            one_line(result["verdict"]),
            detail_of(result),
        ]
        for result in cast("list[dict[str, Any]]", report["results"])
    ]
    skipped = [
        [
            link(pull_label(row), row.get("url")),
            one_line(row.get("title")),
            one_line(row.get("reason")),
        ]
        for row in cast("list[dict[str, Any]]", report["skipped"])
    ]
    lines.extend(["", "## Results", ""])
    assessment = "Tier" if mode == "approve" else "Comments"
    lines.extend(
        table(["PR", "Title", "Author", assessment, "Verdict", "Detail"], result_rows)
    )
    lines.extend(["", "## Skipped", ""])
    lines.extend(table(["PR", "Title", "Reason"], skipped))
    lines.extend(stale_section(report))
    lines.extend(
        [
            "",
            "## Spend",
            "",
            f"Premium requests: {report['premium_requests']}; "
            f"agent seconds: {report['agent_seconds']}.",
            "",
            *usage_section(report),
            "",
            f"Ledger entries: {report['ledger_entries']}.",
            "",
        ]
    )
    return "\n".join(lines)
