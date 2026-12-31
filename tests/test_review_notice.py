# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Review notices: who is owed one, and the one comment that tells them."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from collections.abc import Generator
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
notice = import_module("review_notice")
text = import_module("notice_text")
rules = import_module("selection_rules")
recovery = import_module("review_recovery")
handback = import_module("handback")
comment_body = import_module("comment_body")

ORG = "org"
REPO = "org/repo"
HEAD = "a" * 40
OTHER = "b" * 40
APP = "lf-releng-antagonistic-review-bot"
MONKEY = "lf-releng-code-monkey-bot"
WORKFLOW = "lfreleng-actions/github-code-review-bot"
RUN = 42
RUN_URL = f"https://github.com/{WORKFLOW}/actions/runs/{RUN}"
TITLE = "Fix: Title words <!-- antagonistic-notice -->"
BODY = "Body words that must stay out"
# The one endpoint a notice may write to, spelt independently of the module.
WRITE_RE = re.compile(r"repos/[^/]+/[^/]+/issues/[0-9]+/comments")
# What the listing job's token cannot read: it holds no checks or statuses grant.
UNGRANTED_RE = re.compile(r"statusCheckRollup|CheckRun|StatusContext")
AUTHOR_STATE = notice.pull_reads.pull_author_state


def live(number: int = 7, **overrides: Any) -> dict[str, Any]:
    """What pull_state returns for an open Code Monkey pull request at HEAD."""
    state: dict[str, Any] = {
        "repository": REPO,
        "repo_name": "repo",
        "number": number,
        "state": "OPEN",
        "head_sha": HEAD,
        "labels": [],
        "author": {"login": MONKEY, "is_bot": True},
        "title": TITLE,
        "body": BODY,
    }
    state.update(overrides)
    return state


def review(
    head: str = HEAD, *, login: str = f"{APP}[bot]", kind: str = "Bot"
) -> dict[str, Any]:
    """One submitted review as the REST listing returns it."""
    return {
        "user": {"login": login, "type": kind},
        "state": "COMMENTED",
        "commit_id": head,
        "submitted_at": "2026-11-22T00:00:00Z",
        "body": "Findings.",
    }


def comment(
    reason: str = "no_review",
    head: str = HEAD,
    run: int = RUN,
    *,
    model: str = "gpt-6-astra",
    login: str = f"{APP}[bot]",
    kind: str = "Bot",
) -> dict[str, Any]:
    """An issue comment carrying a notice as this module writes it."""
    body = text.notice_body(
        reason,
        head,
        f"{APP}[bot]",
        RUN_URL,
        run,
        WORKFLOW,
        model if reason == "model_unavailable" else None,
    )
    return {"user": {"login": login, "type": kind}, "body": body}


