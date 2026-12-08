# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Review acknowledgements: the one comment that says a review is coming."""

from __future__ import annotations

import contextlib
import io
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
ack = import_module("review_ack")
text = import_module("notice_text")
rules = import_module("selection_rules")
pull_changes = import_module("pull_changes")
recovery = import_module("review_recovery")
handback = import_module("handback")
comment_body = import_module("comment_body")

ORG = "org"
REPO = "org/repo"
HEAD = "a" * 40
OTHER = "b" * 40
APP = "lf-releng-antagonistic-review-bot"
WORKFLOW = "lfreleng-actions/github-code-review-bot"
RUN = 42
RUN_URL = f"https://github.com/{WORKFLOW}/actions/runs/{RUN}"
TITLE = "Fix: Title words <!-- antagonistic-ack -->"
# The one endpoint an acknowledgement may write to, spelt independently.
WRITE_RE = re.compile(r"repos/[^/]+/[^/]+/issues/[0-9]+/comments")


def live(**overrides: Any) -> dict[str, Any]:
    """What pull_author_state returns for an open pull request at HEAD."""
    state: dict[str, Any] = {
        "repository": REPO,
        "number": 7,
        "state": "OPEN",
        "author": {"login": "lf-releng-code-monkey-bot", "is_bot": True},
        "head_sha": HEAD,
        "title": TITLE,
    }
    state.update(overrides)
    return state


def comment(
    head: str = HEAD, run: int = RUN, *, login: str = f"{APP}[bot]", kind: str = "Bot"
) -> dict[str, Any]:
    """An issue comment carrying an acknowledgement as this module writes it."""
    body = ack.ack_body(head, f"{APP}[bot]", RUN_URL, run)
    return {"user": {"login": login, "type": kind}, "body": body}


class GitHubDouble:
    """Every GitHub call an acknowledgement makes, and the one write it asserts."""

    def __init__(self) -> None:
        """Start with an open pull request at HEAD and no comments or reviews."""
        self.state = live()
        self.reviews: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.unreadable = False
        self.writes: list[dict[str, Any]] = []
        self.write_status: int | None = None
        self.lands_anyway = False
        self.late: list[dict[str, Any]] = []

    def pull_author_state(self, repository: str, number: int) -> dict[str, Any]:
        """Answer ``pull_reads.pull_author_state``."""
        return self.state

    def api_list(self, endpoint: str) -> list[dict[str, Any]]:
        """Answer the issue comment and review listings."""
        if "/issues/" in endpoint:
            if self.unreadable:
                raise ack.github.GitHubError("HTTP 502: ::read failed", 502)
            return list(self.comments)
        return list(self.reviews)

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
            raise ack.github.GitHubError("gh: Bad Gateway", self.write_status)
        self.comments.append(posted)
        return posted

    @contextlib.contextmanager
    def installed(self) -> Generator[None]:
        """Patch the GitHub calls for the duration."""
        with (
            patch.object(ack.github, "api_list", side_effect=self.api_list),
            patch.object(ack.github, "api_write", side_effect=self.api_write),
            patch.object(
                ack.pull_reads,
                "pull_author_state",
                side_effect=self.pull_author_state,
            ),
        ):
            yield


