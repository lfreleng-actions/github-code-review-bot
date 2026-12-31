# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The antagonistic check and comment commands, against patched GitHub calls."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
comment_review = import_module("comment_review")
comments = import_module("review_comments")
markdown = import_module("comment_markdown")
MAX_ROUNDS = import_module("selection_rules").MAX_ROUNDS

HEAD = "a" * 40
MOVED = "b" * 40
BASE = "c" * 40
REPO = "lfreleng-actions/repo"
BOT = "lf-releng-antagonistic-review-bot[bot]"
RUN_URL = "https://github.com/lfreleng-actions/bot/actions/runs/1"
RUN_ID = 1
LANDED_URL = "https://github.com/x/pull/157#pullrequestreview-7"
BAD_GATEWAY = "gh: Bad Gateway (HTTP 502)"
PATCH = "@@ -1,2 +1,3 @@\n one\n+two\n three\n"


def entry() -> dict[str, Any]:
    """A per-PR selection entry for a Code Monkey pull request."""
    return {
        "key": "repo-157",
        "repository": REPO,
        "number": 157,
        "head_sha": HEAD,
        "base_ref": "release",
        "base_sha": BASE,
        "url": "https://github.com/lfreleng-actions/repo/pull/157",
        "title": "Fix: Retry the fetch",
        "author": "lf-releng-code-monkey-bot",
        "files": [{"path": "fetch.py", "patch": PATCH, "patch_truncated": False}],
    }


def selection(**overrides: Any) -> dict[str, Any]:
    """An antagonistic selection.json holding the entry."""
    data: dict[str, Any] = {
        "schema": 1,
        "mode": "antagonistic",
        "dry_run": False,
        "model": "gpt-6-astra",
        "approve_tiers": [],
        "bot_authors": ["lf-releng-code-monkey-bot", "copilot"],
        "handback_authors": ["lf-releng-code-monkey-bot"],
        "bot_login": BOT,
        "pull_requests": [entry()],
    }
    data.update(overrides)
    return data


def verdict_text(**overrides: Any) -> str:
    """An agent message whose final block flags one line."""
    data: dict[str, Any] = {
        "schema": 1,
        "repository": REPO,
        "pull_request": 157,
        "head_sha": HEAD,
        "summary": "The retry repeats writes (#7); ask @someone.",
        "comments": [
            {
                "path": "fetch.py",
                "start_line": 1,
                "line": 2,
                "severity": "blocker",
                "body": "Retries the POST; see #4.",
            }
        ],
        "injection_attempts": [],
    }
    data.update(overrides)
    return f"Done.\n\n```json\n{json.dumps(data)}\n```\n"


def live_state(**overrides: Any) -> dict[str, Any]:
    """What pull_state returns for a pull request still fit to review."""
    state: dict[str, Any] = {
        "state": "OPEN",
        "is_draft": False,
        "head_sha": HEAD,
        "base_ref": "release",
        "base_sha": BASE,
        "author": {"login": "lf-releng-code-monkey-bot", "is_bot": True},
        "reviews": [],
        "ci": "pending",
        "approved_by": [],
    }
    state.update(overrides)
    return state


def rest_review(text: str, **overrides: Any) -> dict[str, Any]:
    """One review as the REST listing returns it, by this App on the head."""
    review: dict[str, Any] = {
        "user": {"login": BOT, "type": "Bot"},
        "commit_id": HEAD,
        "state": "COMMENTED",
        "body": text,
        "html_url": LANDED_URL,
    }
    review.update(overrides)
    return review


def run(argv: list[str]) -> str:
    """Run the CLI and return its stdout."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        comment_review.main(argv)
    return out.getvalue()


class Tree(unittest.TestCase):
    """A temp tree holding a selection and a session directory."""

    def setUp(self) -> None:
        """Lay out the tree."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = self.root / "session"
        self.session.mkdir()
        self.write_selection(selection())

    def write_selection(self, data: dict[str, Any]) -> None:
        """Persist a selection object."""
        (self.root / "selection.json").write_text(json.dumps(data))