class GitHubDouble:
    """Every GitHub call a notice makes: the reads, and the one write it asserts."""

    def __init__(self) -> None:
        """Start with no pull requests, reviews or comments."""
        self.states: dict[int, dict[str, Any]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.comments: list[dict[str, Any]] = []
        self.unreadable: set[str] = set()
        self.writes: list[dict[str, Any]] = []
        self.write_status: int | None = None
        self.lands_anyway = False
        self.late: list[dict[str, Any]] = []
        self.read: list[int] = []
        self.base_gone: set[int] = set()

    def fail(self, what: str) -> None:
        """Raise the 502 an unreadable resource answers with."""
        if what in self.unreadable:
            raise notice.github.GitHubError("HTTP 502: ::read failed", 502)

    def pull_author_state(self, repository: str, number: int) -> dict[str, Any]:
        """Answer ``pull_reads.pull_author_state``, which reads no base branch."""
        self.read.append(number)
        self.fail(f"state {number}")
        return self.states[number]

    def pull_state(self, repository: str, number: int) -> dict[str, Any]:
        """Answer ``pull_reads.pull_state``, which fails once the base is gone."""
        if number in self.base_gone:
            raise notice.github.GitHubError(f"{repository}#{number}: base gone")
        return self.pull_author_state(repository, number)

    def api_list(self, endpoint: str) -> list[dict[str, Any]]:
        """Answer the review and issue comment listings."""
        number = int(re.findall(r"/(?:pulls|issues)/([0-9]+)/", endpoint)[0])
        if "/issues/" in endpoint:
            self.fail(f"comments {number}")
            return list(self.comments)
        self.fail(f"reviews {number}")
        return self.reviews.get(number, [])

    def api_write(
        self, method: str, endpoint: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Record a write, which must be an issue comment, as App or failure."""
        assert method == "POST", method
        assert WRITE_RE.fullmatch(endpoint), endpoint
        assert set(payload) == {"body"}, payload
        self.writes.append({"endpoint": endpoint, **payload})
        posted = {"user": {"login": f"{APP}[bot]", "type": "Bot"}, **payload}
        if self.write_status is not None:
            if self.lands_anyway:
                self.comments.append(posted)
            self.comments.extend(self.late)
            raise notice.github.GitHubError("gh: Bad Gateway", self.write_status)
        self.comments.append(posted)
        return posted

    @contextlib.contextmanager
    def installed(self) -> Generator[None]:
        """Patch the GitHub calls for the duration."""
        with (
            patch.object(notice.github, "api_list", side_effect=self.api_list),
            patch.object(notice.github, "api_write", side_effect=self.api_write),
            patch.object(notice.pull_reads, "pull_state", side_effect=self.pull_state),
            patch.object(
                notice.pull_reads,
                "pull_author_state",
                side_effect=self.pull_author_state,
            ),
        ):
            yield


def run(argv: list[str]) -> tuple[int, str, str]:
    """Run the CLI; return its exit code, stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    code: Any = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            notice.main(argv)
        except SystemExit as exc:
            code = exc.code
    return int(code or 0), out.getvalue(), err.getvalue()


def listed(out: str, pages: int | None = None) -> list[dict[str, Any]]:
    """The matrix entries ``list`` printed, checking its count and page count."""
    count, page_line, matrix = out.splitlines()
    include = json.loads(matrix.removeprefix("matrix="))["include"]
    assert count == f"count={len(include)}", count
    assert re.fullmatch(r"pages=[0-9]+", page_line), page_line
    assert pages is None or page_line == f"pages={pages}", page_line
    return include


class Case(unittest.TestCase):
    """A temp tree holding the bot author list, and a GitHub double."""

    def setUp(self) -> None:
        """Lay out the tree and install the double."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.authors = self.root / "authors.txt"
        self.authors.write_text(f"{MONKEY}\ncopilot\n", encoding="utf-8")
        self.gh = GitHubDouble()
        context = self.gh.installed()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)


class ClassificationTest(unittest.TestCase):
    """Every skip reason is notifying or silent, never both, never neither."""

    def test_the_maintainer_opt_out_is_silent(self) -> None:
        """An opted-out pull request receives no skip notice."""
        self.assertIn("no_agent", text.SILENT)
        self.assertNotIn("no_agent", text.SENTENCES)

    def test_every_skip_reason_is_classified_once(self) -> None:
        """A rule added later fails here until someone classifies it."""
        self.assertEqual(text.NOTIFYING | text.SILENT, frozenset(rules.SKIP_REASONS))
        self.assertFalse(text.NOTIFYING & text.SILENT)
        self.assertTrue({"model_unavailable", "session_failed"} <= text.OWN_REASONS)

    def test_the_review_feedback_rules_owe_no_notice(self) -> None:
        """They hold back a scan alone, so no named pull request meets them."""
        feedback = {
            "changes_requested",
            "copilot_pending",
            "copilot_feedback",
            "reviewer_feedback",
            "copilot_unreviewed",
            "copilot_findings",
        }
        self.assertLessEqual(feedback, text.SILENT)
        self.assertFalse(feedback & set(text.SENTENCES))

    def test_a_refused_named_request_is_told_why(self) -> None:
        """The author, state and reviewed-head skips notify, with no ask-again."""
        refusals = {
            "bot_author",
            "human_author",
            "untrusted_author",
            "closed",
            "already_reviewed",
        }
        self.assertLessEqual(refusals, text.NOTIFYING)
        self.assertFalse(any(text.SENTENCES[reason][1] for reason in refusals))

    def test_no_notice_claims_the_head_is_unreviewed(self) -> None:
        """A refusal can meet a reviewed head; the frame says only this run."""
        for reason in text.SENTENCES:
            with self.subTest(reason=reason):
                body = text.notice_body(
                    reason,
                    HEAD,
                    f"{APP}[bot]",
                    RUN_URL,
                    RUN,
                    WORKFLOW,
                    "gpt-6-astra" if reason == "model_unavailable" else None,
                )
                self.assertNotIn("unreviewed", body)
                self.assertIn(f"this run posted no review of head `{HEAD[:12]}`", body)

    def test_new_failure_reasons_explain_cause_and_how_to_ask_again(self) -> None:
        """Only the selected model and fixed guidance reach either notice."""
        unavailable = text.notice_body(
            "model_unavailable",
            HEAD,
            f"{APP}[bot]",
            RUN_URL,
            RUN,
            WORKFLOW,
            "gpt-6-astra",
        )
        self.assertIn(
            "model `gpt-6-astra` is not available to the review bot's Copilot account",
            unavailable,
        )
        self.assertIn("with `reassess` on and another `model`", unavailable)
        self.assertIn("or change the default", unavailable)
        failed = text.notice_body(
            "session_failed", HEAD, f"{APP}[bot]", RUN_URL, RUN, WORKFLOW
        )
        self.assertIn("failed before it produced a review", failed)
        self.assertIn("with `reassess` on", failed)
        self.assertIn(f"[run]({RUN_URL})", failed)

    def test_the_round_cap_sentence_says_how_to_allow_more(self) -> None:
        """No fixed number: a cap may be raised, so the notice names both ways."""
        self.assertEqual(
            text.SENTENCES["round_cap"],
            (
                "This pull request has had every antagonistic review its round"
                " cap allows; a maintainer takes it from here. To allow more,"
                " dispatch Code Monkey's revision of this pull request with"
                " `antagonistic_rounds`, or dispatch"
                " `code-review-antagonistic.yaml` naming it with `max_rounds`.",
                False,
            ),
        )


class ListFromSelectionTest(Case):
    """``list --selection``: the selected heads left unreviewed, and named skips."""

    def selection(self, *entries: dict[str, Any], **overrides: Any) -> Path:
        """Write a live antagonistic selection and return its path."""
        data: dict[str, Any] = {
            "schema": 1,
            "mode": "antagonistic",
            "dry_run": False,
            "bot_login": f"{APP}[bot]",
            "explicit_pull_requests": [],
            "skipped": [],
            "pull_requests": list(entries),
        }
        data.update(overrides)
        path = self.root / "selection.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def matrix(
        self, path: Path, results_dir: Path | None = None
    ) -> list[dict[str, Any]]:
        """Run ``list`` on a selection and return the matrix entries."""
        results = [] if results_dir is None else ["--results", str(results_dir)]
        code, out, _ = run(
            [
                "list",
                "--org",
                ORG,
                "--bot-authors-file",
                str(self.authors),
                "--selection",
                str(path),
                *results,
            ]
        )
        self.assertEqual(code, 0)
        return listed(out)

    def results(
        self, *items: tuple[int, str, str, str], unverified: set[int] | None = None
    ) -> Path:
        """Write verified apply-result fixtures for selected keys."""
        directory = self.root / "results"
        directory.mkdir()
        artifacts: list[dict[str, Any]] = []
        unverified_numbers = unverified or set()
        for number, cause, summary, artifact_name in items:
            key = f"repo-{number}"
            result_dir = directory / artifact_name
            result_dir.mkdir()
            result = {
                "schema": 1,
                "key": key,
                "repository": REPO,
                "number": number,
                "head_sha": HEAD,
                "verdict": "refused",
                "dry_run": False,
                "run_attempt": 1,
                "session_failure": cause,
                "summary": summary,
            }
            (result_dir / "result.json").write_text(
                json.dumps(result), encoding="utf-8"
            )
            artifacts.append(
                {
                    "directory": artifact_name,
                    "key": key,
                    "attempt": 1,
                    "verified": number not in unverified_numbers,
                }
            )
        (directory / "provenance.json").write_text(
            json.dumps({"schema": 1, "artifacts": artifacts, "notes": []}),
            encoding="utf-8",
        )
        return directory

    @staticmethod
    def entry(number: int, head: str = HEAD, repo: str = REPO) -> dict[str, Any]:
        """A selected pull request."""
        return {"repository": repo, "number": number, "head_sha": head}

    @staticmethod
    def skip(number: int, reason: str, head: str | None = HEAD) -> dict[str, Any]:
        """A skipped row of a named run."""
        return {
            "repository": REPO,
            "number": number,
            "head_sha": head,
            "reason": reason,
        }

    def test_an_entry_without_this_apps_review_is_owed_no_review(self) -> None:
        """A review of an old head, or another bot's, leaves the head owed."""
        self.gh.reviews = {
            1: [review(OTHER), review(login="copilot-pull-request-reviewer[bot]")],
        }
        include = self.matrix(self.selection(self.entry(1)))
        self.assertEqual(
            include,
            [
                {
                    "key": "repo-1",
                    "repository": REPO,
                    "repo_name": "repo",
                    "number": 1,
                    "head_sha": HEAD,
                    "reason": "no_review",
                }
            ],
        )

    def test_an_entry_this_app_reviewed_is_left_out(self) -> None:
        """The review landed, so nothing is owed."""
        self.gh.reviews = {1: [review()]}
        self.assertEqual(self.matrix(self.selection(self.entry(1))), [])

    def test_verified_session_failure_selects_only_its_closed_cause(self) -> None:
        """A result's cause is used, but its summary and model text are not."""
        selected = {**self.entry(3), "key": "repo-3"}
        path = self.selection(selected, model="gpt-6-astra")
        planted = "**markdown** @everyone [link](https://evil.example/) fake-model-99"
        results = self.results((3, "model_unavailable", planted, "apply-3"))
        item = self.matrix(path, results)[0]
        self.assertEqual(item["reason"], "model_unavailable")
        self.assertEqual(item["model"], "gpt-6-astra")
        body = text.notice_body(
            item["reason"],
            item["head_sha"],
            f"{APP}[bot]",
            RUN_URL,
            RUN,
            WORKFLOW,
            item["model"],
        )
        for fragment in ("**markdown**", "@everyone", "evil.example", "fake-model-99"):
            self.assertNotIn(fragment, body)

    def test_a_failure_notice_is_left_out_after_this_app_reviews_the_head(self) -> None:
        """A later review suppresses a cause-specific notice during listing."""
        selected = [
            {**self.entry(8), "key": "repo-8"},
            {**self.entry(9), "key": "repo-9"},
        ]
        path = self.selection(*selected, model="gpt-6-astra")
        results = self.results(
            (8, "session_failed", "untrusted", "apply-8"),
            (9, "model_unavailable", "untrusted", "apply-9"),
        )
        self.gh.reviews = {8: [review()], 9: [review()]}
        self.assertEqual(self.matrix(path, results), [])

    def test_session_failed_cause_and_unreadable_cause_fallback(self) -> None:
        """A verified generic failure is named; an invalid cause stays no_review."""
        failed = {**self.entry(4), "key": "repo-4"}
        invalid = {**self.entry(5), "key": "repo-5"}
        missing = {**self.entry(6), "key": "repo-6"}
        unchecked = {**self.entry(7), "key": "repo-7"}
        path = self.selection(failed, invalid, missing, unchecked)
        results = self.results(
            (4, "session_failed", "untrusted", "apply-4"),
            (5, "untrusted cause", "planted", "apply-5"),
            (6, "session_missing", "unreadable", "apply-6"),
            (7, "model_unavailable", "unverified", "apply-7"),
            unverified={7},
        )
        entries = self.matrix(path, results)
        self.assertEqual(
            [(item["number"], item["reason"]) for item in entries],
            [
                (4, "session_failed"),
                (5, "no_review"),
                (6, "no_review"),
                (7, "no_review"),
            ],
        )

    def test_an_unreadable_history_keeps_the_entry(self) -> None:
        """The selection vouches for it; post reads again."""
        self.gh.unreadable.add("reviews 1")
        include = self.matrix(self.selection(self.entry(1)))
        self.assertEqual([item["reason"] for item in include], ["no_review"])

    def test_a_named_runs_skips_give_their_reason_and_head(self) -> None:
        """Every notifying reason is owed; every silent one is not."""
        reasons = sorted(text.NOTIFYING) + sorted(text.SILENT)
        skipped = [self.skip(n, r) for n, r in enumerate(reasons, start=1)]
        path = self.selection(
            explicit_pull_requests=[f"{REPO}#{n}" for n in range(1, len(reasons) + 1)],
            skipped=skipped,
        )
        include = self.matrix(path)
        self.assertEqual({item["reason"] for item in include}, set(text.NOTIFYING))
        self.assertTrue(all(item["head_sha"] == HEAD for item in include))
        self.assertEqual(
            [item["number"] for item in include],
            list(range(1, len(text.NOTIFYING) + 1)),
        )

    def test_a_scans_skips_give_nothing(self) -> None:
        """Nobody asked for a scanned pull request."""
        path = self.selection(
            skipped=[
                self.skip(1, "cap"),
                self.skip(2, "draft"),
                self.skip(3, "human_author"),
            ]
        )
        self.assertEqual(self.matrix(path), [])

    def test_a_dry_run_gives_nothing(self) -> None:
        """A dry run posts nothing anywhere."""
        path = self.selection(
            self.entry(1),
            dry_run=True,
            explicit_pull_requests=[f"{REPO}#2", f"{REPO}#3"],
            skipped=[self.skip(2, "cap"), self.skip(3, "human_author")],
        )
        self.assertEqual(self.matrix(path), [])

    def test_rows_outside_the_org_or_without_a_head_give_nothing(self) -> None:
        """Every candidate belongs to the org and names a head."""
        path = self.selection(
            self.entry(1, repo="other/repo"),
            explicit_pull_requests=[f"{REPO}#2"],
            skipped=[self.skip(2, "cap", head=None)],
        )
        self.assertEqual(self.matrix(path), [])

    def test_entries_sort_by_repository_and_number(self) -> None:
        """The matrix order is stable."""
        path = self.selection(
            self.entry(9, repo="org/zeta"),
            self.entry(3),
            explicit_pull_requests=[f"{REPO}#2"],
            skipped=[self.skip(2, "cap")],
        )
        keys = [item["key"] for item in self.matrix(path)]
        self.assertEqual(keys, ["repo-2", "repo-3", "zeta-9"])

    def page(self, path: Path, page: int, pages: int) -> list[dict[str, Any]]:
        """Run ``list --page`` on a selection and return that page's entries."""
        code, out, _ = run(
            [
                "list",
                "--org",
                ORG,
                "--bot-authors-file",
                str(self.authors),
                "--selection",
                str(path),
                "--page",
                str(page),
            ]
        )
        self.assertEqual(code, 0)
        return listed(out, pages=pages)

    def test_every_owed_entry_lands_on_some_page(self) -> None:
        """GitHub refuses a matrix over 256 jobs; the rest go on later pages."""
        total = notice.MATRIX_LIMIT + 2
        path = self.selection(
            explicit_pull_requests=[f"{REPO}#{n}" for n in range(1, total + 1)],
            skipped=[self.skip(n, "draft") for n in range(1, total + 1)],
        )
        first, second, past = (self.page(path, n, pages=2) for n in (0, 1, 2))
        self.assertEqual(len(first), notice.MATRIX_LIMIT)
        self.assertEqual(
            [item["number"] for item in first + second], list(range(1, total + 1))
        )
        self.assertEqual(past, [])

    def test_a_review_that_lands_shifts_no_entry_off_its_page(self) -> None:
        """Pages split the selection before the review read, so none is lost."""
        total = notice.MATRIX_LIMIT + 1
        path = self.selection(*(self.entry(n) for n in range(1, total + 1)))
        self.gh.reviews = {1: [review()]}
        first, second = (self.page(path, n, pages=2) for n in (0, 1))
        self.assertEqual(len(first), notice.MATRIX_LIMIT - 1)
        self.assertEqual([item["number"] for item in second], [total])

    def test_an_approve_selection_is_an_error(self) -> None:
        """Only an antagonistic run owes notices."""
        path = self.selection(self.entry(1), mode="approve")
        code, out, _ = run(
            [
                "list",
                "--org",
                ORG,
                "--bot-authors-file",
                str(self.authors),
                "--selection",
                str(path),
            ]
        )
        self.assertEqual((code, out), (1, ""))


class ListFromNamesTest(Case):
    """``list --pull-requests``: a failed selection's named pull requests."""

    def names(self, names: str) -> tuple[int, list[dict[str, Any]]]:
        """Run ``list`` on names; return the exit code and the entries."""
        code, out, _ = run(
            [
                "list",
                "--org",
                ORG,
                "--bot-authors-file",
                str(self.authors),
                "--pull-requests",
                names,
            ]
        )
        if code:
            return code, []
        return code, listed(out)

    def test_an_open_pull_request_by_a_listed_bot_is_owed_at_its_live_head(
        self,
    ) -> None:
        """The head is the one just read."""
        self.gh.states[1] = live(1, head_sha=OTHER)
        code, include = self.names("repo#1")
        self.assertEqual(code, 0)
        self.assertEqual(
            [(item["number"], item["head_sha"], item["reason"]) for item in include],
            [(1, OTHER, "selection_failed")],
        )

    def test_every_readable_name_is_owed_whoever_opened_it(self) -> None:
        """A human's, a closed one and another bot's are listed; an unreadable one is not."""
        self.gh.states[1] = live(1, author={"login": "someone", "is_bot": False})
        self.gh.states[2] = live(2, state="CLOSED")
        self.gh.states[3] = live(3, author={"login": "evil[bot]", "is_bot": True})
        self.gh.unreadable.add("state 4")
        code, include = self.names("repo#1 repo#2 org/repo#3 repo#4")
        self.assertEqual(code, 0)
        self.assertEqual(
            [(item["number"], item["reason"]) for item in include],
            [(1, "selection_failed"), (2, "selection_failed"), (3, "selection_failed")],
        )

    def test_every_named_pull_request_lands_on_some_page(self) -> None:
        """A page reads only its own names, and the last page holds the rest."""
        total = notice.MATRIX_LIMIT + 1
        for number in range(1, total + 1):
            self.gh.states[number] = live(number)
        names = " ".join(f"repo#{n}" for n in range(total, 0, -1))
        code, out, _ = run(
            [
                "list",
                "--org",
                ORG,
                "--bot-authors-file",
                str(self.authors),
                "--pull-requests",
                names,
                "--page",
                "1",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual([item["number"] for item in listed(out, pages=2)], [total])
        self.assertEqual(self.gh.read, [total])

    def test_the_read_asks_for_nothing_the_job_token_cannot_see(self) -> None:
        """A query naming checks or statuses fails on the listing job's token."""
        queries: list[str] = []

        def graphql(query: str, variables: dict[str, Any], **_: Any) -> Any:
            queries.append(query)
            if UNGRANTED_RE.search(query):
                raise notice.github.GitHubError(
                    "Resource not accessible by integration"
                )
            pull: dict[str, Any] = {
                "number": variables["number"],
                "state": "OPEN",
                "headRefOid": OTHER,
                "author": {"__typename": "Bot", "login": MONKEY},
                "labels": {
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                },
            }
            return {"repository": {"nameWithOwner": REPO, "pullRequest": pull}}

        with (
            patch.object(notice.pull_reads, "pull_author_state", AUTHOR_STATE),
            patch.object(notice.github, "graphql", side_effect=graphql),
        ):
            code, include = self.names("repo#1")
        self.assertEqual(code, 0)
        self.assertEqual(
            [(item["number"], item["head_sha"]) for item in include], [(1, OTHER)]
        )
        self.assertEqual(len(queries), 1)

    def test_a_negative_page_is_a_usage_error(self) -> None:
        """Pages count from zero."""
        code, out, _ = run(
            [
                "list",
                "--org",
                ORG,
                "--bot-authors-file",
                str(self.authors),
                "--pull-requests",
                "repo#1",
                "--page",
                "-1",
            ]
        )
        self.assertEqual((code, out, self.gh.read), (2, "", []))

    def test_a_malformed_list_is_an_error(self) -> None:
        """A list that does not parse, or names another owner, fails."""
        for names in ("not a pull", "other/repo#1"):
            with self.subTest(names=names):
                self.assertEqual(self.names(names)[0], 1)


class PostTest(Case):
    """``post``: the four conditions, the one write and its recovery."""

    def setUp(self) -> None:
        """An open Code Monkey pull request, at HEAD, owed nothing yet."""
        super().setUp()
        self.gh.states[7] = live()
        self.summary = self.root / "summary.md"

    def post(self, reason: str = "no_review", **overrides: str) -> tuple[int, str]:
        """Run ``post``; return the exit code and stdout."""
        options = {
            "--repository": REPO,
            "--number": "7",
            "--head": HEAD,
            "--reason": reason,
            "--bot-slug": APP,
            "--bot-authors-file": str(self.authors),
            "--run-id": str(RUN),
            "--run-url": RUN_URL,
            "--workflow-repository": WORKFLOW,
            "--summary": str(self.summary),
        }
        if reason == "model_unavailable":
            options["--model"] = "gpt-6-astra"
        options.update(overrides)
        argv = ["post", *[part for pair in options.items() for part in pair]]
        code, out, _ = run(argv)
        return code, out

    def test_posts_one_notice_ending_with_the_marker(self) -> None:
        """All four hold: one comment, recorded on stdout and in the summary."""
        code, out = self.post()
        self.assertEqual(code, 0)
        (write,) = self.gh.writes
        self.assertEqual(write["endpoint"], f"repos/{REPO}/issues/7/comments")
        self.assertTrue(
            write["body"].endswith(
                f"<!-- antagonistic-notice reason=no_review head={HEAD} run={RUN} -->"
            )
        )
        self.assertIn(f"`{HEAD[:12]}`", write["body"])
        self.assertIn(WORKFLOW, write["body"])
        for word in (TITLE, BODY, MONKEY):
            self.assertNotIn(word, write["body"])
        self.assertIn("posted", out)
        self.assertEqual(self.summary.read_text(encoding="utf-8"), out)

    def test_each_condition_stops_the_write_on_its_own(self) -> None:
        """Closed, moved, reviewed, already noticed: no write, exit 0."""
        cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ("closed", {"state": "MERGED"}, {}),
            ("moved", {"head_sha": OTHER}, {}),
            ("reviewed", {}, {"reviews": {7: [review()]}}),
            ("noticed", {}, {"comments": [comment(run=RUN - 1)]}),
        ]
        for name, state, held in cases:
            with self.subTest(case=name):
                self.gh.states[7] = live(**state)
                self.gh.reviews = held.get("reviews", {})
                self.gh.comments = list(held.get("comments", []))
                code, out = self.post()
                self.assertEqual((code, self.gh.writes), (0, []))
                self.assertIn("no notice", out)

    def test_a_live_opt_out_label_stops_a_notice_after_selection(self) -> None:
        """A label added after selection prevents its live notice."""
        self.gh.states[7] = live(labels=["no-agent"])
        code, out = self.post()
        self.assertEqual((code, self.gh.writes), (0, []))
        self.assertIn("no-agent opt-out label", out)

    def test_a_case_variant_is_the_opt_out_label(self) -> None:
        """A mixed-case opt-out label prevents a notice."""
        self.gh.states[7] = live(labels=["No-Agent"])
        code, out = self.post()
        self.assertEqual((code, self.gh.writes), (0, []))
        self.assertIn("no-agent opt-out label", out)

    def test_a_named_request_is_told_whoever_opened_it(self) -> None:
        """A person's pull request skipped as ``human_author`` gets its notice."""
        self.gh.states[7] = live(author={"login": "someone", "is_bot": False})
        code, out = self.post("human_author")
        self.assertEqual((code, len(self.gh.writes)), (0, 1))
        self.assertIn("reason=human_author", self.gh.writes[0]["body"])
        self.assertIn("posted", out)

    def test_session_failure_notices_name_the_cause(self) -> None:
        """A session failure uses fixed copy and the passed selection model."""
        for reason, expected in (
            ("model_unavailable", "model `gpt-6-astra` is not available"),
            ("session_failed", "failed before it produced a review"),
        ):
            with self.subTest(reason=reason):
                self.gh.writes = []
                code, _ = self.post(reason)
                self.assertEqual(code, 0)
                self.assertIn(expected, self.gh.writes[0]["body"])
                self.assertIn("with `reassess` on", self.gh.writes[0]["body"])

    def test_unavailable_model_notices_deduplicate_per_model(self) -> None:
        """A different unavailable model on the same head still gets a notice."""
        self.gh.comments = [comment("model_unavailable", model="gpt-6-astra")]
        code, _ = self.post("model_unavailable", **{"--model": "claude-x"})
        self.assertEqual(code, 0)
        self.assertEqual(len(self.gh.writes), 1)
        self.assertIn("model `claude-x`", self.gh.writes[0]["body"])

        self.gh.comments = [comment("model_unavailable", model="claude-x")]
        self.gh.writes = []
        code, out = self.post("model_unavailable", **{"--model": "claude-x"})
        self.assertEqual(code, 0)
        self.assertEqual(self.gh.writes, [])
        self.assertIn("already posted", out)

    def test_selected_head_notices_lapse_when_closed_or_reviewed(self) -> None:
        """A closed PR or a landed review suppresses selected-head outcomes."""
        cases: list[tuple[str, dict[int, list[dict[str, Any]]]]] = [
            ("CLOSED", {}),
            ("OPEN", {7: [review()]}),
            ("MERGED", {7: [review()]}),
        ]
        for reason in sorted(text.SELECTED_HEAD_REASONS):
            for state, reviews in cases:
                with self.subTest(reason=reason, state=state, reviewed=bool(reviews)):
                    self.gh.states[7] = live(state=state)
                    self.gh.reviews = reviews
                    self.gh.comments = []
                    self.gh.writes = []
                    self.assertEqual(self.post(reason)[0], 0)
                    self.assertEqual(self.gh.writes, [])

    def test_refused_selection_notices_still_ignore_state_and_review(self) -> None:
        """A selection refusal remains owed regardless of live state or review."""
        for reason in ("selection_failed", "closed"):
            for state, reviews in (
                ("CLOSED", {}),
                ("OPEN", {7: [review()]}),
            ):
                with self.subTest(reason=reason, state=state, reviewed=bool(reviews)):
                    self.gh.states[7] = live(state=state)
                    self.gh.reviews = reviews
                    self.gh.comments = []
                    self.gh.writes = []
                    self.assertEqual(self.post(reason)[0], 0)
                    self.assertEqual(len(self.gh.writes), 1)
                    self.assertIn(f"reason={reason}", self.gh.writes[0]["body"])

    def test_the_other_conditions_still_hold_a_refusal(self) -> None:
        """A moved head or a posted notice stops every reason."""
        for reason in sorted(text.NOTIFYING | {"selection_failed"}):
            cases: list[tuple[str, str, list[dict[str, Any]]]] = [
                ("moved", OTHER, []),
                ("noticed", HEAD, [comment(reason, run=RUN - 1)]),
            ]
            for name, head, comments in cases:
                with self.subTest(reason=reason, case=name):
                    self.gh.states[7] = live(head_sha=head, state="CLOSED")
                    self.gh.comments = comments
                    self.gh.writes = []
                    self.assertEqual(self.post(reason)[0], 0)
                    self.assertEqual(self.gh.writes, [])

    def test_a_deleted_base_branch_does_not_stop_the_notice(self) -> None:
        """The state read names no base branch, so a closed one gone still posts."""
        self.gh.states[7] = live(state="CLOSED")
        self.gh.base_gone.add(7)
        code, out = self.post("closed")
        self.assertEqual((code, len(self.gh.writes)), (0, 1))
        self.assertIn("posted", out)

    def test_a_closed_named_pull_request_is_listed_and_told(self) -> None:
        """A failed selection lists a closed one, and ``post`` tells it."""
        self.gh.states[7] = live(
            state="CLOSED", author={"login": "someone", "is_bot": False}
        )
        self.gh.base_gone.add(7)
        code, out, _ = run(["list", "--org", ORG, "--pull-requests", "repo#7"])
        self.assertEqual(code, 0)
        (item,) = listed(out)
        self.assertEqual(
            self.post(item["reason"], **{"--head": item["head_sha"]})[0], 0
        )
        self.assertEqual(len(self.gh.writes), 1)
        self.assertIn("reason=selection_failed", self.gh.writes[0]["body"])

    def test_a_different_head_or_reason_posts_again(self) -> None:
        """A notice is one per head and reason."""
        for earlier in (comment(head=OTHER), comment(reason="cap")):
            with self.subTest(earlier=earlier["body"][-80:]):
                self.gh.comments = [earlier]
                self.gh.writes = []
                self.assertEqual(self.post()[0], 0)
                self.assertEqual(len(self.gh.writes), 1)

    def test_a_marker_by_anyone_else_suppresses_nothing(self) -> None:
        """A human named like the App, or another bot, cannot hold a notice back."""
        for forged in (
            comment(login=APP, kind="User"),
            comment(login=f"{APP}[bot]", kind="User"),
            comment(login="evil[bot]"),
        ):
            with self.subTest(forged=forged["user"]):
                self.gh.comments = [forged]
                self.gh.writes = []
                self.assertEqual(self.post()[0], 0)
                self.assertEqual(len(self.gh.writes), 1)

    def test_a_transient_failure_that_landed_is_posted_and_not_resent(self) -> None:
        """The marker naming this run reads back, so the write stands."""
        self.gh.write_status = 502
        self.gh.lands_anyway = True
        code, out = self.post()
        self.assertEqual((code, len(self.gh.writes)), (0, 1))
        self.assertIn("posted", out)

    def test_a_transient_failure_that_did_not_land_fails(self) -> None:
        """Nothing reads back: exit 1, and still one write."""
        self.gh.write_status = 502
        code, _ = self.post()
        self.assertEqual((code, len(self.gh.writes)), (1, 1))

    def test_another_runs_notice_does_not_stand_for_this_write(self) -> None:
        """Recovery reads back this run's marker, not one a concurrent run posted."""
        self.gh.write_status = 502
        self.gh.late = [comment(run=RUN - 1)]
        code, _ = self.post()
        self.assertEqual((code, len(self.gh.writes)), (1, 1))

    def test_a_github_read_failure_exits_one(self) -> None:
        """A read that fails is a failure, not a reason to skip."""
        self.gh.unreadable.add("comments 7")
        self.assertEqual(self.post(), (1, ""))
        self.assertEqual(self.gh.writes, [])

    def test_usage_errors(self) -> None:
        """An unknown reason, a bad head or a foreign run URL is refused."""
        for option, value in (
            ("--reason", "approved"),
            ("--reason", "repository"),
            ("--head", HEAD[:12]),
            ("--run-url", "https://github.com/other/repo/actions/runs/42"),
            ("--run-url", f"{RUN_URL}/attempts/1"),
        ):
            with self.subTest(option=option, value=value):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(self.post(**{option: value})[0], 2)
        self.assertEqual(self.gh.writes, [])

    def test_the_write_refuses_any_other_endpoint(self) -> None:
        """The one write function posts issue comments alone."""
        for endpoint in (
            f"repos/{REPO}/pulls/7/reviews",
            f"repos/{REPO}/issues/7/labels",
            f"repos/{REPO}/issues/7/comments/../labels",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                notice.post(endpoint, {"body": "x"})
        self.assertEqual(self.gh.writes, [])


class MarkerTest(unittest.TestCase):
    """A notice's marker is mistaken for no other marker, and none for it."""

    def test_no_other_reader_takes_a_notice_for_its_own(self) -> None:
        """Review, hand-back and Code Monkey footer readers ignore it."""
        body = text.notice_body(
            "no_review", HEAD, f"{APP}[bot]", RUN_URL, RUN, WORKFLOW
        )
        self.assertIsNone(recovery.ANTAGONISTIC_RE.search(body))
        self.assertIsNone(handback.MARKER_RE.search(body))
        self.assertIsNone(handback.ANSWERED_RE.search(body))
        self.assertIsNotNone(text.MARKER_RE.search(body))

    def test_a_review_marker_is_no_notice(self) -> None:
        """This bot's review and hand-back markers are not notices."""
        for marker in (
            comment_body.review_marker(1, HEAD, RUN),
            comment_body.handback_marker(1, HEAD, RUN),
        ):
            with self.subTest(marker=marker):
                self.assertIsNone(text.MARKER_RE.search(marker))


if __name__ == "__main__":
    unittest.main()
