# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Offline contracts over the workflow YAML: trust boundary, pins, plumbing.

The reusable workflow separates a trusted ``select`` job, an untrusted
``review`` matrix and a trusted ``apply`` matrix (docs/DESIGN.md
sections 4 and 5). These tests read the parsed documents, never their
comments, and pin the properties a reviewer would otherwise re-derive
by hand on every change: which job holds which credential, that
downloads go by producer artifact ID, that every action is pinned to
a commit, and that the one write is minted for one repository on the
live path alone.

Two modes share the pipeline. The approve mode's caller holds the
approving App and the antagonistic mode's caller a second App; each
mode checks minted tokens against its own configured slug, and the
antagonistic path carries no approval event at all.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar, cast

import yaml  # pyright: ignore[reportMissingModuleSource]

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPTS = ROOT / "scripts"
REUSABLE = WORKFLOWS / "code-review.yaml"
CRON = WORKFLOWS / "code-review-cron.yaml"
ANTAGONISTIC = WORKFLOWS / "code-review-antagonistic.yaml"
TESTING = WORKFLOWS / "testing.yaml"
PRE_COMMIT_CONFIG = ROOT / ".pre-commit-config.yaml"
DOCUMENTATION = WORKFLOWS / "documentation.yaml"

# PyYAML reads the bare mapping key ``on`` as the boolean ``True``.
TRIGGERS = True

HARDEN_RUNNER = "step-security/harden-runner"
BLOCK_ACTION = "lfreleng-actions/harden-runner-block-action"
CHECKOUT = "actions/checkout"
APP_TOKEN = "actions/create-github-app-token"
SPLITTER = "lfreleng-actions/list-splitter-action"
DOWNLOAD = "actions/download-artifact"
UPLOAD = "actions/upload-artifact"
SETUP_UV = "astral-sh/setup-uv"
# The review job's proof that harden-runner revoked sudo and containers.
SUDO_GATE = "Require sudo and containers off"
REUSABLE_CALL = "$/.github/workflows/code-review.yaml"
TRUSTED_JOBS = (
    "select",
    "acknowledge",
    "outcomes",
    "apply",
    "report",
    "handback",
    "notices",
    "notify",
)
# Review events GitHub accepts besides COMMENT; the antagonistic path
# must never be able to send either.
FORBIDDEN_EVENTS = frozenset({"APPROVE", "REQUEST_CHANGES"})
# The modules the antagonistic apply path loads; apply_review, which
# approves, must not be among them.
COMMENT_PATH = (
    "comment_review",
    "comment_body",
    "comment_markdown",
    "review_comments",
    "review_files",
    "review_notice",
    "notice_text",
    "review_ack",
)

# setup-uv reads uv settings in its working directory and executes
# whatever "uv python find" returns, so every setup runs from the
# runner's temporary directory with config and project discovery off
# and an invalid interpreter preference that refuses the lookup. Its
# Python install directory goes on PATH ahead of its own uv, so that
# directory is pinned too, to the one "Install Python" installs into.
SETUP_UV_ID = "setup-uv"
SETUP_UV_WITH = {
    "working-directory": "${{ runner.temp }}",
    "tool-bin-dir": "${{ runner.temp }}/uv-tool-bin",
    "enable-cache": False,
}
SETUP_UV_ENV = {
    "UV_NO_CONFIG": "1",
    "UV_NO_PROJECT": "1",
    "UV_PYTHON_PREFERENCE": "lookup-disabled",
    "UV_PYTHON_ARCH": "",
    "UV_PYTHON_INSTALL_DIR": "${{ runner.temp }}/uv-python",
}
UV_PATH = "${{ steps.setup-uv.outputs.uv-path }}"
PYTHON_PATH = "${{ steps.python.outputs.path }}"
INSTALL_PYTHON = "Install Python"
# The uv subcommands that pick an interpreter, each of which must name
# the trusted one by absolute path.
UV_GUARDED = frozenset({"run", "venv", "sync", "export", "pip", "tool"})
UV_CALL = re.compile(r'"\$UV" (\S+)')
UV_BARE = re.compile(r'(?<![\w$"/.-])uv (?:run|venv|sync|export|pip|tool|python)\b')
UV_TRUSTED_PYTHON = re.compile(r'--python "\$(PYTHON|venv/bin/python)"')
# The select job's uv steps, which testing.yaml runs as exact copies
# against interpreters planted in the workspace and the environment.
SELECT_UV_STEPS = (
    "Set up uv",
    INSTALL_PYTHON,
    "Install zizmor",
    "Pre-flight: workflow contracts and audit",
)
ISOLATION_JOB = "uv-isolation"
ISOLATION_CONTROL = "Control: unguarded uv starts the bait"
PLANTED_MARK = '"$RUNNER_TEMP/planted-interpreter-ran"'
# Each isolation leg plants the variables named here through GITHUB_ENV.
ISOLATION_ROUTES = {
    "uv-python": ("UV_PYTHON=", "UV_PYTHON_SEARCH_PATH="),
    "virtual-env": (
        "VIRTUAL_ENV=",
        "CONDA_PREFIX=",
        "UV_INTERNAL__PARENT_INTERPRETER=",
    ),
}

COMMIT_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
SECRET_REFERENCE = re.compile(r"secrets\.[A-Za-z0-9_]+")
ALLOW_CONFIG = re.compile(r"^@[0-9a-f]{40}$")
# The review job's own allow-list: the bot list in the organisation
# .github repository, pinned to a full commit SHA.
REVIEW_ALLOW_CONFIG_SHAPE = re.compile(
    r"^lfreleng-actions//\.github/harden-runner/bots/code_review\.txt@[0-9a-f]{40}$"
)


def squash(text: str) -> str:
    """Collapse runs of whitespace so block scalars compare line-wrap free."""
    return re.sub(r"\s+", " ", text).strip()


def flatten(script: str) -> str:
    """Join backslash continuations, then squash, for shell substring checks."""
    return squash(re.sub(r"\\\n\s*", " ", script))


def script_lines(script: str) -> list[str]:
    """Join backslash continuations and split a script into its lines."""
    return re.sub(r"\\\n\s*", " ", script).splitlines()


def uses_of(step: dict[str, Any]) -> str:
    """Return the action coordinate of a step, or an empty string."""
    return str(step.get("uses", ""))


def is_action(step: dict[str, Any], action: str) -> bool:
    """Match an action invocation independently of its commit pin."""
    return uses_of(step).startswith(action + "@")


def dumped(node: object) -> str:
    """Serialise a YAML subtree so a regex can scan every value in it."""
    return json.dumps(node, sort_keys=True)


def load_jobs(path: Path) -> dict[str, dict[str, Any]]:
    """Parse one workflow file and return its jobs."""
    loaded = cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")))
    return cast(dict[str, dict[str, Any]], loaded["jobs"])


def module_tree(name: str) -> ast.Module:
    """Parse one script module from the assets checkout."""
    return ast.parse((SCRIPTS / f"{name}.py").read_text(encoding="utf-8"))