class CheckCommandTests(Tree):
    """The offline check writes check.json and the workflow outputs."""

    def check(self, *extra: str) -> tuple[str, dict[str, Any]]:
        """Run check; return stdout and check.json."""
        outcome = [] if "--agent-outcome" in extra else ["--agent-outcome", "success"]
        out = run(
            [
                "check",
                "--selection",
                str(self.root / "selection.json"),
                "--key",
                "repo-157",
                "--session-dir",
                str(self.session),
                "--output",
                str(self.root / "out" / "check.json"),
                "--summary",
                str(self.root / "out" / "check-summary.md"),
                *extra,
                *outcome,
            ]
        )
        return out, json.loads((self.root / "out" / "check.json").read_text())

    def test_valid_verdict_is_commentable(self) -> None:
        """The outputs name the mode's flag and the comment count; no approvable."""
        (self.session / "session-summary.md").write_text(verdict_text())
        out, check = self.check()
        self.assertEqual(out, "commentable=true\ncomments=1\n")
        self.assertEqual(check["mode"], "antagonistic")
        self.assertEqual(
            check["summary"], "The retry repeats writes (#\u200b7); ask @\u200bsomeone."
        )
        self.assertEqual(
            check["comments"][0]["body"], "Retries the POST; see #\u200b4."
        )

    def test_the_check_reads_the_session_usage(self) -> None:
        """check.json carries the usage record, or null without a usage file."""
        (self.session / "session-summary.md").write_text(verdict_text())
        _, check = self.check()
        self.assertIsNone(check["usage"])
        (self.session / "usage.json").write_text(
            json.dumps(
                {
                    "totalNanoAiu": 9,
                    "modelMetrics": {"gpt-6-astra": {"requests": {"count": 2}}},
                }
            )
        )
        _, check = self.check()
        self.assertEqual(
            check["usage"],
            {"nano_aiu": 9, "models": [{"model": "gpt-6-astra", "requests": 2}]},
        )

    def test_the_summary_names_every_finding_left_out(self) -> None:
        """The posted review points here, so each rejection and its reason shows."""
        text = verdict_text(
            comments=[
                {"path": "fetch.py", "line": 9, "severity": "minor", "body": "a"},
                {"path": "fetch.py", "line": 0, "severity": "nit", "body": "b"},
            ]
        )
        (self.session / "session-summary.md").write_text(text)
        self.check()
        summary = (self.root / "out" / "check-summary.md").read_text()
        self.assertIn("- ` fetch.py ` line 9: not a line the diff shows", summary)
        self.assertIn("- left out: comment 2: line must be a positive integer", summary)

    def test_missing_session_is_not_commentable(self) -> None:
        """No summary, or a failure from the fetch, yields a typed refusal."""
        out, check = self.check()
        self.assertEqual(out, "commentable=false\ncomments=0\n")
        self.assertEqual(check["reasons"], ["no session summary"])
        self.assertEqual(check["session_failure"], "session_missing")
        out, check = self.check("--failure", "the review job produced no session")
        self.assertEqual(check["reasons"], ["the review job produced no session"])
        self.assertEqual(check["session_failure"], "session_missing")

    def test_failed_outcome_records_a_closed_set_session_cause(self) -> None:
        """Only the fixed Error pattern and trusted selected model name the cause."""
        cases = [
            (
                '### Error\nExecution failed: Model "gpt-6-astra" is not available.\n'
                "**markdown** @someone [link](https://evil.example/) fake-model-99\n",
                "model_unavailable",
                "the review session failed: model gpt-6-astra is not available "
                "to the review account",
            ),
            (
                '### Error\nExecution failed: Model "gpt-6-other" is not available.\n',
                "session_failed",
                "the review session failed before it produced a review",
            ),
            (
                "### Error\nThe session ended unexpectedly.\n",
                "session_failed",
                "the review session failed before it produced a review",
            ),
            (
                '### Output\nExecution failed: Model "gpt-6-astra" is not available.\n',
                "session_failed",
                "the review session failed before it produced a review",
            ),
        ]
        for summary, cause, reason in cases:
            with self.subTest(cause=cause, summary=summary):
                (self.session / "session-summary.md").write_text(summary)
                _, check = self.check("--agent-outcome", "failure")
                self.assertEqual(check["session_failure"], cause)
                self.assertEqual(check["reasons"], [reason])
                self.assertNotIn("gpt-6-other", check["reasons"][0])
                self.assertNotIn(
                    "the final fenced block must be json", check["reasons"]
                )

    def test_successful_session_without_json_keeps_the_existing_reason(self) -> None:
        """A missing verdict from a successful session is not a session failure."""
        (self.session / "session-summary.md").write_text("I found no JSON block.\n")
        _, check = self.check("--agent-outcome", "success")
        self.assertIsNone(check["session_failure"])
        self.assertEqual(check["reasons"], ["the final fenced block must be json"])

    def test_an_approve_selection_is_refused(self) -> None:
        """The commenting check never reads an approve run's evidence."""
        self.write_selection(selection(mode="approve"))
        with self.assertRaises(SystemExit) as caught:
            self.check()
        self.assertEqual(caught.exception.code, 1)

    def test_a_read_verdict_with_nothing_to_post_is_settled(self) -> None:
        """No JSON block, a malformed one or only malformed findings settle."""
        cases = {
            "no block": "I read the diff and stopped.\n",
            "malformed block": 'Done.\n\n```json\n{"schema": 1,\n```\n',
            "malformed findings": verdict_text(
                comments=[{"path": "fetch.py", "line": 0, "severity": "nit"}]
            ),
        }
        for name, text in cases.items():
            with self.subTest(name):
                (self.session / "session-summary.md").write_text(text)
                out, check = self.check("--agent-outcome", "success")
                self.assertEqual(out, "commentable=false\ncomments=0\n")
                self.assertIs(check["settled"], True)

    def test_no_message_to_read_or_a_commentable_one_is_not_settled(self) -> None:
        """A missing session or a fetch failure is retried; a posted one never settles."""
        _, check = self.check("--agent-outcome", "success")
        self.assertIs(check["settled"], False)
        (self.session / "session-summary.md").write_text("No block.\n")
        _, check = self.check(
            "--agent-outcome",
            "success",
            "--failure",
            "the review job produced no session",
        )
        self.assertIs(check["settled"], False)
        (self.session / "session-summary.md").write_text(verdict_text())
        _, check = self.check("--agent-outcome", "success")
        self.assertIs(check["commentable"], True)
        self.assertIs(check["settled"], False)

    def test_an_empty_summary_is_not_settled(self) -> None:
        """A session that left no message is retried, even after success."""
        for text in ("", " \n\t\n"):
            with self.subTest(text=text):
                (self.session / "session-summary.md").write_text(text)
                out, check = self.check("--agent-outcome", "success")
                self.assertEqual(out, "commentable=false\ncomments=0\n")
                self.assertIs(check["settled"], False)

    def test_a_summary_from_an_unsuccessful_agent_step_is_not_settled(self) -> None:
        """A timed-out or failed session can still upload a summary; retry it."""
        (self.session / "session-summary.md").write_text("No block.\n")
        for outcome in ("failure", "cancelled", "timed_out", "unknown", ""):
            with self.subTest(outcome=outcome):
                out, check = self.check("--agent-outcome", outcome)
                self.assertEqual(out, "commentable=false\ncomments=0\n")
                self.assertIs(check["settled"], False)
                expected = (
                    "session_failed"
                    if outcome in {"failure", "cancelled", "timed_out"}
                    else None
                )
                self.assertEqual(check["session_failure"], expected)
        _, check = self.check("--agent-outcome", "unknown")
        self.assertIs(check["settled"], False)

    def test_a_valid_verdict_survives_unknown_or_missing_agent_outcome(self) -> None:
        """Uncertain outcomes do not discard a verdict or invent a failure."""
        (self.session / "session-summary.md").write_text(verdict_text())
        for outcome in ("unknown", ""):
            with self.subTest(outcome=outcome):
                _, check = self.check("--agent-outcome", outcome)
                self.assertIs(check["commentable"], True)
                self.assertIs(check["settled"], False)
                self.assertIsNone(check["session_failure"])

    def test_a_valid_verdict_survives_a_failed_agent_step(self) -> None:
        """A usable summary remains commentable even if its step later failed."""
        (self.session / "session-summary.md").write_text(verdict_text())
        _, check = self.check("--agent-outcome", "failure")
        self.assertIs(check["commentable"], True)
        self.assertIs(check["settled"], False)
        self.assertIsNone(check["session_failure"])


