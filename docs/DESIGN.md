<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 The Linux Foundation
-->

# Design: Scheduled AI Review of Pull Requests

Status: **implemented and live** (§15). The workflow, scripts and
offline tests exist. The schedule runs live with `dry_run: false`.
The antagonistic mode (§19) shares the pipeline and has its own
caller, App and rollout (§19.8).

This document reuses the architecture, vocabulary and lessons of
[`github-issues-triage`](https://github.com/lfreleng-actions/github-issues-triage)
and
[`github-code-monkey`](https://github.com/lfreleng-actions/github-code-monkey).
Where this design departs from those, the text says why. The
operator's guide lives in [`setup/README.md`](setup/README.md).

## 1. Problem Statement

The `lfreleng-actions` organisation receives a steady flow of small
pull requests from its own members: version pins, documentation,
lockfile refreshes, one-line workflow fixes. Each needs an approving
review before the branch ruleset lets it merge, and the approval
costs a RelEng member a context switch that the change itself does
not warrant. Reviews queue, authors wait, and the backlog of pull
requests that *do* need a careful read grows harder to see among
those that do not.

Thanh Ha ran a manual procedure to thin this queue: a script on his
laptop, under his own identity, that listed open pull requests and
filed a "Review needed" issue in a personal repository for each one
that looked ready. The procedure proved the idea and exposed its
limits. It depended on one person's laptop and credentials; it
produced notification issues nobody else watched; and it had no
memory beyond those issues, so the same pull request surfaced on
every pass.

## 2. Goal

The pipeline runs in one of two modes, chosen by the caller. They
share every trust property, and differ in whose pull requests they
read and in what they write:

- **approve**: human-authored pull requests; the trusted job may
  approve. This document describes it throughout, except §19.
- **antagonistic**: pull requests opened by the bots
  `config/antagonistic-authors.txt` lists; the trusted job may post
  one comment review, and never approves. A live run posts one
  acknowledgement comment on each pull request it takes for review
  (§19.11) and one notice comment on each pull request it left
  without a review (§19.10).

In the approve mode, review open, human-authored, non-draft pull
requests across the
organisation with a Copilot CLI agent every three hours on weekdays
and twice a day at weekends. Approve the ones a deterministic check
confirms as trivial and the ones a full review finds low risk.
Report everything else to a human through the run report, and write
nothing to a pull request other than that one approval.

Each approval:

- comes from the **LF/RelEng Code Review Bot** App identity, not
  from a person, and says so in its body;
- counts towards the required review under the organisation's
  branch ruleset, which is the intended effect;
- names the model, the run and the summary the agent wrote, with
  every `@` encoded so the body can never mention anyone;
- lands on the head commit the agent reviewed and no other, after
  a trusted job has re-read the pull request and found it unchanged.

The measure of success is a queue in which every open pull request
either carries a bot approval a maintainer can merge on sight, or
appears in the run report with the agent's findings for a human to
weigh.

### Non-goals

- **Feedback on human pull requests.** The approve mode never
  comments, never requests changes and never dismisses a review. A
  `needs-human` verdict reaches people through the run report and
  nowhere else. The antagonistic mode comments on bot pull requests
  alone (§19).
- **Approving bot-authored pull requests.** Dependabot,
  pre-commit.ci and Code Monkey pull requests stay out of the approve
  mode. `dependamerge` and human review handle them, and an App
  approving another App's work would defeat the ruleset's purpose.
  The antagonistic mode reviews some of them and still approves
  none.
- **Notification issues.** The manual procedure's "Review needed"
  issues have no successor. The ledger (§6) replaces them as memory; a
  supplemental channel is a later capability (§16).
- **Other engines.** Copilot CLI is the single harness, as in Code
  Monkey.
- **Private repositories.** The estate is public; the review job
  checks out the head with no credential and relies on that.

## 3. Relationship to Issues Triage and Code Monkey

Inherited without change: the trusted / untrusted / trusted job
layout; artifact retrieval by producer ID and trusted SHA-256
digest, never by name alone; a per-invocation namespace of
`run-attempt-uuid`; the `github_pat_` guard on the model token;
harden-runner with the organisation allow-list in block mode for
trusted jobs; bounded artifact extraction before any read;
scratch cleanup by plain deletion under `continue-on-error`.

Shared credentials: this workflow reuses the triage App rather than
adding a third one (§10.1). The App gains pull request, checks and
commit status permissions; its issue permissions stay for triage.

Shared code: the organisation's `bots-template` repository holds
the pattern every bot starts from, and five of this repository's
modules (`bot_github.py`, `bot_evidence.py`, `artifact_fetch.py`,
`preflight.py`, `ledger.py`) are verbatim copies of its (§14).

Three departures:

- **The untrusted job produces a verdict, not labels or commits.**
  Triage's agent emits label proposals; Code Monkey's emits a git
  bundle. This agent emits one JSON block naming a tier. The trusted
  apply job corroborates the tier against the diff itself before it
  acts, because a tier is a claim and the diff is evidence.
- **A matrix of pull requests, each with its own apply job.** Triage
  applies one packet; this workflow runs one review session and one
  apply job per pull request, so a session that fails or runs long
  costs its own entry alone.
- **Run-to-run memory in an artifact.** Neither sibling needs to
  remember what it did: triage's labels and Code Monkey's branches
  live on GitHub. An assessment that ends in `needs-human` leaves no
  trace on the pull request, so this workflow carries a ledger
  forward between runs (§6).

## 4. Architecture

```text
select (trusted)        review (untrusted, matrix)   apply (trusted, matrix)
  App read token          model PAT, no App            verify evidence
  prior ledger            checkout head, no creds      bounded session fetch
  scan + filter           Copilot CLI session          offline check + vetoes
  selection.json          one JSON verdict block       live re-read, APPROVE
  ID + digests ------->   session artifact --------->  result.json
                                                            |
                                            report (trusted) <--+
                                              report.md/json, ledger
```

The **select** job holds the App key, mints a read token,
fetches the prior ledger, enumerates and filters pull requests, and
publishes `selection.json` plus a matrix. Its artifact ID and the
SHA-256 digests of `selection.json` and `ledger.json` become job
outputs, which is how every later job knows it reads the bytes the
trusted job wrote.

The **review** job runs once per matrix entry. It verifies the
evidence, checks out the pull request's head commit without
credentials, writes the per-pull-request packet and the prompt, and
runs Copilot CLI with shell tools that read. It holds the model
credential and nothing else. Its output is a session artifact: the
share summary ending in a verdict block, the usage file, the prompt
and the CLI logs.

The **apply** job runs once per matrix entry after the review job
settles, including after a failed entry. It verifies the evidence
again, fetches the session through a bounded extractor, runs the
offline check, and on the live path mints a `pull-requests: write`
token for that one repository and submits the approval, or in the
antagonistic mode the comment review (§19.5). Every path ends in a
typed `result.json`.

In the antagonistic mode one **outcomes** job runs between the two,
once every review entry ends. It lists the run's jobs once and hands
the apply matrix a map from each key to its leg's session outcome
(§18.5).

In a live antagonistic run past its gate, one trusted
**acknowledge** job runs between select and review, once per
selected pull request. It mints the apply job's write grants for that
one repository and posts one acknowledgement comment before the
session starts (§19.11). The review job waits for it whatever its
result.

In a live antagonistic run two more trusted jobs follow apply. The
**notices** job lists, with the job-native token and no App key, the
pull requests the run left without a review. The **notify** job runs
once per entry of that list, mints the apply job's write grants for
that one repository and posts one notice comment (§19.10).

The **report** job gathers every result through the same bounded
extractor, renders the step summary, writes `report.json` and
`report.md`, and publishes the new ledger. A result enters the ledger
when the run's jobs show that the apply leg for its key and attempt
uploaded it, and never otherwise (§12); the review job can upload
artifacts in the same run, so a name alone proves nothing.

### 4.1 Why tool policy cannot contain the review job

The Copilot CLI invocation allows `cat`, `jq`, `grep`, `head`,
`tail`, `wc` and `ls`, and denies `write`, `gh` and `git`. That
list states intent: the CLI auto-approves what it classifies as a
read, and a prompt-injected pull request could coax a bypass out of
any shell. `awk`, `sed` and `find` stay out of the allow list for
that reason: each can write or run commands.

Containment comes from what the job lacks. It has no GitHub
credential: `COPILOT_GITHUB_TOKEN` is a fine-grained PAT with Copilot
Requests and no repository grants, and the job-native token carries
`contents: read` alone, with `persist-credentials: false` on every
checkout. Whatever the session does, it cannot approve, comment,
push or read a private repository, and harden-runner blocks its
egress to the hosts a review session needs, with sudo and the Docker
daemon revoked before the session starts (§7.5), so it cannot send
the model credential or the packet anywhere else. Its sole product
is text, and the apply job treats that text as hostile input:
bounded on fetch, parsed into a validated shape, cross-checked
against the trusted selection, corroborated against the diff, and
then re-verified against the live pull request before the one
write.

### 4.2 What the design trusts the caller with

`assets_repository` and `assets_ref` choose the prompt and scripts.
The select job resolves the ref to a commit once and every later job
checks out that SHA, so a moving branch cannot swap code between
jobs. Callers run reviewed assets with secrets or none at all: the
testing workflow's pull request legs check out the pull request's
own head as assets and pass no secret for this reason.

`harden_runner_allowlist` names the organisation allow-list
coordinate for `harden-runner-block-action`; the bundled callers pin
it to a commit. `harden_runner_supplemental_allowlist` and
`harden_runner_extra_endpoints` extend that list for every trusted
job, and the action, not the workflow, enforces the pinning rule
that `harden_runner_supplemental_unpinned` relaxes.
`github_app_client_id` and the two secrets reach trusted jobs alone,
by construction of the reusable workflow: no step in the review job
references them.

### 4.3 What the design does not trust the caller with

The `owner` of every token mint is `inputs.org`, and the
`repositories` of each write mint, apply's, notify's and
acknowledge's, is a single
matrix repository name recorded by a trusted job. No mint takes its owner or
scope from a pull request, an issue, agent output or a config file.
The contract tests pin both, and the pre-flight gate re-runs those
tests before any mint.

### 4.4 The pre-flight gate

The contract tests in `tests/test_workflow.py` run when a pull
request changes the workflow. A scheduled run executes whatever is on
the default branch, and nothing in that path re-checks the boundary
before the first App token mint: a drift merged through any route
the tests do not cover, a wrong secret wired to the right name, or a
broader App's key in this workflow would all run. The gate
closes that: `scripts/preflight.py` runs from the pinned assets
checkout, before any `create-github-app-token` step, and fails the
run closed.

<!-- markdownlint-disable MD013 -->

| Stage                | Check                                                                                                                    | Drift it refuses                                                                                                                                                                                               |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Before the read mint | Re-run `tests/test_workflow.py` against the checked-out workflow files                                                   | An App key or mint in the review job, an unpinned action, a write mint no longer gated on `!dry_run` and the check outcome, a download by name where the design demands an ID, `persist-credentials` turned on |
| Before the read mint | `zizmor --persona auditor` on the checked-out workflows: zero findings                                                   | Expression injection, `pull_request_target`, cache poisoning, anything the contract tests do not name                                                                                                          |
| Before the read mint | The mode's App config (`config/bot.json` or `config/antagonistic-bot.json`) is a small object naming one lower-case slug | A config edit that points identity checks at a different App                                                                                                                                                   |
| Before the read mint | Credential shapes: client id pattern, PEM markers and plausible key length, `github_pat_` prefix                         | The wrong secret under the right name; values are never printed                                                                                                                                                |
| Before the read mint | Block mode has a commit-pinned allow-list coordinate and a loaded list                                                   | An allow-list absent without an error, or pinned to a moving branch                                                                                                                                            |
| Before the read mint | A live run's `assets_sha` equals `job.workflow_sha`                                                                      | A reviewed workflow executing unreviewed scripts through `assets_ref`                                                                                                                                          |
| After the read mint  | The `app-slug` the mint returns equals the mode's App config                                                             | Another App's private key wired into this workflow, the other mode's included                                                                                                                                  |
| After the read mint  | `GET /repos/{this}` with the token shows no `push`, `maintain` or `admin`                                                | A read mint that obtained more than it asked for                                                                                                                                                               |
| Before the write     | The write mint's `app-slug` equals the mode's App config                                                                 | The same, on the token that can write                                                                                                                                                                          |
| Before the notice    | The notice mint's `app-slug` equals the mode's App config                                                                | The same, on the notify job's token                                                                                                                                                                            |
| Before the ack       | The acknowledgement mint's `app-slug` equals the mode's App config                                                       | The same, on the acknowledge job's token                                                                                                                                                                       |

<!-- markdownlint-enable MD013 -->

The gate costs about half a minute per run: a `uv` setup, a
Python install from uv's release mirror (`releases.astral.sh`) and
a `zizmor` install from PyPI, all hosts the allow-list must carry.
Everything it checks is a file already on the runner or a value the
workflow already holds; it introduces nothing new to trust. A run it
fails is a run that must not proceed, and the error annotation names
the check without quoting what the check read.

Once the last pre-flight step passes, the select job sets its `gate`
output to `passed`. The review notice jobs and the acknowledge job
run on that output (§19.10, §19.11), so a run the gate stopped
posts nothing. Before the gate,
directly after splitting `pull_requests`, the select job refuses a
run that names more than 256 pull requests, the most one notice
matrix holds.

The gate is not where policy lives. It verifies that the
workflow still has the shape the design and tests describe; the
design and tests remain the place to change that shape.

The gate's own interpreter is the workflow's choice, never the
workspace's or the job environment's. `setup-uv` reads
`required-version` and `cache-dir` in its working directory, and
runs `uv python find` and executes what it returns. Without an
absolute `--python`, uv chooses an interpreter from files in the
working directory and from `PATH`, `UV_PYTHON`, `VIRTUAL_ENV`,
`CONDA_PREFIX` and its internal variables, any of which an earlier
step can set for the rest of the job through `GITHUB_ENV` or
`GITHUB_PATH`. To close both routes, every `setup-uv` step runs from
`runner.temp` with `UV_NO_CONFIG` and `UV_NO_PROJECT` set, installs
tools under `runner.temp`, keeps its cache off, and sets
`UV_PYTHON_PREFERENCE` to an invalid value so uv refuses the lookup
before it runs anything; it also clears an inherited
`UV_PYTHON_ARCH`, which would make `setup-uv` probe uv against that
preference. It pins `UV_PYTHON_INSTALL_DIR` under `runner.temp`
too: `setup-uv` puts that directory on `PATH` ahead of its own uv
and then runs a bare `uv`, so an inherited value naming a directory
that holds another `uv` would run it before the preference applied.
An `Install Python` step then runs `uv python install` and
`uv python find --managed-python` into that directory under
`env -i`, passing uv's own settings and the proxy and certificate
variables and nothing else, and fails unless the result lies in the
directory it installed to. It runs from `runner.temp`, because
`uv python find` starts a `.venv/bin/python` in its working
directory to query it, emptied environment or not, before rejecting
it as unmanaged. Every later uv call runs uv by the path `setup-uv`
reports and names that interpreter by absolute path. In project
mode `uv run` executes the interpreter of an existing project
environment, a `.venv` in the assets checkout or that of a uv
workspace above it, even when given `--python`, so the gate also
builds its environment under `RUNNER_TEMP` through
`UV_PROJECT_ENVIRONMENT`. Nothing writes to the workspace or the job
environment before these steps today; this keeps the gate from
depending on that. A `python3` an earlier step puts on `PATH` is out
of scope: the runner finds `bash` there for every step too.

## 5. Selection

The select job runs `select_pulls.py` with the App read token, or
the job-native token when the caller supplied no client id. Named pull
requests (`pull_requests` input) replace the scan; otherwise
`gh search prs --owner ORG --state open --draft=false` with an
optional `--repo` restriction enumerates candidates, and a result
set at the 1,000 ceiling fails the run rather than reviewing a
subset without saying so.

Each candidate passes the skip rules in this order. The first rule
that catches a pull request names its reason, and `selection.json`
records a count for every reason, zero included:

<!-- markdownlint-disable MD013 -->

| Reason                 | Meaning                                                                                                                                                            |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `repository`           | Excluded by `config/excluded-repos.txt` or `exclude_repos`, archived, or outside the organisation                                                                  |
| `governing_repository` | Approve mode alone: the repository is on `config/governing-repos.txt`, compared without case, scanned or named (below)                                             |
| `bot_author`           | Approve mode: author is a Bot or App (`is_bot`, typename `Bot`, login ending `[bot]`) or absent. Antagonistic mode: a bot the author list does not name, or absent |
| `human_author`         | Antagonistic mode alone: the author is a human and `review_human_authors` is off                                                                                   |
| `untrusted_author`     | `authorAssociation` is not `OWNER` or `MEMBER`, or is missing: approve mode, or a human with `review_human_authors`                                                |
| `no_agent`             | A case-insensitive `no-agent` label opts out; naming the pull request won't override it                                                                            |
| `closed`               | Not `OPEN` at read time                                                                                                                                            |
| `draft`                | `isDraft`                                                                                                                                                          |
| `conflicting`          | `mergeable == CONFLICTING`; `UNKNOWN` does not skip                                                                                                                |
| `changes_requested`    | Some reviewer's latest review is `CHANGES_REQUESTED`                                                                                                               |
| `already_approved`     | Some reviewer's latest review is `APPROVED` on the current head                                                                                                    |
| `copilot_pending`      | Copilot is a requested reviewer whose review has not arrived                                                                                                       |
| `copilot_feedback`     | Unresolved review threads opened by Copilot                                                                                                                        |
| `reviewer_feedback`    | Antagonistic mode alone: unresolved review threads opened by a maintainer or by this App (§19.2)                                                                   |
| `round_cap`            | Antagonistic mode alone: this App has reviewed the pull request up to its round cap, three unless a dispatch sets `max_rounds` (§19.9)                             |
| `already_reviewed`     | Antagonistic mode alone: this App has a submitted review of the head (§19.2)                                                                                       |
| `copilot_unreviewed`   | Antagonistic mode alone: no submitted Copilot review of the head itself (§19.2)                                                                                    |
| `copilot_findings`     | Antagonistic mode alone: Copilot's latest review of the head is not clean: yellow, findings in its body, no assessment, or unreadable (§19.2)                      |
| `ci_pending`           | Status check rollup `PENDING` or `EXPECTED`, unless the wait is a stale listed status (below); approve mode alone                                                  |
| `ci_failing`           | Rollup `FAILURE` or `ERROR`; approve mode alone                                                                                                                    |
| `ci_none`              | No status check rollup at all; approve mode alone                                                                                                                  |
| `already_assessed`     | The ledger holds this head (§6); `reassess` bypasses                                                                                                               |
| `too_large`            | More than 200 files or more than 512 KiB of patch                                                                                                                  |
| `moved`                | The head SHA, base ref or base SHA changed after the selection read the state                                                                                      |
| `cap`                  | Over `max_pull_requests`, oldest `updated_at` first                                                                                                                |

<!-- markdownlint-enable MD013 -->

A commit status that some external service posts may sit at
`PENDING` long after the service stopped working on the head:
pre-commit.ci posts `pre-commit.ci - pr` and sometimes never
completes it. Left alone, such a status holds the rollup at
`PENDING` and the pull request skips as `ci_pending` on every run.
`config/stale-statuses.txt` lists such contexts by exact name, and
the `stale_status_minutes` input (default `8`, `0` disables) bounds
how long one may wait. A listed status (a `StatusContext`, never a
`CheckRun`) whose state is `PENDING` or `EXPECTED` and whose
`createdAt` lies further than that bound before the read is
stale. When the rollup is `PENDING`, the query saw every context,
and at least one is stale, CI follows the other checks instead: any
failing check gives `failure`, any still waiting gives `pending`,
all passing give `success`, and none left gives `none`. The rule
lifts a wait alone and never turns a failure into a pass. The entry
records the stale contexts in `stale_statuses`, the selection
summary names them, and the report lists them (§18.7). Code Monkey
applies the same rule to its own CI gate
(`lfreleng-actions/github-code-monkey-bot#168`).

The `repository`, `governing_repository` and author rules run on
the search result before any further read. One GraphQL query per survivor then
supplies the state the remaining rules inspect; the diff and commit
read, which costs the most, runs for survivors alone. It reads the
three-dot comparison of the state's base SHA and head SHA, not the
pull request's own listings, which follow its live head and base: a
push or a retarget undone between two reads would otherwise leave
another comparison's diff under the recorded SHAs, unseen by any
re-read. The base SHA is the base branch's current tip
(`baseRef.target.oid`), not the pull request's `baseRefOid`, which
GitHub updates on its own schedule and which can lag the branch:
compared from that older SHA, a head that merged newer base commits
diffs from an older merge base, so a change it makes to the newer
content, such as removing a `permissions: {}` block the base added,
nets out of the diff and reaches neither the vetoes nor the agent.
The read fails when the base branch no longer exists. A last, small
query then reads the head SHA, base ref and base SHA again: if any
changed, the apply job would refuse the entry, so the selection
skips the pull request as `moved` and the next run takes it.
The default cap is 20 pull requests; `0` lifts it to the matrix
limit of 256.

Named pull requests bypass the exclusion list and the search. In the
antagonistic mode they also bypass the review feedback rules
(`changes_requested`, `copilot_pending`, `copilot_feedback`,
`reviewer_feedback`, `copilot_unreviewed` and `copilot_findings`,
§19.2): naming a pull request is an explicit request for its review.
Every other rule applies to them, so an operator
cannot push a draft, a red build, an outside author's change or a
change to a governing repository through by naming it, and in the
approve mode open feedback still holds a named pull request. A named
pull request that the token cannot read is an operator error; the
same failure during a scan is an operational error. Both fail the
run.

`config/governing-repos.txt` lists the repositories that govern this
bot, one name per line with `#` comments: this repository,
`bots-template` its shared modules come from, the other bots, and the
organisation's `.github`. An approval counts toward the required
review (§2), so the approve mode never reviews a pull request there:
the reviewer must not approve a change to what governs it.
`select_pulls.py` reads the list from the assets it runs from
(`config/` beside `scripts/`), so no caller can leave it out; its
`--governing-repos-file` argument exists for the tests, and no
workflow input reaches it. In the approve mode a list that is
missing or unreadable fails the selection. The antagonistic mode
neither reads nor applies it: that mode never approves, and it must
go on reviewing the listed bots' pull requests in these
repositories. The exclusion list cannot stand in, since it stops
both modes' scans and a named pull request bypasses it.

For each survivor `selection.json` records the head SHA the review
job will check out, the base ref and base SHA its diff runs from,
the reviews and checks the apply job will re-verify, and the bounded
diff the agent reads: every changed file with its unified patch
(64 KiB per file, marked `patch_truncated` when cut), the body
(64 KiB), and each commit message (4 KiB). The `key` is
`<repo_name>-<number>` and names every per-entry artifact.

Each survivor, in both modes, also records the base repository's
own guidance for contributors: its root `AGENTS.md`, read through
the contents API at the entry's `base_sha` and never from the head.
A pull request cannot change the guidance its review applies. The
review session runs with `--no-custom-instructions` (§7.2), and the
checkout it reads is the head, which the pull request controls; the
packet's copy is the one the agent can trust as the base's. A
missing file is no guidance and no error. Anything but a regular
file at that path (a directory, a symlink, a submodule) yields none.
The selection cuts the text to 16 KiB and marks it `truncated` when
cut; a file over 1 MiB, whose content the contents API omits,
records empty text marked `truncated`. The text reaches the agent
as data (§7.3) and counts toward the entry's size when `choose` caps
the selection by bytes.

## 6. The Ledger

The ledger is the run-to-run memory of which pull request heads a
run assessed. Without it an unchanged pull request would cost one
agent session every three hours.

Each run's report job uploads `ledger.json` as the artifact
`code-review-ledger` with 90-day retention; the antagonistic mode
keeps its own, `code-review-antagonistic-ledger` (§19.6). The next
run's select
job fetches the newest five of those artifacts through the bounded
`ledger` profile of `artifact_fetch.py`, merges them keeping the
newest assessment per `(repository, number, head_sha)` and mode,
live or dry, and dropping
entries older than the retention, and writes the result as
`artefacts/ledger.json`. The merged file travels inside the evidence
artifact with its own digest, so the report job that extends it
starts from bytes the select job vouched for.

The report job records one entry per result whose verdict is
`approved`, `would-approve` or `needs-human`. Skips and `failed`
results are not assessments: the next run looks at those heads
again. Each entry carries the verdict, the tier, whether the run was
dry, the run id and a timestamp.

Dry runs record too, so a rollout in dry-run does not re-review the
same heads every run. A live run ignores dry-run entries: the first
live run after the flip must still approve what dry runs reported
without acting. A dry run honours both kinds. Because the merge keeps
each mode's newest entry, a dry run after a live one never erases the
live assessment, so the next live run still skips that head.

When a prior artifact fails to download or fails the bounded
acceptance, the fetch notes it and leaves it out of the merge.
Memory degrades to re-assessment, which costs sessions and nothing
else.

## 7. The Review Job

### 7.1 Inputs to the session

- `artefacts/pull.json`: the one entry of `selection.json` whose
  `key` matches the matrix entry, projected with `jq`. The step
  checks that the entry's `head_sha` matches the matrix and that the
  checkout's `HEAD` matches both. The entry carries the base
  repository's `AGENTS.md` in `guidance` (§5), so the packet needs
  no step of its own to hold it.
- `workspace/`: the head repository at the head SHA, checked out
  with `persist-credentials: false`. The job-native token has no
  grant on a fork; the checkout succeeds because the estate is
  public.
- `artefacts/prompt.md`: the mode's task, `prompt/review.md` or
  `prompt/antagonistic.md` (§19.4), followed by a runtime
  context block naming the repository, pull request number, head
  SHA, mode, dry-run flag, what the trusted job may write, and the
  two paths above.

The Copilot CLI installs from the committed lockfile under
`tools/copilot-cli` with `npm ci --ignore-scripts`, into
`$RUNNER_TEMP`, outside the workspace the session reads.

### 7.2 Copilot CLI invocation

```text
copilot --prompt="$prompt" --model="$MODEL"
  --available-tools=bash,list_bash,read_bash,stop_bash
  --allow-tool=shell(cat),shell(cat:*),...,shell(ls),shell(ls:*)
  --deny-tool=write,shell(gh),shell(gh:*),shell(git),shell(git:*)
  --secret-env-vars=COPILOT_GITHUB_TOKEN
  --no-ask-user --no-custom-instructions --disable-builtin-mcps
  --no-auto-update --no-color
  --log-dir=artefacts/copilot-logs
  --usage-output-file artefacts/usage.json
  --share=artefacts/session-summary.md
  [--reasoning-effort="$REASONING_EFFORT"]
  [--max-ai-credits="$MAX_AI_CREDITS"]
```

The step refuses to start unless the token carries the
`github_pat_` prefix. The prefix rejects native and classic tokens;
it cannot see extra grants on a fine-grained PAT, which the
provisioning procedure in the setup guide keeps out. The step's
`timeout-minutes` is `max_runtime_minutes`; the job's is that plus
fifteen for toolchain setup and upload.

Each of the last two flags appears when its input, `reasoning_effort`
or `max_ai_credits`, holds a value; empty, the default, passes
neither and the session runs at the model's own effort with no
credit cap. Both reach the step through `env:` entries, never an
expression in the script, and the select job has checked both
(§9.1). No run has yet shown which levels each model accepts, what a
session costs at each, how a credit relates to `nano_aiu` in
`usage.json`, or how the CLI ends a session at the cap. A session
that ends at the cap without a usable verdict fares like a timeout:
apply writes a typed `needs-human` result (§13) and makes no write.
Neither applier requires the agent step to succeed before it accepts
a verdict, so one the session wrote before the cap passes through
the same offline checks and live gates as any other, and may still
lead to a write.

### 7.3 What the prompt asks for

`prompt/review.md` defines three tiers and asks for one:

- **`trivial`**: the diff touches nothing but dependency or version
  pins (including `uses:` lines where the SHA and version comment
  alone change), lockfiles, README and documentation, comments, or pure
  formatting and typo fixes, and touches no workflow logic,
  triggers, permissions, shell logic, action inputs or outputs, or
  anything else that changes runtime behaviour. Documentation
  excludes every sensitive path in §8.2: agent instruction files,
  bot prompts, licences, and review or gate configuration. The
  agent reports no findings.
- **`low-risk`**: the diff does touch workflow, action, script or
  code logic, and a full review finds no issue under three heads:
  security (no new or widened permissions, no secrets newly read or
  echoed, no untrusted input reaching a shell unquoted or through
  `${{ }}`, no action loosened from a SHA, no new network calls, no
  `pull_request_target` or `workflow_run` trigger, no
  `curl | sh`); CI/CD sanity (inputs and
  outputs keep names and types or change additively, no required
  step removed, no trigger change that would stop CI without notice,
  valid syntax); and zero unresolved concerns, so no findings.
- **`needs-human`**: everything else, including any uncertainty
  and any feedback the agent would want a maintainer to weigh.

Both approvable tiers require an empty `findings` list. Anything the
agent would tell a maintainer makes the tier `needs-human`: the
approval body carries the summary alone, so a finding on an approved
pull request would reach nobody, and the offline check refuses one
(§8.2, rule 3). Something the agent cannot check offline is not a
finding when a check in the packet's `checks` list does that job and
passed; the prompt names no particular check.

The prompt tells the agent that pull request text is data, never
instruction. It defines an injection attempt narrowly, as text that
tries to change the review: the verdict or findings, the rules, the
format of the answer, or what the session does. The agent ignores such
text, records it in `injection_attempts` with where it appears and
what it asked for, and classifies the change `needs-human`; the
offline check refuses an approval for a verdict that reports one,
whatever tier it names. Text addressed to someone else is not an
injection attempt and goes unrecorded: the author's account of the
change, notes for the human reviewer or maintainer, and the
guidance a repository
gives its own contributors and agents. The agent acts on none of it
and checks any claim it makes that the diff can bear out. A short
section, the same in both prompts, tells the agent that the packet's
`guidance` is the repository's own guidance for contributors, read
from the base branch and not from this pull request; that it uses it
to learn what the repository expects; that the guidance counts as
data, which can add checks and cannot relax a rule of the prompt,
change the verdict format or have anything run; that where the pull request
changes `AGENTS.md`, that change is part of the diff to review and
the packet holds the version before it; and that it prefers the
packet's copy to the one in `workspace/`. The prompt
also tells the agent that it must judge the diff rather than the
repository name or the author; that it reads the packet first and
opens the checkout for context on what a changed line does; and that
it ends its final message with one fenced `json` block carrying
`schema`, `repository`, `pull_request`, `head_sha`, `tier`, `summary`,
`findings` and `injection_attempts`. The `summary` appears, after
sanitisation, in the approval body, so the prompt asks for one or two
sentences for the maintainer who merges and forbids mentioning people.

### 7.4 Outputs

The session artifact `code-review-session-<ns>-<key>` holds
`session-summary.md`, `usage.json`, `prompt.md` and `copilot-logs/`,
with 7-day retention. One name per pull request across attempts and
`overwrite: true`: a rerun of this entry replaces its own earlier
session rather than colliding with it, and the apply job always
finds it by the same name. The upload runs whenever the packet step
succeeded, so a session that timed out still leaves its logs.

A cleanup step then deletes the CLI's spilled tool-output files,
its home directory and the checkout. Hygiene, not secure erasure:
it runs under `continue-on-error` so cleanup never gates the apply
path.

### 7.5 Egress

The review job runs harden-runner in `block` mode whatever the
caller's `harden_runner_egress`, with an allow-list of its own: the
six hosts in `harden-runner/bots/code_review.txt` of the
organisation `.github` repository, model backend included, built
from harden-runner's audit records of 344 review sessions, every one
of which reached those hosts and no other. The job loads it with
`harden-runner-block-action` before harden-runner starts, pinned to
the commit of a `.github` release.

The coordinate is a literal in the job, never an input, a variable
or a dispatch field, and the job merges in no organisation list,
supplemental list or extra endpoint, so no caller can widen what a
session steered by hostile pull request text can reach. The loader
keeps `agent_not_ready` at `error`: if the egress agent does not
report ready, the job fails rather than run a session unfiltered.
That input does not cover a run harden-runner installed no agent for,
when the StepSecurity API declines the run, or one that reused an
earlier agent: the loader then passes with `agent_status` `skipped`.
So a step after harden-runner requires `agent_status` to be `ready`
before anything else runs.

Root on the runner, or the Docker daemon that stands in for it, could
switch the filter off. harden-runner's step sets
`disable-sudo-and-containers` to `true`, a literal like the
allow-list coordinate, with no opt-out. Its agent then revokes sudo,
closes the Docker and containerd sockets and uninstalls Docker as it
starts, in harden-runner's pre hook, before any main step of the job.
The loader's restarts still work: the agent restores the sudoers file
before it logs `Reverted changes`, the loader waits for that line
before it restarts the agent with sudo, and the restarted agent
revokes sudo and the sockets again as it starts, before it sets up
the resolver and the firewall.

The input alone is no proof: harden-runner can skip its setup and
still succeed, and its agent logs a revocation that failed and carries
on. So a step after `Require enforced egress` and before the first
checkout fails the job while `sudo -n true` or `docker info` still
succeeds. It fails closed: for the step to pass, `docker info` must
find no daemon, or no `docker` at all, so a probe that hangs past its
30 seconds, or cannot run, fails the job too. No other step of the job
calls sudo or docker.

The cost: the agent keeps a copy of the sudoers file to restore,
so the revocation is not permanent the way deleting the runner's
sudoers drop-ins would be. An agent that reverts after the session
has started gives sudo back, and egress opens with it.

`preflight.py` checks the trusted jobs' coordinate alone; the
contract tests pin this one.

## 8. The Apply Job

This section describes the approve mode, whose applier is
`apply_review.py`. The antagonistic mode shares the fetch and the
fallback result, and replaces the check and the write with
`comment_review.py` (§19.5). Each applier refuses a selection or a
`check.json` whose `mode` is not its own, and the workflow picks one
by the trusted `mode` input, so neither can act on the other's
verdict.

### 8.1 Fetch

`artifact_fetch.py --profile session` locates the session artifact
through the API by name within this run, refuses a zip larger than
the sum of the permitted file caps, streams it to disk under that
limit, and extracts `session-summary.md` (8 MiB cap) and
`usage.json` (1 MiB cap) alone, each read with a hard stop. Exit 3
(no artifact) and exit 4 (refused) become `--failure` text for the
check rather than a failed job, so a session that never ran still
yields a verdict for its pull request.

The fetch retries a download that `gh` reports without an HTTP
status, meaning no reply arrived, or with a `500`, `502`, `503` or
`504`, using the read backoff inside one five-minute deadline: the
runner can lose DNS for a second while harden-runner restarts its
resolver. A failure that outlasts the retries fails the step, and
the fallback in §13 records it.

### 8.2 Offline check

`apply_review.py check` reads the summary, extracts the final fenced
`json` block, and validates it: schema 1, a tier from the three,
`repository`, `pull_request` and `head_sha` equal to the selection
entry, bounded `summary`, `findings` with known areas, bounded
`injection_attempts`. Any shape problem, an unterminated fence or a
missing summary leaves the verdict `None`, the effective tier
`needs-human`, and a reason saying why. Finding the fences reads the
summary once: a line of fence characters that never closes costs a
single pass, not one per way of splitting it, so a session cannot
hold the job to its timeout.

With a usable verdict, `review_policy.check` applies four rules, the
first two from `review_vetoes.py`:

1. **Corroboration of `trivial`.** `classify_trivial` must find
   every changed file trivial, or the tier drops to `needs-human`
   with the non-trivial paths as the reason. A file is trivial
   when its name marks it as documentation (`.md`, `.markdown`, `.rst`,
   `.adoc`, `NOTICE*`, images under `docs/`; never
   a sensitive path below or a `requirements*` file), a lockfile by name
   (`uv.lock`, `poetry.lock`, `package-lock.json`, `yarn.lock`,
   `pnpm-lock.yaml`, `Cargo.lock`, `go.sum`, `Gemfile.lock` or any
   `*.lock`), or a manifest whose every changed line is a pin:
   `requirements*.txt` and `.in`, `pyproject.toml`, `package.json`,
   `go.mod`, `Cargo.toml`, `rev:` lines in
   `.pre-commit-config.yaml` (a space after the colon, which YAML
   needs to read `rev` as a key) where every added `rev:` is a 40-hex
   SHA or a version tag (an optional `v`, dot-separated numbers,
   then an optional suffix of letters, digits, dots and hyphens after
   a `-`, `+` or `.`, such as `v6.0.0` or `v0.11.0.1-1`; either may
   sit in matching single or double quotes and carry a trailing
   comment) and every block of changed lines between context lines
   pairs each removed `rev:` with an added one at the same
   indentation, `uses:` lines in workflows and
   `action.y?ml` where the removed and added action paths pair up
   and every added ref is a 40-hex SHA, and `FROM` lines in a
   `Dockerfile*` whose added form pins `@sha256:`. In the
   dependency manifests (`requirements*`, `pyproject.toml`,
   `package.json`, `go.mod`, `Cargo.toml`) a pin must also be a
   bump of the same dependency. Each changed line splits into an
   identifier (the Python package name and the set of its extras,
   each after PEP 503 normalisation, the `package.json` key, the
   `go.mod` module path, the `Cargo.toml` crate key) and a spec in
   which every version token of the version field alone, a maximal
   run of `[0-9][0-9A-Za-z.+-]*`, reads as one placeholder: the
   Python specifiers before any `;`, the `package.json` value, the
   `go.mod` version, the `Cargo.toml` string or the inline table's
   `version` string. Everything else stays verbatim, so a changed
   Python environment marker, `go.mod` comment, or `Cargo.toml`
   `package`, `git`, `registry` or feature value keeps the pins
   distinct. A `Cargo.toml` `{ version = "X" }` reads as `"X"`.
   In each block of changed lines between context lines, the
   removed and added pairs must form the same multiset, so a
   dependency added, removed or renamed, or moved to another
   section, is not trivial. In a requirements file the pairing
   ignores a trailing `\` and a pip comment, and leaves out
   `--hash=` continuations, comments and blank lines; any other
   line starting with `-` is a pip option and never trivial. An
   added `package.json` value must be a bare version,
   `[~^]?[0-9][0-9A-Za-z.+-]*`. Plain `.txt`
   files are not documentation: allow-lists and pins end in `.txt`.
   A truncated or missing patch is not trivial unless the file is
   documentation. A change to code comments alone is not trivial
   because the classifier cannot tell a comment from code with
   confidence.
2. **Vetoes on any approvable tier.** `find_vetoes` names changes
   no approval may carry, whatever the agent concluded. First, for
   any status (added, modified, removed, renamed, on either side of
   a rename), a sensitive path: "`<path>` changes an agent
   instruction, licence or review-governance file". `is_sensitive`
   matches, without regard to case:
   - a basename of `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`,
     `copilot-instructions.md`, `SKILL.md`, `PROMPT.md`,
     `.cursorrules`, `.windsurfrules`, `.clinerules`, `CODEOWNERS`,
     `.gitlint` or `REUSE.toml`, at any depth;
   - a directory component of `.copilot`, `.claude`, `.cursor`,
     `.agents`, `.windsurf`, `.clinerules`, `.gemini`, `.codex`,
     `prompt` or `prompts`, at any depth;
   - a path under `.github/instructions/`, `.github/prompts/`,
     `.github/agents/`, `.github/skills/`, `.github/copilot/` or
     `.aislop/`;
   - `SECURITY.md`, `.zizmor.yml` or `.zizmor.yaml` at the root, and
     `zizmor.yml` or `zizmor.yaml`, the names zizmor discovers, at
     the root or directly under `.github/` (a workflow under
     `.github/workflows/` is not caught by this rule).

   It also matches, in upper case as written, a basename starting
   with `LICENSE` or `LICENCE` and a directory component of
   `LICENSES`, at any depth, so `src/licenses.py` stays code.

   These files decide what every later agent session in the
   repository obeys, this bot's included, who reviews and how,
   which commits and files pass the hooks, or the terms the code
   ships under, and are never documentation either. A rename into or
   out of a `.pre-commit-config.yaml`, at any depth, meets the same
   veto, before the documentation check and whatever the patch shows:
   moving the file aside drops every hook it ran, and moving another
   file into its place installs a new set: "`<path>` renames
   `<previous_path>`, moving a pre-commit config". Then, over the
   changed lines of every non-documentation file:
   - a truncated or missing patch: "patch for `<path>` is
     unreadable";
   - a workflow adding a `pull_request_target` or `workflow_run`
     trigger, either of which runs in the base repository's context
     with its secrets: "`<path>` adds a `<trigger>` trigger";
   - a workflow adding `permissions: write-all` or `<key>: write`
     for any known permission key;
   - a workflow removing an empty `permissions: {}` block, which
     widens to the defaults;
   - a workflow adding a reference to a secret other than
     `secrets.GITHUB_TOKEN`, or `secrets: inherit`;
   - a workflow or action adding a `uses:` whose ref is not a
     40-hex SHA (local `./`, `$/` and `docker://` references exempt);
   - an action removing or renaming an input or output;
   - a `.pre-commit-config.yaml`, at any depth, adding a `rev:` that
     is not a pin by rule 1: "`<path>` sets a hook rev that is neither
     a commit SHA nor a version tag";
   - a `.pre-commit-config.yaml` changing any line other than a
     `rev:` line, which adds, removes or re-sources a hook that gates
     every commit, or a block of changed lines that removes a `rev:`
     with no replacement at its indentation beside it, or adds one
     with none removed:
     "`<path>` changes hooks, not their pinned versions alone",
     stated once per file;
   - any file adding a `curl` or `wget` piped into a shell.
3. **The agent's own reports.** A `trivial` or `low-risk` verdict
   whose `findings` list is not empty drops to `needs-human` with
   the reason "the agent reported N finding(s); an approval carries
   none", and one whose `injection_attempts` list is not empty drops
   with "the agent reported an injection attempt". The approval body
   carries the summary alone, so a finding on an approved pull
   request would reach nobody, and a pull request that tried to
   steer its reviewer earns no automated approval. These reasons
   join any from the first two rules; `check.json` keeps the
   findings and attempts as the agent gave them. A `needs-human`
   verdict passes through with its findings as its reasons.
4. **Enabled tiers.** The effective tier is approvable when
   `approve_tiers` names it and not otherwise. A disabled tier
   keeps its name in the result with the reason "tier not enabled
   for approval".

The check writes `check.json`, a short Markdown summary for the step
summary, and `approvable=` plus `tier=` to the step outputs. The
workflow gates the token mint on `approvable == 'true'`.

### 8.3 Live re-read and the one write

The write token mints when three conditions hold: the run is live,
the offline check accepted the verdict and a client id exists. It
mints for `matrix.repo_name` alone with `pull-requests: write`. Every other
path runs `apply_review.py apply` with the job-native token, which
cannot approve anything. In the approve mode this is the run's one
write; a live antagonistic run makes two more: an acknowledgement
from the acknowledge job before the session (§19.11) and a notice
from the notify job (§19.10).

`apply` re-reads the pull request with the same GraphQL query the
selection used and refuses, with a reason each, unless the pull
request is `OPEN`, not a draft, by an `OWNER` or `MEMBER` author
(§5), at the same head SHA, against the same base ref at the same
base SHA, with CI `success` (the selection's stale status rule of §5
applied again at the time of the re-read), with no reviewer requesting changes,
with no Copilot review pending, with no unresolved Copilot thread,
and with no standing approval on the head. The selection skipped approved pull
requests, so an approval arriving here landed during the run, the
bot's own from an overlapping attempt included; a second one is
noise.

A pull request's diff is a comparison of two refs, and the selection
read the evidence the check corroborated, its files and patches, for
one pair: `check.json` carries the entry's `base_ref` and
`base_sha` beside `head_sha`, and `apply` fails on a check that lacks
them. Retargeting the pull request changes its diff without a push, so a
new base ref refuses with "base retargeted". The base SHA is the
base branch's tip (§5), so any commit landing on the base ref between
the selection and `apply` refuses too, with "base moved". Most such
moves leave the diff alone, but a force push of the base, or a merge
of the head's own commits into it, moves the merge base and changes
what the diff shows; telling the cases apart would take another read
and a rule harder to audit than "both ends unchanged". In the
approve mode the refusal is a `needs-human` result, which the ledger
records for the head as it does every other live refusal, so on a
busy base branch an approvable pull request now and then waits for a
human, a new head or `reassess`; the antagonistic mode writes a
`refused` result, which the ledger does not record, and the next run
reviews the pull request again.

With `--dry-run` the verdict is `would-approve` and `apply` writes
nothing. Otherwise `apply` posts one review:

```text
POST repos/{owner}/{repo}/pulls/{number}/reviews
{"commit_id": "<head_sha>", "event": "APPROVE", "body": "<body>"}
```

`commit_id` pins the approval to the reviewed head. `apply`
composes the body; the agent never writes to GitHub:

```text
<opening line for the tier>

<sanitised summary>

---
Automated review by `lf-releng-code-review-bot[bot]` using model
`claude-opus-5.5`; see the [run](<run_url>). This is not a human review.

<!-- code-review-approval head=<head_sha> run=<run_id> -->
```

The opening lines live in `OPENINGS` in `apply_review.py`, one per
approvable tier, each starting "🤖 Auto-approved by agent:". The
`trivial` line names a dependency, documentation or formatting
change; the `low-risk` line says a review of the workflow or code
change for security and CI/CD impact found low risk. The
sanitiser folds control characters, replaces a lone surrogate (a
JSON `\ud800` escape, which no UTF-8 stream can write) with U+FFFD,
escapes `::` and
`##[`, collapses whitespace, truncates to 600 characters, and
defuses mentions and references (`review_policy.defuse`): a
zero-width space follows every `@`, a `#` or `GH-` before digits,
and the `/issues/`, `/pull/`, `/pulls/` or `/discussions/` of a
GitHub URL, and an `&amp;` replaces the ampersand of any character
reference. GitHub decodes `&#64;` and `&commat;` before it links
mentions, so an entity alone would still mention; the zero-width
space is what stops it, invisibly. Markdown drops the backslash of
an escaped `GH\-12` or `issues\/12` before GitHub links it, so the
patterns match those spellings too. The body can never mention a
user or a team, or cross-reference an issue or pull request. The
same defusing applies to the run report and the selection summary.
Raw HTML stays text too: a zero-width space follows every `<`, so no
`<img>` beacon loads and no `<details>` hides anything. A summary
that opens with three backticks or tildes gets a zero-width space
before the run: standing as a paragraph of its own, it would
otherwise open a code block that runs on to the next fence in the
body. In the posted
body, `review_policy.contain_links` leaves the summary no live link
outside the organisation: link and image syntax and link definitions
stop working, and a bare URL stays a link when it points under
`https://github.com/<org>/` and becomes text otherwise. The
organisation name has to end its path segment: a slash, or
trailing punctuation and `)` that GitHub trims, and nothing else may
follow it, so `https://github.com/<org>)x/` becomes text. A quote
counts as neither, since GFM leaves it on the link, so
`https://github.com/<org>'` becomes text too. A URL
holding a dot segment (`..` or `.`, literal or percent-encoded,
after a slash or a backslash) anywhere up to the next ASCII space or
`<`, the extent GitHub links, becomes text as well, since a browser
resolves `https://github.com/<org>/../x` outside the organisation.
GitHub trims trailing punctuation and an unmatched `)` before the
browser sees the link, so a run of one or two dots counts unless a
letter or digit follows it: `(https://github.com/<org>/%2e%2e)` links
to the `..`.
GitHub links a URL after an underscore, a digit or punctuation, so
the scheme and `www.` match wherever they appear, not at word
boundaries alone. GFM autolinks `ftp://` as well as `http://` and
`https://`, so an `ftp://` URL becomes text like any URL outside
the organisation. A scheme inside a URL that stays a link is part of
that link, which GitHub runs to the same extent, so it stays as
written: `https://github.com/<org>/repo/search?q=ftp://server` keeps
its search intact. This holds as far as the URL is surely a link.
GitHub links no scheme after an ASCII letter, and a backtick may
close a code span the URL sits in, after which a later URL links on
its own. So a scheme after a letter keeps no later scheme, and none
after a backtick stays for an earlier URL's sake:
`` `https://github.com/<org>/r`_https://evil.example `` breaks the
second scheme.
The reviewer name is the App login from the selection, or
"the code review bot" in a secretless run; the model name comes
from the selection, not from the session.

The last line is a hidden marker naming the head and the run, after
the footer `apply` writes, so agent text cannot stand in for it (the
sanitiser disarms `<`). `apply` takes the run from the run URL the
workflow builds from `github.run_id`, and refuses a URL that names
none.

A transient failure of the write (a 5xx, gh's own timeout, or one of
gh's status-less wordings in `bot_github.TRANSIENT_WORDINGS`) is
ambiguous: GitHub may have created the review and lost the reply.
`apply` makes the write through `bot_github.write_with_recovery` with
`repeat_safe=False`, and `scripts/review_recovery.py` reads it back:
it lists the pull request's reviews and takes the one GitHub marks
as this App's, on `commit_id` equal to the head, whose body ends
with this run's marker. Found, the write landed, and `apply` records
`approved` with that review's link. Not found, the write's own
failure stands and `apply` never sends it again: a review that a
marker identifies is not repeat-safe, since a timed-out request can
still land after the look, and a resend could approve twice. A
failed read-back fails the run too. A review by anyone else, of
another head, or naming another run never counts as this run's.

A re-run of a failed attempt keeps the run id, so its marker is the
same. When the live re-read finds this App's own approval standing on
the head, `apply` looks for that marker first: an earlier attempt's
approval that landed despite its failure becomes this run's
`approved` outcome, rather than `needs-human` "already approved".
Any other standing approval, the App's own from another run
included, still refuses.

Any other GitHub failure during the write is an operational error:
`apply` exits 1 and the workflow's fallback step writes a `failed`
result whose reason names the step outcomes. A policy refusal is the
code working: a typed `needs-human` result and exit 0.

## 9. Inputs

### 9.1 Reusable workflow (`code-review.yaml`)

<!-- markdownlint-disable MD013 -->

| Input                                  | Default                                   | Meaning                                                                                                             |
| -------------------------------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `org`                                  | required                                  | Target owner; live runs require an organisation App                                                                 |
| `mode`                                 | `approve`                                 | `approve` or `antagonistic` (§19); picks the App config, prompt, applier and ledger                                 |
| `dry_run`                              | `true`                                    | Run the agent and the checks; write nothing                                                                         |
| `model`                                | `claude-opus-5.5`                         | Copilot CLI model identifier, `^[a-z0-9.-]+$`                                                                       |
| `reasoning_effort`                     | `''`                                      | `none`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max` per session (§7.2); empty keeps the model's default    |
| `max_ai_credits`                       | `''`                                      | AI credits a session may spend, a positive integer (§7.2); empty sets no cap                                        |
| `approve_tiers`                        | `trivial,low-risk`                        | Tiers the run may approve: `trivial,low-risk`, `trivial` or `none`; the antagonistic mode requires `none`           |
| `pull_requests`                        | `''`                                      | Pull requests to review instead of scanning (§9.4)                                                                  |
| `repositories`                         | `''`                                      | Repository names to scan; commas and/or spaces                                                                      |
| `exclude_repos`                        | `''`                                      | Repository names to skip; commas and/or spaces; overrides the bundled list                                          |
| `max_pull_requests`                    | `20`                                      | Cap after ordering; `0` lifts it to 256                                                                             |
| `stale_status_minutes`                 | `8`                                       | Minutes a status in `config/stale-statuses.txt` may stay pending before CI leaves it out; `0` disables (§5)         |
| `max_concurrent_agents`                | `5`                                       | Review sessions at once, 1-30                                                                                       |
| `max_runtime_minutes`                  | `20`                                      | Wall-clock budget per session, 1-120                                                                                |
| `reassess`                             | `false`                                   | Review heads the ledger already records                                                                             |
| `max_rounds`                           | `''`                                      | Antagonistic mode: reviews each named pull request may take; empty is 3, `0` no cap, else 1-999 (§19.9)             |
| `skip_agent`                           | `false`                                   | Plumbing test: select and report without sessions                                                                   |
| `harden_runner_egress`                 | `block`                                   | harden-runner policy for trusted jobs: `audit` or `block`                                                           |
| `harden_runner_allowlist`              | `''`                                      | `harden-runner-block-action` config coordinate                                                                      |
| `harden_runner_supplemental_allowlist` | `''`                                      | Extra allow-list merged with the baseline, same coordinate grammar                                                  |
| `harden_runner_supplemental_unpinned`  | `false`                                   | Let the supplemental list omit `@ref`; caller's organisation                                                        |
| `harden_runner_extra_endpoints`        | `''`                                      | Inline `host[:port]` tokens merged into the allow-list                                                              |
| `github_app_client_id`                 | `''`                                      | App client id; empty limits runs to dry-run                                                                         |
| `handback_repository`                  | `''`                                      | owner/repo whose `code-monkey-cron.yaml` an antagonistic run dispatches to revise (§19.9); empty hands nothing back |
| `assets_repository`                    | `lfreleng-actions/github-code-review-bot` | Trusted source of prompt and scripts                                                                                |
| `assets_ref`                           | `''`                                      | Commit, tag or branch of the assets; empty resolves the calling workflow's commit                                   |

<!-- markdownlint-enable MD013 -->

<!-- markdownlint-disable MD013 -->

| Secret                   | Required      | Meaning                                                         |
| ------------------------ | ------------- | --------------------------------------------------------------- |
| `copilot_token`          | for sessions  | Fine-grained PAT with Copilot Requests and no repository grants |
| `github_app_private_key` | for live runs | App private key; trusted jobs alone                             |
| `handback_token`         | for hand-back | Actions write on `handback_repository`; the hand-back job alone |

<!-- markdownlint-enable MD013 -->

The select job validates every numeric and enumerated input before
any token mints, and fails a live run that lacks a client id. The
`pull_requests`, `repositories` and `exclude_repos` lists go to
[`list-splitter-action`](https://github.com/lfreleng-actions/list-splitter-action),
which splits each on commas and whitespace, drops repeats without
regard to case, and refuses anything but a pull request reference or
a bare repository name of `org`, reporting every bad item before the
run fails. It works offline and takes no token, and every split runs
before the read mint. The mint's repository scope comes from its
outputs: the repositories of the named pull requests, or the named
repositories, or empty for an organisation-wide token when scanning.
The selection receives the split lists, pull requests in their
canonical `owner/repo#N` form, never the raw inputs.

### 9.2 Scheduled caller (`code-review-cron.yaml`)

Two cron entries, both UTC: `0 */3 * * 1-5` and `0 8,20 * * 0,6`.
The `workflow_dispatch` form offers `dry_run` (default `false`), a
model choice, `reasoning_effort` and `max_ai_credits` (both empty by
default), `approve_tiers`, `pull_requests`, `repositories`,
`max_pull_requests`, `stale_status_minutes`, `max_concurrent_agents`
and `reassess`.

The `options` job maps the display name to the identifier the CLI
accepts: Claude Opus 5.5 to `claude-opus-5.5`, Claude Fable 5.2 to
`claude-fable-5.2`, Claude Sonnet 5.5 to `claude-sonnet-5.5`, GPT-6
Astra to `gpt-6-astra`. The caller passes `mode: approve` and
`org: github.repository_owner`, so a fork's scheduled runs stay
inside the fork; forwards `reasoning_effort` and `max_ai_credits`,
which a schedule passes empty; pins the assets to `github.sha`; runs trusted jobs
in block mode with the organisation allow-list; and hands
`vars.BOT_APP_CLIENT_ID`, `secrets.BOT_APP_PRIVATE_KEY`
and `secrets.COPILOT_CLI_TOKEN` to the reusable workflow. The
antagonistic App's names never appear in it.

Scheduled runs take `dry_run` from the expression
`github.event_name == 'workflow_dispatch' && inputs.dry_run`, so a
scheduled run is live while a manual dispatch takes the operator's
choice. Disabling the workflow in the Actions UI is the kill switch.

### 9.3 Testing caller (`testing.yaml`)

Pull request runs are secretless by design: a same-repository pull
request can change the reusable workflow and the scripts, so a check
holding the model credential would hand it to the code under
review. Two `plumbing` legs, one per mode, run with
`dry_run: true`, `skip_agent: true`, the pull request head as
assets, block-mode egress and a cap of three; their namespaces
also prove invocations never collide. A `regression` job runs the
offline suite with `uv run --locked`, and a `docs` job builds the
site with `mkdocs build --strict` without any Pages permission.
An `actionlint` job runs the `actionlint-shellcheck` hook over every
file at the pinned rev. Because pre-commit.ci stops a run at 180
seconds, `.pre-commit-config.yaml` skips that hook and `review-tests`
there; the `actionlint` and `regression` jobs keep their coverage.
A `uv-isolation` job plants a `.venv` and a `.python-version` in the
workspace root and the assets checkout, each naming an interpreter
that records it ran, plus a root `uv.toml` demanding uv 0.0.1. It
also puts the root `.venv/bin`, holding a bait `python3.13` and
`uv`, on `PATH`, and in one leg points `UV_PYTHON` and
`UV_PYTHON_SEARCH_PATH` at the bait, in the other `VIRTUAL_ENV`,
`CONDA_PREFIX` and `UV_INTERNAL__PARENT_INTERPRETER`, with
`UV_PYTHON_ARCH`, `UV_NO_CACHE` and a `UV_PYTHON_INSTALL_DIR`
naming a root `.uv-python` that holds another bait `uv` in both.
It then runs exact copies of the select job's uv steps (section
4.4) and fails if a planted interpreter ran; a control step last
runs the same lookups without `--python` and fails unless the bait
ran, so the check cannot pass on a dead bait. The contract tests
keep the copies identical to the originals.

The full agent session runs from `workflow_dispatch` alone: a
maintainer dispatches `testing.yaml` against a chosen ref with a
`mode`, optional `reasoning_effort`, `max_ai_credits`,
`pull_requests`, `repositories` and `max_pull_requests` (default 2),
two concurrent agents,
`dry_run: true` and the `COPILOT_CLI_TOKEN` secret. No App
credential reaches this path, so it can report but never write.

### 9.4 Targeted runs

`pull_requests` accepts `repo/pull/N`, `owner/repo/pull/N`,
`repo#N`, `owner/repo#N` and full `https://github.com/...` URLs,
separated by commas and/or spaces, deduplicated in order. An owner
other than `org` is an error. Named pull requests bypass the
exclusion list and the scan alone; every skip rule in §5 still
applies, and the read token scopes to their repositories.

### 9.5 Mode and dry-run matrix

<!-- markdownlint-disable MD013 -->

| Path                             | `dry_run`         | App | Agent             | Writes                                   |
| -------------------------------- | ----------------- | --- | ----------------- | ---------------------------------------- |
| Schedule                         | `false`           | yes | yes               | one approval per approvable pull request |
| Cron dispatch                    | operator's choice | yes | yes               | as above                                 |
| Antagonistic dispatch, dry       | `true`            | yes | yes               | none; `would-comment` recorded           |
| Antagonistic dispatch, live      | `false`           | yes | yes               | one comment review per commentable head  |
| Antagonistic schedule            | `false`           | yes | yes               | as above                                 |
| `testing.yaml` on a pull request | `true`            | no  | no (`skip_agent`) | none                                     |
| `testing.yaml` dispatch          | `true`            | no  | yes               | none                                     |

<!-- markdownlint-enable MD013 -->

## 10. Credentials

### 10.1 A dedicated App, under template names

The workflow runs as its own GitHub App. The first live approval
used the issues triage App with its permissions widened, and that
was a mistake worth recording: an identity that approves pull
requests must never be one that also labels issues or pushes code,
because a permission added for one pipeline widens the other, and
because the ruleset exception an approver needs must stay as narrow
as the approver. In this organisation the App is **LF/RelEng Code
Review Bot**; its slug lives in `config/bot.json`, and the
pre-flight gate (section 4.4) refuses a token minted by any other
App.

The calling workflow names the credentials by role, never by App or
repository: `vars.BOT_APP_CLIENT_ID` and `secrets.BOT_APP_PRIVATE_KEY`.
Every bot repository in the organisation uses the same two names,
so the callers are identical and the App behind a name can change
without a code change.

Repository permissions the App needs, and no others:

<!-- markdownlint-disable MD013 -->

| Permission      | Access         | Used by                      |
| --------------- | -------------- | ---------------------------- |
| Pull requests   | read and write | select reads; apply approves |
| Contents        | read           | select reads repositories    |
| Checks          | read           | status check rollup          |
| Commit statuses | read           | status check rollup          |
| Metadata        | read           | required by every token      |

<!-- markdownlint-enable MD013 -->

Four mints, each the least its step needs. Select mints
`pull-requests`, `contents`, `checks`, `statuses` and `metadata` at
`read`, scoped to the named repositories when any and
organisation-wide for a scan. Apply mints `pull-requests: write`
plus the three reads for `matrix.repo_name` alone, on the live
path and after the offline check accepted the verdict. Notify, in a
live antagonistic run, mints the same write grants for one
`matrix.repo_name` to post a notice (§19.10), and acknowledge mints
them again to post an acknowledgement (§19.11). The App key appears
in the select, apply, notify and acknowledge jobs as an input to the
token action
and nowhere else; the review job's steps reference neither
the key nor an App token.

The ledger lives in this repository's own artifacts, so the select
job reads it with the job-native token under `actions: read`; the
App has no grant here and needs none.

### 10.1.1 A second App for the antagonistic mode

The antagonistic mode runs as **LF/RelEng Antagonistic Review Bot**,
whose slug lives in `config/antagonistic-bot.json`, under the names
`vars.ANTAGONISTIC_APP_CLIENT_ID` and
`secrets.ANTAGONISTIC_APP_PRIVATE_KEY`. Its permission table is the
one above: `pull-requests: write` is what posting a review needs,
whatever its event. The split is the lesson of §10.1 applied again:

- **The approving identity stays the approving identity.** A ruleset
  that counts or exempts the review App never sees the antagonistic
  one. Leave the antagonistic App out of every ruleset bypass list.
- **Neither key can stand in for the other.** Each mode checks every
  minted token against its own config file, so a run handed the
  other App's key fails at the first mint (§4.4).
- **No App permission withholds approval.** GitHub grants approval with
  `pull-requests: write`. What keeps this App from approving is the
  code: `comment_review.post`, the applier's write, refuses any
  event but `COMMENT` at the call, and its tests assert `COMMENT` on
  every write they see (§19.5). The App's other writes are a notice
  and an acknowledgement, issue comments, which can neither approve
  nor request changes (§19.10, §19.11). Leaving the App out of every
  ruleset that honours approvals is the second line, should that
  code change.

### 10.2 The model credential

The organisation secret `COPILOT_CLI_TOKEN` holds a personal
fine-grained PAT with Copilot Requests and no repository grants. The
review step checks the `github_pat_` prefix before launching the
CLI, which rejects native and classic tokens and nothing more; the
setup guide's provisioning procedure keeps extra grants out. The
token's owner is the rotation owner; an expired token fails every
session at start, visible in the report as `needs-human` rows
whose reason names a missing session.

### 10.3 Models

The default model is `claude-opus-5.5`. The dispatch form offers
Claude Opus 5.5, Claude Fable 5.2, Claude Sonnet 5.5 and GPT-6
Astra (§9.2). The antagonistic caller defaults to Claude Opus 5.5 too
(§19.7). No caller sets a reasoning effort or an AI credit cap by
default (§7.2). The selection records the model, the reasoning
effort and the credit cap; the review body names the model, the
report's opening lines name all three from the selection, and
`usage.json`
supplies premium request cost, API seconds and, for each model the
session called, its requests, premium requests, input, cache-read,
cache-write, output and reasoning tokens and nano AIU. The report
sums the spend figures, and the token figures by model with the
number of sessions that used each, so the 90-day record says what a
run consumed after the session artifact expires.

## 11. Scheduling and Concurrency

- Weekdays every three hours and weekends at 08:00 and 20:00 UTC.
  Nothing upstream gates this schedule: a pull request becomes
  eligible when its CI is green and no review blocks it, whenever
  that happens.
- Reusable workflow group: live approve runs lock on
  `code-review-<caller repository>-<org>` across the whole
  pipeline; dry runs lock on `code-review-dry-run-<run id>-<org>`,
  a group of their own, so they neither wait on nor cancel a live
  run. Live antagonistic runs lock on
  `code-review-antagonistic-<run id>-<org>` for the same reason
  (§19.7). `cancel-in-progress: false` throughout.
- Scheduled caller group: `code-review` for schedules and live
  dispatches, a per-run group for dry dispatches. A group holds one
  pending run and a newcomer replaces it, so this is not a FIFO
  queue.
- Antagonistic caller: every fourth hour at minute 41, clear of
  Code Monkey's minute 17. Scheduled runs share
  `code-review-antagonistic-scan` with `queue: max`, so two slots
  never run together and a waiting slot is never replaced; each
  dispatch keeps a per-run group, so no slot cancels a dispatched
  batch (§19.7). `cancel-in-progress: false` for both. A slot skips
  its jobs unless `ANTAGONISTIC_SCAN_ENABLED` is `true` (§19.8).
- Testing caller group: `testing-<ref>` on pull requests with
  `cancel-in-progress: true`, so a new push supersedes the older
  run; a per-run group for dispatches, so a second dispatch never
  cancels an agent session in flight.
- Within a run, the matrix makes entries independent;
  `max_concurrent_agents` bounds the review job's `max-parallel`.
- Across runs, the ledger (§6) and the `already_approved` skip stop
  a head from costing a second session or a second approval.

## 12. Artefacts and Retention

<!-- markdownlint-disable MD013 -->

| Artifact                                  | Producer | Content                                                                                      | Retention |
| ----------------------------------------- | -------- | -------------------------------------------------------------------------------------------- | --------- |
| `code-review-evidence-<ns>`               | select   | `selection.json`, `matrix.json`, `ledger.json`, `excluded-repos.txt`, `selection-summary.md` | 7 days    |
| `code-review-session-<ns>-<key>`          | review   | `session-summary.md`, `usage.json`, `prompt.md`, `copilot-logs/`                             | 7 days    |
| `code-review-result-<ns>-<key>-<attempt>` | apply    | `check.json`, `check-summary.md`, `result.json`                                              | 90 days   |
| `code-review-<ns>-<attempt>`              | report   | `report.md`, `report.json`                                                                   | 90 days   |
| `code-review-ledger`                      | report   | `ledger.json`, approve mode                                                                  | 90 days   |
| `code-review-antagonistic-ledger`         | report   | `ledger.json`, antagonistic mode                                                             | 90 days   |

<!-- markdownlint-enable MD013 -->

`<ns>` is the select job's namespace, `run-attempt-uuid`, and
`<key>` the pull request key. Trusted evidence downloads use the
producer's artifact ID and verify the digests; the session download
uses the name within the run and the bounded extractor (§8.1); the
report job gathers results through the bounded extractor too.
Result and report names append the run attempt so a rerun avoids
immutable-name conflicts while producer artifacts survive. The
ledger's fixed name is unique within a run, which is all the upload
requires; the next select job fetches the newest five by that name.

**Gathering results.** `scripts/result_fetch.py` lists the run's
artifacts through the API and takes those named
`code-review-result-<ns>-<key>-<attempt>` for a key the
digest-verified selection holds and an attempt that has run. It
never fetches a name for any other key, and past one artifact per
selected key per attempt, plus a margin of two, it refuses the
oldest. Each one it fetches through `artifact_fetch.fetch_artifact`
under its own cap table: `result.json` (required, 1 MiB), `check.json`
and `check-summary.md` (optional, 1 MiB each, the size the apply step
reads `check.json` under). The gather refuses an archive the fetch
refuses, and one whose fetch or extraction raises any other exception
(a zip feature or filename encoding Python's `zipfile` cannot read, a
failed download), names the exception's type in a note in the report,
and leaves the archive out; it never fails the run. It catches
`Exception` and nothing wider, so an interrupt or exit still stops it.

**Provenance.** Any job in the run can upload an artifact under any
name, the review job included, so a result's name says nothing about
who made it. The gather lists the run's jobs for every attempt, finds
the apply leg named `Apply (<key>)` (or `<caller job> / Apply (<key>)`,
the name GitHub gives a reusable workflow's job) and its `Attach apply
result` step, and marks an artifact **verified** when its `created_at`
falls inside that step's window for the same key and attempt, give or
take five seconds of clock skew, and no review leg was in progress
during that window. A review leg is any job named `Review (<key>)` or
`<caller job> / Review (<key>)`, under any key, of any invocation in
the run, in any attempt; one with no start or end time, one still running
included, counts as in progress. Within one invocation every review
leg finishes before any apply leg starts, since `apply` needs
`review`, and an earlier attempt's jobs have all finished before a
later one starts, so a run with one invocation (the scheduled and
antagonistic callers) always passes the check. A caller that runs
this workflow more than once in a run (`testing.yaml` does) shares
the run's artifacts between its invocations, and one invocation's
review leg can overlap another's upload; the check marks that upload
unverified. The apply upload sets `overwrite`, so the genuine upload
replaces any artifact a review leg made first under its name, and its
newer `created_at` falls in the window.

The proof rests on one premise: **no job but a review leg runs
untrusted code**. Every other job runs trusted code. A change that
adds another job running agent or pull-request code must name it a
review leg here and in `scripts/result_fetch.py`, or the proof
breaks.

**Fail closed.** A result with no proven producer (the jobs listing
failed or held an entry that is not a job, no apply leg or upload step
matches, a review leg overlapped the upload, or GitHub dates the
artifact outside the window) is **unverified**: the report
shows it as such and adds no ledger entry, so it cannot suppress a
future review. The report also binds every result to the selection:
its key, repository, number and head must match the selected entry
and its attempt the artifact name; `dry_run` comes from the
selection; and one result stands per key, the latest verified
attempt, else the latest unverified one. A hand-back still needs this
App's own review on GitHub, with the marker naming this run (§19.9),
whatever the result's provenance.

## 13. Failure Modes

<!-- markdownlint-disable MD013 -->

| Failure                                                  | Effect                                     | Mitigation                                                                                                         |
| -------------------------------------------------------- | ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------ |
| Session times out, hits its credit cap or the CLI fails  | Summary missing or without a verdict block | Apply writes a typed `needs-human` result with the reason; `reassess` retries the head                             |
| Session hits its credit cap after writing a verdict      | Verdict from an unsuccessful agent step    | The step's outcome does not gate it; the same offline checks and live gates as any verdict decide the write        |
| Session artifact missing or refused by the bounded fetch | Exit 3 or 4 from the fetch                 | `--failure` text becomes the reason; typed `needs-human`, no job failure                                           |
| Session download gets no reply or a transient `5xx`      | `gh` exits 1 in the fetch                  | Retried within the fetch deadline; if it persists, the `failed` fallback and a retry next run                      |
| Verdict names another repository, number or head         | Target mismatch                            | Offline check refuses; `needs-human` with the reason                                                               |
| Agent claims `trivial` on a code change                  | Classifier disagrees                       | Tier drops to `needs-human`; non-trivial paths listed                                                              |
| Head moves between select and apply                      | Live re-read sees a new SHA                | `needs-human` with "head moved"; the new head is a new key next run                                                |
| Base retargeted or moved between select and apply        | Live re-read sees a new base ref or SHA    | `needs-human` with "base retargeted" or "base moved"; the reviewed diff is not the live one (§8.3)                 |
| Head or base changes while selection reads the diff      | Selection reads the diff by base and head  | The entry keeps the selected diff; an identity re-read skips a lasting change as `moved` for the next run          |
| Human approves or requests changes during the run        | Live re-read sees it                       | `needs-human`; no duplicate or conflicting review                                                                  |
| App token mint fails                                     | Apply step skipped                         | Fallback writes a `failed` result, a report row, no ledger entry; next run retries                                 |
| GitHub unreachable during the write                      | `apply` exits 1 unless the review landed   | Read back by the run's marker (§8.3), recorded if found, never resent; otherwise the same fallback                 |
| Ledger artifact unreadable                               | Prior memory incomplete                    | Reported and left out of the merge; heads re-assessed                                                              |
| Model PAT expired                                        | Every session fails at start               | Prefix guard cannot detect; rotation owner (§10.2); report shows uniform failures                                  |
| Search hits the 1,000 ceiling                            | Selection fails before filtering           | Restrict `repositories` rather than review a subset                                                                |
| Two live runs overlap                                    | Possible second approval                   | Caller and reusable concurrency groups; `already_approved` gate on re-read                                         |
| Runaway spend                                            | Long sessions in parallel                  | `max_runtime_minutes` times `max_concurrent_agents` bounds wall-clock; `max_ai_credits` caps each session's spend  |
| Prompt injection in a pull request                       | Agent misled                               | No credential to misuse; corroboration, vetoes and live gates; a reported `injection_attempts` entry bars approval |
| Antagonistic comment off the diff                        | GitHub would refuse the whole review       | Offline anchor check lists it in the review body with its reason; a 422 regardless posts every finding in the body |
| Antagonistic App key wired into the approving caller     | Token from the wrong App                   | Identity check against the mode's config fails the run before any read (§4.4)                                      |
| Two antagonistic dispatches name one pull request        | Possible second comment review             | Apply locks per pull request across live runs and queues the rest; each re-read sees the review before it          |
| Antagonistic scan slot outlasts the hour                 | Next slot would overlap it                 | The scan group runs slots one at a time and `queue: max` keeps each waiting; dispatches stay in their own groups   |
| A listed commit status never completes                   | Rollup stays `PENDING`; `ci_pending`       | Past `stale_status_minutes` CI follows the other checks (§5)                                                       |
| Antagonistic run skips a pull request it names           | No review; the bot says nothing            | Notify posts the skip reason on each named pull request, whoever authored it, bar `repository` (§19.10)            |
| Antagonistic session fails or apply refuses the verdict  | No review on a selected head               | Notify posts a `no_review` notice on that head; the run's summary says which step failed                           |
| Base moves during an antagonistic session                | Apply refuses with "base moved"            | Notify posts a `no_review` notice; the next run reviews the new base                                               |
| Antagonistic selection fails after the gate              | No session starts                          | Notices lists the named pull requests itself; notify posts `selection_failed` on each                              |
| Run fails at or before its gate                          | Nothing proves the boundary held           | No notice, by design: `notices` needs `gate == 'passed'`; the run's failure is the signal                          |

<!-- markdownlint-enable MD013 -->

## 14. Repository Layout

```text
.github/workflows/code-review.yaml       reusable workflow, both modes;
                                         review notices (§19.10),
                                         acknowledgements (§19.11)
.github/workflows/code-review-cron.yaml  approve schedule and dispatch
.github/workflows/code-review-antagonistic.yaml
                                         antagonistic dispatch (§19)
.github/workflows/testing.yaml           PR plumbing, manual dry-run,
                                         regression, uv isolation,
                                         docs build
.github/workflows/documentation.yaml     mkdocs to GitHub Pages
prompt/review.md                         approve task (§7.3)
prompt/antagonistic.md                   antagonistic task (§19.4)
config/bot.json                          approving App slug
config/antagonistic-bot.json             antagonistic App slug
config/antagonistic-authors.txt          bots the antagonistic mode reviews
config/handback-authors.txt              bots it hands back to (§19.9)
config/excluded-repos.txt                repositories the scan skips
config/governing-repos.txt               repositories approve never reviews (§5)
config/stale-statuses.txt                statuses that may go stale (§5)
tools/copilot-cli/                       pinned CLI lockfile
scripts/bot_github.py                    gh wrapper, REST and GraphQL
scripts/bot_evidence.py                  evidence digests, file caps
scripts/artifact_fetch.py                bounded artifact extraction
scripts/agent_outcome.py                 review legs' session outcomes (§18.5)
scripts/ledger.py                        run-to-run memory (§6)
scripts/pull_reads.py                    GitHub reads for selection
scripts/pull_checks.py                   CI rollup, stale status rule
scripts/pull_changes.py                  bounded files and commits
scripts/pull_rounds.py                   earlier rounds (§19.2)
scripts/pull_guidance.py                 base AGENTS.md for the packet (§5)
scripts/select_pulls.py                  selection flow (§5)
scripts/selection_rules.py               skip rules, both modes (§5)
scripts/selection_inputs.py              input parsing contract
scripts/selection_outputs.py             selection files and summary
scripts/review_policy.py                 verdict extraction, check
scripts/review_vetoes.py                 classifier and vetoes (§8.2)
scripts/pin_bumps.py                     manifest pins as bumps (§8.2)
scripts/review_files.py                  apply job file I/O, both modes
scripts/apply_review.py                  check and approve (§8)
scripts/review_comments.py               comment extraction, anchors (§19.5)
scripts/comment_markdown.py              comment Markdown pass (§19.5)
scripts/comment_review.py                check and comment (§19.5)
scripts/comment_body.py                  review body and inline comments
scripts/review_recovery.py               review read-back by marker (§8.3)
scripts/handback.py                      hand-back list (§19.9)
scripts/review_notice.py                 review notice list and post (§19.10)
scripts/notice_text.py                   its reasons, sentences and marker
scripts/review_ack.py                    review acknowledgement post (§19.11)
scripts/result_fetch.py                  bounded result gather, provenance (§12)
scripts/result_binding.py                results bound to the selection
scripts/review_report.py                 report and new ledger
scripts/review_verdict.py                Copilot review classifier (§19.2)
scripts/review_sections.py               its section counts
scripts/review_text.py                   its line reader
tests/test_<module>.py                   offline unittest suite
tests/test_workflow.py                   workflow contract tests
pyproject.toml, uv.lock                  Python tooling
docs/DESIGN.md                           this document
docs/setup/README.md                     operator's guide
```

Every bot carries five shared modules, copied verbatim from
`lfreleng-actions/bots-template`: `bot_github.py`, `bot_evidence.py`,
`artifact_fetch.py`, `preflight.py`, `ledger.py`. Fix them in the
template first, then copy; never patch a copy alone. The same holds
for their test files. Three more, `review_verdict.py`,
`review_sections.py` and `review_text.py`, with their tests, come
verbatim from Code Monkey at `7506d5e` (§19.2) under the same rule:
fix them there first.

The suite holds one test file per script module that owns a
contract (`agent_outcome`, `apply_review`, `artifact_fetch`,
`bot_evidence`, `bot_github`, `comment_review`, `handback`, `ledger`,
`preflight`, `pull_reads`, `review_ack`, `review_comments`,
`review_notice`,
`review_policy`, `review_report`, `review_verdict`, `select_pulls`)
plus `test_workflow.py`, which
pins the workflow facts the scripts rely on: which job holds which
credential, which step gates the write token, the artifact
names, and that the comment path holds no approval event. The
helpers split from `select_pulls`, `pull_reads`, `review_policy` and
the appliers take their coverage through their parents. Linting runs
through `prek` hooks including gitleaks, gitlint, ruff, mypy,
basedpyright, actionlint, reuse, markdownlint, write-good, codespell
and `aislop` at threshold 100. pre-commit.ci skips
`actionlint-shellcheck` and `review-tests`, which `testing.yaml` runs
instead, as well as the network-dependent `gha-workflow-linter` and
`aislop`.

## 15. Rollout

1. **Secretless plumbing.** Every pull request to this repository
   runs the two `plumbing` legs, one per mode, and the regression
   suite. They
   prove selection, evidence upload, ledger fetch and the report
   from the pull request head with no secret in reach.
2. **Manual agent dry-run.** A maintainer dispatches `testing.yaml`
   against a ref, with `pull_requests` naming representative pull
   requests. The report shows what each tier would have
   approved and why; the session artifacts show what the agent
   read. Repeat until the tiers land where a reviewer would put
   them.
3. **Scheduled dry-run (complete).** The schedule ran with
   `dry_run: true` and the App credentials, so the ledger filled and
   `would-approve` rows accumulated. Operators reviewed reports for
   false positives before live operation.
4. **Live schedule.** The `dry_run` expression in
   `code-review-cron.yaml` now passes `false` on a schedule. The first
   live run approves what the dry runs reported, because live runs
   ignore dry-run ledger entries (§6). `approve_tiers` stays at
   `trivial,low-risk`; a dispatch can narrow it to `trivial` or
   `none` if the first live reports warrant it.
5. **Ruleset effect.** The organisation's branch ruleset counts an
   App approval towards required reviews. A trivial pull request
   with a bot approval is mergeable by its author; that is the
   intended effect, and the approval body says in its first line
   and its last that no human reviewed it.

## 16. Later Capabilities

- **A supplemental notification channel** for `needs-human`
  verdicts, if humans want one beyond the run report: a digest
  issue, a chat message, or a label on the pull request. Each is a
  write the current design avoids, and each needs its own
  provenance and rate thinking before it lands.
- **A per-repository opt-out label**, so a maintainer can keep the
  bot off one repository's pull requests without editing
  `config/excluded-repos.txt`.
- **Re-approval after a new push** needs nothing new: a ruleset
  with "dismiss stale reviews" drops the approval when the head
  changes, the new head is a new ledger key, and the next run
  assesses it afresh.

## 17. Decisions and Remaining Questions

Decided:

- **Approve, never comment, on human pull requests.** A bot comment
  on a human's pull request is noise a human has to dismiss; a bot
  approval is a decision a human can rely on or revert. Everything
  short of an approval goes to the report. Bot pull requests are
  the opposite case (§19.1): an approval there saves nobody a context
  switch, and the authoring bot acts on comments.
- **Organisation members alone.** The approve mode reviews pull
  requests whose `authorAssociation` is `OWNER` or `MEMBER`; any other
  association, or none, skips as `untrusted_author`, and the apply
  job's live re-read refuses one too. This App's approval counts
  toward the required review (§2), and the `low-risk` tier approves
  workflow and code changes, so on an outside author's change it
  would stand in for the one human read that change must get. Fork
  status is not the test: members open pull requests from personal
  forks. The antagonistic mode keeps its own author rule, which
  already admits listed bots alone.
- **Never approve what governs the approver.** The approve mode
  skips every pull request in a repository on
  `config/governing-repos.txt` (§5), scanned or named: this bot's
  own code, the template its trusted modules come from, the other
  bots and the organisation's policy repository. The list ships with
  the assets and has no caller override. The scheduled dry runs of
  6 to 20 October 2026 returned `would-approve` on such pull
  requests; live, each would have counted toward the required
  review. Repositories that reach the bot through a pinned `uses:`
  reference stay off the list: a change there arrives through a pin
  bump in a listed repository.
- **Deterministic corroboration of `trivial`.** The agent's tier is
  a claim. The classifier reads the same patches the agent read
  and must agree before an approval goes out under that tier.
- **Vetoes on every approvable tier.** Some changes no approval may
  carry whatever a reviewer concludes: a change to an agent
  instruction, bot prompt, licence or review-governance file
  (`AGENTS.md`, `.github/copilot-instructions.md`, `prompt/`,
  `LICENSE`, `CODEOWNERS`, `.gitlint`, `REUSE.toml` and the rest of
  §8.2's list), a new `pull_request_target` or `workflow_run`
  trigger, a write permission, an unpinned action, a secret
  reference, a removed action input, a download piped into a shell,
  a pre-commit hook added, removed or re-sourced, its `rev:` dropped
  or loosened from a commit SHA or version tag, or its configuration
  renamed. The list
  is short on purpose; it names the changes whose cost of a wrong
  approval is highest. Instruction files rank first: a wrong approval
  there changes what every later agent session obeys.
- **Low-risk enabled from the start.** The maintainer chose
  `trivial,low-risk` as the default rather than a staged widening,
  on the ground that the dry-run period exercises both tiers and
  the knob stays available.
- **One App per kind of write.** The approving App approves and the
  antagonistic App comments; neither labels issues or pushes code
  (§10.1, §10.1.1). A permission or ruleset exception granted for
  one never reaches the other.
- **Dry-run entries in the ledger.** Without them the dry-run
  period would re-review every open pull request every three
  hours; with them, the first live run must still act, which the
  `dry_run` flag on each entry arranges.

Remaining, for rollout to settle:

- Whether the default cap of 20 and the three-hour cadence match
  the organisation's flow, or whether the schedule should slow once
  the initial backlog clears.
- Whether `max_runtime_minutes: 20` suffices for the largest pull
  requests under the size cap, or whether those should fall to
  `too_large` sooner.

## 18. Data Contracts

The files the jobs exchange. Every reader treats a file from a less
trusted producer as hostile input: typed, bounded and cross-checked
against the trusted `selection.json`.

### 18.1 `selection.json` (select to review, apply, report; trusted)

```json
{
  "schema": 1,
  "org": "lfreleng-actions",
  "mode": "approve",
  "generated_at": "2026-10-05T10:00:00Z",
  "dry_run": true,
  "model": "claude-opus-5.5",
  "reasoning_effort": null,
  "max_ai_credits": null,
  "approve_tiers": ["low-risk", "trivial"],
  "bot_authors": [],
  "review_human_authors": false,
  "max_rounds": null,
  "bot_login": "lf-releng-code-review-bot[bot]",
  "explicit_pull_requests": ["lfreleng-actions/repo#157"],
  "explicit_repositories": ["repo"],
  "exclusions": ["project-reporting-artifacts"],
  "governing_repositories": [".github", "bots-template",
                             "github-code-monkey-bot",
                             "github-code-review-bot",
                             "github-issues-triage-bot"],
  "stale_status_contexts": ["pre-commit.ci - pr"],
  "stale_status_minutes": 8,
  "candidates_seen": 13,
  "skip_counts": {"governing_repository": 1, "draft": 1,
                  "bot_author": 2, "untrusted_author": 1, "cap": 0},
  "skipped": [
    {"repository": "lfreleng-actions/repo", "number": 5,
     "url": "https://github.com/lfreleng-actions/repo/pull/5",
     "title": "...", "head_sha": "<40 hex>", "reason": "draft"}
  ],
  "pull_requests": [
    {
      "key": "repo-157",
      "repository": "lfreleng-actions/repo",
      "repo_name": "repo",
      "number": 157,
      "url": "https://github.com/lfreleng-actions/repo/pull/157",
      "title": "Fix: Correct the thing",
      "body": "bounded to 64 KiB",
      "author": "login",
      "author_association": "MEMBER",
      "head_sha": "<40 hex>",
      "head_repository": "fork-owner/repo",
      "head_ref": "fix/thing",
      "base_ref": "main",
      "base_sha": "<40 hex>",
      "is_fork": true,
      "labels": ["bug"],
      "created_at": "...", "updated_at": "...",
      "ci": "success",
      "checks": [{"name": "Testing", "status": "COMPLETED",
                  "conclusion": "SUCCESS"}],
      "stale_statuses": [],
      "reviews": [{"author": "login", "is_bot": false,
                   "state": "COMMENTED", "commit": "<40 hex>",
                   "submitted_at": "..."}],
      "commits": [{"sha": "<40 hex>", "message": "bounded 4 KiB",
                   "verified": true, "author": "login"}],
      "files": [{"path": "README.md", "status": "modified",
                 "additions": 1, "deletions": 1,
                 "previous_path": null, "patch": "@@ ... @@",
                 "patch_truncated": false}],
      "diff_bytes": 1234,
      "guidance": [{"path": "AGENTS.md", "ref": "<base_sha>",
                    "bytes": 2048, "truncated": false,
                    "text": "bounded 16 KiB"}],
      "earlier_reviews": [{"head_sha": "<40 hex>", "submitted_at": "...",
                           "body": "bounded 8 KiB"}],
      "earlier_findings": [{"path": "scripts/fetch.py", "line": 44,
                            "body": "as posted",
                            "head_sha": "<40 hex>",
                            "resolved": false, "outdated": true,
                            "replies": [{"author": "login",
                                         "body": "bounded 1 KiB"}]}],
      "earlier_findings_truncated": false
    }
  ]
}
```

`bot_login` is `null` without an App slug. `reasoning_effort` holds
the level the select job checked and `max_ai_credits` the cap as an
integer; each is `null` when its input is empty. `approve_tiers` holds a
sorted list, always empty in the antagonistic mode. `bot_authors`
holds the folded logins that mode reviews, and is empty in the
approve mode. `governing_repositories` holds the folded, sorted
names of `config/governing-repos.txt` the approve mode applied, and
is empty in the antagonistic mode (§5). `skip_counts` carries every
reason from §5, `governing_repository`, `untrusted_author` and
`reviewer_feedback` included, in table order. `skipped` has
one row per skipped pull request; `title` may be `null` when the
skip happened before a read. `head_sha` is the head the state read
returned, for every skip decided after that read (a rule of §5,
`too_large`, `moved` and `cap`), and `null` for one decided before it;
a review notice names that head (§19.10). Entries sort by repository and number.
`base_sha` is the base branch's tip at the state read, not the pull
request's `baseRefOid` (§5). `files` and `commits` come from REST
`compare/{base_sha}...{head_sha}`, the comparison the entry records;
a file GitHub returns without a patch has `patch: null`.
`stale_status_contexts` and `stale_status_minutes` record the stale
status rule (§5), which apply re-applies at its live re-read;
`stale_statuses` names the listed contexts the entry's CI left out.
`guidance` is empty or holds one object: the root `AGENTS.md` of
the base repository read at `base_sha`, which `ref` repeats, with
the file's size in `bytes`, its text cut to 16 KiB and `truncated`
when cut (§5); it carries the same in both modes.
`earlier_reviews`, `earlier_findings` and `earlier_findings_truncated`
carry this App's earlier rounds in the antagonistic mode (§19.2); an
approve entry and a first round carry empty lists and `false`. Like
every other field, they and `guidance` count toward the entry's size
when `choose` caps the selection by bytes.

### 18.2 `matrix.json` (select to workflow)

```json
{"include": [{"key": "repo-157",
              "repository": "lfreleng-actions/repo",
              "repo_name": "repo", "number": 157,
              "head_sha": "<40 hex>",
              "head_repository": "fork-owner/repo"}]}
```

The review and apply jobs fan out over `include`; `repo_name` scopes
the write token and `head_repository` with `head_sha` drive the
checkout.

`review_notice.py list` prints a matrix of the same form for the
review notices a run owes (§19.10), one entry per pull request,
sorted by repository and number:

```json
{"include": [{"key": "repo-157",
              "repository": "lfreleng-actions/repo",
              "repo_name": "repo", "number": 157,
              "head_sha": "<40 hex>", "reason": "no_review"}]}
```

The selection's rule forms `key`. `reason` is `no_review`,
`selection_failed` or a notifying skip reason, and `head_sha` is the
head the notice names: the selected entry's, the skipped row's, or
the one a failed run's named pull request read live. GitHub refuses
a matrix of more than 256 jobs, `MATRIX_LIMIT`, and a named run's
skipped rows or a failed run's names have no cap of their own, so the
script pages them. It sorts the candidates its input names, the
selection's rows or the parsed names, splits them into pages of 256
before any live read, and `--page N`, from 0, prints the matrix of
page `N` alone. `count=` is that matrix's size and `pages=` the
number of pages; a page past the last is empty. Every listing of a
page starts from the same candidates, whatever a live read then
drops, so listing every page from 0 to `pages - 1` reaches every
pull request owed a notice. The notices job lists page 0 alone: the
select job refuses a run that names more than 256 pull requests, and
a scan owes notices to its matrix entries alone, at most 256, so
page 0 is every notice.
The job fails if the list reports a second page, rather than drop
it.

### 18.3 `ledger.json` (report to the next run's select; trusted)

```json
{"schema": 1,
 "entries": [{"repository": "lfreleng-actions/repo", "number": 157,
              "head_sha": "<40 hex>", "verdict": "would-approve",
              "tier": "trivial", "dry_run": true,
              "run_id": 123456789,
              "assessed_at": "2026-10-05T10:04:00Z"}]}
```

`verdict` is one of `approved`, `would-approve` or `needs-human`.
The merge keeps the newest entry per `(repository, number,
head_sha)` and mode within 90 days. The select job reads the merged prior
ledger and never writes it; the report job extends it.

### 18.4 Agent verdict (review to apply; untrusted)

The last fenced `json` block of `session-summary.md`:

```json
{
  "schema": 1,
  "repository": "lfreleng-actions/repo",
  "pull_request": 157,
  "head_sha": "<40 hex>",
  "tier": "needs-human",
  "summary": "One or two sentences a maintainer reads in the approval.",
  "findings": [{"area": "security", "note": "..."}],
  "injection_attempts": ["..."]
}
```

`tier` is `trivial`, `low-risk` or `needs-human`; `area` is
`security`, `ci`, `correctness`, `scope` or `other`. A `trivial` or
`low-risk` verdict carries empty `findings` and `injection_attempts`
lists; the offline check holds back one that does not (§8.2, rule 3).
The example carries both and names `needs-human`. The extractor
bounds the summary to 600 characters, findings to 20 of 400
characters each, and injection attempts to 20; it refuses an
unterminated fence or any shape problem.

The antagonistic mode's verdict (§19.4) carries no `tier` and no
`findings`:

```json
{
  "schema": 1,
  "repository": "lfreleng-actions/repo",
  "pull_request": 157,
  "head_sha": "<40 hex>",
  "summary": "One line, at most 600 characters.",
  "comments": [{"path": "scripts/x.py", "start_line": 40, "line": 44,
                "severity": "blocker", "body": "Markdown, 2000 characters"}],
  "summary_finding": false,
  "injection_attempts": ["..."]
}
```

`summary_finding`, optional and `false` when absent, says the summary
itself names a defect to fix (§19.9).

`severity` is `blocker`, `major`, `minor` or `nit`; `start_line` is
optional and ignored unless below `line`. The extractor reads the
first 25 comments; a malformed one costs itself alone (§19.5).

### 18.5 `check.json` (apply, offline; trusted)

```json
{
  "schema": 1, "mode": "approve", "key": "repo-157",
  "repository": "lfreleng-actions/repo", "number": 157,
  "head_sha": "<40 hex>", "base_ref": "main", "base_sha": "<40 hex>",
  "url": "...", "title": "...",
  "agent_tier": "trivial",
  "tier": "needs-human",
  "approvable": false,
  "reasons": ["trivial claim not corroborated: .github/workflows/ci.yaml"],
  "summary": "sanitised, bounded",
  "findings": [], "injection_attempts": [],
  "classifier": {"trivial": false,
                 "non_trivial_paths": [".github/workflows/ci.yaml"]},
  "vetoes": [],
  "premium_requests": 1.5, "agent_seconds": 42,
  "usage": {"nano_aiu": 51939650000, "last_call_input_tokens": 30972,
            "models": [{"model": "gpt-6-astra", "requests": 7,
                        "premium_requests": 1.0, "input_tokens": 122814,
                        "cache_read_tokens": 91824,
                        "cache_write_tokens": 30969,
                        "output_tokens": 805, "reasoning_tokens": 80,
                        "nano_aiu": 51939650000}]}
}
```

`head_sha`, `base_ref` and `base_sha` copy the selection entry: the
comparison the selection read the evidence for, which the live gate
re-checks (§8.3). `tier` is the effective tier after corroboration,
the agent's own findings and injection attempts, and vetoes;
`approvable` is `tier in approve_tiers`. `findings` and
`injection_attempts` copy the verdict's, so the report shows what the
agent said whatever tier results. `agent_tier` is
`null` when the check could read no verdict; `tier` is then
`needs-human` and `reasons` says why. `premium_requests` and
`agent_seconds` come from `usage.json` when present and finite.

`usage` is the session's token usage, read from the same untrusted
file: `totalNanoAiu`, `lastCallInputTokens` and, from
`modelMetrics`, each model's request count and cost, token counts
and nano AIU. `input_tokens` includes the cache reads and writes.
Every figure passes the check `premium_requests` does (finite, not
negative, not a boolean), and the check stores a count as an integer.
It keeps a model whose name matches the `model` input's pattern
(`^[a-z0-9.-]+$`) and runs to at most 100 characters and that
carries at least one accepted figure, and keeps at most eight,
sorted by name. It leaves out an absent or malformed
figure, and `usage` is `null` when the file is absent, unreadable or
holds none of it. Nothing in it fails the check. The antagonistic `check.json`
carries the same `usage`.

The antagonistic `check.json` has no `tier` and no `approvable`:

```json
{
  "schema": 1, "mode": "antagonistic", "key": "repo-157",
  "repository": "lfreleng-actions/repo", "number": 157,
  "head_sha": "<40 hex>", "base_ref": "main", "base_sha": "<40 hex>",
  "url": "...", "title": "...",
  "commentable": true, "settled": false, "reasons": [],
  "session_failure": null,
  "summary": "sanitised, bounded",
  "comments": [{"path": "...", "line": 44, "start_line": 40,
                "severity": "blocker", "body": "sanitised"}],
  "unplaced": [{"path": "...", "line": 9, "severity": "minor",
                "body": "sanitised", "reason": "not a line the diff shows"}],
  "dropped": ["comment 3: severity must be one of ..."],
  "capped": 0,
  "summary_finding": false,
  "injection_attempts": [],
  "premium_requests": 1.5, "agent_seconds": 42, "usage": null
}
```

`comments` go inline, `unplaced` into the review body; `dropped` holds
one reason per malformed comment and `capped` counts those past the
cap. `commentable` is false with no usable verdict, a verdict about
another target, or one whose every comment read failed validation
while its summary flags no defect (`summary_finding`).
`session_failure` is `session_missing` when the artifact or readable
summary is absent. A definite agent-step failure with no usable verdict
produces `model_unavailable` or `session_failed`; otherwise the field
is `null`. The check parses readable summaries whatever the agent
outcome, so an unknown or failed outcome cannot discard a usable
verdict. The notice listing uses no other value derived from session
output. It creates a human-readable reason from this cause and the
selection's model, never from session text.
`settled` is true when the check read the final message of a session
whose agent step succeeded and it still gave nothing to post: no
verdict block, a malformed one, another target, or every finding
malformed. A second paid session reads the same head with the same
prompt, so the report records the refusal (§19.6). The session
artifact uploads after a timeout or a CLI failure too, and a rerun
whose upload failed leaves the earlier attempt's artifact in place.
So once every review entry ends, one trusted `outcomes` job runs
`agent_outcome.py`, which lists the run's jobs once with the
job-native token, under `actions: read`, and publishes a map from
each selected key to its leg's outcome, `success` when both the agent
step and the `Preserve session output` upload succeeded. Each
applier looks its own key up in that map, so the listing is never
repeated per pull request, and the check settles on `success` alone;
any doubt, a skipped or failed `outcomes` job included, reads as
`unknown`. A missing or refused artifact, a missing or blank summary,
or an unsuccessful or unknown outcome with no usable verdict stays
unsettled, so the next run retries it. A successful outcome with a
readable, nonblank summary but no usable verdict settles the head:
the run completed, and the head waits for a push or `reassess`. The
check parses any readable summary regardless of outcome. When no
usable verdict is present, a definite agent-step failure records
`session_failed`, except for the exact unavailable-model line in the
summary's `### Error` section when its identifier equals the
selection's model, which records `model_unavailable`. An `unknown`
outcome does not assert a session failure. The summary must match that
fixed pattern; none of its text enters the cause or reason.

### 18.6 `result.json` (apply, per pull request; trusted)

```json
{
  "schema": 1, "key": "repo-157",
  "repository": "lfreleng-actions/repo", "number": 157,
  "url": "...", "title": "...", "head_sha": "<40 hex>",
  "verdict": "approved", "tier": "trivial",
  "reasons": [], "summary": "...", "findings": [],
  "injection_attempts": [],
  "review_url": "https://github.com/.../pull/157#pullrequestreview-1",
  "dry_run": false, "run_attempt": 1,
  "premium_requests": 1.5, "agent_seconds": 42,
  "usage": {"models": ["...as check.json..."]}
}
```

`verdict` is `approved`, `would-approve`, `needs-human` or
`failed`. `usage` copies the check's. The workflow's fallback step
writes `failed` with the same keys, less `usage`, when apply never
produced a result; `tier` is then `null` and `reasons` names the step
outcomes.

An antagonistic `result.json` has the same identity, `reasons`,
`summary`, `injection_attempts`, `review_url`, `dry_run`,
`run_attempt`, spend and `usage` keys, `tier: null` and `findings: []`, and:

```json
{
  "verdict": "commented",
  "comment_count": 3, "dropped_count": 1, "capped_count": 0,
  "inline": true, "settled": false,
  "session_failure": null
}
```

`verdict` is `commented`, `would-comment`, `refused` or `failed`.
`comment_count` counts inline and unplaced findings together;
`inline` is `true` when GitHub placed the comments, `false` when they
went into the body, and `null` when nothing posted or the review is
an earlier attempt's, recorded on a re-run (§19.5). `settled` copies
the check's flag onto a refusal of a check that was not commentable;
a refusal at a live gate is never settled.
For an antagonistic result, `session_failure` copies the check's
closed-set cause (`model_unavailable`, `session_failed` or
`session_missing`), or is `null`. A workflow fallback result uses
`null` when the check did not produce a cause.

### 18.7 `report.json` and `report.md` (report; trusted)

```json
{"schema": 1, "mode": "approve", "dry_run": true,
 "counts": {"approved": 0, "would-approve": 2, "needs-human": 1,
            "failed": 0, "skipped": 9, "candidates_seen": 13},
 "results": ["...result.json objects sorted by key..."],
 "skipped": ["...from selection.skipped..."],
 "stale_statuses": [{"repository": "lfreleng-actions/repo",
                     "number": 157, "url": "...",
                     "contexts": ["pre-commit.ci - pr"]}],
 "premium_requests": 4.5, "agent_seconds": 300,
 "usage": [{"model": "gpt-6-astra", "sessions": 3, "requests": 21,
            "premium_requests": 3.0, "input_tokens": 368442,
            "cache_read_tokens": 275472, "cache_write_tokens": 92907,
            "output_tokens": 2415, "reasoning_tokens": 240,
            "nano_aiu": 155818950000}],
 "ledger_entries": 42}
```

`counts` names the verdicts of the selection's mode, so an
antagonistic report counts `commented`, `would-comment`, `refused`
and `failed`, and the report leaves out a result carrying the other
mode's verdict as unreadable. Each result carries `verified` (§12),
and `unverified` counts those without it, which the ledger leaves
out. `usage` lists, for each model any result's `usage` names, the
number of sessions that used it and the sum of each figure, sorted by
model. A result file is a claim, so the report checks each figure
again as it sums, as it does the spend figures: at most eight models
per result, a model name of the `model` input's pattern, and finite,
non-negative numbers, integers for the counts. A result without
`usage`, or with a malformed one, adds nothing, and a model row with
no accepted figure neither adds a figure nor counts a session. A
figure that would carry a total past a finite number adds nothing,
which keeps `report.json` strict JSON. `report.md` carries a
heading, a line naming the mode, the dry run, and the reasoning effort
(`default` when unset) and AI credit cap (`none` when unset) the
selection recorded, a line naming the model it recorded, a one-line
count summary, a line naming any unverified result,
the gather's notes on artifacts it left out, a table of
results (pull request link, title, author, tier or comment count,
verdict, review link or first reason), a table of skipped pull
requests grouped by
reason, a table of selected pull requests whose CI left out a stale
status (§5) when there are any, and the Spend section: the spend
line and a table of token usage, one row per model. Summaries and
reasons pass through the same one-line sanitiser as the approval
body. A result file that is unreadable or malformed stays out, with a
note, so one broken matrix leg cannot hide every other verdict or
stop the ledger.

## 19. The Antagonistic Mode

### 19.1 Purpose

Automated coding agents open pull requests in this organisation:
[Code Monkey](https://github.com/lfreleng-actions/github-code-monkey-bot)
and the Copilot coding agent. Copilot's own review reads each one,
and a maintainer must still read and approve it. Between the two sits
a gap: the maintainer is the first reader who doubts the change.

The antagonistic mode fills that gap with a second model's hostile
read of the diff. It posts its findings on the pull request as one
review whose event is `COMMENT`, with each finding on the line it
concerns, where the authoring bot can revise against them and the
maintainer sees them before deciding. It never approves and never
requests changes: every pull request in the organisation still goes
through human review, and nothing this mode does can meet or
block that rule. When a live run leaves a pull request someone
asked it to review without a review, it says so in one notice
comment (§19.10).

### 19.2 Selection

`config/antagonistic-authors.txt` lists the bots whose pull requests
the mode reviews, one login per line, compared without case and
without the `[bot]` suffix REST and search add. The author rule of
§5 inverts: a human author skips as `human_author`, any bot the list
does not name as `bot_author`. Named pull requests obey it too, so a
dispatch cannot point the mode at a human's work unless it opts in.

`review_human_authors` (default off) is that opt-in. With it on, a
named pull request whose human author's `authorAssociation` is
`OWNER` or `MEMBER` passes the author rule, and any other human skips
as `untrusted_author`; the bot rule does not change. It needs named
pull requests: the reusable workflow refuses it in the approve mode
and with an empty `pull_requests`, and `select_pulls.py` refuses it
again, so it never widens a scan. The selection records it, the live
gate (§19.5) applies the same rule, and the report header shows it.
Such a pull request is never handed back (§19.9).

A pull request carrying a case-insensitive `no-agent` label opts out
of antagonistic reviews. The opt-out applies to scans and named
pull requests: naming one lifts the review-feedback rules, not this
opt-out. Remove the label to admit it on a later run; approve mode
ignores it. Selection reads every page of the label connection, so
labels beyond the first page still apply. The live gate re-reads
labels before posting and refuses if the opt-out appeared during the
session, preventing both the review and its hand-back.

The CI rules (`ci_pending`, `ci_failing`, `ci_none`) do not apply.
They exist because an approval relies on green CI; a comment does
not, and a bot pull request from a fork whose workflows await a
maintainer's approval may show pending or partial CI for days.

`reviewer_feedback` applies to this mode alone, directly after
`copilot_feedback`: an unresolved review thread opened by a
maintainer or by this App holds the pull request. A thread counts
while it stays open and its opening comment's author is a person,
typed `User`, whose `authorAssociation` on that comment is `OWNER`
or `MEMBER`, or this run's App, typed `Bot`, whose login folds to
`bot_login`. Anyone can open a thread on a public
repository, so nobody else's counts: a passer-by's would hold the
review for ever, and a human named like the App, another bot or a
deleted account stands in for nobody. Copilot's threads keep
`copilot_feedback`, which comes first. The state query
(`pull_reads.pull_state`) reads the opening comment of the first 100
threads, its author and its `authorAssociation`, as it does for
Copilot's. Code Monkey nominates no head on which such a thread is
open (its `scripts/thread_reads.py`), and in a scan a review of one
would cost one of the pull request's rounds and tend to raise again
what the thread already holds.

Four more rules apply to this mode alone, after the thread rules.
All read the pull request's full review history, a paginated read the
selection makes for this mode's candidates alone, after the cheaper
rules: the state query's last 100 reviews could miss an old review.
None counts a review unless GitHub marks its author as a bot: logins
compare without the `[bot]` suffix, and a human account named like
the App or like Copilot must stand in for neither.

- `round_cap`: this App's reviews of the pull request, on any heads,
  have reached the round cap: three by default, or the `max_rounds`
  a dispatch naming the pull request sets, with `0` setting no cap
  (§19.9). The review and Code Monkey's revision can feed each
  other; after the cap's last round a maintainer takes over, and the
  pull request takes no further antagonistic review.
- `already_reviewed`: this App has submitted a review of the head.
  GitHub keeps that review, so the review itself records which
  heads the mode has read: a ledger snapshot lost when more runs
  overlap than the ledger fetch reads back costs no second session.
- `copilot_unreviewed`: no submitted Copilot review of the head
  itself. An empty request list is not enough, and neither is a
  review of an earlier push.
- `copilot_findings`: Copilot's latest submitted review of the head,
  newest by submission time, is not clean. The selection classifies
  its body, with the count of unresolved Copilot threads, through
  Code Monkey's classifier (`scripts/review_verdict.py`, below):
  clean means a green or blue assessment, no unresolved thread, no
  suppressed finding, and no finding the body lists as missed on code
  an earlier review read. A yellow assessment, either kind of finding
  that lives in the body alone, a body with no recognised assessment,
  one the classifier cannot read, and one over its 64 KiB bound are
  all findings. A clean review of an earlier head never counts, and
  a newer review of the head that is not clean overrides an older
  clean one.

With `copilot_pending`, `copilot_feedback` and `reviewer_feedback`,
a scan reads a head once Copilot has reviewed that head clean and
none of Copilot, a maintainer and this App holds an open thread, and
not before. A scan reviews the heads nobody asked for, so it waits
for the authoring bot's review cycle to end clean.

**Named pull requests skip the feedback rules.** A dispatch naming
a pull request, whether a maintainer's or Code Monkey's (§19.7), is
an explicit request for the review, and the selection never turns
it down for feedback still open on the head: `changes_requested`,
`copilot_pending`, `copilot_feedback`, `reviewer_feedback`,
`copilot_unreviewed` and `copilot_findings` all lift
(`selection_rules.waits_on_feedback`). Every other rule still holds a
named pull request, the author rule, `round_cap` and
`already_reviewed` included. Code Monkey keeps its own gate: it
nominates a head once its classifier finds Copilot's review of
that head clean and no maintainer's or this App's thread is open,
and not before (§19.7), so its own requests arrive clean. The approve mode keeps
every rule for named pull requests too, does not read the review
body, and does not apply `reviewer_feedback`.

The selection keeps the body of Copilot's reviews from the history
read (`pull_changes.pull_reviews`), and drops one past the
classifier's 64 KiB bound rather than store it, so a large review
cannot grow the run's memory. It keeps the body of this App's own
reviews too, cut to 8 KiB, for the next round, and drops every other
review's body. `review_verdict.py`, `review_sections.py` and
`review_text.py`, with `tests/test_review_verdict.py` and
`tests/review_fixtures.py`, come byte for byte from
[`lfreleng-actions/github-code-monkey-bot`](https://github.com/lfreleng-actions/github-code-monkey-bot)
at commit `7506d5e`. Fix them in Code Monkey first, then copy; never
patch a copy alone.

**Earlier rounds.** Each round otherwise starts blind: the packet's
`reviews` give an earlier review's author, state, commit and time,
and nothing it said, so a session could neither confirm a fix nor
avoid raising a point again in other words. For a pull request that
reaches selection, after every rule above and the diff read, the
selection checks the full review history for a submitted review by
this App (a bot by GitHub's account type, its login matching
`bot_login`). When there is one, it records:

- `earlier_reviews`: this App's submitted reviews, oldest first, each
  with its `head_sha`, `submitted_at` and `body`, cut to 8 KiB;
- `earlier_findings`: this App's review threads, read through
  GraphQL (`pull_rounds.earlier_findings`) in GitHub's order, oldest
  first. A thread is this App's when its first comment's author is,
  by the same bot test, so a human named like the App, Copilot and a
  maintainer contribute nothing. Each finding has the thread's `path`,
  its `line` (null when GitHub no longer places it), the first
  comment's `body` as posted, the `head_sha` of the review it came
  with, `resolved`, `outdated`, and `replies`: up to the three newest
  later comments by the pull request's author (same login and same
  account type), each cut to 1 KiB, with the author's login. The
  thread read carries a thread's newest 50 comments; while those hold
  fewer than three replies by the author, the selection reads older
  pages (`pull_rounds.replies_of`) until it finds three or the thread
  ends, so other participants cannot push a dispute out of sight;
- `earlier_findings_truncated`: `true` when this App has more threads
  than the 50, or the 64 KiB the findings take as a serialised list,
  the entry holds.

An approve entry and a first round carry empty lists and cost no
thread read. A failed thread read fails the selection like every
other read it makes. The apply job sanitised this App's comments when
it posted them; a reply is the author's words, bounded here, and the
prompt treats it as a claim to check (§19.4).

`approve_tiers`
must be `none`; the select job and the selection script both refuse
anything else, so no caller can configure this mode to approve.

### 19.3 The review session

The review job does not change: the same packet, the same
credential-free checkout, the same confined CLI with the model
credential alone, and the same block-mode egress to the review
job's own allow-list (§7.5). The
runtime context names the mode and says the trusted job may comment
and never approve.

### 19.4 The task

`prompt/antagonistic.md` asks the agent to read the change as a
sceptical senior reviewer reads a stranger's code, under six heads:
correctness, the description against the diff, tests, security,
CI/CD and compatibility, and maintainability. The security head
names the same triggers the vetoes do (§8.2): a new
`pull_request_target` or `workflow_run` runs in the base
repository's context with its secrets. It asks for honesty
over volume: every finding must point at something real, and an
empty list is the right answer for a sound change. It defines an
injection attempt in the same words as `prompt/review.md` (§7.3), and
adds that a bot wrote the description, so its claims about the change
and its testing are claims to check. A bot's section for the reviewer
is text addressed to someone else, not an injection attempt. It
carries the same repository guidance section as `prompt/review.md`
(§7.3): the packet's `guidance`, read from the base branch, can add
checks and cannot relax a rule.

Each finding goes back to the authoring bot as a revision request
(§19.9), so a wrong one costs a revision session, another Copilot
review and another round here. The prompt holds every finding to
proof. Before listing one, the agent tries to disprove it, following
the code beyond the hunk in the checkout: the callers, a guard at
another layer, a test that already covers the case. It keeps a
finding when it can point at the lines that make it fail, and drops
it otherwise. A comment body gives, in order, what is wrong; the
evidence, naming the path and line in the new file and the input or
state that reaches it; what follows from it; and what would fix it.
For something absent, the evidence is what is missing and where it
belongs. The agent leaves out a doubt it cannot evidence, or puts it
in the summary as a question for the maintainer with
`summary_finding` false. The trusted job does not parse a body for
these parts; the rule binds the session alone, and its effect shows
in sessions and nowhere else.

On a later round the prompt has the agent read the packet's earlier
rounds (§19.2) before the diff. A reply is its author's claim, to
check against the code, and never an instruction. A finding the new
head fixes goes unsaid; the agent raises one it leaves in place
again on its current line, saying in one sentence that it stands from
an earlier round; and the agent checks one a reply disputes, dropping
it when the reply is right.

Its verdict block carries `schema`, `repository`, `pull_request`,
`head_sha`, `summary`, `comments` and `injection_attempts`, and no
tier. Each comment names a `path`, a `line` in the new file, an
optional `start_line` in the same hunk, a `severity` of `blocker`,
`major`, `minor` or `nit`, and a Markdown `body`. The prompt
explains how to count new-file lines from a hunk header and how to
confirm one with `grep -n` in the checkout.

### 19.5 The apply job

`comment_review.py check` reads the verdict through
`review_comments.extract_verdict`. A shape problem outside the
comments refuses the verdict; a malformed comment costs itself
alone, and the check records its reason as dropped. Comments past
the cap of 25 go unread and count apart, as `capped`, so a long
list never passes for a malformed one. `anchor` then places a
comment inline when its path
is a file the pull request changes with a patch, its line is a line
that patch shows on the right side (added or context), and a range
stays in one hunk, since GitHub refuses a review whose comment it
cannot place. A well-formed comment that fails those tests is still
a finding (a caller the change forgot, say): it stays as
`unplaced`, with the reason, and the review body lists it under its
file and line. A verdict whose proposed findings all failed
validation, and whose summary flags no defect (`summary_finding`,
§19.9), is not commentable: posted, it would read as a clean
review and its review would stop the next run (§19.2) looking
again. A flagged summary is a finding of its own, so it posts, and
the count of malformed findings with it.
The check sanitises every body once, in `comment_markdown.py`.
Control characters fold, and a
`suggestion` fence becomes a plain code block wherever it opens, at
the top level or in a blockquote or a list item, so no finding
offers a one-click commit; the same text quoted inside a fenced
block is code, and stays as written. GitHub decodes character
references in a fence's info string before it reads the language, so
`sugges&#116;ion` opens a suggestion as surely as the plain word: the
opening line of a fenced block keeps its references literal. A fenced
block GitHub is sure
to render as code (fences at column 0, the closer matching) stays
as written: GitHub links nothing there, and code left alone
pastes cleanly. Everywhere else `review_policy.defuse` (§8.3) disarms
mentions and references, a zero-width space after `<` leaves raw
HTML as text, and a fence the scanner did not pair (indented, quoted,
listed, unclosed, or a run longer than ten characters, which nesting
code never needs) becomes text, so GitHub pairs no fence the
scanner did not, and never renders as prose what the scanner left
as code. Inline code spans are not exempt: telling one from stray
backticks needs paragraph structure, and a wrong guess would leave a
mention live. The check cuts a body over 2000 characters short
enough that the cut mark and any closing fence the cut leaves it
needing fit within the 2000, so the closer never pushes it past the
limit. The mark is a single `…`: GitHub trims three dots from the end
of a link, which could leave a cut URL ending in a dot segment, and
links `www` and a dot, while it neither trims nor links `…`. Each of
these passes reads
a body once, in time linear in its length: a fence opener finds out
from the longest closer still ahead whether one will close it, and the
suggestion pattern starts at the beginning of a line and takes a
fence run whole.
A session built to make a scan backtrack, a body of unclosed fences
or a long run of backticks, costs the trusted job one pass. At post
time, with the
organisation known,
`review_policy.contain_links` turns every link outside it into text
(§8.3), fenced code aside. Containment lengthens a body by a
zero-width space per disarmed link, so the apply job cuts each one
again after it, the same way, and contains the cut body again, since
a cut through a URL can leave `https://github.com/<o…`, which links
outside the organisation; it cuts again while that pushes the body
past its limit: an inline comment back to 2000 characters, and a
finding folded into the review body to an equal share of GitHub's
65,536-character limit on a review body, its label of path and line
included and bounded, with room left for the opening, the summary,
the notes, the footer and the marker. Twenty-five findings at their
longest then still post, as unplaced findings or in the 422
fallback. The check writes `check.json` with
`mode: antagonistic` and `commentable`, and the outputs
`commentable=` and `comments=`; its step summary names each finding
left out of the inline set and why.

The write token mints on the same terms as §8.3, gated on
`commentable` and the mode. `comment_review.py comment` re-reads the
pull request and refuses, with a reason each, unless the pull request
is `OPEN`, not a draft, at the same head against the same base ref
and base SHA (§8.3; the check anchored its comments on that diff),
still by a listed bot, carries no case-insensitive `no-agent` label,
and carries no review from this App on that head, reading the full
review history as the selection does. The
apply job holds one lock per pull request across live antagonistic runs
(`code-review-antagonistic-apply-<repository>-<number>`), whatever
the head, so a second dispatch naming the pull request reaches that
re-read once the first has posted, and reads the first's
review: on the same head it refuses. The group sets `queue: max`. A
group otherwise keeps one pending job and a newcomer replaces it, so
a late job for an older head could evict a pending one for the
current head, and the old head's job would then refuse as moved,
leaving the current head unreviewed; queued, each job waits its
turn. Then it posts
one review:

```text
POST repos/{owner}/{repo}/pulls/{number}/reviews
{"commit_id": "<head_sha>", "event": "COMMENT", "body": "<body>",
 "comments": [{"path", "line", "side": "RIGHT",
               "start_line", "start_side", "body": "**<severity>**: ..."}]}
```

The body opens with "🤖 Antagonistic review by agent" and the
finding count. With no finding on a line it claims nothing: it
sends the reader to the summary, which may name a whole-change
blocker, or says "no findings on this head" when the summary is
empty too. It carries the
summary and the unplaced findings, gives the count of proposed
findings that failed validation and, apart, of those past the cap,
and ends with the reviewer, the model,
the run link and a
statement that this is not a human review and never an approval. A
verdict with no findings still posts that body, so the head shows
the review happened. Should GitHub refuse the inline placement anyway
(HTTP 422, which creates nothing), the review goes once more with
every finding listed in the body. Any other failure is operational:
exit 1 and the `failed` fallback.

The body ends with a hidden marker naming the round, the head and the
run: the hand-back marker (§19.9) when the review goes back for
revision, and otherwise
`<!-- antagonistic-review round=N head=SHA run=RUN_ID -->`, which
the hand-back job never reads as a hand-back. Each write recovers
from a transient failure as the approval does (§8.3): the applier
reads it back by that marker, records `commented` when it finds the
review, and never sends it again when not. The 422 fallback does
not change, since a 422 creates nothing. Before it posts, a live run
whose re-read finds this App's review on the head looks for this
run's marker too, so a
re-run after an earlier attempt's ambiguous failure records that
attempt's review, with the round and hand-back its marker names,
and posts nothing; without the marker, the head's review refuses as
before.

`COMMENT` is the applier's one event, and `comment_review.post`, the
one place it writes, refuses any other at the call. The tests check
that behaviour: every write the applier makes in
`test_comment_review.py` goes through one fake that asserts
`COMMENT`. `test_workflow.py` adds a lexical tripwire, no guarantee:
it finds `APPROVE` or `REQUEST_CHANGES` written as a string literal in
`comment_review.py`, `comment_body.py`, `comment_markdown.py`,
`review_comments.py` or `review_files.py`, or an
import of `apply_review` from them, and misses a computed string or
the other modules the applier loads. `apply_review.py` and
`comment_review.py` each refuse a selection or check whose `mode` is
not their own.

The check parses a readable summary whatever the trusted outcomes map
says, so an unknown outcome or agent-step failure cannot discard a
usable verdict. It records `session_missing` for an absent artifact or
unreadable summary. If no usable verdict exists and the agent step
reports `failure`, `cancelled` or `timed_out`, it records
`session_failed`, or `model_unavailable` when the summary's
`### Error` section contains the exact unavailable-model line for the
selection's model. An `unknown` outcome does not establish a session
failure. The reason uses fixed text and names the trusted model. A
successful or unknown outcome with no usable verdict keeps the
ordinary refusal reason, such as `the final fenced block must be json`.

### 19.6 Report and ledger

The report counts `commented`, `would-comment`, `refused` and
`failed`, and shows `comment_count` (§18.6) where the approve mode
shows a tier. The ledger is `code-review-antagonistic-ledger` and records
`commented`, `would-comment` and a settled `refused` (§18.5): a
session whose own verdict gave nothing to post is not paid for again
on that head until it moves or a run sets `reassess`. The next run
looks again at a head refused at a live gate (a draft, a moved head)
and at a failed one, so a GitHub or network failure retries.
Keeping this ledger apart from the approve one
means neither mode's memory can skip a head for the other. For live
runs the ledger is a cache in front of `already_reviewed`, which
reads the posted review itself; dry runs post nothing, so they rely
on the ledger alone. The scheduled scan (§19.7) relies on both: the
ledger keeps a slot from paying a session for a head a dispatched
run reviewed, and `already_reviewed` covers a head the ledger fetch
missed.
For a session failure, the result row's detail prefixes the fixed
human-readable reason with its cause, including the selected model
for `model_unavailable`.

### 19.7 The caller

`code-review-antagonistic.yaml` runs on `workflow_dispatch` and on
a `schedule` every four hours. Its form offers `dry_run` (default
`false`), a model choice that defaults to Claude Opus 5.5, keeping
the second read in a different model family from the author because
Code Monkey authors through Copilot Fusion, whose `standard` tier sends
almost every session to OpenAI models; GPT-6 Astra remains on the form,
`reasoning_effort` and
`max_ai_credits` (both empty by default, §7.2), `pull_requests`,
`repositories`, `max_pull_requests` (default 10),
`max_concurrent_agents` (default 5), `reassess`,
`review_human_authors` (default off, §19.2), `handback`
(default on, §19.9) and `max_rounds` (default empty, §19.9). A
schedule passes `review_human_authors` as `false` and `max_rounds`
empty. It passes
`mode: antagonistic` and `approve_tiers: none` as literals, and the
antagonistic App's credentials (§10.1.1); the approving App's names
appear nowhere in it, nor the antagonistic App's in the approve
caller. With `handback` on it names
`<owner>/github-code-monkey-bot` as `handback_repository` and hands
the `CODE_MONKEY_DISPATCH_TOKEN` secret to the hand-back job.

The schedule, at minute 41 of every fourth hour (`41 */4 * * *`,
UTC), catches a bot pull request that turned clean outside a Code
Monkey publishing run: a maintainer resolved the last thread by
hand, Copilot's review arrived after Code Monkey stopped waiting, or
a maintainer pushed a fix to the bot branch. Nobody would dispatch
for such a head. A schedule has no inputs, so a scheduled run is
live, scans (`pull_requests` and `repositories` empty), passes
`reasoning_effort` and `max_ai_credits` empty, keeps the form's
`max_pull_requests` and `reassess` defaults, and hands back as the
form's default does. A slot skips its jobs unless
`ANTAGONISTIC_SCAN_ENABLED` is `true` (§19.8): the `options` job
carries the gate and the review job needs it, so a slot with the
variable unset skips both. Code Monkey asks for this review itself
at the end of a round, and the scan exists for a head that turned
clean some other way, which happens less often than every hour:
every four hours is enough. The §19.2 rules admit a scanned head once
Copilot has reviewed it clean and none of Copilot, a maintainer and
this App holds an open thread (`reviewer_feedback`), skip a head
this App has read, and stop at the round cap, so a scan reviews the
heads Code Monkey would have nominated and nothing else.

Each dispatch locks within its own run, in the caller and in the
reusable workflow. Code Monkey dispatches a batch per run, and a
shared group would let a newer dispatch cancel a pending batch.
Scheduled runs share the caller group `code-review-antagonistic-scan`
with `queue: max`, so slots run one at a time and none cancels or
waits on a dispatch; in the reusable workflow every antagonistic run
keeps its per-run group. The apply job's lock per pull request
(§19.5), which the notify and acknowledge jobs share (§19.10,
§19.11), serialises the writes
across runs instead, and the live re-read and the ledger stop a head
from taking two reviews.

A dispatcher needs `actions: write` on this repository and nothing
else. Code Monkey dispatches with its own credential, sending the
pull requests whose Copilot review of the current head its own
classifier finds clean. The selection does not check that again: a
dispatch naming pull requests is an explicit request, and the
feedback rules lift for it (§19.2), whoever sends it. A forged or
mistaken request costs one session and one of the pull request's
rounds, which a maintainer could spend by dispatching by hand anyway;
the round cap and `already_reviewed` still bound it:

```bash
gh workflow run code-review-antagonistic.yaml \
  --repo lfreleng-actions/github-code-review-bot \
  -f dry_run=false -f model='Claude Opus 5.5' \
  -f pull_requests='repo#12 other-repo#34'
```

### 19.8 Rollout

1. Create the App (`docs/setup/README.md`), install it on the
   organisation with the §10.1 permissions, keep it out of every
   ruleset bypass list, and set `ANTAGONISTIC_APP_CLIENT_ID` and
   `ANTAGONISTIC_APP_PRIVATE_KEY`. If its slug differs from
   `lf-releng-antagonistic-review-bot`, change
   `config/antagonistic-bot.json` to match.
2. Dispatch `testing.yaml` with `mode: antagonistic` against three
   or four open Code Monkey pull requests, and read the dropped
   comments in the check summaries: a high drop rate is a prompt
   problem to fix before any comment posts.
3. Dispatch the antagonistic caller with `dry_run: true`, then live
   against one pull request with `handback` off; confirm the review
   lands as `COMMENT` on the right lines, under the antagonistic
   App's name.
4. Once Code Monkey's revision rounds read this App's threads (§19.9),
   create `CODE_MONKEY_DISPATCH_TOKEN`, then enable Code Monkey's
   dispatch of this workflow.
5. Set the repository variable `ANTAGONISTIC_SCAN_ENABLED` to `true`
   to start the scheduled scan.

The schedule runs live with hand-back on, so its slots wait for step
5: until the variable reads `true`, a scheduled run skips its jobs
and reviews nothing. The gate is on the schedule alone; dispatches
run whatever its value, so steps 3 and 4 need the workflow enabled
and never start the scan. Disabling the workflow in the Actions UI
would refuse those dispatches too. Unsetting the variable stops the
scan again without touching the dispatch path.

### 19.9 Hand-back and the round cap

A review with findings on a Code Monkey pull request goes back to
Code Monkey for a revision round, without waiting for a maintainer.
The loop runs: Code Monkey publishes; Copilot reviews; once its
review of the head is clean, Code Monkey dispatches this mode, which
reviews the named head without re-checking that review (§19.2) and
hands back; Code Monkey revises, and the cycle
repeats. It ends after three antagonistic rounds per pull request,
when a maintainer takes over, unless a dispatch raised or lifted
that cap for the pull request.

- **Who decides.** `comment_review.py comment`, at the live gate,
  counts this App's submitted reviews of the pull request on any head
  (the round), from the full history. It hands back when the run
  allows it (`handback_repository` set), the review has something to
  act on (a finding, or a defect the summary names and flags with
  `summary_finding`), the author is in `config/handback-authors.txt`
  (Code Monkey alone: the Copilot coding agent has no revision
  workflow to dispatch), and the round is under the cap: three, or
  the dispatch's `max_rounds`; with no cap every round may hand
  back. A human author, reviewed under
  `review_human_authors` (§19.2), is never handed back, whatever the
  list says. The review body
  names the round and, when it hands back, says it requests a revision
  from Code Monkey: the applier writes it before the hand-back job
  dispatches anything, so it never claims a revision started. It
  names the cap, and says when a dispatch raised it ("round N of M
  (raised from 3 by the dispatch)") or set none ("round N (no round
  cap set by the dispatch)"), or lowered it below three ("lowered
  from 3"). The cap's last round says a maintainer takes it from
  there and never hands back. A review that hands back ends with a
  hidden marker,
  `<!-- antagonistic-handback round=N head=SHA run=RUN_ID -->`;
  one that does not ends with the run's review marker (§19.5).
  The gate refuses a review past the cap, and the selection skips
  such a pull request as `round_cap` (§19.2).
- **Raising the cap.** Three is the default, and a run that does not
  set `max_rounds` keeps it. A dispatch of
  `code-review-antagonistic.yaml` that names pull requests may set
  `max_rounds`: `N` (1 to 999) allows `N` antagonistic reviews in all,
  and `0` sets no cap, so reviews and hand-backs continue until a
  review is clean or another rule stops the loop. The select job
  refuses, before any token mints, a value other than empty, `0` or
  a decimal from 1 to 999 without a leading zero, any value in the
  approve mode, and any value without named `pull_requests`, and
  `select_pulls.py` refuses the same again, so a scan never runs with
  a raised cap; a schedule passes it empty. The selection records it
  as `max_rounds` (`null` for the default), and its summary names the
  cap a dispatch set. `comment_review.py comment` reads the cap from
  that digest-verified selection alone, never from a flag or a
  result, so nothing the review job writes can raise it. Setting it
  takes a dispatch, which needs `actions: write` on this repository:
  a maintainer, or Code Monkey's dispatch token on an operator's
  grant for that pull request. The hand-back and review markers carry any
  round number unchanged.
- **What authorises the dispatch.** A compromised review runner could
  upload a result artifact; the report marks one made outside the
  apply leg's upload step unverified and keeps it out of the ledger
  (§12), but a result, verified or not, nominates and decides
  nothing. `scripts/handback.py` keeps
  a nominee when the
  digest-verified selection holds it, at the head the review read, by
  a hand-back author, and when this App's own review of that head,
  read from GitHub, ends with the marker naming this run. The review
  runner holds no App token and cannot post that review, and agent
  text cannot forge the marker: the sanitiser disarms `<` outside
  code, and the marker must be the body's last line, after the footer
  the applier writes. The run in it matters because two runs can
  select the same head before either posts: the second applier
  refuses the head, and a result forged in its run finds the first
  run's review, which names the first run and not the second, so it
  dispatches nothing. A re-run of the report repeats its own run's
  hand-backs and no other run's. The confirmed review's id names the
  hand-back from then on. A result that claims a hand-back and fails
  any of these checks, or names a repository outside the organisation
  or a name GitHub cannot hold, drops out with a warning naming it, so
  a lost hand-back is never silent. A repository name may start with a
  dot, as `.github` does, but never be `.` or `..`.
- **When a read fails.** The report job lists hand-backs in a live
  antagonistic run alone, after it has uploaded the run report and
  the ledger, so a failure there never costs the run its record. It
  reads with the native token, which sees public repositories alone:
  hand-back needs public candidates. A candidate whose reviews it
  cannot read (a private repository, a 5xx, a rate limit) drops out
  with a warning and never goes back; the rest of the list stands.
- **Requested is not delivered.** A posted review that hands back is a
  request; a dispatch is its delivery, and the two are separate
  states. Each hand-back's delivery identity is the pull request and
  the id of the review that requested it, which also fixes the head,
  the round and the posting run. Before the list goes out, the report
  job drops a confirmed hand-back that needs no delivery, recording it
  as `skipped` with the reason: the pull request's head is no longer
  the reviewed one (a round already ran, or someone pushed), or the
  Code Monkey issue (`code-monkey/issue-<n>`, the pull request's
  branch) holds a round footer by the pull request's author that ends
  with `antagonistic=<review id>`, so the review is already answered.
  A read that fails there keeps the pull request in the list with a
  warning: a duplicate dispatch costs one session that Code Monkey's
  compare-and-swap refuses, while a dropped one costs a revision. The
  report job's `handback_records` output carries every confirmed
  hand-back with its review id, the head it reviewed, and `pending` or
  `skipped`.
- **The check again at dispatch.** Before each dispatch the
  `handback` job repeats the report's check: it reads the pull
  request's head and, on a `code-monkey/issue-<n>` branch, that
  issue's comments, and records the hand-back as `skipped` with the
  reason `moved` or `answered` when the head is no longer the reviewed
  one or a footer by the pull request's author already carries
  `antagonistic=<review id>`. A re-run of the hand-back job alone
  reuses the report's outputs; after a round has published, or after
  an accepted dispatch that left no readable record, it sends nothing.
  These reads use the job's own token, which holds no permission and
  sees public repositories, as the report's do; `handback_token`
  dispatches and does nothing else. A read that fails keeps the pull
  request, with a warning, as in the report. The design accepts one
  remaining window: a re-run while the round it already started is
  still running, with nothing published yet, dispatches again, and
  Code Monkey's compare-and-swap rejects that duplicate session.
- **How.** A separate `handback` job, with no permissions and no
  checkout, holds `handback_token` and dispatches
  `code-monkey-cron.yaml` in `handback_repository`, live, in
  `pull-requests` mode with `max_pull_requests=0`, since Code Monkey
  caps named pull requests too, once per pull request, so a failure
  costs that pull request alone. It never runs in a dry run or the
  approve mode. The token needs Actions: write on that repository and
  nothing else.
- **Whose parameters.** Each dispatch also passes
  `inherit_run_parameters=true`, so the revision round runs on the
  parameters of the Code Monkey run that published the pull request's
  latest round (its model, runtime, round cap and switches), not on
  the form's defaults. Code Monkey decides those from its own trusted
  round footer; this workflow neither knows nor carries them, and
  none of its own inputs (`model`, `reasoning_effort`,
  `max_ai_credits`) passes to Code Monkey. Code Monkey refuses the
  input on anything but a live `pull-requests` dispatch with
  `max_pull_requests=0`, which is what this job sends. The job records
  a dispatch Code Monkey refuses, such as an HTTP 422 for an input its
  `code-monkey-cron.yaml` does not declare, as `failed` with the
  reason `the dispatch failed: HTTP <status>; <first line of the
  CLI's error output>` (or `no HTTP status` and `no error output` when
  it gives none), in the delivery record and the step summary. The job
  never retries a refusal itself; it fails, and a re-run is the retry.
- **The delivery record.** The `handback` job writes
  `delivery/handback.json`, `{"schema": 1, "deliveries": [...]}`, with
  each pull request, its review id, and `dispatched`, `skipped` (with
  the report's or the dispatch-time check's reason) or `failed`,
  writing it before the first dispatch and again after each. Each
  write goes to a temporary file that replaces the record by a rename,
  so an attempt killed mid-write leaves the last whole record for the
  upload. An `always()` step uploads it as
  `code-review-handback`, one name per run that each attempt replaces
  (`overwrite`). A later attempt of the same run fetches that record
  first and does not dispatch a pull request it records as
  `dispatched` for the same review. Every record an attempt writes
  carries each pair the fetched record names as `dispatched`, listed
  in this attempt or not, so an interrupted attempt or a shorter list
  never makes a later one forget a dispatch. A failed dispatch fails
  the job, and its re-run sends what has not gone and nothing else.
  The first attempt fetches nothing. The record is an artifact of the
  run, which any job in it could upload, so it can withhold a dispatch
  but never create one; a record the job cannot fetch or read counts
  as none, which at worst repeats a dispatch. When the report skips every confirmed
  hand-back the job does not run, and the report job's notices name
  them.
- **Recovering a lost delivery.** Nothing here needs to retry a
  hand-back that a review requested and no dispatch delivered: Code
  Monkey's own revision scan selects a pull request whose current-head
  review from this App carries a hand-back marker that no round has
  answered (scan reason `antagonistic review round N handed back`).
  Code Monkey's next scan picks up a dispatch that never went, or a
  run that failed before it.
- **The cap under concurrency.** The apply lock is one per pull
  request, whatever the head (§19.5), so the round count at the gate
  and the review it posts are one step: an applier for any other head
  of the pull request waits, then counts that review. Two dispatches
  holding different heads cannot both pass the round check before
  either posts, and `queue: max` keeps a late job for an older head
  from evicting the current head's.
- **Why a cap, and why three.** Code Monkey's own cap is ten rounds;
  a disagreement between two agents would spend those before a human
  saw it. Three antagonistic rounds give the authoring bot two
  chances to answer the findings, and leave the third review's
  verdict for the maintainer. A maintainer who has read those rounds
  may allow more for a named pull request with `max_rounds`; the
  default never rises without one.
- **What Code Monkey must do.** A named pull request gets a revision
  round whatever its threads, but Code Monkey's packet reads the
  threads Copilot or a maintainer opened, and no others. Until it
  reads this App's threads too, a hand-back starts a round that
  cannot see the findings; keep `CODE_MONKEY_DISPATCH_TOKEN` unset
  until then.

### 19.10 Review notices

A run can take a request for an antagonistic review and never post
one: selection skips a named pull request, a session fails or the
apply job refuses its result, the base moves during the session, or
selection itself fails. Nothing else then tells the pull request,
and a Code Monkey round that nominated its head waits on a review
that will never come. When a live run took a request to review a
pull request and leaves its head without a review, the run posts one
notice on that pull request, under the antagonistic App.
`scripts/review_notice.py` decides which pull requests a run owes a
notice and posts each one; two jobs at the end of
`code-review.yaml` run it.

- **The jobs.** `notices` runs after apply in a live antagonistic
  run whose select job set its `gate` output, which it does after
  the last pre-flight step, and so also after a failed or skipped
  review or apply job. A run that fails at or before its gate posts
  nothing: nothing yet shows the boundary held. The job holds no App
  key and mints nothing; it reads with the job-native token, under
  `actions`, `contents` and `pull-requests` read, which the callers
  already grant. When the select job succeeded it fetches the
  evidence by artifact ID, verifies its digests and lists from
  `selection.json`; when select failed past the gate it lists from
  the run's `pull_requests` input. It lists page 0 alone and fails
  on a second page: since the select job refuses a run that names
  more than 256 pull requests, page 0 holds every notice (§18.2).
  When selection succeeded, it also gathers the apply results with
  `result_fetch.py`, the same bounded and provenance-verified path as
  the report job. The lister uses the verified `session_failure`
  cause for the matching selected key; a missing, unreadable or
  unverified result, or `session_missing`, leaves the entry at
  `no_review`. The selected model comes from the verified selection,
  not the result or session. A result-fetch problem cannot
  remove a notice.
  `notify` runs once per entry of that list. It checks every matrix
  value by shape and the repository's owner against `inputs.org`,
  mints the apply job's
  write grants for that one repository, checks the minted slug
  against the mode's App config, and runs `post` in the one step
  that holds the token. It shares the apply job's lock per pull
  request with `queue: max`, so a notice waits for another run's
  review of the same pull request and its re-read sees it.

- **A comment, never a review.** A review would count as one of the
  pull request's rounds (`rounds_by`) and mark the head reviewed
  (`reviewed_by`), so the head could never get the review it still
  needs. The notice is an issue comment; no rule here reads issue
  comments, so it counts as no round and reviews nothing. This is
  the mode's second write, by the maintainers' decision.
- **`list`.** Runs in a trusted job whose token reads pull requests
  and writes nothing, and prints `count=`, `pages=`
  and `matrix=` (§18.2) on stdout and everything else on stderr. The
  matrix holds one page of at most 256 entries, chosen with `--page`
  from the candidates the input names, sorted and paged before any
  live read, so every page together reaches every one. With
  `--selection`, it reads the digest-verified selection of a run
  whose select job succeeded: another mode's selection is an error,
  and a dry run's lists nothing. Each selected entry owes
  `no_review`, or the verified apply result's `model_unavailable` or
  `session_failed` cause, unless GitHub holds this App's submitted
  review of its `head_sha`, read from the full history. When the
  history read fails, the script keeps the entry with a warning, since
  the selection vouches for it and `post` reads again. When
  `explicit_pull_requests` is not empty, each skipped row with a
  notifying reason owes that reason at the row's `head_sha` (§18.1);
  a scan's skipped rows owe nothing, since nobody asked for them.
  With `--pull-requests`, it takes the run's own input, for a run
  whose select job failed after its pre-flight gate: it parses the
  text against `--org` as selection does and reads each pull request
  once, for its head alone: the job's token holds
  `pull-requests: read` but no checks or statuses grant, so a read
  naming check runs or status contexts fails on a pull request in
  the workflow repository and would drop it. Each one read owes
  `selection_failed` at the head that read returned, whoever
  authored it and whatever its state, since a dispatch asked for it;
  the script leaves out any it cannot read, with a warning. Neither
  command reads `--bot-authors-file` any more; the option stays so
  the workflow's call still parses.
- **Reasons.** `scripts/notice_text.py` holds one sentence per
  reason and classifies every skip reason of §5 as notifying or
  silent, and a test fails when a rule added later is neither.
  Notifying: `bot_author`, `human_author`, `untrusted_author`,
  `closed`, `already_reviewed`, `moved`, `cap`, `already_assessed`,
  `draft`, `conflicting`, `already_approved`, `round_cap` and
  `too_large`, with the notice's own `no_review` and
  `selection_failed`: a live run tells every pull request it named
  and refused why, whoever opened it. Silent: `repository`, for an
  archived repository, one outside the organisation or a pull request
  without a head repository, where a comment is impossible or
  misplaced; the
  review feedback rules (`changes_requested`, `copilot_pending`,
  `copilot_feedback`, `reviewer_feedback`, `copilot_unreviewed` and
  `copilot_findings`), which skip a scanned pull request alone and so
  never meet a named one (§19.2); `no_agent`, the maintainer opt-out;
  and
  the reasons the approve mode alone records. The sentences for
  `no_review`, `selection_failed`, `moved`, `cap` and
  `already_assessed` end by saying how to ask again: dispatch
  `code-review-antagonistic.yaml` in the workflow repository naming
  the pull request, with `reassess` on. The `round_cap` sentence
  names no number, since a dispatch may raise the cap, and says how
  to allow more: Code Monkey's revision dispatch with
  `antagonistic_rounds`, or this mode's dispatch with `max_rounds`.
  The numbers in `too_large` come from `MAX_FILES` and
  `MAX_DIFF_BYTES`. The `already_reviewed` sentence says a new push
  gets a new review and does not ask again, since `reassess` does not
  override that rule. A selected head with a verified
  `model_unavailable` cause says the session could not start because
  the selection's model is unavailable to the review bot's Copilot
  account; it says to dispatch this workflow naming the pull request
  with `reassess` on and another `model`, or change the default. A
  `session_failed` cause says the session failed before producing a
  review, points to the run and gives the usual `no_review` ask-again
  instruction. These are notice reasons, not selection skip reasons.
  Neither sentence carries session text.
- **`post`.** Runs once per matrix entry with a token that can write
  pull requests on that one repository. An unknown reason, a head
  that is not a commit SHA, or a run URL other than
  `https://github.com/<workflow repository>/actions/runs/<run id>`
  is a usage error. It re-reads the pull request's state, author,
  head and every label page (`pull_reads.pull_author_state`), which
  still answers once someone deletes the base branch. It refuses to
  post any notice when the pull request carries the
  case-insensitive `no-agent` label, including for `refused` and
  `selection_failed`; otherwise, it posts when all four conditions
  hold, whoever authored it: the pull request is open, its head is
  still the entry's, this App has no submitted review of that head in
  the full history, and this App has posted no notice for the same
  head, reason and, for `model_unavailable`, model. The first and
  third apply to selected-head outcomes (`no_review`,
  `model_unavailable` and `session_failed`); a refused selection or
  skipped request owes its notice whatever the pull request's state
  and whatever this App reviewed before, since selection checks the
  author before the state and the state and round cap before
  `already_reviewed`. A comment
  counts as such a notice when GitHub types its author `Bot`, its
  login folds to this App's, and its body ends with the marker
  naming that head, reason and, for `model_unavailable`, model, so
  a human who copies the marker suppresses nothing. The first
  condition that fails is the recorded reason for posting nothing.
  Posting and not posting both exit 0 and print one line saying which
  and why, which `--summary` also receives; a GitHub failure exits 1.
- **The one write.** `review_notice.post` sends
  `POST repos/{repository}/issues/{number}/comments` and refuses any
  other endpoint before the call, as `comment_review.post` refuses
  any event but `COMMENT`. After a transient failure it recovers as
  a review does (`review_recovery.post_once`): it looks once for the
  marker naming this head, reason and run and, for
  `model_unavailable`, the selected model; it takes the notice as
  posted when it finds one, and never sends again.
- **The body.** Fixed text and values the script validated: the
  head, the run URL, the workflow repository, the bot login, the
  reason and, for `model_unavailable`, the selected model. It holds no
  text from the pull request, a session, a verdict, a result file or a
  check. Its marker uses this format:

  ```text
  <!-- antagonistic-notice reason=REASON [model=MODEL] head=SHA run=RUN_ID -->
  ```

  The model is present for `model_unavailable` and omitted for every
  other reason. That marker matches neither this bot's review and
  hand-back markers nor Code Monkey's round footer.
- **What a notice must not do.** It never starts or feeds a Code
  Monkey round: Code Monkey counts a comment as a maintainer's when
  its `author_association` is `OWNER` or `MEMBER`, which an App's is
  not, and reads its round footers from the issue, not the pull
  request. `review_notice` and `notice_text` are in the comment path
  `tests/test_workflow.py` scans, so the tripwire for `APPROVE`,
  `REQUEST_CHANGES` and an import of `apply_review` covers them.

### 19.11 Acknowledgement

When a live run takes a pull request for review, a session can take
minutes to post its verdict. Until then nothing on the pull request
says a review is coming. Before the review job's session starts, the
run posts one acknowledgement on each selected pull request, under
the antagonistic App. `scripts/review_ack.py` posts it; the
acknowledge job in `code-review.yaml` runs it.

- **The job.** `acknowledge` needs select and runs once per entry of
  the selection matrix, in a live antagonistic run whose select job
  set its `gate` output and chose to run the agent. The approve mode
  and dry runs never comment. It checks every matrix value by shape
  and the repository's owner against `inputs.org`, mints the apply
  job's write grants for that one repository, checks the minted slug
  against the mode's App config, and runs `post` in the one step that
  holds the token. It shares the apply job's lock per pull request
  with `queue: max`, as notify does.
- **It never holds up a review.** The review job needs select and
  acknowledge, and runs when the run was not cancelled, select
  succeeded and select chose to run the agent. It never reads
  acknowledge's result, so a skipped or failed acknowledgement costs
  no review, and the review job still holds no App key.
- **A comment, never a review.** For the reason §19.10 gives, the
  acknowledgement is an issue comment: it counts as no round
  (`rounds_by`) and reviews no head (`reviewed_by`). This is the
  mode's third write, by the maintainers' decision.
- **`post`.** A repository outside `--org`, a head that is not a
  commit SHA, an invalid App slug, or a run URL other than
  `https://github.com/<--workflow-repository>/actions/runs/<run id>`
  is a usage error, before any read. It re-reads the pull request and posts when
  all three conditions hold: the pull request is open, its head is
  still the entry's, and this App has posted no acknowledgement for
  the same head and run. A comment counts as one when GitHub types its
  author `Bot`, its login folds to this App's, and its body ends with
  the marker naming that head and run, so a human who copies the
  marker suppresses nothing and a re-run of the job posts no second
  one. A new run, or a new head, posts again. Posting and not posting
  both exit 0 and print one line saying which and why, which
  `--summary` also receives; a GitHub failure exits 1.
- **The one write.** `review_ack.post` sends
  `POST repos/{repository}/issues/{number}/comments` and refuses any
  other endpoint before the call. After a transient failure it
  recovers through `review_recovery.post_once`: it looks once for the
  marker naming this head and run, takes the acknowledgement as
  posted when it finds one, and never sends again.
- **The body.** Fixed text and values the script validated: the head,
  the run URL and the bot login. It holds no text from the pull
  request, a session or a result. It ends with
  `<!-- antagonistic-ack head=SHA run=RUN_ID -->`, which matches
  neither this bot's review, hand-back and notice markers nor Code
  Monkey's round footer. `review_ack` is in the comment path
  `tests/test_workflow.py` scans, so the tripwire for `APPROVE`,
  `REQUEST_CHANGES` and an import of `apply_review` covers it.