def string_constants(tree: ast.Module) -> set[str]:
    """Every string literal a module holds, docstrings included."""
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def imported_modules(tree: ast.Module) -> set[str]:
    """The top-level names of every module a module imports."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


class WorkflowCase(unittest.TestCase):
    """Read workflow structure, never comments."""

    WORKFLOW: ClassVar[Path]

    def setUp(self) -> None:
        """Load a fresh document for each contract."""
        loaded = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        self.workflow: dict[str | bool, Any] = cast(dict[str | bool, Any], loaded)
        self.jobs: dict[str, dict[str, Any]] = cast(
            dict[str, dict[str, Any]], self.workflow["jobs"]
        )
        self.triggers: dict[str, Any] = cast(dict[str, Any], self.workflow[TRIGGERS])

    def steps(self, job: str) -> list[dict[str, Any]]:
        """Return the step list of a job that runs on a runner."""
        return cast(list[dict[str, Any]], self.jobs[job]["steps"])

    def step(self, job: str, identity: str) -> dict[str, Any]:
        """Find exactly one step by id or name."""
        matches = [
            s for s in self.steps(job) if identity in (s.get("id"), s.get("name"))
        ]
        self.assertEqual(len(matches), 1, f"{job}: expected one {identity!r} step")
        return matches[0]

    def position(self, job: str, identity: str) -> int:
        """Return the index of a step so ordering contracts can compare."""
        return self.steps(job).index(self.step(job, identity))

    def actions(self, job: str, action: str) -> list[dict[str, Any]]:
        """Select action invocations independently of their commit pin."""
        return [s for s in self.steps(job) if is_action(s, action)]

    def action(self, job: str, action: str) -> dict[str, Any]:
        """Return the single invocation of an action within a job."""
        matches = self.actions(job, action)
        self.assertEqual(len(matches), 1, f"{job}: expected one {action} step")
        return matches[0]

    def assert_pinned_steps(self) -> None:
        """Every step-level `uses:` names a 40-hex commit, never a tag or branch."""
        for job in self.jobs:
            if "steps" not in self.jobs[job]:
                continue
            for step in self.steps(job):
                if "uses" not in step:
                    continue
                with self.subTest(job=job, uses=step["uses"]):
                    self.assertRegex(uses_of(step), COMMIT_PIN)


class ReusableWorkflowCase(WorkflowCase):
    """Shared fixture for the reusable workflow contracts."""

    WORKFLOW = REUSABLE


class TopLevelContracts(ReusableWorkflowCase):
    """Permissions, concurrency, pins and runner hardening across all jobs."""

    def test_default_permissions_are_empty(self) -> None:
        """Every job opts into its own grants; the workflow default is none."""
        self.assertEqual(self.workflow["permissions"], {})

    def test_concurrency_separates_dry_runs_from_live_runs(self) -> None:
        """Live approve runs lock per caller and owner; dry and antagonistic per run."""
        group = squash(str(self.workflow["concurrency"]["group"]))
        self.assertIn("inputs.dry_run", group)
        self.assertIn("code-review-dry-run-{0}-{1}', github.run_id", group)
        self.assertIn("inputs.mode == 'antagonistic'", group)
        self.assertIn("code-review-antagonistic-{0}-{1}', github.run_id", group)
        self.assertIn("code-review-{0}-{1}', github.repository", group)
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])

    def test_every_action_is_pinned_to_a_commit(self) -> None:
        """No step uses a floating tag or branch."""
        self.assert_pinned_steps()

    def test_every_checkout_drops_credentials(self) -> None:
        """No checkout persists a token into its working tree."""
        for job in self.jobs:
            for step in self.actions(job, CHECKOUT):
                with self.subTest(job=job, path=step["with"].get("path")):
                    self.assertIs(step["with"]["persist-credentials"], False)

    def test_harden_runner_leads_every_job(self) -> None:
        """Egress hardening is the first action in each job; trusted jobs honour the input."""
        for job in self.jobs:
            steps = self.steps(job)
            first_action = next(s for s in steps if "uses" in s)
            with self.subTest(job=job):
                self.assertTrue(is_action(first_action, BLOCK_ACTION))
                harden = self.action(job, HARDEN_RUNNER)
                self.assertLess(steps.index(first_action), steps.index(harden))
                if job in TRUSTED_JOBS:
                    self.assertEqual(
                        harden["with"]["egress-policy"],
                        "${{ inputs.harden_runner_egress }}",
                    )

    def test_review_job_blocks_egress_to_the_bot_list(self) -> None:
        """The review job always blocks, with a literal, pinned bot list.

        No input, variable or merged list reaches the loader, so no
        caller can widen what the agent can reach, and the loader
        keeps failing closed when the egress agent is not ready.
        """
        steps = self.steps("review")
        loader = self.action("review", BLOCK_ACTION)
        harden = self.action("review", HARDEN_RUNNER)
        self.assertLess(steps.index(loader), steps.index(harden))
        self.assertNotIn("if", loader)
        self.assertRegex(loader["with"]["config"], REVIEW_ALLOW_CONFIG_SHAPE)
        for key in ("supplemental_config", "extra_endpoints"):
            with self.subTest(key=key):
                self.assertNotIn(key, loader["with"])
        self.assertEqual(loader["with"].get("agent_not_ready", "error"), "error")
        self.assertEqual(harden["with"]["egress-policy"], "block")
        self.assertEqual(
            harden["with"]["allowed-endpoints"], "${{ env.CONNECTION_ALLOW_LIST }}"
        )

    def test_review_job_requires_a_ready_egress_agent(self) -> None:
        """The session waits on an agent that reports ready, never skipped.

        The loader passes with ``agent_status`` ``skipped`` when
        harden-runner installed no agent, whatever ``agent_not_ready``
        says, so a gate after harden-runner and before the session
        accepts ``ready`` alone.
        """
        loader = self.action("review", BLOCK_ACTION)
        harden = self.action("review", HARDEN_RUNNER)
        gate = self.step("review", "Require enforced egress")
        steps = self.steps("review")
        self.assertLess(steps.index(harden), steps.index(gate))
        self.assertLess(steps.index(gate), self.position("review", "agent"))
        self.assertEqual(
            gate["env"]["AGENT_STATUS"],
            f"${{{{ steps.{loader['id']}.outputs.agent_status }}}}",
        )
        for key in ("if", "continue-on-error"):
            with self.subTest(key=key):
                self.assertNotIn(key, gate)
        script = flatten(gate["run"])
        self.assertIn("if [ \"$AGENT_STATUS\" != 'ready' ]; then", script)
        self.assertIn("exit 1", script)

    def test_review_job_disables_sudo_and_containers(self) -> None:
        """harden-runner's agent revokes both at setup, as a literal.

        The value is the YAML boolean, never an expression, so no
        input, variable or dispatch field can opt the job out.
        """
        harden = self.action("review", HARDEN_RUNNER)
        self.assertIs(harden["with"].get("disable-sudo-and-containers"), True)

    def test_other_jobs_leave_sudo_and_containers_alone(self) -> None:
        """Only the review job sets the input; the trusted jobs are apart."""
        for job in self.jobs:
            if job == "review":
                continue
            with self.subTest(job=job):
                harden = self.action(job, HARDEN_RUNNER)
                self.assertNotIn("disable-sudo-and-containers", harden["with"])

    def test_review_job_requires_sudo_and_containers_off(self) -> None:
        """A gate proves both are gone before any checkout or the session.

        harden-runner can skip its setup and still succeed, and its
        agent carries on past a failed revocation, so the input alone
        is no proof. No other step of the job calls sudo or docker.
        """
        steps = self.steps("review")
        gate = self.step("review", SUDO_GATE)
        index = steps.index(gate)
        self.assertLess(self.position("review", "Require enforced egress"), index)
        self.assertLess(index, self.position("review", "agent"))
        self.assertLess(index, steps.index(self.actions("review", CHECKOUT)[0]))
        for key in ("if", "continue-on-error"):
            with self.subTest(key=key):
                self.assertNotIn(key, gate)
        script = flatten(gate["run"])
        self.assertIn("if sudo -n true", script)
        self.assertIn("timeout 30 docker info", script)
        for other in steps:
            if other is gate:
                continue
            with self.subTest(step=other.get("name")):
                self.assertNotRegex(str(other.get("run", "")), r"\b(sudo|docker)\b")

    def test_every_allow_list_loader_passes_every_input(self) -> None:
        """Each loader passes the baseline, supplemental and extra endpoints.

        Every key is passed even when empty, so no call site silently
        drops one; ``supplemental_required`` is derived, never an input.
        """
        expected = {
            "config": "${{ inputs.harden_runner_allowlist }}",
            "supplemental_config": (
                "${{ inputs.harden_runner_supplemental_allowlist }}"
            ),
            "supplemental_required": (
                "${{ inputs.harden_runner_supplemental_allowlist != ''"
                " && 'true' || 'false' }}"
            ),
            "supplemental_unpinned": (
                "${{ inputs.harden_runner_supplemental_unpinned && 'true' || 'false' }}"
            ),
            "extra_endpoints": "${{ inputs.harden_runner_extra_endpoints }}",
        }
        loaders = 0
        for job in TRUSTED_JOBS:
            for step in self.actions(job, BLOCK_ACTION):
                loaders += 1
                with self.subTest(job=job):
                    self.assertEqual(
                        step["if"], "inputs.harden_runner_egress == 'block'"
                    )
                    passed = dict(step["with"])
                    passed.pop("allow_list_summary")
                    self.assertEqual(passed, expected)
        self.assertEqual(loaders, len(TRUSTED_JOBS))


class SelectContracts(ReusableWorkflowCase):
    """The trusted select job: scoped reads, ledger, evidence and matrix."""

    def test_read_token_is_read_only(self) -> None:
        """The scan token reads alone; ListInputContracts pins its scope."""
        mint = self.action("select", APP_TOKEN)
        grants = {k: v for k, v in mint["with"].items() if k.startswith("permission-")}
        self.assertEqual(set(grants.values()), {"read"})

    def test_live_runs_require_the_app(self) -> None:
        """Without a client id the workflow refuses to leave dry-run."""
        guard = self.step("select", "Require App for live runs")
        self.assertIn("!inputs.dry_run", guard["if"])
        self.assertIn("inputs.github_app_client_id == ''", guard["if"])

    def test_ledger_comes_from_the_native_token_before_selection(self) -> None:
        """The prior ledger is this repository's artifact, read with GITHUB_TOKEN."""
        ledger = self.step("select", "Fetch prior ledger")
        self.assertEqual(ledger["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn("ledger.py fetch", flatten(ledger["run"]))
        self.assertIn('--artifact-name "$LEDGER_NAME"', flatten(ledger["run"]))
        self.assertEqual(
            ledger["env"]["LEDGER_NAME"], "${{ steps.budget.outputs.ledger_name }}"
        )
        self.assertLess(
            self.position("select", "Fetch prior ledger"),
            self.position("select", "Select pull requests"),
        )
        select = self.step("select", "Select pull requests")
        self.assertIn("--ledger artefacts/ledger.json", flatten(select["run"]))
        self.assertEqual(
            select["env"]["GH_TOKEN"],
            "${{ steps.app-token.outputs.token || github.token }}",
        )
        self.assertEqual(self.jobs["select"]["permissions"]["actions"], "read")

    def test_each_mode_names_its_app_and_its_ledger(self) -> None:
        """The mode, checked before any token, picks the App config and ledger.

        An unknown mode fails, and the antagonistic mode refuses any
        approve tier, so no caller can configure it to approve.
        """
        step = self.step("select", "Check inputs")
        self.assertEqual(step["env"]["MODE"], "${{ inputs.mode }}")
        run = flatten(step["run"])
        self.assertIn(
            "approve) bot_config='config/bot.json' ledger_name='code-review-ledger' ;;",
            run,
        )
        self.assertIn(
            "bot_config='config/antagonistic-bot.json'"
            " ledger_name='code-review-antagonistic-ledger' ;;",
            run,
        )
        self.assertIn("echo '::error::the antagonistic mode approves nothing'", run)
        self.assertIn("*) echo '::error::mode must be approve or antagonistic'", run)
        self.assertLess(
            self.position("select", "Check inputs"),
            self.position("select", "Mint read-only App token"),
        )
        outputs = self.jobs["select"]["outputs"]
        self.assertEqual(
            outputs["bot_config"], "${{ steps.budget.outputs.bot_config }}"
        )
        self.assertEqual(
            outputs["ledger_name"], "${{ steps.budget.outputs.ledger_name }}"
        )

    def test_selection_forwards_every_scoping_input(self) -> None:
        """Mode, named pull requests, repositories, tiers and the cap reach the script."""
        run = flatten(self.step("select", "Select pull requests")["run"])
        for flag in (
            '--mode "$MODE"',
            "--bot-authors-file review-assets/config/antagonistic-authors.txt",
            '--pull-requests "$PULL_REQUESTS"',
            '--repositories "$REPOSITORIES"',
            '--approve-tiers "$APPROVE_TIERS"',
            '--max-pull-requests "$MAX_PRS"',
            "--exclude-file review-assets/config/excluded-repos.txt",
            "--stale-statuses-file review-assets/config/stale-statuses.txt",
            '--stale-status-minutes "$STALE_MINUTES"',
            '--bot-slug "$BOT_SLUG"',
        ):
            self.assertIn(flag, run)

    def test_the_stale_status_bound_is_checked_and_forwarded(self) -> None:
        """The bound is validated before any mint and reaches the selection."""
        expected = "${{ inputs.stale_status_minutes }}"
        budget = self.step("select", "Check inputs")
        self.assertEqual(budget["env"]["STALE_MINUTES"], expected)
        self.assertIn('[[ "$STALE_MINUTES" =~ ^[0-9]+$ ]]', budget["run"])
        select = self.step("select", "Select pull requests")
        self.assertEqual(select["env"]["STALE_MINUTES"], expected)

    def test_skip_agent_and_empty_selection_stop_the_sessions(self) -> None:
        """run_agent is false for plumbing runs and for runs that select nothing."""
        run = flatten(self.step("select", "Publish selection outputs")["run"])
        self.assertIn('[ "$SKIP_AGENT" != true ] && [ "$count" != 0 ]', run)
        self.assertIn(
            "needs.select.outputs.run_agent == 'true'",
            squash(str(self.jobs["review"]["if"])),
        )

    def test_select_publishes_the_full_provenance_set(self) -> None:
        """Downstream jobs receive the asset SHA, evidence ID and both digests."""
        outputs = self.jobs["select"]["outputs"]
        self.assertEqual(outputs["assets_sha"], "${{ steps.pinned.outputs.sha }}")
        self.assertEqual(
            outputs["evidence_id"], "${{ steps.evidence.outputs.artifact-id }}"
        )
        self.assertEqual(
            outputs["selection_sha256"], "${{ steps.digests.outputs.selection }}"
        )
        self.assertEqual(
            outputs["ledger_sha256"], "${{ steps.digests.outputs.ledger }}"
        )
        evidence = self.action("select", UPLOAD)
        self.assertEqual(evidence["with"]["retention-days"], 7)
        self.assertEqual(evidence["with"]["if-no-files-found"], "error")


class PreflightContracts(ReusableWorkflowCase):
    """The run-time gate runs from pinned assets before any token exists."""

    def test_gate_runs_after_pinning_and_before_the_read_mint(self) -> None:
        """Contract tests, zizmor and the config check precede the mint."""
        pinned = self.position("select", "Pin assets commit")
        workflow = self.position("select", "Pre-flight: workflow contracts and audit")
        config = self.position("select", "Pre-flight: configuration and credentials")
        mint = self.position("select", "Mint read-only App token")
        self.assertLess(pinned, workflow)
        self.assertLess(workflow, config)
        self.assertLess(config, mint)
        run = flatten(
            self.step("select", "Pre-flight: workflow contracts and audit")["run"]
        )
        self.assertIn("scripts/preflight.py workflow --root .", run)
        self.assertIn("cd review-assets", run)

    def test_config_gate_sees_the_credentials_under_template_names(self) -> None:
        """Shape checks read the inputs the workflow was handed, nothing else."""
        step = self.step("select", "Pre-flight: configuration and credentials")
        self.assertEqual(
            step["env"]["BOT_APP_CLIENT_ID"], "${{ inputs.github_app_client_id }}"
        )
        self.assertEqual(
            step["env"]["BOT_APP_PRIVATE_KEY"], "${{ secrets.github_app_private_key }}"
        )
        self.assertEqual(
            step["env"]["COPILOT_GITHUB_TOKEN"], "${{ secrets.copilot_token }}"
        )
        run = flatten(step["run"])
        self.assertIn('--config "review-assets/$BOT_CONFIG"', run)
        self.assertEqual(
            step["env"]["BOT_CONFIG"], "${{ steps.budget.outputs.bot_config }}"
        )
        self.assertIn(
            '--workflow-sha "$JOB_WORKFLOW_SHA" --assets-sha "$ASSETS_SHA"', run
        )

    def test_minted_tokens_are_checked_for_identity(self) -> None:
        """Both mints hand their app-slug to the mode's identity check before use."""
        read = self.step("select", "Pre-flight: App identity and token grants")
        self.assertEqual(
            read["env"]["MINTED_SLUG"], "${{ steps.app-token.outputs.app-slug }}"
        )
        self.assertEqual(
            read["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token }}"
        )
        self.assertIn("preflight.py token", flatten(read["run"]))
        self.assertEqual(
            read["env"]["BOT_CONFIG"], "${{ steps.budget.outputs.bot_config }}"
        )
        self.assertIn('--config "review-assets/$BOT_CONFIG"', flatten(read["run"]))
        self.assertLess(
            self.position("select", "Pre-flight: App identity and token grants"),
            self.position("select", "Fetch prior ledger"),
        )
        write = self.step("apply", "Pre-flight: write token identity")
        self.assertEqual(
            write["env"]["MINTED_SLUG"], "${{ steps.write-token.outputs.app-slug }}"
        )
        self.assertEqual(
            write["env"]["BOT_CONFIG"], "${{ needs.select.outputs.bot_config }}"
        )
        self.assertIn('--config "review-assets/$BOT_CONFIG"', flatten(write["run"]))
        self.assertLess(
            self.position("apply", "Pre-flight: write token identity"),
            self.position("apply", "Apply verdict"),
        )

    def test_preflight_python_is_installed_from_an_empty_environment(self) -> None:
        """No variable of the job steers the install or lookup of the gate's Python."""
        step = self.step("select", INSTALL_PYTHON)
        self.assertEqual(step["id"], "python")
        self.assertEqual(
            step["env"],
            {"UV": UV_PATH, "INSTALL_DIR": SETUP_UV_ENV["UV_PYTHON_INSTALL_DIR"]},
        )
        # uv python find starts a .venv/bin/python in its working
        # directory to query it, even under env -i, before rejecting it.
        self.assertEqual(step["working-directory"], "${{ runner.temp }}")
        run = flatten(step["run"])
        for needle in (
            'env -i "${clean[@]}" "$UV" python install --quiet --no-bin 3.13',
            'env -i "${clean[@]}" "$UV" python find --managed-python 3.13',
            '"$INSTALL_DIR"/*) ;;',
            "exit 1",
            'echo "path=$py" >> "$GITHUB_OUTPUT"',
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, run)
        self.assertLess(
            self.position("select", SETUP_UV_ID), self.position("select", "python")
        )

    def test_preflight_python_comes_from_outside_the_workspace(self) -> None:
        """The gate's interpreter and environment are chosen outside the checkout."""
        step = self.step("select", "Pre-flight: workflow contracts and audit")
        self.assertEqual(
            step["env"],
            {
                "UV": UV_PATH,
                "PYTHON": PYTHON_PATH,
                "UV_PROJECT_ENVIRONMENT": "${{ runner.temp }}/preflight-venv",
            },
        )
        run = flatten(step["run"])
        self.assertNotIn("python find", run)
        self.assertIn(
            '"$UV" run --locked --python "$PYTHON" python -B scripts/preflight.py', run
        )
        self.assertLess(
            self.position("select", "python"),
            self.position("select", "Pre-flight: workflow contracts and audit"),
        )

    def test_zizmor_is_pinned(self) -> None:
        """The auditor the gate runs is an exact version."""
        run = flatten(self.step("select", "Install zizmor")["run"])
        self.assertRegex(
            run,
            r"\"\$UV\" tool install --python \"\$PYTHON\" 'zizmor==\d+\.\d+\.\d+'",
        )


class MintProvenanceContracts(ReusableWorkflowCase):
    """No token is ever minted for an owner or scope from untrusted input."""

    def test_every_mint_owner_is_the_trusted_org_input(self) -> None:
        """owner is literally inputs.org on every create-github-app-token step."""
        mints = [
            (job, step)
            for job in self.jobs
            if "steps" in self.jobs[job]
            for step in self.actions(job, APP_TOKEN)
        ]
        self.assertEqual(
            {job for job, _ in mints}, {"select", "apply", "notify", "acknowledge"}
        )
        for job, step in mints:
            with self.subTest(job=job):
                self.assertEqual(step["with"]["owner"], "${{ inputs.org }}")
                self.assertEqual(
                    step["with"]["client-id"], "${{ inputs.github_app_client_id }}"
                )
                self.assertEqual(
                    step["with"]["private-key"], "${{ secrets.github_app_private_key }}"
                )

    def test_write_mint_scope_is_one_recorded_repository(self) -> None:
        """The only write token names a single matrix repository, never a list."""
        mint = self.action("apply", APP_TOKEN)
        self.assertEqual(mint["with"]["repositories"], "${{ matrix.repo_name }}")

    def test_notice_mint_is_the_apply_write_mint_and_no_more(self) -> None:
        """The notify and acknowledge jobs each mint once, for one matrix
        repository, with the apply job's write grants exactly.
        """
        apply = self.action("apply", APP_TOKEN)
        for job in ("notify", "acknowledge"):
            with self.subTest(job=job):
                mint = self.action(job, APP_TOKEN)
                grants = {
                    k: v for k, v in mint["with"].items() if k.startswith("permission-")
                }
                self.assertEqual(
                    grants,
                    {
                        k: v
                        for k, v in apply["with"].items()
                        if k.startswith("permission-")
                    },
                )
                self.assertEqual(
                    grants,
                    {
                        "permission-pull-requests": "write",
                        "permission-checks": "read",
                        "permission-statuses": "read",
                        "permission-metadata": "read",
                    },
                )
                self.assertEqual(mint["with"]["owner"], "${{ inputs.org }}")
                self.assertEqual(
                    mint["with"]["repositories"], "${{ matrix.repo_name }}"
                )


class ReviewContracts(ReusableWorkflowCase):
    """The untrusted review job: no App key, bounded tools, typed outputs."""

    def test_review_holds_no_app_key(self) -> None:
        """No action in the review job receives the private key, and no mint runs."""
        self.assertEqual(self.actions("review", APP_TOKEN), [])
        self.assertNotIn("github_app_private_key", dumped(self.jobs["review"]))
        self.assertEqual(self.jobs["review"]["permissions"], {"contents": "read"})
        secrets = set(SECRET_REFERENCE.findall(dumped(self.jobs["review"])))
        self.assertEqual(secrets, {"secrets.copilot_token"})

    def test_budget_and_fan_out_come_from_select(self) -> None:
        """Timeouts and parallelism are computed once in the trusted job."""
        job = self.jobs["review"]
        self.assertEqual(
            job["timeout-minutes"],
            "${{ fromJSON(needs.select.outputs.review_timeout) }}",
        )
        self.assertEqual(
            job["strategy"]["max-parallel"],
            "${{ fromJSON(needs.select.outputs.max_parallel) }}",
        )
        self.assertEqual(
            job["strategy"]["matrix"], "${{ fromJSON(needs.select.outputs.matrix) }}"
        )
        self.assertFalse(job["strategy"]["fail-fast"])

    def test_evidence_arrives_by_id_and_is_verified_before_use(self) -> None:
        """The packet is fetched by producer ID and checked against trusted digests."""
        download = self.action("review", DOWNLOAD)
        self.assertEqual(
            download["with"]["artifact-ids"], "${{ needs.select.outputs.evidence_id }}"
        )
        for job in ("review", "apply", "report"):
            run = flatten(self.step(job, "Verify evidence bytes")["run"])
            self.assertIn("bot_evidence.py verify", run)
            self.assertIn('--expect "selection.json=$SELECTION_SHA"', run)
            self.assertIn('--expect "ledger.json=$LEDGER_SHA"', run)
        self.assertLess(
            self.position("review", "Verify evidence bytes"),
            self.position("review", "Prepare packet and prompt"),
        )

    def test_head_checkout_is_the_recorded_commit(self) -> None:
        """The context checkout is the head SHA the selection recorded, no credential."""
        checkouts = self.actions("review", CHECKOUT)
        head = next(s for s in checkouts if s["with"].get("path") == "workspace")
        self.assertEqual(head["with"]["repository"], "${{ matrix.head_repository }}")
        self.assertEqual(head["with"]["ref"], "${{ matrix.head_sha }}")
        packet = flatten(self.step("review", "Prepare packet and prompt")["run"])
        self.assertIn('[ "$(git -C workspace rev-parse HEAD)" = "$HEAD_SHA" ]', packet)

    def test_each_mode_reads_its_own_task(self) -> None:
        """The prompt comes from the trusted assets, chosen by the trusted mode."""
        step = self.step("review", "Prepare packet and prompt")
        self.assertEqual(step["env"]["MODE"], "${{ inputs.mode }}")
        packet = flatten(step["run"])
        self.assertIn("approve) task='review-assets/prompt/review.md'", packet)
        self.assertIn(
            "antagonistic) task='review-assets/prompt/antagonistic.md'", packet
        )
        self.assertIn("*) echo '::error::unknown mode'; exit 1 ;;", packet)
        self.assertIn('cat "$task"', packet)

    def test_agent_invocation_is_confined(self) -> None:
        """Read-only tools, denied gh/git/write, redacted PAT, typed outputs."""
        run = flatten(self.step("review", "Run review agent (Copilot)")["run"])
        self.assertIn("github_pat_*) ;;", run)
        self.assertIn("for cmd in cat jq grep head tail wc ls; do", run)
        self.assertIn(
            "--deny-tool='write,shell(gh),shell(gh:*),shell(git),shell(git:*)'", run
        )
        self.assertIn("--secret-env-vars=COPILOT_GITHUB_TOKEN", run)
        self.assertIn(
            "--no-ask-user --no-custom-instructions --disable-builtin-mcps", run
        )
        self.assertIn("--usage-output-file artefacts/usage.json", run)
        self.assertIn("--share=artefacts/session-summary.md", run)
        self.assertNotIn("--allow-all-tools", run)

    def test_cli_installs_from_the_committed_lockfile(self) -> None:
        """The Copilot CLI comes from npm ci against the verified assets checkout."""
        run = flatten(self.step("review", "Install Copilot CLI")["run"])
        self.assertIn("npm ci --ignore-scripts --no-audit --no-fund", run)
        self.assertNotIn("npm install -g", run)

    def test_session_artifact_is_stable_per_key(self) -> None:
        """One session name per pull request so the apply job always finds it."""
        upload = self.action("review", UPLOAD)
        self.assertEqual(
            upload["with"]["name"],
            "code-review-session-${{ needs.select.outputs.namespace }}-${{ matrix.key }}",
        )
        self.assertTrue(upload["with"]["overwrite"])
        self.assertEqual(upload["with"]["retention-days"], 7)

    def test_cleanup_never_gates_apply(self) -> None:
        """Scratch cleanup always runs and cannot fail the job."""
        cleanup = self.step("review", "Clear session scratch files")
        self.assertEqual(cleanup["if"], "always()")
        self.assertTrue(cleanup["continue-on-error"])


# Stands for sudo or docker: succeeds when its name is in FAKE_WORKING.
# Otherwise docker exits FAKE_DOCKER_STATUS, as timeout passes it on.
FAKE_PRIVILEGE = """#!/bin/bash
case " $FAKE_WORKING " in *" ${0##*/} "*) exit 0 ;; esac
[ "${0##*/}" = docker ] && exit "${FAKE_DOCKER_STATUS:-1}"
exit 1
"""


class SudoGateRuns(ReusableWorkflowCase):
    """Run the review job's sudo and containers gate against stand-ins."""

    def setUp(self) -> None:
        """Put a fake ``sudo`` and ``docker`` ahead of the real ones."""
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name in ("sudo", "docker"):
            fake = bin_dir / name
            fake.write_text(FAKE_PRIVILEGE, encoding="utf-8")
            fake.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

    def run_gate(self, working: str, docker_status: int = 1) -> int:
        """Run the gate with the named commands working; its exit code."""
        script = self.tmp / "step.sh"
        script.write_text(self.step("review", SUDO_GATE)["run"], encoding="utf-8")
        done = subprocess.run(
            ["bash", "-eo", "pipefail", str(script)],
            cwd=self.tmp,
            env={
                "PATH": self.path,
                "FAKE_WORKING": working,
                "FAKE_DOCKER_STATUS": str(docker_status),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode

    def test_gate_fails_while_either_still_works(self) -> None:
        """Working sudo or a reachable daemon fails the job; neither passes."""
        for working, failed in (
            ("", False),
            ("sudo", True),
            ("docker", True),
            ("sudo docker", True),
        ):
            with self.subTest(working=working):
                self.assertEqual(self.run_gate(working) != 0, failed)

    def test_gate_fails_on_a_docker_probe_without_a_verdict(self) -> None:
        """Only an unreachable daemon or a missing docker passes.

        timeout exits 124 when docker info hangs past 30 seconds, and
        125 or 126 when the probe cannot run; none proves the daemon
        gone, so each fails the job.
        """
        for status, failed in (
            (1, False),
            (127, False),
            (124, True),
            (125, True),
            (126, True),
        ):
            with self.subTest(status=status):
                self.assertEqual(self.run_gate("", status) != 0, failed)


FAKE_COPILOT = """#!/bin/bash
printf '%s\\n' "$@" > "$COPILOT_ARGS"
"""
# Every level the Copilot CLI lists for --reasoning-effort.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
TUNING_INPUTS = ("reasoning_effort", "max_ai_credits")


class SessionTuningContracts(ReusableWorkflowCase):
    """The reasoning effort and credit cap: checked, recorded, then passed."""

    def test_both_are_checked_before_any_mint(self) -> None:
        """The select job reads each from an env entry before a token mints."""
        step = self.step("select", "Check inputs")
        self.assertEqual(
            step["env"]["REASONING_EFFORT"], "${{ inputs.reasoning_effort }}"
        )
        self.assertEqual(step["env"]["MAX_AI_CREDITS"], "${{ inputs.max_ai_credits }}")
        self.assertLess(
            self.position("select", "Check inputs"),
            self.position("select", "Mint read-only App token"),
        )

    def test_the_selection_records_both(self) -> None:
        """The selection script receives both from env entries."""
        step = self.step("select", "Select pull requests")
        self.assertEqual(
            step["env"]["REASONING_EFFORT"], "${{ inputs.reasoning_effort }}"
        )
        self.assertEqual(step["env"]["MAX_AI_CREDITS"], "${{ inputs.max_ai_credits }}")
        run = flatten(step["run"])
        self.assertIn('--reasoning-effort "$REASONING_EFFORT"', run)
        self.assertIn('--max-ai-credits "$MAX_AI_CREDITS"', run)

    def test_the_agent_reads_both_from_env_alone(self) -> None:
        """No expression in the agent's script names either input."""
        step = self.step("review", "Run review agent (Copilot)")
        self.assertEqual(
            step["env"]["REASONING_EFFORT"], "${{ inputs.reasoning_effort }}"
        )
        self.assertEqual(step["env"]["MAX_AI_CREDITS"], "${{ inputs.max_ai_credits }}")
        self.assertNotIn("${{", step["run"])


class SessionTuningRuns(ReusableWorkflowCase):
    """Run the input check and the agent step's scripts."""

    def setUp(self) -> None:
        """Lay out a workspace with a fake ``copilot`` on ``PATH``."""
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        copilot = bin_dir / "copilot"
        copilot.write_text(FAKE_COPILOT, encoding="utf-8")
        copilot.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

    def run_step(self, job: str, name: str, env: dict[str, str]) -> int:
        """Run one step's script under bash as Actions does; its exit code."""
        script = self.tmp / "step.sh"
        script.write_text(self.step(job, name)["run"], encoding="utf-8")
        output = self.tmp / "output"
        output.write_text("", encoding="utf-8")
        done = subprocess.run(
            ["bash", "-eo", "pipefail", str(script)],
            cwd=self.tmp,
            env={"PATH": self.path, "GITHUB_OUTPUT": str(output), **env},
            capture_output=True,
            text=True,
            check=False,
        )
        self.output = done.stdout + done.stderr
        return done.returncode

    def check(self, effort: str, credits: str) -> int:
        """Run the select job's input check with every other input valid."""
        return self.run_step(
            "select",
            "Check inputs",
            {
                "MAX_PRS": "20",
                "STALE_MINUTES": "8",
                "MAX_RUNTIME": "20",
                "MAX_AGENTS": "5",
                "MODEL": "claude-opus-5.5",
                "REASONING_EFFORT": effort,
                "MAX_AI_CREDITS": credits,
                "MODE": "approve",
                "APPROVE_TIERS": "trivial,low-risk",
            },
        )

    def agent_arguments(self, effort: str, credits: str) -> list[str]:
        """Run the agent step; the arguments the CLI received."""
        artefacts = self.tmp / "artefacts"
        artefacts.mkdir(exist_ok=True)
        (artefacts / "prompt.md").write_text("Review.", encoding="utf-8")
        arguments = self.tmp / "arguments"
        code = self.run_step(
            "review",
            "Run review agent (Copilot)",
            {
                "COPILOT_GITHUB_TOKEN": "github_pat_x",
                "COPILOT_ARGS": str(arguments),
                "MODEL": "claude-opus-5.5",
                "REASONING_EFFORT": effort,
                "MAX_AI_CREDITS": credits,
            },
        )
        self.assertEqual(code, 0, self.output)
        return arguments.read_text(encoding="utf-8").splitlines()

    def test_the_check_accepts_empty_and_every_level(self) -> None:
        """Empty passes, as does each level and any positive integer."""
        self.assertEqual(self.check("", ""), 0, self.output)
        for level in REASONING_EFFORTS:
            with self.subTest(level=level):
                self.assertEqual(self.check(level, "1"), 0, self.output)
        self.assertEqual(self.check("", "250"), 0, self.output)

    def test_the_check_refuses_anything_else(self) -> None:
        """An unknown level or a cap that is not a positive integer fails."""
        for effort in ("High", "extreme", "default", "high low"):
            with self.subTest(effort=effort):
                self.assertNotEqual(self.check(effort, ""), 0)
                self.assertIn("reasoning_effort must be", self.output)
        for credits in ("0", "-1", "07", "1.5", "ten", " 5", "5 "):
            with self.subTest(credits=credits):
                self.assertNotEqual(self.check("", credits), 0)
                self.assertIn("max_ai_credits must be", self.output)

    def test_empty_inputs_pass_neither_flag(self) -> None:
        """Empty leaves the CLI at its own defaults."""
        arguments = self.agent_arguments("", "")
        self.assertIn("--model=claude-opus-5.5", arguments)
        self.assertIn("--share=artefacts/session-summary.md", arguments)
        self.assertFalse(
            [a for a in arguments if a.startswith(("--reasoning", "--max-ai"))]
        )

    def test_each_set_input_passes_its_flag_alone(self) -> None:
        """Each flag appears when its input is set and not otherwise."""
        arguments = self.agent_arguments("xhigh", "")
        self.assertIn("--reasoning-effort=xhigh", arguments)
        self.assertFalse([a for a in arguments if a.startswith("--max-ai")])
        arguments = self.agent_arguments("", "40")
        self.assertIn("--max-ai-credits=40", arguments)
        self.assertFalse([a for a in arguments if a.startswith("--reasoning")])
        arguments = self.agent_arguments("low", "7")
        self.assertIn("--reasoning-effort=low", arguments)
        self.assertIn("--max-ai-credits=7", arguments)


class SessionTuningCallers(unittest.TestCase):
    """Each dispatch form offers both, empty by default, and forwards them."""

    def test_each_caller_offers_and_forwards_both(self) -> None:
        """A schedule has no inputs, so its forwarded values are empty."""
        for path, job in (
            (CRON, "code-review"),
            (ANTAGONISTIC, "code-review"),
            (TESTING, "dry-run"),
        ):
            loaded = cast(
                dict[str | bool, Any], yaml.safe_load(path.read_text(encoding="utf-8"))
            )
            form = loaded[TRIGGERS]["workflow_dispatch"]["inputs"]
            call = cast(dict[str, Any], loaded["jobs"][job])
            for name in TUNING_INPUTS:
                with self.subTest(caller=path.name, input=name):
                    self.assertEqual(form[name]["type"], "string")
                    self.assertEqual(form[name]["default"], "")
                    self.assertEqual(
                        call["with"][name], f"${{{{ inputs.{name} || '' }}}}"
                    )


class ApplyContracts(ReusableWorkflowCase):
    """The trusted apply job: verification, bounded fetch, the one write."""

    def test_apply_runs_for_every_entry_after_review(self) -> None:
        """Failed review entries still get a verdict; cancellation stops everything."""
        job = self.jobs["apply"]
        self.assertLessEqual({"select", "review"}, set(job["needs"]))
        condition = squash(str(job["if"]))
        self.assertIn("!cancelled()", condition)
        self.assertIn("needs.select.result == 'success'", condition)
        self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})

    def test_live_antagonistic_writes_serialise_per_pull_request(self) -> None:
        """Across runs, one live antagonistic applier per pull request at a
        time, whatever its head, so the round count and the post are one
        step; waiting jobs queue rather than evict each other, and every
        other leg locks on a group of its own and never waits.
        """
        concurrency = self.jobs["apply"]["concurrency"]
        self.assertEqual(
            squash(str(concurrency["group"])),
            "${{ inputs.mode == 'antagonistic' && !inputs.dry_run"
            " && format('code-review-antagonistic-apply-{0}-{1}',"
            " matrix.repository, matrix.number)"
            " || format('code-review-apply-{0}-{1}-{2}',"
            " github.run_id, github.run_attempt, matrix.key) }}",
        )
        self.assertIs(concurrency["cancel-in-progress"], False)
        self.assertEqual(concurrency["queue"], "max")

    def test_evidence_is_verified_before_the_session_is_fetched(self) -> None:
        """Trusted evidence first; the untrusted session arrives through the bounded fetch."""
        self.assertLess(
            self.position("apply", "Verify evidence bytes"),
            self.position("apply", "Fetch and accept bounded session"),
        )
        fetch = self.step("apply", "Fetch and accept bounded session")
        run = flatten(fetch["run"])
        self.assertIn("artifact_fetch.py", run)
        self.assertIn("--profile session", run)
        self.assertIn("3) failure=", run)
        self.assertIn("4) failure=", run)
        self.assertEqual(fetch["env"]["GH_TOKEN"], "${{ github.token }}")
        downloads = self.actions("apply", DOWNLOAD)
        self.assertEqual(len(downloads), 1)
        self.assertEqual(
            downloads[0]["with"]["artifact-ids"],
            "${{ needs.select.outputs.evidence_id }}",
        )

    def test_a_refusal_settles_only_after_the_agent_step_succeeded(self) -> None:
        """One trusted job reads every leg's agent and upload outcome from
        GitHub's record of the run, under the names the reader looks for,
        and each applier looks its own key up in that map: no leg lists
        the run's jobs itself.
        """
        self.assertEqual(self.jobs["review"]["name"], "Review (${{ matrix.key }})")
        self.assertEqual(
            self.step("review", "agent")["name"], "Run review agent (Copilot)"
        )
        self.step("review", "Preserve session output")
        constants = string_constants(module_tree("agent_outcome"))
        self.assertIn("Review ({})", constants)
        self.assertIn("Run review agent (Copilot)", constants)
        self.assertIn("Preserve session output", constants)

        job = self.jobs["outcomes"]
        self.assertEqual(job["needs"], ["select", "review"])
        condition = squash(str(job["if"]))
        self.assertIn("!cancelled()", condition)
        self.assertIn("needs.select.result == 'success'", condition)
        self.assertIn("needs.select.outputs.run_agent == 'true'", condition)
        self.assertIn("inputs.mode == 'antagonistic'", condition)
        self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})
        self.assertEqual(
            job["outputs"], {"outcomes": "${{ steps.agent-outcome.outputs.outcomes }}"}
        )
        outcome = self.step("outcomes", "agent-outcome")
        self.assertEqual(outcome["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(outcome["env"]["RUN_ID"], "${{ github.run_id }}")
        run = flatten(outcome["run"])
        self.assertIn("review-assets/scripts/agent_outcome.py", run)
        self.assertIn("--selection evidence/selection.json", run)
        self.assertLess(
            self.position("outcomes", "Verify evidence bytes"),
            self.position("outcomes", "agent-outcome"),
        )

        self.assertEqual(self.jobs["apply"]["needs"], ["select", "review", "outcomes"])
        for step in self.steps("apply"):
            with self.subTest(step=step.get("name")):
                self.assertNotIn("agent_outcome.py", flatten(str(step.get("run", ""))))
        check = self.step("apply", "Check verdict offline")
        self.assertEqual(
            check["env"]["AGENT_OUTCOMES"], "${{ needs.outcomes.outputs.outcomes }}"
        )
        run = flatten(check["run"])
        self.assertIn(
            'outcome="$(jq -rn --arg key "$KEY" --arg map "$AGENT_OUTCOMES"', run
        )
        self.assertLess(run.index('outcome="$(jq'), run.index('case "$MODE" in'))
        self.assertIn(
            "antagonistic) python3 review-assets/scripts/comment_review.py check"
            ' --agent-outcome "$outcome"',
            run,
        )

    def test_write_token_is_minted_for_one_repository_on_the_live_path(self) -> None:
        """pull-requests: write for matrix.repo_name, live, and accepted by
        the offline check of the run's own mode.
        """
        mint = self.action("apply", APP_TOKEN)
        self.assertEqual(
            squash(str(mint["if"])),
            "!inputs.dry_run && inputs.github_app_client_id != '' && ("
            " (inputs.mode == 'approve' && steps.check.outputs.approvable == 'true') ||"
            " (inputs.mode == 'antagonistic'"
            " && steps.check.outputs.commentable == 'true'))",
        )
        self.assertEqual(mint["with"]["repositories"], "${{ matrix.repo_name }}")
        self.assertEqual(mint["with"]["permission-pull-requests"], "write")
        for grant, level in mint["with"].items():
            if grant.startswith("permission-") and grant != "permission-pull-requests":
                self.assertEqual(level, "read", grant)
        self.assertLess(
            self.position("apply", "Check verdict offline"),
            self.position("apply", "Mint pull request write token"),
        )

    def test_apply_falls_back_to_the_native_token_which_cannot_approve(self) -> None:
        """Dry runs and refused verdicts re-read with GITHUB_TOKEN alone."""
        apply = self.step("apply", "Apply verdict")
        self.assertEqual(
            apply["env"]["GH_TOKEN"],
            "${{ steps.write-token.outputs.token || github.token }}",
        )
        run = flatten(apply["run"])
        self.assertIn('if [ "$DRY_RUN" = true ]; then extra+=(--dry-run); fi', run)
        self.assertIn('python3 "review-assets/scripts/${command[0]}"', run)

    def test_each_mode_checks_and_applies_with_its_own_script(self) -> None:
        """approve uses apply_review; antagonistic uses comment_review, which
        cannot approve. An unknown mode fails both steps.
        """
        check = self.step("apply", "Check verdict offline")
        self.assertEqual(check["env"]["MODE"], "${{ inputs.mode }}")
        run = flatten(check["run"])
        self.assertIn(
            "approve) python3 review-assets/scripts/apply_review.py check", run
        )
        self.assertIn(
            "antagonistic) python3 review-assets/scripts/comment_review.py check", run
        )
        self.assertIn("*) echo '::error::unknown mode'; exit 1 ;;", run)
        apply = self.step("apply", "Apply verdict")
        self.assertEqual(apply["env"]["MODE"], "${{ inputs.mode }}")
        run = flatten(apply["run"])
        self.assertIn("approve) command=(apply_review.py apply) ;;", run)
        self.assertIn(
            "antagonistic) command=(comment_review.py comment)"
            ' extra+=(--run-id "$RUN_ID")'
            ' if [ "$HANDBACK" = true ]; then extra+=(--handback); fi ;;',
            run,
        )
        self.assertEqual(
            apply["env"]["HANDBACK"], "${{ inputs.handback_repository != '' }}"
        )
        self.assertEqual(apply["env"]["RUN_ID"], "${{ github.run_id }}")
        self.assertIn("*) echo '::error::unknown mode'; exit 1 ;;", run)

    def test_every_entry_uploads_a_typed_result(self) -> None:
        """A missing result becomes a failed verdict so the report has a row."""
        fallback = self.step("apply", "Ensure a result exists")
        self.assertEqual(fallback["if"], "always()")
        run = flatten(fallback["run"])
        self.assertIn('verdict: "failed"', run)
        self.assertIn("session_failure: null", run)
        upload = self.action("apply", UPLOAD)
        self.assertEqual(upload["if"], "always()")
        self.assertEqual(upload["with"]["retention-days"], 90)
        self.assertEqual(
            upload["with"]["name"],
            "code-review-result-${{ needs.select.outputs.namespace }}"
            "-${{ matrix.key }}-${{ github.run_attempt }}",
        )


class ReportContracts(ReusableWorkflowCase):
    """The report job gathers results and publishes the next run's ledger."""

    def test_report_builds_from_the_gathered_results(self) -> None:
        """The report reads the gathered results and carries the ledger."""
        run = flatten(self.step("report", "Build report and ledger")["run"])
        self.assertIn("review_report.py", run)
        self.assertIn("--ledger evidence/ledger.json", run)
        self.assertIn("--output-ledger ledger/ledger.json", run)

    def test_results_arrive_through_the_bounded_fetch(self) -> None:
        """No archive expands unbounded, and provenance is judged on arrival."""
        self.assertEqual(
            self.actions("report", DOWNLOAD),
            [self.step("report", "Fetch selection evidence")],
        )
        gather = self.step("report", "Gather results")
        self.assertFalse(is_action(gather, DOWNLOAD))
        self.assertEqual(gather["if"], "needs.select.outputs.run_agent == 'true'")
        self.assertEqual(
            gather["env"],
            {
                "GH_TOKEN": "${{ github.token }}",
                "REPOSITORY": "${{ github.repository }}",
                "RUN_ID": "${{ github.run_id }}",
                "RUN_ATTEMPT": "${{ github.run_attempt }}",
                "NAMESPACE": "${{ needs.select.outputs.namespace }}",
            },
        )
        self.assertIn(
            "python3 review-assets/scripts/result_fetch.py"
            ' --repository "$REPOSITORY" --run-id "$RUN_ID"'
            ' --run-attempt "$RUN_ATTEMPT" --namespace "$NAMESPACE"'
            " --selection evidence/selection.json --output results",
            flatten(gather["run"]),
        )
        self.assertLess(
            self.position("report", "Verify evidence bytes"),
            self.position("report", "Gather results"),
        )
        self.assertEqual(
            self.jobs["report"]["permissions"],
            {"actions": "read", "contents": "read"},
        )

    def test_the_apply_upload_replaces_a_squatted_name(self) -> None:
        """A review leg that uploads first under the name cannot keep it."""
        upload = self.action("apply", UPLOAD)
        self.assertIs(upload["with"]["overwrite"], True)

    def test_ledger_artifact_has_a_fixed_name_and_long_retention(self) -> None:
        """The next select job finds the mode's ledger by name across runs."""
        ledger = self.step("report", "Publish ledger")
        self.assertEqual(
            ledger["with"]["name"], "${{ needs.select.outputs.ledger_name }}"
        )
        self.assertEqual(ledger["with"]["retention-days"], 90)
        self.assertEqual(ledger["with"]["if-no-files-found"], "error")
        report = self.step("report", "Attach run report")
        self.assertEqual(report["with"]["retention-days"], 90)


class ListInputContracts(ReusableWorkflowCase):
    """Operator lists are split and checked once, before any token exists."""

    # Splitter step id and validate mode for each list input.
    LISTS: ClassVar[dict[str, tuple[str, str]]] = {
        "repositories": ("repositories", "repository"),
        "exclude_repos": ("exclusions", "repository"),
        "pull_requests": ("pulls", "pull-request"),
    }

    def test_each_list_is_split_as_objects_of_the_org(self) -> None:
        """Names and references of the trusted owner, offline, with no token."""
        self.assertEqual(len(self.actions("select", SPLITTER)), len(self.LISTS))
        for name, (identity, mode) in self.LISTS.items():
            with self.subTest(input=name):
                split = self.step("select", identity)
                self.assertTrue(is_action(split, SPLITTER))
                self.assertEqual(split["with"]["list"], f"${{{{ inputs.{name} }}}}")
                self.assertEqual(split["with"]["validate"], mode)
                self.assertEqual(split["with"]["owner"], "${{ inputs.org }}")
                self.assertEqual(split["with"]["token"], "")
                self.assertNotIn("verify", split["with"])

    def test_lists_are_split_before_the_read_mint(self) -> None:
        """A bad name or reference fails the run before the App key is used."""
        mint = self.position("select", "app-token")
        for identity, _ in self.LISTS.values():
            with self.subTest(step=identity):
                self.assertLess(self.position("select", identity), mint)

    def test_read_mint_scope_follows_the_named_targets(self) -> None:
        """Named pull requests win, then named repositories; blank scans."""
        mint = self.action("select", APP_TOKEN)
        self.assertEqual(
            squash(mint["with"]["repositories"]),
            "${{ steps.pulls.outputs.count != '0'"
            " && steps.pulls.outputs.repositories"
            " || steps.repositories.outputs.repositories }}",
        )

    def test_selection_reads_the_split_lists(self) -> None:
        """The raw inputs reach the splitters and nothing else, but for the
        notice list of a run whose select job failed, which parses the
        named pull requests itself, through an env entry.
        """
        env = self.step("select", "Select pull requests")["env"]
        self.assertEqual(env["PULL_REQUESTS"], "${{ steps.pulls.outputs.csv }}")
        self.assertEqual(env["REPOSITORIES"], "${{ steps.repositories.outputs.csv }}")
        self.assertEqual(env["EXCLUDE_REPOS"], "${{ steps.exclusions.outputs.csv }}")
        listing = self.step("notices", "list")
        self.assertEqual(listing["env"]["PULL_REQUESTS"], "${{ inputs.pull_requests }}")
        self.assertNotIn("${{", listing["run"])
        exempt = {id(s) for s in self.actions("select", SPLITTER)} | {id(listing)}
        for job in self.jobs:
            for step in self.steps(job):
                if id(step) in exempt:
                    continue
                with self.subTest(job=job, step=step.get("name")):
                    text = dumped(step)
                    for name in self.LISTS:
                        self.assertNotIn(f"inputs.{name}", text)


class InputContracts(ReusableWorkflowCase):
    """Declared inputs, secrets and their defaults."""

    def test_declared_inputs_and_secrets(self) -> None:
        """The caller contract matches the design."""
        call = self.triggers["workflow_call"]
        self.assertEqual(
            set(call["inputs"]),
            {
                "org",
                "mode",
                "dry_run",
                "model",
                "reasoning_effort",
                "max_ai_credits",
                "approve_tiers",
                "pull_requests",
                "repositories",
                "exclude_repos",
                "max_pull_requests",
                "stale_status_minutes",
                "max_concurrent_agents",
                "max_runtime_minutes",
                "reassess",
                "review_human_authors",
                "max_rounds",
                "skip_agent",
                "harden_runner_egress",
                "harden_runner_allowlist",
                "harden_runner_supplemental_allowlist",
                "harden_runner_supplemental_unpinned",
                "harden_runner_extra_endpoints",
                "github_app_client_id",
                "handback_repository",
                "assets_repository",
                "assets_ref",
            },
        )
        self.assertEqual(
            set(call["secrets"]),
            {"copilot_token", "github_app_private_key", "handback_token"},
        )

    def test_input_defaults(self) -> None:
        """Approve mode and dry-run by default, both tiers, block egress."""
        inputs = self.triggers["workflow_call"]["inputs"]
        self.assertEqual(inputs["mode"]["default"], "approve")
        self.assertTrue(inputs["dry_run"]["default"])
        self.assertEqual(inputs["model"]["default"], "claude-opus-5.5")
        self.assertEqual(inputs["reasoning_effort"]["default"], "")
        self.assertEqual(inputs["max_ai_credits"]["default"], "")
        self.assertEqual(inputs["approve_tiers"]["default"], "trivial,low-risk")
        self.assertEqual(inputs["max_pull_requests"]["default"], "20")
        self.assertEqual(inputs["stale_status_minutes"]["default"], "8")
        self.assertEqual(inputs["harden_runner_egress"]["default"], "block")
        self.assertEqual(inputs["harden_runner_supplemental_allowlist"]["default"], "")
        self.assertFalse(inputs["harden_runner_supplemental_unpinned"]["default"])
        self.assertEqual(inputs["harden_runner_extra_endpoints"]["default"], "")
        self.assertFalse(inputs["reassess"]["default"])
        self.assertFalse(inputs["skip_agent"]["default"])


class CronContracts(WorkflowCase):
    """The scheduled caller."""

    WORKFLOW = CRON

    def test_schedule_runs_three_hourly_on_weekdays_and_twice_at_weekends(self) -> None:
        """Two cron lines: every three hours Mon-Fri, 08:00 and 20:00 Sat-Sun."""
        crons = [entry["cron"] for entry in self.triggers["schedule"]]
        self.assertEqual(crons, ["0 */3 * * 1-5", "0 8,20 * * 0,6"])

    def test_schedule_runs_live(self) -> None:
        """Scheduled runs pass dry_run false; a dispatch takes the operator's choice."""
        call = self.jobs["code-review"]
        self.assertEqual(call["uses"], REUSABLE_CALL)
        self.assertEqual(call["with"]["mode"], "approve")
        self.assertEqual(
            squash(str(call["with"]["dry_run"])),
            "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run }}",
        )
        self.assertEqual(
            call["with"]["approve_tiers"],
            "${{ inputs.approve_tiers || 'trivial,low-risk' }}",
        )

    def test_dispatch_form(self) -> None:
        """The form offers the operator every tunable the design names."""
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(
            set(inputs),
            {
                "dry_run",
                "model",
                "reasoning_effort",
                "max_ai_credits",
                "approve_tiers",
                "pull_requests",
                "repositories",
                "max_pull_requests",
                "stale_status_minutes",
                "max_concurrent_agents",
                "reassess",
            },
        )
        self.assertIs(inputs["dry_run"]["default"], False)
        self.assertEqual(inputs["model"]["default"], "Claude Opus 5.5")
        self.assertEqual(inputs["stale_status_minutes"]["default"], "8")
        self.assertEqual(
            self.jobs["code-review"]["with"]["stale_status_minutes"],
            "${{ inputs.stale_status_minutes || '8' }}",
        )
        self.assertEqual(
            inputs["approve_tiers"]["options"], ["trivial,low-risk", "trivial", "none"]
        )

    def test_model_display_names_map_to_identifiers(self) -> None:
        """Every choice in the form has a case arm mapping it to a CLI identifier."""
        options = self.triggers["workflow_dispatch"]["inputs"]["model"]["options"]
        run = self.step("options", "Map display name to identifier")["run"]
        for name in options:
            self.assertIn(f"'{name}') id='", run)
        self.assertEqual(
            self.jobs["code-review"]["with"]["model"],
            "${{ needs.options.outputs.model }}",
        )

    def test_caller_forwards_credentials_and_pins_assets(self) -> None:
        """The template-named App credentials and the model PAT reach the workflow.

        Every bot repository uses the same names, so no caller names an
        App or a repository in a credential.
        """
        call = self.jobs["code-review"]
        self.assertEqual(
            call["with"]["github_app_client_id"],
            "${{ vars.BOT_APP_CLIENT_ID || '' }}",
        )
        self.assertEqual(
            call["secrets"],
            {
                "copilot_token": "${{ secrets.COPILOT_CLI_TOKEN }}",
                "github_app_private_key": "${{ secrets.BOT_APP_PRIVATE_KEY }}",
            },
        )
        self.assertEqual(call["with"]["assets_repository"], "${{ github.repository }}")
        self.assertEqual(call["with"]["assets_ref"], "${{ github.sha }}")
        self.assertEqual(call["with"]["harden_runner_egress"], "block")
        self.assertRegex(call["with"]["harden_runner_allowlist"], ALLOW_CONFIG)
        self.assertEqual(
            call["permissions"],
            {"pull-requests": "read", "contents": "read", "actions": "read"},
        )

    def test_concurrency_keeps_dry_dispatches_out_of_the_live_group(self) -> None:
        """A dry dispatch never queues behind or cancels the schedule."""
        group = squash(str(self.workflow["concurrency"]["group"]))
        self.assertIn("inputs.dry_run", group)
        self.assertIn("'code-review'", group)
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])

    def test_options_job_blocks_egress_with_the_allow_list(self) -> None:
        """The options job loads the caller's allow-list, then blocks with it.

        Without the loader, harden-runner in block mode configures no
        egress rules at all. The loader reads the public ``.github``
        repository, so the job keeps an empty permission set.
        """
        self.assertEqual(self.jobs["options"]["permissions"], {})
        steps = self.steps("options")
        first_action = next(s for s in steps if "uses" in s)
        self.assertTrue(is_action(first_action, BLOCK_ACTION))
        loader = self.action("options", BLOCK_ACTION)
        self.assertEqual(
            loader["with"]["config"],
            self.jobs["code-review"]["with"]["harden_runner_allowlist"],
        )
        self.assertEqual(loader["with"]["allow_list_summary"], "false")
        harden = self.action("options", HARDEN_RUNNER)
        self.assertLess(steps.index(loader), steps.index(harden))
        self.assertEqual(harden["with"]["egress-policy"], "block")
        self.assertEqual(
            harden["with"]["allowed-endpoints"], "${{ env.CONNECTION_ALLOW_LIST }}"
        )

    def test_caller_steps_are_pinned(self) -> None:
        """The options job's actions name commits."""
        self.assert_pinned_steps()


class TestingContracts(WorkflowCase):
    """The pull request plumbing, the manual dry-run and the regression job."""

    WORKFLOW = TESTING

    def test_plumbing_is_secretless_selection_of_the_pr_head(self) -> None:
        """PR runs skip the agent, pass no secrets, and run the PR head's assets."""
        plumbing = self.jobs["plumbing"]
        self.assertEqual(plumbing["uses"], REUSABLE_CALL)
        self.assertEqual(plumbing["if"], "github.event_name == 'pull_request'")
        self.assertNotIn("secrets", plumbing)
        self.assertTrue(plumbing["with"]["dry_run"])
        self.assertTrue(plumbing["with"]["skip_agent"])
        self.assertEqual(
            squash(str(plumbing["with"]["assets_repository"])),
            "${{ github.event.pull_request.head.repo.full_name }}",
        )
        self.assertEqual(
            plumbing["with"]["assets_ref"], "${{ github.event.pull_request.head.sha }}"
        )
        self.assertEqual(
            plumbing["strategy"]["matrix"]["mode"], ["approve", "antagonistic"]
        )
        self.assertEqual(plumbing["with"]["mode"], "${{ matrix.mode }}")
        self.assertEqual(
            squash(str(plumbing["with"]["approve_tiers"])),
            "${{ matrix.mode == 'antagonistic' && 'none' || 'trivial,low-risk' }}",
        )

    def test_manual_dry_run_holds_the_model_credential_alone(self) -> None:
        """The dispatch path runs the agent dry with no App key."""
        dry = self.jobs["dry-run"]
        self.assertEqual(dry["if"], "github.event_name == 'workflow_dispatch'")
        self.assertTrue(dry["with"]["dry_run"])
        self.assertEqual(
            dry["secrets"], {"copilot_token": "${{ secrets.COPILOT_CLI_TOKEN }}"}
        )
        self.assertNotIn("github_app_client_id", dry["with"])
        self.assertEqual(
            dry["with"]["pull_requests"], "${{ inputs.pull_requests || '' }}"
        )

    def test_regression_runs_the_locked_unittest_suite(self) -> None:
        """The offline suite runs from the lockfile with read-only permissions."""
        regression = self.jobs["regression"]
        self.assertEqual(regression["permissions"], {"contents": "read"})
        run = flatten(self.step("regression", "Run offline regression suite")["run"])
        self.assertIn(
            '"$UV" run --locked --python "$PYTHON" '
            "python -B -m unittest discover -s tests",
            run,
        )

    def test_actionlint_job_runs_the_hook_pre_commit_ci_skips(self) -> None:
        """actionlint-shellcheck outruns pre-commit.ci, so Actions runs it.

        pre-commit.ci stops a run at 180 seconds; skipping the hook there
        keeps its coverage only while this job runs the same hook, at the
        rev and arguments the configuration pins, over every file. The
        regression job runs the suite review-tests would, so that hook
        is skipped there too.
        """
        config = cast(
            dict[str, Any],
            yaml.safe_load(PRE_COMMIT_CONFIG.read_text(encoding="utf-8")),
        )
        hooks = [
            hook["id"]
            for repo in cast(list[dict[str, Any]], config["repos"])
            for hook in cast(list[dict[str, Any]], repo["hooks"])
        ]
        for hook in ("actionlint-shellcheck", "review-tests"):
            with self.subTest(hook=hook):
                self.assertIn(hook, hooks)
                self.assertIn(hook, config["ci"]["skip"])
        self.assertIn("regression", self.jobs)
        job = self.jobs["actionlint"]
        self.assertNotIn("if", job)
        self.assertNotIn("secrets", job)
        self.assertEqual(job["permissions"], {"contents": "read"})
        install = self.step("actionlint", "Install prek")
        self.assertRegex(
            flatten(str(install["run"])),
            r"^\"\$UV\" tool install --python \"\$PYTHON\" 'prek==\d+\.\d+\.\d+'$",
        )
        lint = self.step("actionlint", "Run actionlint with ShellCheck")
        self.assertEqual(
            flatten(str(lint["run"])),
            '"$RUNNER_TEMP/uv-tool-bin/prek" run actionlint-shellcheck --all-files',
        )
        self.assertEqual(
            self.position("actionlint", "Run actionlint with ShellCheck"),
            len(self.steps("actionlint")) - 1,
        )

    def test_isolation_job_runs_copies_of_the_select_uv_steps(self) -> None:
        """The isolation job proves the select job's own uv steps, unedited."""
        select = cast(list[dict[str, Any]], load_jobs(REUSABLE)["select"]["steps"])
        for name in SELECT_UV_STEPS:
            with self.subTest(step=name):
                originals = [s for s in select if s.get("name") == name]
                self.assertEqual(len(originals), 1)
                self.assertEqual(self.step(ISOLATION_JOB, name), originals[0])

    def test_isolation_job_fails_when_a_planted_interpreter_runs(self) -> None:
        """Interpreters planted in the workspace and assets must never run."""
        self.assertEqual(self.jobs[ISOLATION_JOB]["permissions"], {"contents": "read"})
        checkout = self.action(ISOLATION_JOB, CHECKOUT)
        self.assertEqual(checkout["with"]["path"], "review-assets")
        plant = flatten(self.step(ISOLATION_JOB, "Plant workspace interpreters")["run"])
        for needle in (
            'for dir in "$GITHUB_WORKSPACE" "$GITHUB_WORKSPACE/review-assets"',
            "/.venv/bin/python",
            "/.venv/pyvenv.cfg",
            "/.python-version",
            '\'required-version = "==0.0.1"\' > "$GITHUB_WORKSPACE/uv.toml"',
            f"mark={PLANTED_MARK}",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, plant)
        check = self.step(ISOLATION_JOB, "Check no planted interpreter ran")
        self.assertEqual(check["if"], "always()")
        self.assertIn(f"mark={PLANTED_MARK}", flatten(check["run"]))
        order = [
            self.steps(ISOLATION_JOB).index(checkout),
            self.position(ISOLATION_JOB, "Plant workspace interpreters"),
            *(self.position(ISOLATION_JOB, name) for name in SELECT_UV_STEPS),
            self.position(ISOLATION_JOB, "Check no planted interpreter ran"),
            self.position(ISOLATION_JOB, ISOLATION_CONTROL),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(order[-1], len(self.steps(ISOLATION_JOB)) - 1)

    def test_isolation_job_plants_the_job_environment_routes(self) -> None:
        """Bait on PATH and in uv's variables reaches every later step."""
        job = self.jobs[ISOLATION_JOB]
        self.assertFalse(job["strategy"]["fail-fast"])
        self.assertEqual(job["strategy"]["matrix"]["route"], list(ISOLATION_ROUTES))
        step = self.step(ISOLATION_JOB, "Plant workspace interpreters")
        self.assertEqual(step["env"], {"ROUTE": "${{ matrix.route }}"})
        plant = flatten(step["run"])
        for needle in (
            'venv="$GITHUB_WORKSPACE/.venv"',
            'pydir="$GITHUB_WORKSPACE/.uv-python"',
            'for bait in "$venv/bin/python3.13" "$venv/bin/uv" "$pydir/uv"',
            "exit 1",
            'mkdir -p "$venv/conda-meta"',
            'echo "$venv/bin" >> "$GITHUB_PATH"',
            'echo "UV_PYTHON_ARCH=$(uname -m)"',
            'echo "UV_PYTHON_INSTALL_DIR=$pydir"',
            "echo 'UV_NO_CACHE=1'",
            '} >> "$GITHUB_ENV"',
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, plant)
        for route, variables in ISOLATION_ROUTES.items():
            branch = plant.split(f"{route})", 1)[1].split(";;", 1)[0]
            for variable in variables:
                with self.subTest(route=route, variable=variable):
                    self.assertIn(f'echo "{variable}$venv', branch)

    def test_isolation_control_proves_the_bait_is_live(self) -> None:
        """Unguarded lookups must start the bait, or the check proves nothing."""
        step = self.step(ISOLATION_JOB, ISOLATION_CONTROL)
        self.assertNotIn("if", step)
        self.assertEqual(step["env"], {"UV": UV_PATH})
        run = flatten(step["run"])
        for needle in (
            f"mark={PLANTED_MARK}",
            '"$UV" python find --system --no-project --no-config || true',
            '"$UV" run --no-config --no-project python -c pass || true',
            'if [ ! -e "$mark" ]',
            "exit 1",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, run)

    def test_caller_steps_are_pinned(self) -> None:
        """Runner steps name commits."""
        self.assert_pinned_steps()


class AntagonisticCallerContracts(WorkflowCase):
    """The antagonistic caller: dispatch and scan, its own App, never an approval."""

    WORKFLOW = ANTAGONISTIC

    def test_dispatch_and_schedule_with_opus_by_default(self) -> None:
        """The form defaults to a live run on Claude Opus 5.5, hand-back on."""
        self.assertEqual(set(self.triggers), {"workflow_dispatch", "schedule"})
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(
            set(inputs),
            {
                "dry_run",
                "model",
                "reasoning_effort",
                "max_ai_credits",
                "pull_requests",
                "repositories",
                "max_pull_requests",
                "max_concurrent_agents",
                "reassess",
                "review_human_authors",
                "handback",
                "max_rounds",
            },
        )
        self.assertIs(inputs["dry_run"]["default"], False)
        self.assertIs(inputs["handback"]["default"], True)
        self.assertEqual(inputs["model"]["default"], "Claude Opus 5.5")
        self.assertEqual(
            inputs["model"]["options"],
            ["Claude Opus 5.5", "Claude Fable 5.2", "Claude Sonnet 5.5", "GPT-6 Astra"],
        )
        self.assertNotIn("approve_tiers", inputs)

    def test_model_display_names_map_to_identifiers(self) -> None:
        """Every choice in the form has a case arm mapping it to a CLI identifier."""
        options = self.triggers["workflow_dispatch"]["inputs"]["model"]["options"]
        run = self.step("options", "Map display name to identifier")["run"]
        for name in options:
            self.assertIn(f"'{name}') id='", run)
        self.assertIn("'Claude Opus 5.5') id='claude-opus-5.5' ;;", run)
        self.assertEqual(
            self.step("options", "Map display name to identifier")["env"]["MODEL"],
            "${{ inputs.model || 'Claude Opus 5.5' }}",
        )

    def test_schedule_scans_four_hourly_off_code_monkeys_minute(self) -> None:
        """One cron, every fourth hour at :41, clear of Code Monkey's :17."""
        crons = [entry["cron"] for entry in self.triggers["schedule"]]
        self.assertEqual(crons, ["41 */4 * * *"])

    def test_a_schedule_waits_for_the_scan_variable(self) -> None:
        """A slot runs once ``ANTAGONISTIC_SCAN_ENABLED`` is ``true``.

        A dispatch always runs, so the rollout's dry and single pull
        request dispatches work while the scan stays off. The review
        job needs the options job, so a skipped slot reviews nothing.
        """
        self.assertEqual(
            squash(str(self.jobs["options"]["if"])),
            "${{ github.event_name != 'schedule'"
            " || vars.ANTAGONISTIC_SCAN_ENABLED == 'true' }}",
        )
        self.assertEqual(self.jobs["code-review"]["needs"], "options")
        self.assertNotIn("if", self.jobs["code-review"])

    def test_a_schedule_runs_live_and_scans_with_the_form_defaults(self) -> None:
        """A schedule has no inputs: live, a scan, the form's cap and reassess.

        ``inputs.dry_run`` is empty on a schedule, so only a dispatch
        reads it; every other input falls back to its form default.
        """
        call = self.jobs["code-review"]
        self.assertEqual(
            squash(str(call["with"]["dry_run"])),
            "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run }}",
        )
        self.assertEqual(
            call["with"]["pull_requests"], "${{ inputs.pull_requests || '' }}"
        )
        self.assertEqual(
            call["with"]["repositories"], "${{ inputs.repositories || '' }}"
        )
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["max_pull_requests"]["default"], "10")
        self.assertEqual(
            call["with"]["max_pull_requests"], "${{ inputs.max_pull_requests || '10' }}"
        )
        self.assertIs(inputs["reassess"]["default"], False)
        self.assertEqual(call["with"]["reassess"], "${{ inputs.reassess || false }}")

    def test_a_schedule_hands_back_as_a_dispatch_does(self) -> None:
        """An empty ``inputs.handback`` on a schedule reads as the form's ``true``."""
        self.assertIs(
            self.triggers["workflow_dispatch"]["inputs"]["handback"]["default"], True
        )
        self.assertEqual(
            squash(str(self.jobs["code-review"]["with"]["handback_repository"])),
            "${{ (github.event_name != 'workflow_dispatch' || inputs.handback)"
            " && format('{0}/github-code-monkey-bot', github.repository_owner)"
            " || '' }}",
        )

    def test_runs_the_antagonistic_mode_and_never_approves(self) -> None:
        """The mode and an empty tier set are literals the dispatch cannot change."""
        call = self.jobs["code-review"]
        self.assertEqual(call["uses"], REUSABLE_CALL)
        self.assertEqual(call["with"]["mode"], "antagonistic")
        self.assertEqual(call["with"]["approve_tiers"], "none")
        self.assertEqual(call["with"]["model"], "${{ needs.options.outputs.model }}")

    def test_holds_the_antagonistic_app_alone(self) -> None:
        """The approving App's names appear nowhere in this caller."""
        call = self.jobs["code-review"]
        self.assertEqual(
            call["with"]["github_app_client_id"],
            "${{ vars.ANTAGONISTIC_APP_CLIENT_ID || '' }}",
        )
        self.assertEqual(
            call["secrets"],
            {
                "copilot_token": "${{ secrets.COPILOT_CLI_TOKEN }}",
                "github_app_private_key": "${{ secrets.ANTAGONISTIC_APP_PRIVATE_KEY }}",
                "handback_token": "${{ secrets.CODE_MONKEY_DISPATCH_TOKEN }}",
            },
        )
        text = dumped(self.jobs)
        self.assertNotIn("BOT_APP_CLIENT_ID", text)
        self.assertNotIn("BOT_APP_PRIVATE_KEY", text)
        self.assertEqual(call["with"]["assets_repository"], "${{ github.repository }}")
        self.assertEqual(call["with"]["assets_ref"], "${{ github.sha }}")
        self.assertEqual(call["with"]["harden_runner_egress"], "block")
        self.assertRegex(call["with"]["harden_runner_allowlist"], ALLOW_CONFIG)
        self.assertEqual(
            call["permissions"],
            {"pull-requests": "read", "contents": "read", "actions": "read"},
        )

    def test_each_dispatch_locks_within_its_own_run(self) -> None:
        """A newer dispatch never cancels a pending batch."""
        group = squash(str(self.workflow["concurrency"]["group"]))
        self.assertIn("code-review-antagonistic-{0}', github.run_id", group)
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])
        self.assertEqual(self.workflow["permissions"], {})

    def test_a_schedule_takes_the_scan_group_and_queues(self) -> None:
        """Slots never overlap, and none cancels a dispatched batch.

        Only a schedule enters the shared group; ``queue: max`` keeps
        every waiting slot rather than letting a newcomer replace one.
        """
        concurrency = self.workflow["concurrency"]
        self.assertEqual(
            squash(str(concurrency["group"])),
            "${{ github.event_name == 'schedule'"
            " && 'code-review-antagonistic-scan'"
            " || format('code-review-antagonistic-{0}', github.run_id) }}",
        )
        self.assertFalse(concurrency["cancel-in-progress"])
        self.assertEqual(concurrency["queue"], "max")

    def test_options_job_blocks_egress_with_the_allow_list(self) -> None:
        """The options job loads the caller's allow-list, then blocks with it."""
        self.assertEqual(self.jobs["options"]["permissions"], {})
        loader = self.action("options", BLOCK_ACTION)
        self.assertEqual(
            loader["with"]["config"],
            self.jobs["code-review"]["with"]["harden_runner_allowlist"],
        )
        harden = self.action("options", HARDEN_RUNNER)
        self.assertEqual(harden["with"]["egress-policy"], "block")

    def test_caller_steps_are_pinned(self) -> None:
        """The options job's actions name commits."""
        self.assert_pinned_steps()