class CommentCommandTests(Tree):
    """The live gates and the single COMMENT review."""

    def setUp(self) -> None:
        """Write a commentable check.json; serve the review history from a list."""
        super().setUp()
        verdict = comments.extract_verdict(verdict_text())
        self.check = comments.check(entry(), verdict)
        self.write_check()
        self.history: list[dict[str, Any]] = []

        def history(_repository: str, _number: int) -> list[dict[str, Any]]:
            """Serve whatever review history the test has set."""
            return self.history

        reviews = patch.object(
            comment_review.pull_changes, "pull_reviews", side_effect=history
        )
        reviews.start()
        self.addCleanup(reviews.stop)
        # One GitHub write fake for every test: each call must carry the
        # COMMENT event, so the invariant is checked on what the applier
        # sends rather than on how its source is spelt.
        self.replies: list[Any] = [{}]
        self.write = patch.object(
            comment_review.github, "api_write", side_effect=self.serve
        ).start()
        # The REST review listing the applier reads its own review back
        # from: a list, a function of what was posted, or a failure.
        self.listing: Any = []
        self.listed = patch.object(
            comment_review.github, "api_list", side_effect=self.list_reviews
        ).start()
        self.addCleanup(patch.stopall)

    def list_reviews(self, _endpoint: str) -> list[dict[str, Any]]:
        """Answer the review listing from ``self.listing``."""
        if isinstance(self.listing, BaseException):
            raise self.listing
        if callable(self.listing):
            return cast("list[dict[str, Any]]", self.listing())
        return cast("list[dict[str, Any]]", self.listing)

    def posted(self) -> list[dict[str, Any]]:
        """The listing after the last write landed despite its failure."""
        return [rest_review(self.write.call_args.args[2]["body"])]

    def serve(self, method: str, endpoint: str, payload: dict[str, Any]) -> Any:
        """Answer one write from ``self.replies``, refusing any other event."""
        self.assertEqual(method, "POST")
        self.assertEqual(payload.get("event"), "COMMENT", endpoint)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def write_check(self) -> None:
        """Persist the current check object."""
        (self.root / "check.json").write_text(json.dumps(self.check))

    def comment(self, *extra: str) -> dict[str, Any]:
        """Run comment and return result.json."""
        run(
            [
                "comment",
                "--check",
                str(self.root / "check.json"),
                "--selection",
                str(self.root / "selection.json"),
                "--output",
                str(self.root / "out" / "result.json"),
                "--run-url",
                RUN_URL,
                "--run-id",
                str(RUN_ID),
                "--run-attempt",
                "1",
                *extra,
            ]
        )
        return json.loads((self.root / "out" / "result.json").read_text())

    def test_a_path_cannot_break_out_of_its_code_span(self) -> None:
        """Backticks in an agent's path stay inside the span; no image loads."""
        path = "x` ![pixel](https://outside.example/pixel.png) `x"
        rendered = comment_review.body.code_span(path)
        self.assertEqual(rendered, f"`` {path} ``")
        self.assertEqual(comment_review.body.code_span("a``b"), "``` a``b ```")
        self.assertEqual(comment_review.body.code_span("plain.py"), "` plain.py `")

    def test_a_cut_through_an_organisation_url_leaves_no_link(self) -> None:
        """Reported in review: a cut that ends a URL inside the organisation
        name, ``https://github.com/lfr…``, links outside it, so the cut
        body is contained again and still fits. One run of organisation
        URLs is one link into the organisation, the cut one part of it.
        """
        text = "http://x " * 3 + "https://github.com/lfreleng-actions/"
        cut = comment_review.body.fitted(text, "lfreleng-actions", 64)
        self.assertLessEqual(len(cut), 64)
        self.assertTrue(cut.endswith("https:\u200b//github.com/lfr\u2026"))
        many = "https://github.com/lfreleng-actions/" * 20
        for limit in range(64, 200, 7):
            with self.subTest(limit=limit):
                cut = comment_review.body.fitted(many, "lfreleng-actions", limit)
                self.assertLessEqual(len(cut), limit)
                self.assertRegex(cut, r"\Ahttps://github\.com/lfreleng-actions/\S*\Z")

    def test_the_largest_review_fits_what_github_accepts(self) -> None:
        """Twenty-five findings at their worst, each body grown by half by
        containment, with the longest label a path and a line can make,
        still post: the body folding them in, as unplaced findings or in
        the 422 fallback alike, stays within GitHub's limit, leaves no
        fence open, and each inline comment stays within its own.
        """
        bodies = comments.extract_verdict(
            verdict_text(
                summary="](" * 300,
                comments=[
                    {
                        "path": "`" * 400,
                        "line": 10**4000,
                        "severity": "blocker",
                        "body": f"{n}" + "](" * 1000,
                    }
                    for n in range(25)
                ],
            )
        )
        check = comments.check(entry(), bodies)
        self.assertEqual(len(check["unplaced"]), 25)
        body = comment_review.body.review_body(
            check, selection(), RUN_URL, check["unplaced"], "note", "marker"
        )
        self.assertLessEqual(len(body), comment_review.body.REVIEW_BODY_CHARS)
        self.assertIsNone(markdown.fences(body.split("\n"))[1])
        inline = comment_review.body.inline(
            {**check["unplaced"][0], "line": 2}, "lfreleng-actions"
        )
        self.assertLessEqual(len(inline["body"]), markdown.MAX_COMMENT_CHARS + 20)
        self.assertTrue(inline["body"].endswith("\u2026"))
        placed = comments.extract_verdict(
            verdict_text(
                summary="](" * 300,
                comments=[
                    {
                        "path": "fetch.py",
                        "line": 2,
                        "severity": "major",
                        "body": f"{n}" + "](" * 1000,
                    }
                    for n in range(25)
                ],
            )
        )
        self.check = comments.check(entry(), placed)
        self.write_check()
        refusal = comment_review.github.GitHubError("gh: Unprocessable (HTTP 422)")
        self.replies = [refusal, {}]
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            self.comment("--handback")
        retry = self.write.call_args.args[2]["body"]
        self.assertEqual(retry.count("- ` fetch.py ` line 2"), 25)
        self.assertLessEqual(len(retry), comment_review.body.REVIEW_BODY_CHARS)
        self.assertIsNone(markdown.fences(retry.split("\n"))[1])

    def test_post_refuses_any_event_but_comment(self) -> None:
        """The write path itself refuses an approval or a change request."""
        for event in ("APPROVE", "REQUEST_CHANGES", None):
            with self.subTest(event=event), self.assertRaises(ValueError):
                comment_review.post("repos/o/r/pulls/1/reviews", {"event": event})
        self.write.assert_not_called()

    def test_live_run_posts_one_comment_review_inline(self) -> None:
        """One COMMENT review on the checked head, the finding on its lines."""
        reply = {"html_url": "https://github.com/x/pull/157#pullrequestreview-9"}
        self.replies = [reply]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            result = self.comment()
        self.write.assert_called_once()
        method, endpoint, payload = self.write.call_args.args
        self.assertEqual(
            (method, endpoint), ("POST", f"repos/{REPO}/pulls/157/reviews")
        )
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(payload["commit_id"], HEAD)
        self.assertEqual(
            payload["comments"],
            [
                {
                    "path": "fetch.py",
                    "line": 2,
                    "side": "RIGHT",
                    "start_line": 1,
                    "start_side": "RIGHT",
                    "body": "**blocker**:\n\nRetries the POST; see #\u200b4.",
                }
            ],
        )
        body = payload["body"]
        self.assertTrue(body.startswith(f"{comment_review.OPENING}: 1 finding(s)"))
        self.assertIn(f"`{BOT}` using model `gpt-6-astra`", body)
        self.assertIn(comment_review.DISCLAIMER, body)
        self.assertNotRegex(body, "@(?!\u200b)")
        self.assertEqual(result["verdict"], "commented")
        self.assertTrue(result["inline"])
        self.assertEqual(result["review_url"], reply["html_url"])
        self.assertEqual(result["comment_count"], 1)

    def test_unplaceable_comments_fold_into_the_body(self) -> None:
        """A 422 created nothing, so the review goes again with the findings in the body."""
        refusal = comment_review.github.GitHubError(
            "gh: Line could not be resolved (HTTP 422)"
        )
        self.replies = [refusal, {}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            result = self.comment()
        self.assertEqual(self.write.call_count, 2)
        retry = self.write.call_args.args[2]
        self.assertEqual(retry["event"], "COMMENT")
        self.assertNotIn("comments", retry)
        self.assertIn("` fetch.py ` line 2, **blocker**", retry["body"])
        self.assertEqual(result["verdict"], "commented")
        self.assertFalse(result["inline"])

    def test_other_github_failures_exit_one(self) -> None:
        """Anything but a placement refusal is operational, and is not retried."""
        failure = comment_review.github.GitHubError("gh: boom (HTTP 502)")
        self.replies = [failure]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
            self.assertRaises(SystemExit) as caught,
        ):
            self.comment()
        self.assertEqual(caught.exception.code, 1)
        self.write.assert_called_once()

    def test_each_failing_gate_refuses(self) -> None:
        """A live change since selection withholds the review; CI never gates."""
        cases: list[tuple[dict[str, Any], str]] = [
            ({"state": "MERGED"}, "pull request is MERGED"),
            ({"is_draft": True}, "pull request is a draft"),
            ({"head_sha": MOVED}, "head moved"),
            ({"author": {"login": "alice", "is_bot": False}}, "no longer a listed bot"),
        ]
        for overrides, expected in cases:
            self.replies = [{}]
            with (
                self.subTest(overrides=overrides),
                patch.object(
                    comment_review.pull_reads,
                    "pull_state",
                    return_value=live_state(**overrides),
                ),
            ):
                result = self.comment()
                self.write.assert_not_called()
                self.assertEqual(result["verdict"], "refused")
                self.assertEqual(len(result["reasons"]), 1)
                self.assertIn(expected, result["reasons"][0])

    def test_a_live_no_agent_label_refuses_review_and_handback(self) -> None:
        """A newly applied opt-out stops the review after selection."""
        self.replies = [{}]
        with patch.object(
            comment_review.pull_reads,
            "pull_state",
            return_value=live_state(labels=["no-agent"]),
        ):
            result = self.comment("--handback")
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "refused")
        self.assertFalse(result["handback"])
        self.assertIn("no-agent", result["reasons"][0])

    def test_a_changed_base_refuses(self) -> None:
        """Anchors computed against one comparison are not posted on another."""
        cases: list[tuple[dict[str, Any], str]] = [
            (
                {"base_ref": "main", "base_sha": MOVED},
                "base retargeted from release to main",
            ),
            ({"base_sha": MOVED}, f"base release moved to {MOVED[:12]}"),
        ]
        for overrides, expected in cases:
            self.replies = [{}]
            with (
                self.subTest(overrides=overrides),
                patch.object(
                    comment_review.pull_reads,
                    "pull_state",
                    return_value=live_state(**overrides),
                ),
            ):
                result = self.comment()
                self.write.assert_not_called()
                self.assertEqual(result["verdict"], "refused")
                self.assertEqual(result["reasons"], [expected])

    def test_a_check_without_its_base_is_refused(self) -> None:
        """A check.json that does not name the reviewed base cannot comment."""
        for key in ("base_ref", "base_sha"):
            check = {k: v for k, v in self.check.items() if k != key}
            (self.root / "check.json").write_text(json.dumps(check))
            self.replies = [{}]
            with (
                self.subTest(key=key),
                patch.object(
                    comment_review.pull_reads, "pull_state", return_value=live_state()
                ),
                self.assertRaises(SystemExit),
            ):
                self.comment()
            self.write.assert_not_called()

    def test_a_review_of_this_head_anywhere_in_the_history_refuses(self) -> None:
        """The full history decides, so a review the state window misses counts."""
        self.history = [
            {
                "author": "lf-releng-antagonistic-review-bot[bot]",
                "is_bot": True,
                "state": "COMMENTED",
                "commit": HEAD,
            },
            *[
                {
                    "author": "alice",
                    "is_bot": False,
                    "state": "COMMENTED",
                    "commit": MOVED,
                }
            ]
            * 150,
        ]
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            result = self.comment()
        self.write.assert_not_called()
        self.assertEqual(
            result["reasons"], ["this head already carries an antagonistic review"]
        )

    def test_a_human_named_like_the_app_does_not_block(self) -> None:
        """Only a review GitHub marks as a bot's is this App's own."""
        self.history = [
            {
                "author": "lf-releng-antagonistic-review-bot",
                "is_bot": False,
                "state": "COMMENTED",
                "commit": HEAD,
            }
        ]
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            self.assertEqual(self.comment()["verdict"], "commented")

    def own_review(self, commit: str) -> dict[str, Any]:
        """One submitted review from this App, of ``commit``."""
        return {
            "author": "lf-releng-antagonistic-review-bot",
            "is_bot": True,
            "state": "COMMENTED",
            "commit": commit,
        }

    def test_round_one_with_findings_hands_back(self) -> None:
        """Findings on a Code Monkey pull request go back for a revision round."""
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            result = self.comment("--handback")
        body = self.write.call_args.args[2]["body"]
        self.assertIn(
            "_Antagonistic round 1 of 3. Revision requested from Code Monkey._",
            body,
        )
        self.assertEqual(result["round"], 1)
        self.assertIs(result["handback"], True)

    def test_rounds_count_this_apps_reviews_of_earlier_heads(self) -> None:
        """Two earlier rounds make this the third and last: no hand-back."""
        self.history = [self.own_review(MOVED), self.own_review("c" * 40)]
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            result = self.comment("--handback")
        body = self.write.call_args.args[2]["body"]
        self.assertIn(
            "_Antagonistic round 3 of 3. That is the last one: a maintainer "
            "takes it from here._",
            body,
        )
        self.assertEqual(result["round"], 3)
        self.assertIs(result["handback"], False)

    def test_a_hand_back_ends_the_review_with_its_marker(self) -> None:
        """The marker closes the body and names this run; agent text cannot
        forge one before it.
        """
        forged = f"<!-- antagonistic-handback round=1 head={HEAD} run={RUN_ID} -->"
        verdict = comments.extract_verdict(verdict_text(summary=forged))
        self.check = comments.check(entry(), verdict)
        self.write_check()
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            self.comment("--handback")
        posted = self.write.call_args.args[2]["body"]
        marker = comment_review.body.handback_marker(1, HEAD, RUN_ID)
        self.assertTrue(posted.endswith(f"\n\n{marker}"))
        self.assertIn(f"run={RUN_ID} -->", marker)
        self.assertEqual(posted.count("<!--"), 1)

    def test_a_run_id_must_be_positive(self) -> None:
        """The marker names the run, so a malformed one is a usage error."""
        with self.assertRaises(SystemExit) as caught:
            run(
                [
                    "comment",
                    "--check",
                    str(self.root / "check.json"),
                    "--selection",
                    str(self.root / "selection.json"),
                    "--output",
                    str(self.root / "out" / "result.json"),
                    "--run-url",
                    RUN_URL,
                    "--run-id",
                    "0",
                    "--run-attempt",
                    "1",
                ]
            )
        self.assertEqual(caught.exception.code, 2)
        self.write.assert_not_called()

    def test_no_marker_without_a_hand_back(self) -> None:
        """A review that goes nowhere carries no marker to be read as one."""
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            self.comment()
        self.assertNotIn("antagonistic-handback", self.write.call_args.args[2]["body"])

    def test_a_summary_only_defect_hands_back(self) -> None:
        """A blocker with no line to sit on still goes back for revision."""
        verdict = comments.extract_verdict(
            verdict_text(
                comments=[], summary="Deletes the test it adds.", summary_finding=True
            )
        )
        self.check = comments.check(entry(), verdict)
        self.write_check()
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            result = self.comment("--handback")
        self.assertIs(result["handback"], True)
        self.assertEqual(result["comment_count"], 0)

    def test_a_flagged_summary_hands_back_when_every_comment_is_malformed(
        self,
    ) -> None:
        """Losing the line comments to validation leaves the flagged summary,
        which still posts, says how many were malformed, and goes back.
        """
        broken = {"path": "fetch.py", "line": 0, "severity": "nit", "body": "x"}
        verdict = comments.extract_verdict(
            verdict_text(
                comments=[broken], summary="Deletes the test.", summary_finding=True
            )
        )
        self.check = comments.check(entry(), verdict)
        self.write_check()
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            result = self.comment("--handback")
        body = self.write.call_args.args[2]["body"]
        self.assertIn("_1 further proposed finding(s) were malformed", body)
        self.assertEqual(result["verdict"], "commented")
        self.assertIs(result["handback"], True)

    def test_a_summary_cannot_open_a_fence_around_the_findings(self) -> None:
        """A summary of three backticks stands as a paragraph of its own. Left
        live, it would open a code block that a finding's own fence then
        closes, turning that finding's code, kept as written, into live
        Markdown. In the body and in the 422 fallback alike, the only fence
        lines are each finding's own pair.
        """
        code = "Look:\n\n```\n@ModeSevenIndustrialSolutions <img src=x>\n```"
        verdict = comments.extract_verdict(
            verdict_text(
                summary="```",
                comments=[
                    {"path": "fetch.py", "line": 2, "severity": "major", "body": code},
                    {"path": "other.py", "line": 7, "severity": "major", "body": code},
                ],
            )
        )
        self.check = comments.check(entry(), verdict)
        self.write_check()
        refusal = comment_review.github.GitHubError(
            "gh: Line could not be resolved (HTTP 422)"
        )
        paths: list[tuple[str, list[Any], int]] = [
            ("folded", [{}], 1),
            ("422", [refusal, {}], 2),
        ]
        for name, replies, pairs in paths:
            self.replies = list(replies)
            self.write.reset_mock()
            with (
                self.subTest(path=name),
                patch.object(
                    comment_review.pull_reads, "pull_state", return_value=live_state()
                ),
            ):
                self.comment()
                body = self.write.call_args.args[2]["body"]
                self.assertIn("\n\n\u200b```\n\n", body)
                fences = [line for line in body.split("\n") if line.startswith("```")]
                self.assertEqual(fences, ["```", "```"] * pairs)

    def test_the_cap_refuses_a_fourth_round(self) -> None:
        """Three reviews of earlier heads: the live gate posts nothing more."""
        self.history = [self.own_review(c * 40) for c in "bcd"]
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            result = self.comment("--handback")
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "refused")
        self.assertIn(f"round cap of {MAX_ROUNDS} is reached", result["reasons"][0])
        self.assertIs(result["handback"], False)

    def round_after(self, earlier: int, max_rounds: object) -> dict[str, Any]:
        """Comment with hand-back on after ``earlier`` rounds under a dispatch cap."""
        self.write_selection(selection(max_rounds=max_rounds))
        self.replies = [{}]
        self.history = [self.own_review(f"{n:040x}") for n in range(1, earlier + 1)]
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            return self.comment("--handback")

    def test_a_raised_cap_hands_back_until_its_last_round(self) -> None:
        """max_rounds=5: round 4 hands back, round 5 posts alone, 6 is refused."""
        result = self.round_after(3, 5)
        self.assertEqual((result["round"], result["handback"]), (4, True))
        self.assertIn(
            "_Antagonistic round 4 of 5 (raised from 3 by the dispatch)."
            " Revision requested from Code Monkey._",
            self.write.call_args.args[2]["body"],
        )
        result = self.round_after(4, 5)
        self.assertEqual(result["verdict"], "commented")
        self.assertEqual((result["round"], result["handback"]), (5, False))
        self.assertIn(
            "That is the last one: a maintainer takes it from here._",
            self.write.call_args.args[2]["body"],
        )
        self.write.reset_mock()
        result = self.round_after(5, 5)
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "refused")
        self.assertIn("round cap of 5 is reached", result["reasons"][0])

    def test_no_cap_hands_back_at_any_round(self) -> None:
        """max_rounds=0: a seventh round with findings still hands back."""
        result = self.round_after(6, 0)
        self.assertEqual(result["verdict"], "commented")
        self.assertEqual((result["round"], result["handback"]), (7, True))
        self.assertIn(
            "_Antagonistic round 7 (no round cap set by the dispatch)."
            " Revision requested from Code Monkey._",
            self.write.call_args.args[2]["body"],
        )

    def test_a_malformed_cap_in_the_selection_is_refused(self) -> None:
        """Only null, 0 or 1-999 is a cap; anything else stops the applier."""
        for bad in (-1, 1000, True, "5", 2.0):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as caught:
                self.round_after(0, bad)
            self.assertEqual(caught.exception.code, 1)

    def test_the_round_note_names_the_cap_in_effect(self) -> None:
        """Default, raised and lifted caps each read as the dispatch set them."""
        note = comment_review.body.round_note
        self.assertEqual(note(2, False), "_Antagonistic round 2 of 3._")
        self.assertEqual(
            note(3, False),
            "_Antagonistic round 3 of 3. That is the last one: a maintainer"
            " takes it from here._",
        )
        self.assertEqual(
            note(4, False, 5),
            "_Antagonistic round 4 of 5 (raised from 3 by the dispatch)._",
        )
        self.assertEqual(
            note(5, False, 5),
            "_Antagonistic round 5 of 5 (raised from 3 by the dispatch). That is"
            " the last one: a maintainer takes it from here._",
        )
        self.assertEqual(
            note(9, False, 0),
            "_Antagonistic round 9 (no round cap set by the dispatch)._",
        )

    def test_no_hand_back_without_cause_or_a_bot_that_can_revise(self) -> None:
        """Disabled, nothing found, or an author outside the hand-back list."""
        clean = comments.check(
            entry(), comments.extract_verdict(verdict_text(comments=[]))
        )
        copilot = live_state(author={"login": "Copilot", "is_bot": True})
        cases: list[tuple[str, dict[str, Any], dict[str, Any], list[str]]] = [
            ("not enabled", self.check, live_state(), []),
            ("no findings", clean, live_state(), ["--handback"]),
            ("copilot authored", self.check, copilot, ["--handback"]),
        ]
        for name, check, state, extra in cases:
            with (
                self.subTest(case=name),
                patch.object(
                    comment_review.pull_reads, "pull_state", return_value=state
                ),
            ):
                self.replies = [{}]
                (self.root / "check.json").write_text(json.dumps(check))
                result = self.comment(*extra)
                self.assertEqual(result["verdict"], "commented")
                self.assertIs(result["handback"], False)
                body = self.write.call_args.args[2]["body"]
                self.assertIn("_Antagonistic round 1 of 3._", body)

    def human_state(self, association: str = "MEMBER") -> dict[str, Any]:
        """A live human-authored pull request with ``association``."""
        return live_state(
            author={"login": "alice", "is_bot": False},
            author_association=association,
        )

    def test_the_opt_in_admits_a_maintainer_at_the_gate(self) -> None:
        """A selection that reviews humans posts on a member's pull request."""
        self.write_selection(selection(review_human_authors=True))
        for association in ("OWNER", "MEMBER"):
            self.replies = [{}]
            with (
                self.subTest(association=association),
                patch.object(
                    comment_review.pull_reads,
                    "pull_state",
                    return_value=self.human_state(association),
                ),
            ):
                self.assertEqual(self.comment()["verdict"], "commented")

    def test_the_opt_in_refuses_an_outside_human_at_the_gate(self) -> None:
        """A contributor is refused live, as the selection would skip them."""
        self.write_selection(selection(review_human_authors=True))
        with patch.object(
            comment_review.pull_reads,
            "pull_state",
            return_value=self.human_state("CONTRIBUTOR"),
        ):
            result = self.comment()
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "refused")
        self.assertIn("neither a listed bot nor", result["reasons"][0])

    def test_a_human_pull_request_is_never_handed_back(self) -> None:
        """Findings, hand-back on, even a hand-back list naming the human."""
        self.write_selection(
            selection(
                review_human_authors=True,
                handback_authors=["lf-releng-code-monkey-bot", "alice"],
            )
        )
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=self.human_state()
        ):
            result = self.comment("--handback")
        self.assertEqual(result["verdict"], "commented")
        self.assertIs(result["handback"], False)
        body = self.write.call_args.args[2]["body"]
        self.assertNotIn("Revision requested", body)
        self.assertNotIn("antagonistic-handback", body)
        self.assertIn("_Antagonistic round 1 of 3._", body)

    def test_a_dry_run_hands_nothing_back(self) -> None:
        """Nothing posted, so nothing to revise against."""
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            result = self.comment("--handback", "--dry-run")
        self.assertEqual(result["verdict"], "would-comment")
        self.assertEqual(result["round"], 1)
        self.assertIs(result["handback"], False)

    def test_an_earlier_head_review_does_not_block(self) -> None:
        """The bot's review of a previous push is no reason to skip this one."""
        self.history = [
            {
                "author": "lf-releng-antagonistic-review-bot",
                "is_bot": True,
                "state": "COMMENTED",
                "commit": MOVED,
            }
        ]
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            self.assertEqual(self.comment()["verdict"], "commented")

    def test_dry_run_reads_live_state_but_does_not_write(self) -> None:
        """A dry run reports what a live run would have posted."""
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ) as state,
        ):
            result = self.comment("--dry-run")
        state.assert_called_once_with(REPO, 157)
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "would-comment")

    def test_not_commentable_makes_no_network_call(self) -> None:
        """A refused check never reads or writes GitHub."""
        self.check = comments.check(entry(), None, failure="no session summary")
        self.write_check()
        self.replies = [{}]
        with (
            patch.object(comment_review.pull_reads, "pull_state") as state,
        ):
            result = self.comment()
        state.assert_not_called()
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "refused")
        self.assertEqual(result["reasons"], ["no session summary"])

    def test_the_result_carries_the_checks_usage(self) -> None:
        """result.json copies the check's usage record beside the spend figures."""
        usage = {
            "nano_aiu": 5,
            "models": [{"model": "gpt-6-astra", "requests": 7, "output_tokens": 805}],
        }
        self.check = comments.check(entry(), None, failure="no session summary")
        self.check["usage"] = usage
        self.check["session_failure"] = "session_failed"
        self.write_check()
        result = self.comment()
        self.assertEqual(result["usage"], usage)
        self.assertEqual(result["session_failure"], "session_failed")

    def test_a_settled_check_yields_a_settled_refusal(self) -> None:
        """The report records this refusal, so it carries the check's flag."""
        for read in (True, False):
            self.check = comments.check(
                entry(), None, failure="the final fenced block must be json", read=read
            )
            self.write_check()
            with (
                self.subTest(read=read),
                patch.object(comment_review.pull_reads, "pull_state") as state,
            ):
                result = self.comment()
                state.assert_not_called()
                self.assertEqual(result["verdict"], "refused")
                self.assertIs(result["settled"], read)

    def test_a_gate_refusal_is_never_settled(self) -> None:
        """A draft or a moved head is looked at again, whatever the check says."""
        self.check["settled"] = True
        self.write_check()
        with patch.object(
            comment_review.pull_reads,
            "pull_state",
            return_value=live_state(is_draft=True),
        ):
            result = self.comment()
        self.write.assert_not_called()
        self.assertEqual(result["verdict"], "refused")
        self.assertIs(result["settled"], False)

    def test_unplaced_findings_go_in_the_body_and_malformed_ones_are_counted(
        self,
    ) -> None:
        """A finding with no line still reaches the reviewer; a short review
        that dropped malformed findings says so instead of passing as clean.
        """
        verdict = comments.extract_verdict(
            verdict_text(
                comments=[
                    {
                        "path": "other.py",
                        "line": 7,
                        "severity": "major",
                        "body": "The caller in other.py was not updated.",
                    },
                    {"path": "fetch.py", "line": 0, "severity": "nit", "body": "x"},
                ]
            )
        )
        self.check = comments.check(entry(), verdict)
        self.write_check()
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            result = self.comment()
        payload = self.write.call_args.args[2]
        self.assertNotIn("comments", payload)
        body = payload["body"]
        self.assertIn(f"{comment_review.OPENING}: 1 finding(s)", body)
        self.assertIn("- ` other.py ` line 7, **major**:", body)
        self.assertIn("_1 further proposed finding(s) were malformed", body)
        self.assertEqual(result["comment_count"], 1)
        self.assertEqual(result["dropped_count"], 1)

    def test_capped_findings_are_reported_apart_from_malformed_ones(self) -> None:
        """Findings past the cap were never read: the body and the result say
        so, and neither counts them as malformed.
        """
        many = [
            {"path": "fetch.py", "line": 2, "severity": "minor", "body": f"n{n}"}
            for n in range(30)
        ]
        verdict = comments.extract_verdict(verdict_text(comments=many))
        self.check = comments.check(entry(), verdict)
        self.write_check()
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            result = self.comment()
        body = self.write.call_args.args[2]["body"]
        self.assertIn("25 finding(s) for the human reviewer", body)
        self.assertIn("proposed 5 finding(s) beyond the cap of 25", body)
        self.assertNotIn("malformed", body)
        self.assertEqual(result["capped_count"], 5)
        self.assertEqual(result["dropped_count"], 0)

    def test_a_summary_only_verdict_points_at_the_summary(self) -> None:
        """No line-level finding is not "nothing wrong": the summary may carry
        a whole-change blocker, so the opening sends the reader to it.
        """
        verdict = comments.extract_verdict(
            verdict_text(
                comments=[],
                summary="Blocker: the change deletes the retry test it claims to add.",
            )
        )
        self.check = comments.check(entry(), verdict)
        self.write_check()
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            result = self.comment()
        payload = self.write.call_args.args[2]
        self.assertNotIn("comments", payload)
        body = payload["body"]
        self.assertTrue(
            body.startswith(
                f"{comment_review.OPENING}: no line-level findings; "
                "the summary below is the verdict.\n\nBlocker: the change deletes"
            )
        )
        self.assertNotIn("nothing to flag", body)
        self.assertEqual(result["verdict"], "commented")
        self.assertFalse(result["inline"])

    def test_an_empty_verdict_says_no_findings(self) -> None:
        """With no comment and no summary there is nothing to point at."""
        verdict = comments.extract_verdict(verdict_text(comments=[], summary=""))
        self.check = comments.check(entry(), verdict)
        self.write_check()
        self.replies = [{}]
        with (
            patch.object(
                comment_review.pull_reads, "pull_state", return_value=live_state()
            ),
        ):
            self.comment()
        self.assertTrue(
            self.write.call_args.args[2]["body"].startswith(
                f"{comment_review.OPENING}: no findings on this head."
            )
        )

    def test_another_mode_or_a_tampered_check_is_refused(self) -> None:
        """An approve check, an approve selection or a bad comment cannot drive a self.write."""
        tampered: list[dict[str, Any]] = [
            {**self.check, "mode": "approve"},
            {**self.check, "comments": [{"path": "fetch.py", "line": 2}]},
            {**self.check, "comments": "none"},
        ]
        for check in tampered:
            self.replies = [{}]
            with (
                self.subTest(check=check),
                self.assertRaises(SystemExit),
            ):
                (self.root / "check.json").write_text(json.dumps(check))
                self.comment()
            self.write.assert_not_called()
        self.write_check()
        self.write_selection(selection(mode="approve"))
        self.replies = [{}]
        with (
            self.assertRaises(SystemExit),
        ):
            self.comment()
        self.write.assert_not_called()

    def live_comment(self, *extra: str) -> dict[str, Any]:
        """Run comment against a pull request still fit to review."""
        with patch.object(
            comment_review.pull_reads, "pull_state", return_value=live_state()
        ):
            return self.comment(*extra)

    def failed_comment(self, *extra: str) -> None:
        """Run comment and expect it to fail the run with exit 1."""
        with self.assertRaises(SystemExit) as caught:
            self.live_comment(*extra)
        self.assertEqual(caught.exception.code, 1)

    def test_a_review_without_a_hand_back_ends_with_the_run_marker(self) -> None:
        """The marker names the round, the head and the run, and closes the body."""
        self.live_comment()
        posted = self.write.call_args.args[2]["body"]
        self.assertTrue(
            posted.endswith(
                f"\n\n<!-- antagonistic-review round=1 head={HEAD} run={RUN_ID} -->"
            )
        )
        self.assertEqual(posted.count("<!--"), 1)

    def test_a_lost_review_that_did_not_land_fails_without_a_second_post(
        self,
    ) -> None:
        """A 502 whose review is not found fails the run and never resends."""
        self.replies = [comment_review.github.GitHubError(BAD_GATEWAY)]
        self.failed_comment("--handback")
        self.write.assert_called_once()
        self.listed.assert_called_once_with(
            f"repos/{REPO}/pulls/157/reviews?per_page=100"
        )

    def test_a_lost_review_that_landed_is_recorded_without_a_second_post(
        self,
    ) -> None:
        """A 502 whose review is found, by this run's marker, is a posted review."""
        for extra, handback in (((), False), (("--handback",), True)):
            with self.subTest(handback=handback):
                self.write.reset_mock()
                self.replies = [comment_review.github.GitHubError(BAD_GATEWAY)]
                self.listing = self.posted
                result = self.live_comment(*extra)
                self.write.assert_called_once()
                self.assertEqual(result["verdict"], "commented")
                self.assertEqual(result["review_url"], LANDED_URL)
                self.assertIs(result["inline"], True)
                self.assertIs(result["handback"], handback)
                self.assertEqual(result["round"], 1)

    def test_a_rerun_after_a_landed_review_posts_nothing(self) -> None:
        """An earlier attempt's review naming this run is this run's outcome."""
        self.history = [self.own_review(HEAD)]
        cases = (
            ("antagonistic-review", False),
            ("antagonistic-handback", True),
        )
        for kind, handback in cases:
            with self.subTest(kind=kind):
                marker = f"<!-- {kind} round=2 head={HEAD} run={RUN_ID} -->"
                self.listing = [rest_review(f"Earlier attempt.\n\n{marker}\n")]
                result = self.live_comment("--handback")
                self.write.assert_not_called()
                self.assertEqual(result["verdict"], "commented")
                self.assertEqual(result["review_url"], LANDED_URL)
                self.assertEqual(result["reasons"], [])
                self.assertEqual(result["round"], 2)
                self.assertIs(result["handback"], handback)
                self.assertIsNone(result["inline"])

    def test_a_dry_run_never_looks_for_an_earlier_review(self) -> None:
        """A dry run posts nothing, so no earlier attempt of it posted either."""
        self.history = [self.own_review(HEAD)]
        result = self.live_comment("--dry-run")
        self.listed.assert_not_called()
        self.assertEqual(result["verdict"], "refused")

    def others(self) -> list[dict[str, Any]]:
        """Reviews carrying this run's marker that are not this run's own."""
        mark = f"<!-- antagonistic-review round=1 head={HEAD} run={RUN_ID} -->"
        return [
            rest_review(
                mark, user={"login": BOT.removesuffix("[bot]"), "type": "User"}
            ),
            rest_review(mark, user={"login": "other-bot[bot]", "type": "Bot"}),
            rest_review(mark, commit_id=MOVED),
            rest_review(mark.replace(HEAD, MOVED)),
            rest_review(mark.replace(f"run={RUN_ID}", "run=2")),
            rest_review(f"{mark}\n\nagent text after the marker"),
            rest_review(mark, body=None),
        ]

    def test_another_actors_or_runs_review_is_never_this_runs(self) -> None:
        """Only this App's review of this head ending in this run's marker counts."""
        self.listing = self.others()
        self.replies = [comment_review.github.GitHubError(BAD_GATEWAY)]
        self.failed_comment()
        self.write.assert_called_once()
        self.listed.assert_called_once()
        self.history = [self.own_review(HEAD)]
        result = self.live_comment()
        self.write.assert_called_once()
        self.assertEqual(result["verdict"], "refused")
        self.assertEqual(
            result["reasons"], ["this head already carries an antagonistic review"]
        )

    def test_a_failed_read_back_fails_the_run(self) -> None:
        """When the look cannot say whether the review landed, nothing resends."""
        self.replies = [comment_review.github.GitHubError(BAD_GATEWAY)]
        self.listing = comment_review.github.GitHubError(BAD_GATEWAY)
        self.failed_comment()
        self.write.assert_called_once()
        self.listed.assert_called_once()
        self.history = [self.own_review(HEAD)]
        self.failed_comment()
        self.write.assert_called_once()
        self.assertEqual(self.listed.call_count, 2)


if __name__ == "__main__":
    unittest.main()