class PostTest(unittest.TestCase):
    """``post``: the three conditions, the one write and its recovery."""

    def setUp(self) -> None:
        """An open pull request at HEAD, acknowledged by nobody yet."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.summary = Path(tmp.name) / "summary.md"
        self.gh = GitHubDouble()
        context = self.gh.installed()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def post(self, **overrides: str) -> tuple[int, str]:
        """Run ``post``; return the exit code and stdout."""
        options = {
            "--repository": REPO,
            "--number": "7",
            "--head": HEAD,
            "--bot-slug": APP,
            "--run-id": str(RUN),
            "--run-url": RUN_URL,
            "--workflow-repository": WORKFLOW,
            "--org": ORG,
            "--summary": str(self.summary),
        }
        options.update(overrides)
        argv = ["post", *[part for pair in options.items() for part in pair]]
        out = io.StringIO()
        code: Any = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                ack.main(argv)
            except SystemExit as exc:
                code = exc.code
        return int(code or 0), out.getvalue()

    def test_posts_one_acknowledgement_ending_with_the_marker(self) -> None:
        """Open, at HEAD, not yet acknowledged: one comment, recorded twice."""
        code, out = self.post()
        self.assertEqual(code, 0)
        (write,) = self.gh.writes
        self.assertEqual(write["endpoint"], f"repos/{REPO}/issues/7/comments")
        self.assertTrue(
            write["body"].endswith(f"<!-- antagonistic-ack head={HEAD} run={RUN} -->")
        )
        self.assertIn(f"`{HEAD[:12]}`", write["body"])
        self.assertIn(f"[this run]({RUN_URL})", write["body"])
        self.assertIn(f"`{APP}[bot]`", write["body"])
        self.assertNotIn(TITLE, write["body"])
        self.assertIn("acknowledged", out)
        self.assertEqual(self.summary.read_text(encoding="utf-8"), out)

    def test_each_condition_stops_the_write_on_its_own(self) -> None:
        """Closed, merged, moved, already acknowledged: no write, exit 0."""
        cases: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = [
            ("closed", {"state": "CLOSED"}, []),
            ("merged", {"state": "MERGED"}, []),
            ("moved", {"head_sha": OTHER}, []),
            ("acknowledged", {}, [comment()]),
        ]
        for name, state, comments in cases:
            with self.subTest(case=name):
                self.gh.state = live(**state)
                self.gh.comments = list(comments)
                code, out = self.post()
                self.assertEqual((code, self.gh.writes), (0, []))
                self.assertIn("no acknowledgement", out)

    def test_a_re_run_posts_no_second_acknowledgement(self) -> None:
        """The second post of one head in one run finds the first."""
        self.assertEqual(self.post()[0], 0)
        code, out = self.post()
        self.assertEqual((code, len(self.gh.writes)), (0, 1))
        self.assertIn("already acknowledged", out)

    def test_a_different_head_or_run_posts_again(self) -> None:
        """An acknowledgement is one per head and run."""
        for earlier in (comment(head=OTHER), comment(run=RUN - 1)):
            with self.subTest(earlier=earlier["body"][-60:]):
                self.gh.comments = [earlier]
                self.gh.writes = []
                self.assertEqual(self.post()[0], 0)
                self.assertEqual(len(self.gh.writes), 1)

    def test_a_marker_by_anyone_else_suppresses_nothing(self) -> None:
        """A human named like the App, or another bot, cannot hold one back."""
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

    def test_a_marker_that_is_not_last_suppresses_nothing(self) -> None:
        """The marker counts only as the body's last line."""
        forged = comment()
        forged["body"] += "\n\nMore text."
        self.gh.comments = [forged]
        self.assertEqual(self.post()[0], 0)
        self.assertEqual(len(self.gh.writes), 1)

    def test_a_transient_failure_that_landed_is_posted_and_not_resent(self) -> None:
        """The marker naming this run reads back, so the write stands."""
        self.gh.write_status = 502
        self.gh.lands_anyway = True
        code, out = self.post()
        self.assertEqual((code, len(self.gh.writes)), (0, 1))
        self.assertIn("acknowledged", out)

    def test_a_transient_failure_that_did_not_land_fails(self) -> None:
        """Nothing reads back: exit 1, and still one write."""
        self.gh.write_status = 502
        code, _ = self.post()
        self.assertEqual((code, len(self.gh.writes)), (1, 1))

    def test_another_runs_acknowledgement_does_not_stand_for_this_write(
        self,
    ) -> None:
        """Recovery reads back this run's marker, not one another run posted."""
        self.gh.write_status = 502
        self.gh.late = [comment(run=RUN - 1)]
        code, _ = self.post()
        self.assertEqual((code, len(self.gh.writes)), (1, 1))

    def test_a_github_read_failure_exits_one(self) -> None:
        """A read that fails is a failure, not a reason to skip."""
        self.gh.unreadable = True
        self.assertEqual(self.post(), (1, ""))
        self.assertEqual(self.gh.writes, [])

    def test_usage_errors(self) -> None:
        """Refused before any read: a foreign repository, a bad head or run URL.

        A run URL counts only when it names this run in the workflow
        repository, never another repository's run of the same id.
        """
        with patch.object(ack.pull_reads, "pull_author_state") as read:
            for option, value in (
                ("--repository", "other/repo"),
                ("--repository", "org"),
                ("--org", "org/repo"),
                ("--head", HEAD[:12]),
                ("--head", HEAD.upper()),
                ("--number", "0"),
                ("--bot-slug", "evil[bot]"),
                ("--run-url", f"https://github.com/{WORKFLOW}/actions/runs/43"),
                ("--run-url", f"{RUN_URL}/attempts/1"),
                ("--run-url", f"https://example.com/{WORKFLOW}/actions/runs/{RUN}"),
                ("--run-url", f"https://github.com/{WORKFLOW}/pull/{RUN}"),
                ("--run-url", f"https://github.com/other/workflow/actions/runs/{RUN}"),
                ("--workflow-repository", "other"),
            ):
                with self.subTest(option=option, value=value):
                    self.assertEqual(self.post(**{option: value})[0], 2)
            read.assert_not_called()
        self.assertEqual(self.gh.writes, [])

    def test_the_write_refuses_any_other_endpoint(self) -> None:
        """The one write function posts issue comments alone."""
        for endpoint in (
            f"repos/{REPO}/pulls/7/reviews",
            f"repos/{REPO}/issues/7/labels",
            f"repos/{REPO}/issues/7/comments/../labels",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                ack.post(endpoint, {"body": "x"})
        self.assertEqual(self.gh.writes, [])

    def test_an_acknowledgement_is_no_round_and_reviews_no_head(self) -> None:
        """The rules read reviews, never issue comments: after an
        acknowledgement this App's round count and reviewed heads are
        what its reviews alone make them.
        """
        self.gh.reviews = [
            {
                "user": {"login": f"{APP}[bot]", "type": "Bot"},
                "state": "COMMENTED",
                "commit_id": OTHER,
                "submitted_at": "2026-12-01T00:00:00Z",
                "body": "Findings.",
            }
        ]
        self.assertEqual(self.post()[0], 0)
        self.assertEqual(len(self.gh.comments), 1)
        history = pull_changes.pull_reviews(REPO, 7)
        self.assertEqual(rules.rounds_by(history, f"{APP}[bot]"), 1)
        self.assertFalse(rules.reviewed_by(history, f"{APP}[bot]", HEAD))


class MarkerTest(unittest.TestCase):
    """An acknowledgement's marker is mistaken for no other marker, and none for it."""

    def test_no_other_reader_takes_an_acknowledgement_for_its_own(self) -> None:
        """Review, hand-back, notice and Code Monkey footer readers ignore it."""
        body = ack.ack_body(HEAD, f"{APP}[bot]", RUN_URL, RUN)
        self.assertIsNone(recovery.ANTAGONISTIC_RE.search(body))
        self.assertIsNone(handback.MARKER_RE.search(body))
        self.assertIsNone(handback.ANSWERED_RE.search(body))
        self.assertIsNone(text.MARKER_RE.search(body))
        self.assertIsNotNone(ack.MARKER_RE.search(body))

    def test_no_other_marker_is_an_acknowledgement(self) -> None:
        """This bot's review, hand-back and notice markers are not one."""
        for marker in (
            comment_body.review_marker(1, HEAD, RUN),
            comment_body.handback_marker(1, HEAD, RUN),
            text.notice_body("no_review", HEAD, f"{APP}[bot]", RUN_URL, RUN, WORKFLOW),
        ):
            with self.subTest(marker=marker[-60:]):
                self.assertIsNone(ack.MARKER_RE.search(marker))


if __name__ == "__main__":
    unittest.main()