class ApprovingCallerContracts(WorkflowCase):
    """The approving caller never holds the antagonistic App's names."""

    WORKFLOW = CRON

    def test_holds_the_approving_app_alone(self) -> None:
        """Neither of the antagonistic App's names appears in the cron caller."""
        text = dumped(self.jobs)
        self.assertNotIn("ANTAGONISTIC_APP", text)


class HandbackContracts(ReusableWorkflowCase):
    """The hand-back: one job, one credential, one fixed dispatch target."""

    def test_report_lists_the_hand_backs_from_its_own_report(self) -> None:
        """The trusted report job derives the list, from markers naming this
        run alone; the hand-back job reads none.
        """
        step = self.step("report", "List hand-backs")
        self.assertIn(
            "handback.py list --report artefacts/report.json"
            " --selection evidence/selection.json"
            ' --org "$ORG" --run-id "$RUN_ID" >> "$GITHUB_OUTPUT"',
            flatten(step["run"]),
        )
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(step["env"]["RUN_ID"], "${{ github.run_id }}")
        self.assertLess(
            self.position("report", "Build report and ledger"),
            self.position("report", "List hand-backs"),
        )
        outputs = self.jobs["report"]["outputs"]
        self.assertEqual(
            outputs["handback_pulls"], "${{ steps.handback.outputs.pulls }}"
        )
        self.assertEqual(
            outputs["handback_count"], "${{ steps.handback.outputs.count }}"
        )

    def test_listing_runs_live_antagonistic_runs_after_the_uploads(self) -> None:
        """The listing reads GitHub only when a hand-back could follow, and only
        once the report and ledger are uploaded, so a failed read cannot cost
        the run its record.
        """
        step = self.step("report", "List hand-backs")
        self.assertEqual(
            squash(str(step["if"])),
            "inputs.mode == 'antagonistic' && !inputs.dry_run",
        )
        for upload in ("Attach run report", "Publish ledger"):
            with self.subTest(upload=upload):
                self.assertLess(
                    self.position("report", upload),
                    self.position("report", "List hand-backs"),
                )

    def test_hand_back_runs_live_antagonistic_runs_with_work_alone(self) -> None:
        """Never in a dry run, never in the approve mode, never without a target."""
        job = self.jobs["handback"]
        self.assertEqual(job["needs"], ["select", "report"])
        self.assertEqual(
            squash(str(job["if"])),
            "!cancelled() && needs.report.result == 'success' &&"
            " !inputs.dry_run && inputs.mode == 'antagonistic' &&"
            " inputs.handback_repository != '' &&"
            " needs.report.outputs.handback_count != '0' &&"
            " needs.report.outputs.handback_count != ''",
        )
        self.assertEqual(job["permissions"], {})
        self.assertEqual(self.actions("handback", CHECKOUT), [])
        downloads = self.actions("handback", DOWNLOAD)
        self.assertEqual([s["name"] for s in downloads], ["Fetch the delivery record"])

    def test_the_token_reaches_the_dispatch_step_alone(self) -> None:
        """handback_token appears in one step of one job, and nowhere else."""
        for job, body in self.jobs.items():
            refs = SECRET_REFERENCE.findall(dumped(body))
            with self.subTest(job=job):
                if job == "handback":
                    self.assertEqual(refs, ["secrets.handback_token"])
                else:
                    self.assertNotIn("secrets.handback_token", refs)
        step = self.step("handback", "Dispatch the revision round")
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ secrets.handback_token }}")

    def test_dispatch_target_and_list_are_fixed_and_checked(self) -> None:
        """One workflow file, live, revision mode, no count cap, the parameters
        of the run that published the round, and a validated list dispatched
        whole, one pull request per dispatch.
        """
        step = self.step("handback", "Dispatch the revision round")
        run = flatten(step["run"])
        self.assertIn(
            'gh workflow run code-monkey-cron.yaml --repo "$REPOSITORY"'
            " -f dry_run=false -f mode=pull-requests -f max_pull_requests=0"
            " -f inherit_run_parameters=true"
            ' -f pull_requests="$pull"',
            run,
        )
        self.assertIn("for pull in $PULLS; do", run)
        self.assertIn('[[ "$REPOSITORY" =~ $repo_re ]]', run)
        self.assertIn('[[ "$PULLS" =~ ^$ref(\\ $ref)*$ ]]', run)
        self.assertEqual(
            step["env"]["PULLS"], "${{ needs.report.outputs.handback_pulls }}"
        )

    def test_the_approve_callers_hand_nothing_back(self) -> None:
        """Neither the schedule nor the testing workflow names a target or token."""
        for path in (CRON, TESTING):
            loaded = cast(dict[str | bool, Any], yaml.safe_load(path.read_text()))
            text = dumped(loaded["jobs"])
            with self.subTest(workflow=path.name):
                self.assertNotIn("handback", text)


class HandbackDeliveryContracts(ReusableWorkflowCase):
    """The hand-back records each delivery and a re-run reads that record."""

    def test_report_passes_a_record_of_each_hand_back(self) -> None:
        """The records carry each confirmed hand-back's review and state."""
        self.assertEqual(
            self.jobs["report"]["outputs"]["handback_records"],
            "${{ steps.handback.outputs.records }}",
        )
        step = self.step("handback", "Dispatch the revision round")
        self.assertEqual(
            step["env"]["RECORDS"], "${{ needs.report.outputs.handback_records }}"
        )

    def test_a_re_run_reads_the_earlier_record_alone(self) -> None:
        """The first attempt reads nothing; a later one reads this run's record
        before it dispatches, and a failed fetch never blocks a dispatch.
        """
        step = self.step("handback", "Fetch the delivery record")
        self.assertTrue(is_action(step, DOWNLOAD))
        self.assertEqual(step["if"], "github.run_attempt != '1'")
        self.assertIs(step["continue-on-error"], True)
        self.assertEqual(
            step["with"],
            {
                "pattern": "code-review-handback",
                "merge-multiple": True,
                "path": "delivery-prior",
            },
        )
        self.assertLess(
            self.position("handback", "Fetch the delivery record"),
            self.position("handback", "Dispatch the revision round"),
        )
        self.assertEqual(self.actions("handback", CHECKOUT), [])

    def test_the_dispatch_time_check_reads_with_the_job_token(self) -> None:
        """Each read before a dispatch uses the job's own token, which holds
        no permission; handback_token dispatches and does nothing else.
        """
        step = self.step("handback", "Dispatch the revision round")
        self.assertEqual(step["env"]["READ_TOKEN"], "${{ github.token }}")
        run = flatten(step["run"])
        reads = run.count("gh api")
        self.assertGreaterEqual(reads, 2)
        self.assertEqual(run.count('GH_TOKEN="$READ_TOKEN" gh api'), reads)
        self.assertEqual(len(re.findall(r"(?<![\w-])gh ", run)), reads + 1)
        self.assertEqual(self.jobs["handback"]["permissions"], {})

    def test_the_record_uploads_whatever_the_dispatch_did(self) -> None:
        """One name per run, replaced by each attempt, after any outcome."""
        step = self.step("handback", "Record the deliveries")
        self.assertTrue(is_action(step, UPLOAD))
        self.assertEqual(step["if"], "always()")
        self.assertEqual(step["with"]["name"], "code-review-handback")
        self.assertEqual(step["with"]["path"], "delivery/handback.json")
        self.assertIs(step["with"]["overwrite"], True)
        self.assertEqual(step["with"]["if-no-files-found"], "ignore")
        self.assertLess(
            self.position("handback", "Dispatch the revision round"),
            self.position("handback", "Record the deliveries"),
        )


FAKE_GH = """#!/bin/bash
if [ "$1" = api ]; then
  shift
  filter=. path=
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --jq) filter=$2; shift 2 ;;
      --paginate) shift ;;
      *) path=$1; shift ;;
    esac
  done
  printf '%s %s\\n' "$GH_TOKEN" "$path" >> "$GH_API_LOG"
  file="$GH_API_DIR/${path%%\\?*}.json"
  [ -f "$file" ] || exit 1
  exec "$REAL_JQ" -r "$filter" "$file"
fi
printf '%s\\n' "$*" >> "$GH_LOG"
for arg; do
  case "$arg" in pull_requests=*) pull="${arg#pull_requests=}" ;; esac
done
case " $GH_ABORT " in *" $pull "*) kill -KILL "$PPID"; exit 1 ;; esac
case " $GH_FAIL " in *" $pull "*) printf '%s' "$GH_FAIL_OUTPUT" >&2; exit 1 ;; esac
"""

# Stands for jq, and kills the step part-way through writing the Nth
# checkpoint, the one jq call that takes --argjson prior.
FAKE_JQ = """#!/bin/bash
case " $* " in
  *" --argjson prior "*)
    count=$(( $(cat "$JQ_COUNT" 2>/dev/null || echo 0) + 1 ))
    echo "$count" > "$JQ_COUNT"
    if [ "$count" = "$JQ_ABORT_AT" ]; then
      printf '{"schema": 1, "deliv'
      kill -KILL "$PPID"
      exit 1
    fi ;;
esac
exec "$REAL_JQ" "$@"
"""
HEAD = "a" * 40
MOVED = "b" * 40


@unittest.skipUnless(shutil.which("jq"), "the dispatch step needs jq")
class HandbackDeliveryRuns(ReusableWorkflowCase):
    """Run the dispatch step's script against a fake ``gh``."""

    def setUp(self) -> None:
        """Lay out a workspace with a fake ``gh`` ahead of the real one."""
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        jq = bin_dir / "jq"
        jq.write_text(FAKE_JQ, encoding="utf-8")
        jq.chmod(0o755)
        self.real_jq = str(shutil.which("jq"))
        self.path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        self.api = self.tmp / "api"
        self.script = self.tmp / "dispatch.sh"
        self.script.write_text(
            self.step("handback", "Dispatch the revision round")["run"],
            encoding="utf-8",
        )

    def serve(self, path: str, body: object) -> None:
        """Answer the fake ``gh api`` read of ``path`` with ``body``."""
        file = self.api / f"{path}.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(body), encoding="utf-8")

    def reads(self) -> list[str]:
        """Each ``gh api`` read of the last run, as ``token path``."""
        log = self.tmp / "api.log"
        return log.read_text().splitlines() if log.exists() else []

    def dispatch(
        self,
        records: list[dict[str, Any]],
        fail: str = "",
        abort: str = "",
        jq_abort_at: int = 0,
        fail_output: str = "",
    ) -> tuple[int, list[str], dict[str, Any] | None, str]:
        """Run once: the exit code, the pull requests sent, the record, and
        the step summary.
        """
        log = self.tmp / "gh.log"
        log.unlink(missing_ok=True)
        (self.tmp / "api.log").unlink(missing_ok=True)
        (self.tmp / "jq.count").unlink(missing_ok=True)
        self.output = ""
        summary = self.tmp / "summary.md"
        summary.write_text("", encoding="utf-8")
        pulls = " ".join(r["pull"] for r in records if r["state"] == "pending")
        env = {
            "PATH": self.path,
            "GH_TOKEN": "token",
            "READ_TOKEN": "read-token",
            "GH_LOG": str(log),
            "GH_API_LOG": str(self.tmp / "api.log"),
            "GH_API_DIR": str(self.api),
            "REAL_JQ": self.real_jq,
            "JQ_COUNT": str(self.tmp / "jq.count"),
            "JQ_ABORT_AT": str(jq_abort_at),
            "GH_FAIL": fail,
            "GH_FAIL_OUTPUT": fail_output,
            "GH_ABORT": abort,
            "REPOSITORY": "org/github-code-monkey-bot",
            "PULLS": pulls,
            "RECORDS": json.dumps(records),
            "GITHUB_STEP_SUMMARY": str(summary),
        }
        done = subprocess.run(
            ["bash", "-eo", "pipefail", str(self.script)],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.output = done.stdout + done.stderr
        sent = [
            line.rsplit("pull_requests=", 1)[1]
            for line in (log.read_text().splitlines() if log.exists() else [])
        ]
        record_path = self.tmp / "delivery" / "handback.json"
        record = json.loads(record_path.read_text()) if record_path.exists() else None
        return done.returncode, sent, record, summary.read_text()

    def carry_forward(self, record: dict[str, Any] | None) -> None:
        """Stand the uploaded record where a re-run's fetch puts it."""
        assert record is not None
        prior = self.tmp / "delivery-prior"
        prior.mkdir(exist_ok=True)
        (prior / "handback.json").write_text(json.dumps(record), encoding="utf-8")
        shutil.rmtree(self.tmp / "delivery")

    @staticmethod
    def pending(*numbers: int) -> list[dict[str, Any]]:
        """Records of pending hand-backs, review id 500 + N."""
        return [
            {
                "pull": f"org/repo#{n}",
                "review": 500 + n,
                "head": HEAD,
                "state": "pending",
            }
            for n in numbers
        ]

    def states(self, record: dict[str, Any] | None) -> dict[str, str]:
        """Each pull request's recorded state."""
        assert record is not None
        self.assertEqual(record["schema"], 1)
        return {d["pull"]: d["state"] for d in record["deliveries"]}

    def test_each_pull_request_is_one_dispatch(self) -> None:
        """One live, uncapped dispatch per pull request, each recorded."""
        code, sent, record, summary = self.dispatch(self.pending(1, 2))
        self.assertEqual(code, 0)
        self.assertEqual(sent, ["org/repo#1", "org/repo#2"])
        self.assertEqual(
            self.states(record),
            {"org/repo#1": "dispatched", "org/repo#2": "dispatched"},
        )
        self.assertIn("- `org/repo#1` (review 501): dispatched", summary)

    def test_a_failed_dispatch_fails_the_job_and_a_re_run_sends_it_alone(
        self,
    ) -> None:
        """One failure costs that pull request alone, and the re-run reads the
        record to send only what has not gone.
        """
        records = self.pending(1, 2, 3)
        code, sent, record, _ = self.dispatch(records, fail="org/repo#2")
        self.assertEqual(code, 1)
        self.assertEqual(sent, ["org/repo#1", "org/repo#2", "org/repo#3"])
        self.assertEqual(
            self.states(record),
            {
                "org/repo#1": "dispatched",
                "org/repo#2": "failed",
                "org/repo#3": "dispatched",
            },
        )
        self.carry_forward(record)
        code, sent, record, _ = self.dispatch(records)
        self.assertEqual(code, 0)
        self.assertEqual(sent, ["org/repo#2"])
        self.assertEqual(set(self.states(record).values()), {"dispatched"})

    def test_a_refused_dispatch_records_its_status_and_reason(self) -> None:
        """A refused input reads as one in the record and the summary, and the
        refusal is sent once, never retried.
        """
        refusal = (
            "could not create workflow dispatch event: HTTP 422: Unexpected"
            ' inputs provided: ["inherit_run_parameters"]\nsecond line\n'
        )
        code, sent, record, summary = self.dispatch(
            self.pending(1), fail="org/repo#1", fail_output=refusal
        )
        self.assertEqual(code, 1)
        self.assertEqual(sent, ["org/repo#1"])
        assert record is not None
        reason = (
            "the dispatch failed: HTTP 422; could not create workflow dispatch"
            " event: HTTP 422: Unexpected inputs provided:"
            ' ["inherit_run_parameters"]'
        )
        self.assertEqual(
            record["deliveries"],
            [
                {
                    "pull": "org/repo#1",
                    "review": 501,
                    "state": "failed",
                    "reason": reason,
                }
            ],
        )
        self.assertIn(f"- `org/repo#1` (review 501): failed; {reason}", summary)

    def test_a_silent_refusal_says_so(self) -> None:
        """A failure with no output or status still records a reason."""
        _, _, record, _ = self.dispatch(self.pending(1), fail="org/repo#1")
        assert record is not None
        self.assertEqual(
            record["deliveries"][0]["reason"],
            "the dispatch failed: no HTTP status; no error output",
        )

    def test_a_re_run_after_a_late_failure_sends_nothing(self) -> None:
        """Every dispatch went before the job failed: the re-run repeats none."""
        records = self.pending(1, 2)
        _, _, record, _ = self.dispatch(records)
        self.carry_forward(record)
        code, sent, record, summary = self.dispatch(records)
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(set(self.states(record).values()), {"dispatched"})
        self.assertIn("dispatched by an earlier attempt of this run", summary)

    def test_a_shorter_list_forgets_no_earlier_dispatch(self) -> None:
        """Three attempts: the second lists less than the first dispatched,
        and the third still sends nothing the first sent.
        """
        _, sent, record, _ = self.dispatch(self.pending(1, 2, 3), fail="org/repo#3")
        self.assertEqual(sent, ["org/repo#1", "org/repo#2", "org/repo#3"])
        self.carry_forward(record)
        code, sent, record, _ = self.dispatch(self.pending(1, 3))
        self.assertEqual((code, sent), (0, ["org/repo#3"]))
        self.assertEqual(
            self.states(record),
            {
                "org/repo#1": "dispatched",
                "org/repo#2": "dispatched",
                "org/repo#3": "dispatched",
            },
        )
        self.carry_forward(record)
        code, sent, record, _ = self.dispatch(self.pending(1, 2, 3))
        self.assertEqual((code, sent), (0, []))
        self.assertEqual(len((record or {})["deliveries"]), 3)

    def test_an_interrupted_attempt_forgets_no_earlier_dispatch(self) -> None:
        """Three attempts: the second dies mid-dispatch, and its record still
        names what the first sent, so the third sends the rest alone.
        """
        _, _, record, _ = self.dispatch(
            self.pending(1, 2, 3, 4), fail="org/repo#3 org/repo#4"
        )
        self.carry_forward(record)
        code, sent, record, _ = self.dispatch(
            self.pending(3, 1, 4, 2), abort="org/repo#4"
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(sent, ["org/repo#3", "org/repo#4"])
        self.assertEqual(
            self.states(record),
            {
                "org/repo#1": "dispatched",
                "org/repo#2": "dispatched",
                "org/repo#3": "dispatched",
            },
        )
        self.carry_forward(record)
        code, sent, _, _ = self.dispatch(self.pending(1, 2, 3, 4))
        self.assertEqual((code, sent), (0, ["org/repo#4"]))

    def test_a_new_review_is_a_new_delivery(self) -> None:
        """The earlier record stands for the same review alone."""
        _, _, record, _ = self.dispatch(self.pending(1))
        self.carry_forward(record)
        newer = [
            {"pull": "org/repo#1", "review": 999, "head": HEAD, "state": "pending"}
        ]
        code, sent, _, _ = self.dispatch(newer)
        self.assertEqual((code, sent), (0, ["org/repo#1"]))

    def test_skipped_hand_backs_are_recorded_and_not_sent(self) -> None:
        """The report's skips reach the record and the summary with their reason."""
        skipped = {
            "pull": "org/repo#9",
            "review": 509,
            "head": HEAD,
            "state": "skipped",
            "reason": "the head moved",
        }
        code, sent, record, summary = self.dispatch([*self.pending(1), skipped])
        self.assertEqual((code, sent), (0, ["org/repo#1"]))
        self.assertIn(skipped, (record or {})["deliveries"])
        self.assertIn("- `org/repo#9` (review 509): skipped; the head moved", summary)

    def test_an_unreadable_earlier_record_counts_as_none(self) -> None:
        """A malformed record cannot suppress a dispatch it does not name."""
        prior = self.tmp / "delivery-prior"
        prior.mkdir()
        (prior / "handback.json").write_text("[1, 2]", encoding="utf-8")
        code, sent, record, _ = self.dispatch(self.pending(1))
        self.assertEqual((code, sent), (0, ["org/repo#1"]))
        self.assertEqual(self.states(record), {"org/repo#1": "dispatched"})

    def test_a_pull_request_without_a_review_dispatches_nothing(self) -> None:
        """Every dispatch names the review that requested it."""
        records = [{"pull": "org/repo#1", "head": HEAD, "state": "pending"}]
        code, sent, _, _ = self.dispatch(records)
        self.assertEqual((code, sent), (1, []))

    def test_a_pull_request_without_a_reviewed_head_dispatches_nothing(
        self,
    ) -> None:
        """The dispatch-time check needs the head the review read."""
        for head in (None, "HEAD", "a" * 39):
            records = [{"pull": "org/repo#1", "review": 501, "state": "pending"}]
            if head is not None:
                records[0]["head"] = head
            with self.subTest(head=head):
                code, sent, _, _ = self.dispatch(records)
                self.assertEqual((code, sent), (1, []))

    def test_a_delayed_retry_after_the_head_moved_sends_nothing(self) -> None:
        """An accepted dispatch left no readable record; by the retry the
        round has published a new head, so the retry sends nothing.
        """
        records = self.pending(1)
        _, sent, record, _ = self.dispatch(records)
        self.assertEqual(sent, ["org/repo#1"])
        self.assertIsNotNone(record)
        shutil.rmtree(self.tmp / "delivery")
        self.serve(
            "repos/org/repo/pulls/1",
            {
                "head": {"sha": MOVED, "ref": "code-monkey/issue-31"},
                "user": {"login": "lf-releng-code-monkey-bot[bot]"},
            },
        )
        code, sent, record, summary = self.dispatch(records)
        self.assertEqual((code, sent), (0, []))
        reason = f"moved: the head moved from {HEAD[:12]} to {MOVED[:12]}"
        self.assertEqual(
            (record or {})["deliveries"],
            [
                {
                    "pull": "org/repo#1",
                    "review": 501,
                    "state": "skipped",
                    "reason": reason,
                }
            ],
        )
        self.assertIn(f"- `org/repo#1` (review 501): skipped; {reason}", summary)
        self.assertIn("::notice::org/repo#1 skipped", self.output)

    def test_an_answered_review_is_not_sent_again(self) -> None:
        """A round footer by the author naming this review means it went."""
        self.serve(
            "repos/org/repo/pulls/1",
            {
                "head": {"sha": HEAD, "ref": "code-monkey/issue-31"},
                "user": {"login": "Lf-Releng-Code-Monkey-Bot[bot]"},
            },
        )
        footer = (
            "Round 2 summary\n\n<!-- code-monkey https://example.invalid/run"
            " proposed round=2 pr=1 antagonistic=501 -->\n"
        )
        self.serve(
            "repos/org/repo/issues/31/comments",
            [
                {"user": {"login": "someone", "type": "User"}, "body": footer},
                {
                    "user": {"login": "lf-releng-code-monkey-bot", "type": "Bot"},
                    "body": footer,
                },
            ],
        )
        code, sent, record, _ = self.dispatch(self.pending(1))
        self.assertEqual((code, sent), (0, []))
        self.assertEqual(self.states(record), {"org/repo#1": "skipped"})
        self.assertEqual(
            (record or {})["deliveries"][0]["reason"],
            "answered: issue #31 already answers review 501",
        )

    def test_other_footers_do_not_answer(self) -> None:
        """Another review, a human, another bot, a footer mid-body, or a branch
        with no Code Monkey issue: still sent.
        """
        bot = {"login": "lf-releng-code-monkey-bot[bot]", "type": "Bot"}
        tail = " proposed antagonistic={review} -->"
        cases = {
            "another review": [
                {"user": bot, "body": "<!-- code-monkey x" + tail.format(review=5011)}
            ],
            "a human": [
                {
                    "user": {"login": "lf-releng-code-monkey-bot", "type": "User"},
                    "body": "<!-- code-monkey x" + tail.format(review=501),
                }
            ],
            "another bot": [
                {
                    "user": {"login": "evil[bot]", "type": "Bot"},
                    "body": "<!-- code-monkey x" + tail.format(review=501),
                }
            ],
            "mid-body": [
                {
                    "user": bot,
                    "body": "<!-- code-monkey x" + tail.format(review=501) + "\nlater",
                }
            ],
        }
        for name, comments in cases.items():
            with self.subTest(case=name):
                self.serve(
                    "repos/org/repo/pulls/1",
                    {
                        "head": {"sha": HEAD, "ref": "code-monkey/issue-31"},
                        "user": {"login": "lf-releng-code-monkey-bot[bot]"},
                    },
                )
                self.serve("repos/org/repo/issues/31/comments", comments)
                code, sent, _, _ = self.dispatch(self.pending(1))
                self.assertEqual((code, sent), (0, ["org/repo#1"]))
        self.serve(
            "repos/org/repo/pulls/1",
            {
                "head": {"sha": HEAD, "ref": "feature"},
                "user": {"login": "lf-releng-code-monkey-bot[bot]"},
            },
        )
        code, sent, _, _ = self.dispatch(self.pending(1))
        self.assertEqual((code, sent), (0, ["org/repo#1"]))
        self.assertEqual(self.reads(), ["read-token repos/org/repo/pulls/1"])

    def test_the_check_reads_with_the_job_token_and_keeps_on_failure(
        self,
    ) -> None:
        """Every read uses the job's own token, never the dispatch token, and
        a read that fails keeps the pull request with a warning.
        """
        self.serve(
            "repos/org/repo/pulls/1",
            {
                "head": {"sha": HEAD, "ref": "code-monkey/issue-31"},
                "user": {"login": "lf-releng-code-monkey-bot[bot]"},
            },
        )
        code, sent, record, _ = self.dispatch(self.pending(1, 2))
        self.assertEqual((code, sent), (0, ["org/repo#1", "org/repo#2"]))
        self.assertEqual(
            self.reads(),
            [
                "read-token repos/org/repo/pulls/1",
                "read-token repos/org/repo/issues/31/comments?per_page=100",
                "read-token repos/org/repo/pulls/2",
            ],
        )
        self.assertEqual(
            self.states(record),
            {"org/repo#1": "dispatched", "org/repo#2": "dispatched"},
        )
        self.assertEqual(self.output.count("delivery check could not be read"), 2)

    def test_an_interrupted_checkpoint_keeps_the_last_one_whole(self) -> None:
        """A step killed while it writes a checkpoint leaves the one before it
        for the upload, so a re-run still knows what went.
        """
        code, sent, record, _ = self.dispatch(self.pending(1, 2), jq_abort_at=3)
        self.assertNotEqual(code, 0)
        self.assertEqual(sent, ["org/repo#1", "org/repo#2"])
        self.assertEqual(
            self.states(record),
            {"org/repo#1": "dispatched"},
        )


# The condition on the notices job, and through it the notify job.
NOTICES_IF = (
    "!cancelled() && inputs.mode == 'antagonistic' && !inputs.dry_run &&"
    " inputs.github_app_client_id != '' &&"
    " needs.select.outputs.gate == 'passed'"
)
LIVE_APPLY_GROUP = (
    "format('code-review-antagonistic-apply-{0}-{1}', matrix.repository, matrix.number)"
)


class NoticeContracts(ReusableWorkflowCase):
    """The review notice jobs (docs/DESIGN.md section 19.10).

    ``notices`` lists the pull requests a live antagonistic run left
    without a review, holding no App key; ``notify`` mints the apply
    job's write grants for one repository and posts one issue comment.
    Neither runs for a run whose gate did not pass.
    """

    def test_a_run_names_at_most_256_pull_requests_before_the_gate(self) -> None:
        """The bound reads the splitter's count, directly after it, in
        either mode, before the pre-flight gate and any mint.
        """
        bound = self.step("select", "Bound named pull requests")
        self.assertEqual(
            self.position("select", "Bound named pull requests"),
            self.position("select", "pulls") + 1,
        )
        self.assertNotIn("if", bound)
        self.assertEqual(
            bound["env"],
            {
                "COUNT": "${{ steps.pulls.outputs.count }}",
                "HUMAN_AUTHORS": "${{ inputs.review_human_authors }}",
                "MAX_ROUNDS": "${{ inputs.max_rounds }}",
            },
        )
        mint = self.steps("select").index(self.action("select", APP_TOKEN))
        for later in (
            self.position("select", "Require App for live runs"),
            self.position("select", "Pre-flight: workflow contracts and audit"),
            self.position("select", "gate"),
            mint,
        ):
            self.assertLess(self.position("select", "Bound named pull requests"), later)
        self.assertIn('if [ "$count" -gt 256 ]; then', flatten(bound["run"]))

    def test_gate_is_set_after_the_last_preflight_step(self) -> None:
        """``gate`` is ``passed`` only once the identity and grant checks ran."""
        identity = self.step("select", "Pre-flight: App identity and token grants")
        gate = self.step("select", "gate")
        self.assertEqual(
            self.position("select", "gate"),
            self.position("select", "Pre-flight: App identity and token grants") + 1,
        )
        self.assertEqual(gate["if"], identity["if"])
        self.assertEqual(
            flatten(gate["run"]), "echo 'gate=passed' >> \"$GITHUB_OUTPUT\""
        )
        self.assertEqual(
            self.jobs["select"]["outputs"]["gate"], "${{ steps.gate.outputs.gate }}"
        )

    def test_notices_runs_live_antagonistic_runs_past_the_gate(self) -> None:
        """After a failed or skipped review or apply job too; never in a dry
        run, the approve mode, a cancelled run or one that failed its gate.
        """
        job = self.jobs["notices"]
        self.assertEqual(job["name"], "List missing reviews")
        self.assertEqual(job["needs"], ["select", "review", "apply"])
        self.assertEqual(squash(str(job["if"])), NOTICES_IF)
        # Its GraphQL reads of each candidate need pull-requests: read.
        self.assertEqual(
            job["permissions"],
            {"actions": "read", "contents": "read", "pull-requests": "read"},
        )
        self.assertEqual(job["timeout-minutes"], 10)
        self.assertEqual(
            job["outputs"],
            {
                "count": "${{ steps.list.outputs.count }}",
                "matrix": "${{ steps.list.outputs.matrix }}",
            },
        )

    def test_notices_holds_no_app_key_and_mints_nothing(self) -> None:
        """Its reads use the job's own token."""
        self.assertEqual(self.actions("notices", APP_TOKEN), [])
        self.assertEqual(SECRET_REFERENCE.findall(dumped(self.jobs["notices"])), [])
        listing = self.step("notices", "list")
        self.assertEqual(listing["env"]["GH_TOKEN"], "${{ github.token }}")

    def test_optional_result_gather_times_out_before_notice_job(self) -> None:
        """A stalled optional fetch leaves time to list fallback notices."""
        gather = self.step("notices", "Gather verified apply results")
        self.assertEqual(gather["timeout-minutes"], 5)
        self.assertLess(
            gather["timeout-minutes"], self.jobs["notices"]["timeout-minutes"]
        )
        self.assertIs(gather["continue-on-error"], True)

    def test_notices_evidence_arrives_by_id_and_is_verified_before_use(
        self,
    ) -> None:
        """When the select job succeeded, as the report job fetches it."""
        provenance = self.step("notices", "Require trusted provenance")
        run = flatten(provenance["run"])
        self.assertIn('[[ "$ASSETS_SHA" =~ ^[0-9a-f]{40}$ ]]', run)
        self.assertIn('if [ "$SELECTED" = success ]; then', run)
        self.assertIn('[[ "$EVIDENCE_ID" =~ ^[1-9][0-9]*$ ]]', run)
        self.assertEqual(provenance["env"]["SELECTED"], "${{ needs.select.result }}")
        checkout = self.action("notices", CHECKOUT)
        self.assertEqual(
            checkout["with"]["ref"], "${{ needs.select.outputs.assets_sha }}"
        )
        download = self.action("notices", DOWNLOAD)
        verify = self.step("notices", "Verify evidence bytes")
        for step in (download, verify):
            with self.subTest(step=step["name"]):
                self.assertEqual(step["if"], "needs.select.result == 'success'")
        self.assertEqual(
            download["with"]["artifact-ids"], "${{ needs.select.outputs.evidence_id }}"
        )
        run = flatten(verify["run"])
        self.assertIn('--expect "selection.json=$SELECTION_SHA"', run)
        self.assertIn('--expect "ledger.json=$LEDGER_SHA"', run)
        order = [
            self.position("notices", "Require trusted provenance"),
            self.steps("notices").index(checkout),
            self.steps("notices").index(download),
            self.position("notices", "Verify evidence bytes"),
            self.position("notices", "Gather verified apply results"),
            self.position("notices", "list"),
        ]
        self.assertEqual(order, sorted(order))
        results = self.step("notices", "Gather verified apply results")
        self.assertEqual(results["if"], "needs.select.result == 'success'")
        self.assertIs(results["continue-on-error"], True)
        self.assertEqual(results["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn("review-assets/scripts/result_fetch.py", flatten(results["run"]))
        self.assertIn(
            "--selection evidence/selection.json --output results",
            flatten(results["run"]),
        )

    def test_notices_lists_page_0_from_the_selection_or_the_input(self) -> None:
        """The verified selection when select succeeded, the run's input when
        not; no ``--page``, and more than one page fails the step.
        """
        listing = self.step("notices", "list")
        self.assertEqual(listing["name"], "List missing reviews")
        self.assertEqual(listing["env"]["SELECTED"], "${{ needs.select.result }}")
        run = flatten(listing["run"])
        self.assertIn(
            'python3 review-assets/scripts/review_notice.py list --org "$ORG"'
            " --bot-authors-file review-assets/config/antagonistic-authors.txt",
            run,
        )
        self.assertIn("source=(--selection evidence/selection.json)", run)
        self.assertIn('source=(--pull-requests "$PULL_REQUESTS")', run)
        self.assertIn("results=(--results results)", run)
        self.assertIn('"${results[@]}"', run)
        self.assertNotIn("--page", run)
        self.assertIn('if [ "$pages" -gt 1 ]; then', run)

    def test_notify_runs_one_leg_per_listed_notice(self) -> None:
        """Gated on the list, so on the gate; one leg per entry, none fail-fast."""
        job = self.jobs["notify"]
        self.assertEqual(job["name"], "Notify (${{ matrix.key }})")
        self.assertEqual(job["needs"], ["select", "notices"])
        self.assertEqual(
            squash(str(job["if"])),
            "!cancelled() && needs.notices.result == 'success' &&"
            " needs.notices.outputs.count != '' &&"
            " needs.notices.outputs.count != '0'",
        )
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertEqual(job["timeout-minutes"], 10)
        self.assertIs(job["strategy"]["fail-fast"], False)
        self.assertEqual(
            job["strategy"]["matrix"], "${{ fromJSON(needs.notices.outputs.matrix) }}"
        )

    def test_notify_shares_the_apply_jobs_per_pull_request_group(self) -> None:
        """A notice waits for another run's review of the same pull request."""
        concurrency = self.jobs["notify"]["concurrency"]
        self.assertEqual(
            squash(str(concurrency["group"])), f"${{{{ {LIVE_APPLY_GROUP} }}}}"
        )
        self.assertIn(
            LIVE_APPLY_GROUP, squash(str(self.jobs["apply"]["concurrency"]["group"]))
        )
        self.assertIs(concurrency["cancel-in-progress"], False)
        self.assertEqual(concurrency["queue"], "max")

    def test_notify_checks_the_matrix_before_the_mint(self) -> None:
        """Every matrix value by shape, the owner against the trusted org."""
        provenance = self.step("notify", "Require trusted provenance")
        self.assertEqual(provenance["env"]["ORG"], "${{ inputs.org }}")
        for value in (
            "key",
            "repository",
            "repo_name",
            "number",
            "head_sha",
            "reason",
            "model",
        ):
            with self.subTest(value=value):
                self.assertIn(f"${{{{ matrix.{value} }}}}", provenance["env"].values())
        self.assertIn('[ "${owner,,}" = "${ORG,,}" ]', flatten(provenance["run"]))
        self.assertIn(
            'if [ "$REASON" = model_unavailable ]; then', flatten(provenance["run"])
        )
        self.assertLess(
            self.position("notify", "Require trusted provenance"),
            self.position("notify", "notice-token"),
        )

    def test_notify_checks_the_identity_before_the_write(self) -> None:
        """The minted slug meets the mode's App config before the post."""
        identity = self.step("notify", "Pre-flight: notice token identity")
        self.assertEqual(
            identity["env"],
            {
                "MINTED_SLUG": "${{ steps.notice-token.outputs.app-slug }}",
                "BOT_CONFIG": "${{ needs.select.outputs.bot_config }}",
            },
        )
        self.assertIn(
            'preflight.py identity --config "review-assets/$BOT_CONFIG"'
            ' --minted-slug "$MINTED_SLUG"',
            flatten(identity["run"]),
        )
        order = [
            self.position("notify", "notice-token"),
            self.position("notify", "Pre-flight: notice token identity"),
            self.position("notify", "Post the notice"),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(self.actions("notify", APP_TOKEN)), 1)

    def test_the_post_step_alone_holds_the_token(self) -> None:
        """It posts with the matrix values, the minted slug and the run."""
        post = self.step("notify", "Post the notice")
        holders = [
            step.get("name")
            for step in self.steps("notify")
            if "steps.notice-token.outputs.token" in dumped(step)
        ]
        self.assertEqual(holders, ["Post the notice"])
        self.assertEqual(
            post["env"]["GH_TOKEN"], "${{ steps.notice-token.outputs.token }}"
        )
        self.assertEqual(
            post["env"]["BOT_SLUG"], "${{ steps.notice-token.outputs.app-slug }}"
        )
        self.assertEqual(post["env"]["MODEL"], "${{ matrix.model }}")
        self.assertEqual(post["env"]["WORKFLOW_REPOSITORY"], "${{ github.repository }}")
        self.assertEqual(
            post["env"]["RUN_URL"],
            "${{ github.server_url }}/${{ github.repository }}"
            "/actions/runs/${{ github.run_id }}",
        )
        self.assertNotIn("${{", post["run"])
        self.assertIn(
            "python3 review-assets/scripts/review_notice.py post"
            ' --repository "$REPOSITORY" --number "$NUMBER"'
            ' --head "$HEAD_SHA" --reason "$REASON" --model "$MODEL"'
            ' --bot-slug "$BOT_SLUG"'
            " --bot-authors-file review-assets/config/antagonistic-authors.txt"
            ' --run-id "$RUN_ID" --run-url "$RUN_URL"'
            ' --workflow-repository "$WORKFLOW_REPOSITORY"'
            ' --summary "$GITHUB_STEP_SUMMARY"',
            flatten(post["run"]),
        )

    def test_the_app_key_reaches_select_apply_notify_and_acknowledge_alone(
        self,
    ) -> None:
        """No other job names the key."""
        holders = {
            job
            for job, body in self.jobs.items()
            if "secrets.github_app_private_key" in dumped(body)
        }
        self.assertEqual(holders, {"select", "apply", "notify", "acknowledge"})


ACK_IF = (
    "inputs.mode == 'antagonistic' && !inputs.dry_run &&"
    " needs.select.outputs.gate == 'passed' &&"
    " needs.select.outputs.run_agent == 'true'"
)


class AcknowledgeContracts(ReusableWorkflowCase):
    """The acknowledgement job (docs/DESIGN.md section 19.11).

    ``acknowledge`` mints the apply job's write grants for one selected
    pull request and posts one issue comment before the review session
    starts. Only live antagonistic runs past the gate run it, and its
    result never decides whether the review runs.
    """

    def test_acknowledge_runs_live_antagonistic_runs_past_the_gate(self) -> None:
        """One leg per selected pull request, none fail-fast."""
        job = self.jobs["acknowledge"]
        self.assertEqual(job["name"], "Acknowledge (${{ matrix.key }})")
        self.assertEqual(job["needs"], "select")
        self.assertEqual(squash(str(job["if"])), ACK_IF)
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertEqual(job["timeout-minutes"], 10)
        self.assertIs(job["strategy"]["fail-fast"], False)
        self.assertEqual(
            job["strategy"]["matrix"], "${{ fromJSON(needs.select.outputs.matrix) }}"
        )

    def test_acknowledge_shares_the_apply_jobs_per_pull_request_group(
        self,
    ) -> None:
        """An acknowledgement waits for another run's write to the same
        pull request.
        """
        concurrency = self.jobs["acknowledge"]["concurrency"]
        self.assertEqual(
            squash(str(concurrency["group"])), f"${{{{ {LIVE_APPLY_GROUP} }}}}"
        )
        self.assertIs(concurrency["cancel-in-progress"], False)
        self.assertEqual(concurrency["queue"], "max")

    def test_review_waits_for_acknowledge_whatever_its_result(self) -> None:
        """A skipped or failed acknowledgement costs no review."""
        review = self.jobs["review"]
        self.assertEqual(review["needs"], ["select", "acknowledge"])
        condition = squash(str(review["if"]))
        self.assertEqual(
            condition,
            "!cancelled() && needs.select.result == 'success' &&"
            " needs.select.outputs.run_agent == 'true'",
        )
        self.assertNotIn("needs.acknowledge", dumped(review))
        self.assertEqual(self.actions("review", APP_TOKEN), [])
        self.assertNotIn("secrets.github_app_private_key", dumped(review))

    def test_acknowledge_checks_the_matrix_before_the_mint(self) -> None:
        """Every matrix value by shape, the owner against the trusted org."""
        provenance = self.step("acknowledge", "Require trusted provenance")
        self.assertEqual(provenance["env"]["ORG"], "${{ inputs.org }}")
        for value in (
            "key",
            "repository",
            "repo_name",
            "number",
            "head_sha",
            "head_repository",
        ):
            with self.subTest(value=value):
                self.assertIn(f"${{{{ matrix.{value} }}}}", provenance["env"].values())
        self.assertIn('[ "${owner,,}" = "${ORG,,}" ]', flatten(provenance["run"]))
        self.assertLess(
            self.position("acknowledge", "Require trusted provenance"),
            self.position("acknowledge", "ack-token"),
        )
        checkout = self.action("acknowledge", CHECKOUT)
        self.assertEqual(
            checkout["with"]["ref"], "${{ needs.select.outputs.assets_sha }}"
        )
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_acknowledge_checks_the_identity_before_the_write(self) -> None:
        """The minted slug meets the mode's App config before the post."""
        identity = self.step(
            "acknowledge", "Pre-flight: acknowledgement token identity"
        )
        self.assertEqual(
            identity["env"],
            {
                "MINTED_SLUG": "${{ steps.ack-token.outputs.app-slug }}",
                "BOT_CONFIG": "${{ needs.select.outputs.bot_config }}",
            },
        )
        self.assertIn(
            'preflight.py identity --config "review-assets/$BOT_CONFIG"'
            ' --minted-slug "$MINTED_SLUG"',
            flatten(identity["run"]),
        )
        order = [
            self.position("acknowledge", "ack-token"),
            self.position("acknowledge", "Pre-flight: acknowledgement token identity"),
            self.position("acknowledge", "Post the acknowledgement"),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(self.actions("acknowledge", APP_TOKEN)), 1)

    def test_the_acknowledgement_post_step_alone_holds_the_token(self) -> None:
        """It posts with the matrix values, the minted slug and the run."""
        post = self.step("acknowledge", "Post the acknowledgement")
        holders = [
            step.get("name")
            for step in self.steps("acknowledge")
            if "steps.ack-token.outputs.token" in dumped(step)
        ]
        self.assertEqual(holders, ["Post the acknowledgement"])
        self.assertEqual(
            post["env"]["GH_TOKEN"], "${{ steps.ack-token.outputs.token }}"
        )
        self.assertEqual(
            post["env"]["BOT_SLUG"], "${{ steps.ack-token.outputs.app-slug }}"
        )
        self.assertEqual(post["env"]["RUN_ID"], "${{ github.run_id }}")
        self.assertEqual(post["env"]["WORKFLOW_REPOSITORY"], "${{ github.repository }}")
        self.assertEqual(
            post["env"]["RUN_URL"],
            "${{ github.server_url }}/${{ github.repository }}"
            "/actions/runs/${{ github.run_id }}",
        )
        self.assertNotIn("${{", post["run"])
        self.assertEqual(
            flatten(post["run"]),
            "python3 review-assets/scripts/review_ack.py post"
            ' --repository "$REPOSITORY" --number "$NUMBER"'
            ' --head "$HEAD_SHA" --bot-slug "$BOT_SLUG"'
            ' --run-id "$RUN_ID" --run-url "$RUN_URL" --org "$ORG"'
            ' --workflow-repository "$WORKFLOW_REPOSITORY"'
            ' --summary "$GITHUB_STEP_SUMMARY"',
        )


FAKE_PYTHON = """#!/bin/bash
printf '%s\\n' "$@" > "$PYTHON_ARGS"
printf '%s' "$NOTICE_OUTPUT"
"""


class NoticeRuns(ReusableWorkflowCase):
    """Run the bound and the notice list's page check under bash."""

    def setUp(self) -> None:
        """A scratch directory with a fake ``python3`` on ``PATH``."""
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        python = bin_dir / "python3"
        python.write_text(FAKE_PYTHON, encoding="utf-8")
        python.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        self.output = self.tmp / "output"

    def run_step(self, job: str, name: str, env: dict[str, str]) -> int:
        """Run one step's script as Actions does; its exit code."""
        script = self.tmp / "step.sh"
        script.write_text(self.step(job, name)["run"], encoding="utf-8")
        self.output.write_text("", encoding="utf-8")
        done = subprocess.run(
            ["bash", "-eo", "pipefail", str(script)],
            cwd=self.tmp,
            env={
                "PATH": self.path,
                "GITHUB_OUTPUT": str(self.output),
                "PYTHON_ARGS": str(self.tmp / "arguments"),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.log = done.stdout + done.stderr
        return done.returncode

    def bound(self, count: str) -> int:
        """Run the select job's bound with the splitter's ``count``."""
        return self.run_step("select", "Bound named pull requests", {"COUNT": count})

    def listing(self, pages: str, selected: str = "success") -> int:
        """Run the notice list with a fake list printing ``pages``."""
        printed = f'count=0\npages={pages}\nmatrix={{"include":[]}}\n'
        return self.run_step(
            "notices",
            "list",
            {
                "ORG": "org",
                "SELECTED": selected,
                "PULL_REQUESTS": "repo#1 repo#2",
                "NOTICE_OUTPUT": printed,
            },
        )

    def test_the_bound_passes_256_and_an_empty_list(self) -> None:
        """256 is the most a matrix runs; no named pull request is a scan."""
        for count in ("256", "1", "0", ""):
            with self.subTest(count=count):
                self.assertEqual(self.bound(count), 0, self.log)

    def test_the_bound_refuses_257(self) -> None:
        """One more than a matrix runs fails the select job."""
        self.assertNotEqual(self.bound("257"), 0)
        self.assertIn("at most 256 pull requests, not 257", self.log)

    def test_one_page_publishes_its_outputs(self) -> None:
        """Page 0 of at most one page reaches the job outputs."""
        for pages in ("0", "1"):
            with self.subTest(pages=pages):
                self.assertEqual(self.listing(pages), 0, self.log)
                self.assertIn(f"pages={pages}", self.output.read_text(encoding="utf-8"))

    def test_more_than_one_page_fails_loudly(self) -> None:
        """A broken bound fails the job rather than drop a page."""
        self.assertNotEqual(self.listing("2"), 0)
        self.assertIn("notices fill 2 pages", self.log)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "")

    def test_each_source_reaches_the_list(self) -> None:
        """The selection after a select job that succeeded, else the input."""
        self.assertEqual(self.listing("1"), 0, self.log)
        arguments = (self.tmp / "arguments").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            arguments[-4:],
            ["--selection", "evidence/selection.json", "--results", "results"],
        )
        self.assertEqual(self.listing("1", selected="failure"), 0, self.log)
        arguments = (self.tmp / "arguments").read_text(encoding="utf-8").splitlines()
        self.assertEqual(arguments[-2:], ["--pull-requests", "repo#1 repo#2"])


HUMAN_INPUT = "review_human_authors"


def load_workflow(path: Path) -> dict[str | bool, Any]:
    """Parse one workflow file."""
    return cast(dict[str | bool, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


class SelectStepCase(ReusableWorkflowCase):
    """Runs one select-job step's script under bash."""

    def run_step(self, name: str, env: dict[str, str]) -> tuple[int, str]:
        """Run one select-job step under bash; its exit code and output."""
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "step.sh"
            script.write_text(self.step("select", name)["run"])
            output = Path(tmp) / "output"
            output.write_text("", encoding="utf-8")
            done = subprocess.run(
                ["bash", "-eo", "pipefail", str(script)],
                cwd=tmp,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "GITHUB_OUTPUT": str(output),
                    **env,
                },
                capture_output=True,
                text=True,
                check=False,
            )
        return done.returncode, done.stdout + done.stderr


class HumanAuthorContracts(SelectStepCase):
    """The antagonistic opt-in for maintainers' pull requests (section 19.2)."""

    def check(self, mode: str, human: str) -> tuple[int, str]:
        """Run the input check for one mode and opt-in value."""
        return self.run_step(
            "Check inputs",
            {
                "MAX_PRS": "20",
                "STALE_MINUTES": "8",
                "MAX_RUNTIME": "20",
                "MAX_AGENTS": "5",
                "MODEL": "claude-opus-5.5",
                "REASONING_EFFORT": "",
                "MAX_AI_CREDITS": "",
                "MODE": mode,
                "APPROVE_TIERS": "none",
                "HUMAN_AUTHORS": human,
            },
        )

    def bound(self, human: str, count: str) -> tuple[int, str]:
        """Run the named pull request bound for one opt-in value and count."""
        return self.run_step(
            "Bound named pull requests", {"HUMAN_AUTHORS": human, "COUNT": count}
        )

    def test_the_input_is_a_boolean_off_by_default(self) -> None:
        """Declared on the reusable workflow, false unless a caller asks."""
        declared = self.triggers["workflow_call"]["inputs"][HUMAN_INPUT]
        self.assertEqual(declared["type"], "boolean")
        self.assertIs(declared["default"], False)

    def test_the_checks_read_the_input(self) -> None:
        """The mode check and the named-list bound both see the input."""
        for name in ("Check inputs", "Bound named pull requests"):
            with self.subTest(step=name):
                env = self.step("select", name)["env"]
                self.assertEqual(
                    env["HUMAN_AUTHORS"], f"${{{{ inputs.{HUMAN_INPUT} }}}}"
                )

    def test_the_check_refuses_the_approve_mode(self) -> None:
        """True in the approve mode fails before the App key is used."""
        code, output = self.check("approve", "true")
        self.assertNotEqual(code, 0)
        self.assertIn("needs the antagonistic mode", output)
        for mode, human in (
            ("antagonistic", "true"),
            ("antagonistic", "false"),
            ("approve", "false"),
        ):
            with self.subTest(mode=mode, human=human):
                code, output = self.check(mode, human)
                self.assertEqual(code, 0, output)

    def test_the_bound_refuses_a_scan(self) -> None:
        """True with no named pull request fails; a named one passes."""
        code, output = self.bound("true", "0")
        self.assertNotEqual(code, 0)
        self.assertIn("needs named pull_requests", output)
        for human, count in (("true", "1"), ("false", "0")):
            with self.subTest(human=human, count=count):
                code, output = self.bound(human, count)
                self.assertEqual(code, 0, output)

    def test_the_selection_receives_the_input(self) -> None:
        """The select step passes the flag only when the input is true."""
        select = self.step("select", "Select pull requests")
        self.assertEqual(
            select["env"]["HUMAN_AUTHORS"], f"${{{{ inputs.{HUMAN_INPUT} }}}}"
        )
        self.assertIn(
            'if [ "$HUMAN_AUTHORS" = true ]; then extra+=(--review-human-authors) fi',
            flatten(select["run"]),
        )

    def test_the_antagonistic_form_offers_it_and_a_schedule_passes_false(
        self,
    ) -> None:
        """A dispatch forwards the operator's choice; a schedule never asks."""
        caller = load_workflow(ANTAGONISTIC)
        form = caller[TRIGGERS]["workflow_dispatch"]["inputs"][HUMAN_INPUT]
        self.assertEqual(form["type"], "boolean")
        self.assertIs(form["default"], False)
        self.assertEqual(
            squash(str(caller["jobs"]["code-review"]["with"][HUMAN_INPUT])),
            "${{ github.event_name == 'workflow_dispatch'"
            f" && inputs.{HUMAN_INPUT} || false }}}}",
        )

    def test_testing_forwards_it_in_the_antagonistic_mode_alone(self) -> None:
        """The manual dry run offers it; the plumbing legs never pass it."""
        testing = load_workflow(TESTING)
        form = testing[TRIGGERS]["workflow_dispatch"]["inputs"][HUMAN_INPUT]
        self.assertEqual(form["type"], "boolean")
        self.assertIs(form["default"], False)
        self.assertEqual(
            squash(str(testing["jobs"]["dry-run"]["with"][HUMAN_INPUT])),
            "${{ inputs.mode == 'antagonistic'"
            f" && inputs.{HUMAN_INPUT} || false }}}}",
        )
        self.assertNotIn(HUMAN_INPUT, testing["jobs"]["plumbing"]["with"])

    def test_the_approving_caller_never_passes_it(self) -> None:
        """The approve mode ignores the input, and its caller leaves it out."""
        cron = load_workflow(CRON)
        self.assertNotIn(HUMAN_INPUT, cron[TRIGGERS]["workflow_dispatch"]["inputs"])
        self.assertNotIn(HUMAN_INPUT, cron["jobs"]["code-review"]["with"])


class MaxRoundsContracts(SelectStepCase):
    """A dispatch's round cap for named pull requests (section 19.9)."""

    def check(self, mode: str, rounds: str) -> tuple[int, str]:
        """Run the input check for one mode and round cap."""
        return self.run_step(
            "Check inputs",
            {
                "MAX_PRS": "20",
                "STALE_MINUTES": "8",
                "MAX_RUNTIME": "20",
                "MAX_AGENTS": "5",
                "MODEL": "claude-opus-5.5",
                "REASONING_EFFORT": "",
                "MAX_AI_CREDITS": "",
                "MODE": mode,
                "APPROVE_TIERS": "none",
                "HUMAN_AUTHORS": "false",
                "MAX_ROUNDS": rounds,
            },
        )

    def bound(self, rounds: str, count: str) -> tuple[int, str]:
        """Run the named pull request bound for one round cap and count."""
        return self.run_step(
            "Bound named pull requests",
            {"HUMAN_AUTHORS": "false", "MAX_ROUNDS": rounds, "COUNT": count},
        )

    def test_both_workflows_declare_it_empty_by_default(self) -> None:
        """A string input, empty unless a dispatch sets it."""
        caller = load_workflow(ANTAGONISTIC)
        for declared in (
            self.triggers["workflow_call"]["inputs"]["max_rounds"],
            caller[TRIGGERS]["workflow_dispatch"]["inputs"]["max_rounds"],
        ):
            self.assertEqual(declared["type"], "string")
            self.assertEqual(declared["default"], "")

    def test_a_schedule_passes_it_empty(self) -> None:
        """The caller forwards a dispatch's value and nothing on a schedule."""
        caller = load_workflow(ANTAGONISTIC)
        self.assertEqual(
            squash(str(caller["jobs"]["code-review"]["with"]["max_rounds"])),
            "${{ github.event_name == 'workflow_dispatch'"
            " && inputs.max_rounds || '' }}",
        )

    def test_the_check_accepts_empty_zero_and_1_to_999(self) -> None:
        """The antagonistic mode takes each well-formed value."""
        for rounds in ("", "0", "1", "5", "10", "999"):
            with self.subTest(rounds=rounds):
                code, output = self.check("antagonistic", rounds)
                self.assertEqual(code, 0, output)

    def test_the_check_refuses_a_malformed_value(self) -> None:
        """A leading zero, a sign, four digits or text fails before any mint."""
        for rounds in ("00", "05", "-1", "1000", "abc", " 5", "5 ", "1.5"):
            with self.subTest(rounds=rounds):
                code, output = self.check("antagonistic", rounds)
                self.assertNotEqual(code, 0)
                self.assertIn("max_rounds must be empty, 0 or 1-999", output)

    def test_the_check_refuses_the_approve_mode(self) -> None:
        """Any value in the approve mode fails; empty passes."""
        code, output = self.check("approve", "5")
        self.assertNotEqual(code, 0)
        self.assertIn("max_rounds needs the antagonistic mode", output)
        code, output = self.check("approve", "")
        self.assertEqual(code, 0, output)

    def test_the_bound_refuses_a_scan(self) -> None:
        """A value with no named pull request fails; a named one passes."""
        for rounds in ("0", "5"):
            with self.subTest(rounds=rounds):
                code, output = self.bound(rounds, "0")
                self.assertNotEqual(code, 0)
                self.assertIn("max_rounds needs named pull_requests", output)
        for rounds, count in (("5", "1"), ("", "0")):
            with self.subTest(rounds=rounds, count=count):
                code, output = self.bound(rounds, count)
                self.assertEqual(code, 0, output)

    def test_the_value_reaches_the_selection_through_env(self) -> None:
        """Every step that reads it does so from env, never inline."""
        expected = "${{ inputs.max_rounds }}"
        for name in (
            "Check inputs",
            "Bound named pull requests",
            "Select pull requests",
        ):
            with self.subTest(step=name):
                step = self.step("select", name)
                self.assertEqual(step["env"]["MAX_ROUNDS"], expected)
                self.assertNotIn("inputs.max_rounds", step["run"])
        self.assertIn(
            '--max-rounds "$MAX_ROUNDS"',
            flatten(self.step("select", "Select pull requests")["run"]),
        )


class CommentPathContracts(unittest.TestCase):
    """A lexical tripwire over the antagonistic apply path.

    It scans the string literals of the modules the path owns for the
    two review events it must never send, and their imports for the
    approving applier. It catches an honest mistake, not a determined
    one: a split or computed string passes, and the other modules the
    applier loads are not scanned. The enforcement is behavioural: the
    applier's ``post`` refuses any event but COMMENT at the call, and
    ``test_comment_review`` asserts COMMENT on every write it sees.
    """

    def test_no_other_review_event_in_the_comment_path(self) -> None:
        """Neither APPROVE nor REQUEST_CHANGES is a string in those modules."""
        for name in COMMENT_PATH:
            constants = string_constants(module_tree(name))
            for event in FORBIDDEN_EVENTS:
                with self.subTest(module=name, event=event):
                    self.assertFalse(any(event in text for text in constants))

    def test_the_comment_path_never_imports_the_approver(self) -> None:
        """apply_review, which approves, stays out of the comment path."""
        for name in COMMENT_PATH:
            with self.subTest(module=name):
                self.assertNotIn("apply_review", imported_modules(module_tree(name)))

    def test_the_one_event_is_comment(self) -> None:
        """comment_review names COMMENT as its event and posts no other."""
        tree = module_tree("comment_review")
        events = [
            node.value.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "EVENT"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
        ]
        self.assertEqual(events, ["COMMENT"])


class SetupUvContracts(unittest.TestCase):
    """No uv step runs a Python the workspace or the job's environment chose."""

    UV_WORKFLOWS = (REUSABLE, TESTING, DOCUMENTATION)

    def uv_jobs(self) -> list[tuple[str, str, list[dict[str, Any]]]]:
        """Every job, by workflow, whose steps set up uv."""
        found: list[tuple[str, str, list[dict[str, Any]]]] = []
        for path in self.UV_WORKFLOWS:
            for job, body in load_jobs(path).items():
                steps = cast(list[dict[str, Any]], body.get("steps", []))
                if any(is_action(step, SETUP_UV) for step in steps):
                    found.append((path.name, job, steps))
        return found

    def test_every_setup_uv_step_refuses_the_interpreter_lookup(self) -> None:
        """Every setup-uv step runs in the runner's temp directory, lookup off."""
        for path in self.UV_WORKFLOWS:
            setups = [
                (job, step)
                for job, body in load_jobs(path).items()
                for step in cast(list[dict[str, Any]], body.get("steps", []))
                if is_action(step, SETUP_UV)
            ]
            with self.subTest(workflow=path.name):
                self.assertTrue(setups)
            for job, step in setups:
                with self.subTest(workflow=path.name, job=job):
                    self.assertEqual(step.get("id"), SETUP_UV_ID)
                    self.assertEqual(step.get("with"), SETUP_UV_WITH)
                    self.assertEqual(step.get("env"), SETUP_UV_ENV)

    def test_every_uv_job_installs_the_select_jobs_python(self) -> None:
        """Each uv job installs its interpreter exactly as the select job does."""
        select = cast(list[dict[str, Any]], load_jobs(REUSABLE)["select"]["steps"])
        reference = next(s for s in select if s.get("name") == INSTALL_PYTHON)
        for workflow, job, steps in self.uv_jobs():
            with self.subTest(workflow=workflow, job=job):
                installs = [s for s in steps if s.get("name") == INSTALL_PYTHON]
                self.assertEqual(installs, [reference])
                setup = next(i for i, s in enumerate(steps) if is_action(s, SETUP_UV))
                self.assertEqual(steps.index(installs[0]), setup + 1)

    def test_every_uv_call_names_the_trusted_python(self) -> None:
        """uv runs by path, and each call that picks a Python names the trusted one."""
        for workflow, job, steps in self.uv_jobs():
            for step in steps:
                name = step.get("name")
                if "run" not in step or name == ISOLATION_CONTROL:
                    continue
                env = cast(dict[str, Any], step.get("env", {}))
                for line in script_lines(str(step["run"])):
                    with self.subTest(workflow=workflow, job=job, line=line):
                        self.assertNotRegex(line, UV_BARE)
                        for call in UV_CALL.finditer(line):
                            self.assertEqual(env.get("UV"), UV_PATH)
                            command = call.group(1)
                            if command == "python":
                                self.assertEqual(name, INSTALL_PYTHON)
                                self.assertIn('env -i "${clean[@]}" "$UV"', line)
                                self.assertNotIn("--system", line)
                                continue
                            self.assertIn(command, UV_GUARDED)
                            self.assertRegex(line[call.end() :], UV_TRUSTED_PYTHON)
                        if "$PYTHON" in line:
                            self.assertEqual(env.get("PYTHON"), PYTHON_PATH)


if __name__ == "__main__":
    unittest.main()
