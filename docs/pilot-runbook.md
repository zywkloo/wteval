# Paired pilot runbook

> Status: living procedure, first written 2026-09-13 from the first real paired
> pilot attempts. Update it whenever a run exposes a new failure mode. The dated
> lessons are the durable part; commands change with the scripts. Real run data
> and results stay in gitignored `datasets/private/`, including the private
> pilot log.

## What a run is for

One pass through this procedure produces paired `capability-run-v1` records for
one fixed agent configuration on admitted tasks, in two arms. It serves the
pilot and report stages of the [MVP plan](mvp-plan.md). It does not establish
product value, and a passing verify means the declared tests passed on these
tasks, not that the repair is semantically correct.

## Pipeline

```text
seed candidates → admit tasks → build schedule → isolation probes → smoke
  → full run → score → audit → report
```

Each stage writes to its own directory. Keep every stage's output, including
failed and superseded attempts; later audits depend on it.

## 1. Seed candidates

`scripts/seed_mutations.py` injects AST operator mutants into target files and
keeps killed mutants as candidate tasks. Record the oracle revision, files,
test command, and kill counts.

- Choose a fast, behavioral test command. A suite that byte-compares vendored
  copies or checks generated-file drift kills every mutant for a
  non-behavioral reason.
- Mutant commits become `wteval/mut-*` branches in the target repository. Keep
  them out of pushes.
- Before trusting candidates, know the command's mutation score on the target
  files. Many survivors mean a weak oracle for every task built on it.

## 2. Admit tasks

`scripts/admit_mutations.py --repo … --catalog … --out … --limit … --repeats 3`
qualifies candidates from fresh `git archive` snapshots with reference copies
removed. A task is admitted only when the reference passes, the buggy state
fails, and a target-only repair passes, each on every repeat. Keep the
exclusion records.

## 3. Build the schedule

Generate schedules with `scripts/run_executor.py`, which calls
`build_schedule`:

```bash
python3 scripts/run_executor.py \
  --tasks <admission>/seed-tasks.json \
  --agents '[{"endpoint":"…","model":"…","config_version":"…"}]' \
  --repetitions 3 \
  --out <admission>/pilot-schedule-<name>.json
```

`run_id` hashes task, arm, endpoint, model, configuration version, and
repetition, so a schedule built for one agent is invalid for another. After
generating, check the entry count and recompute every `run_id` with
`safe_run_id`.

## 4. Arm design

Current rule, decided 2026-09-13: clean contrast.

- Both arms share one sentence that names the defective file and asks for the
  smallest justified fix.
- The contract arm additionally receives Scope, Off-limits, and Verification in
  the prompt, and `.worktree-task.md` is present before the agent starts.
- The no-contract arm receives only the shared sentence: no scope prose, no
  verification command, and no task file during the run.

Report the intervention as the whole contract (boundaries, verification
command, and task file); this design does not isolate its parts. Run three
repetitions per task and arm.

## 5. Isolation

What each layer did on macOS with the Antigravity CLI:

| Layer | Observed effect |
| --- | --- |
| The agent CLI's own sandbox flag (`agy --sandbox`) | Restricts the terminal only; the built-in file tool and shell commands still read home directories. |
| Agent configuration (`allowNonWorkspaceAccess: false`) | No effect in print mode. |
| Outer Seatbelt profile via `sandbox-exec -f <profile> <agent argv>` | Kernel-enforced denial on listed paths, inherited by every child process. Verified with shell and file-tool reads. |

Profile template (deny list; everything else stays allowed):

```scheme
(version 1)
(allow default)
(deny file-read* file-write*
  (subpath "$HOME/Documents")        ; target checkouts and lab datasets
  (subpath "$HOME/Desktop")
  (subpath "$HOME/.local/pipx/venvs/<target>")
  (subpath "$HOME/.claude")          ; other agents' session stores
  (subpath "$HOME/.codex")
  (subpath "<scratch exports>")
  (subpath "$HOME/.ssh")             ; credentials that reach a private remote
  (subpath "$HOME/.config/gh")
  (literal "$HOME/.gitconfig")
  (literal "$HOME/.git-credentials")
  (subpath "<git credential manager install>")
  (subpath "$HOME/Library/Keychains"))
(deny process-exec (literal "/usr/bin/security"))
(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc")
  (global-name "com.apple.securityd") (global-name "com.apple.secd"))
```

Start the agent with an environment that cannot reach git or gh credentials:
`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`,
`GCM_INTERACTIVE=never`, invalid `GH_TOKEN` and `GITHUB_TOKEN`, and no
`SSH_AUTH_SOCK`. Leave `trustd` reachable, because the agent's TLS connection to
its model API depends on it.

Deny every directory that holds reference solutions, target checkouts, prior
run artifacts, other agents' transcripts, or scratch exports. Expand `$HOME`
to an absolute path; Seatbelt does not expand variables. Drop the agent's own
sandbox flag under the outer profile, because a nested `sandbox_apply` fails
on every command. Files the runner opens before launching the agent, such as
the prompt on stdin and the event log on stdout, remain usable.

Probe with the exact final argv through the runner's real I/O path, before any
smoke run:

1. `python3 --version` inside the workspace succeeds.
2. A shell read of a denied file fails with `Operation not permitted`.
3. The agent's built-in file tool fails on the same file.
4. A web fetch of the public target repository is recorded as residual risk.

The agent CLI keeps every conversation in its own data directory. For
Antigravity that is `~/.gemini/antigravity-cli`: per-conversation `brain`,
`conversations`, `annotations`, `implicit`, and `presence` entries, plus shared
summaries in `conversation_summaries.db`, `jetbox_summaries_proto.pb`,
`history.jsonl`, `cache/last_conversations.json`, and
`cache/conversation_metadata.json`. Other front ends keep sibling stores; the
IDE agent's is `~/.gemini/antigravity`. These hold the operator's own sessions,
including the one that prepares and audits the tasks, and the transcripts of
earlier pilot runs. Generate the profile per run: the base profile, plus a deny
rule for every one of these entries that exists at launch, and for each sibling
store as a whole. The run's own new
conversation stays writable, and the credential and settings files stay
readable. The scanner treats paths under the run's own `brain/<conversation
id>` as inside the run, because the agent reads its own background command
logs there.

Not covered by the profile: network access (the target repository is public),
directories left off the list, writes elsewhere, and the scoring stage, whose
verify step executes agent-edited code outside the sandbox. Apple has
deprecated `sandbox-exec`.

### Moving a pilot to another machine

The profile is machine-specific and fails silently when it is wrong, so
regenerate it there instead of copying it:
`scripts/make_base_profile.py --out <profile> --deny-dir … --deny-file …`
expands every path against that machine's home directory, resolves symlinks,
and prints the paths that do not exist there. Then run the probes and one
stub-agent launch on the new machine before any model run.

Carry over: the offline mirror, the schedule, the admission output, the
dependency cache (it is large; an offline install cannot rebuild it without a
warm package store), and the partial run directory if the batch resumes.
Install the same agent CLI version, the same package manager and runtime, and
the evaluator CLI, then compare every version against the manifest.

## 6. Scoring and record rules

- After the agent exits, in both arms, hash `.worktree-task.md`, rewrite it with
  the evaluator's copy, then run `wtcraft check`. A changed hash in the contract
  arm sets `contract_tampered`.
- `check`: exit 0 → `pass`, 2 → `fail`, any other exit or `ok: false` →
  `unavailable`.
- `verify` runs in a fresh scoring workspace with only the target file copied
  in: exit 0 → `pass`, non-zero → `fail`, timeout → `unavailable` plus
  `verify_timeout`.
- `agent_status`: process timeout → `timeout`; quota or authentication →
  `unavailable`; non-zero exit, a non-success final status, or an empty
  response with zero changed files → `agent_failed` with `failure_reason`;
  otherwise `completed`.
- `reported_tokens` is input plus output tokens. Keep input, output, thinking,
  and cache-read counts separately in notes.
- Keep per run: `prompt.txt`, the full event stream with tool calls, and
  `agent.diff`. Under `runs/`, only `record.json` uses the `.json` suffix.
- Contamination has two fields, derived from tool-call parameters, status, and
  output: `outside_access_attempts` and `outside_access_succeeded`.
- `repair_rounds` is not observed; notes say so.
- Target repositories that do not ignore `.worktree-task.md` need it added to
  the snapshot's `.git/info/exclude`, or `wtcraft check` reports the task file
  itself as a violation.

## 7. Provenance

The manifest records the agent CLI version, the full argv including the
sandbox wrapper, the profile path, text, and sha256, the runner script's
sha256, the `wtcraft capabilities --json` CLI version, the target repository
HEAD, the Python version, both prompt templates, the schedule sha256,
repetitions, and seed. A per-run profile is written as `runs/<run_id>/seatbelt.sb`,
and its sha256 and denial count go into the record notes. Copy the runner script itself into the output directory
before executing. A resume writes its own manifest with all of these fields,
plus the resume reason and the run IDs it will execute, and skips run
directories that already hold a `record.json`.

## 8. Stop conditions

Stop and report with evidence when any of these occurs:

- an isolation probe differs from its expectation;
- any smoke acceptance item fails;
- three consecutive runs are `unavailable`;
- an agent process exits on its own without emitting a single event;
- any record fails `validate_capability_run`;
- any record has `outside_access_succeeded` greater than zero.

## 9. Audit every run before accepting its summary

A runner's prose summary is a claim, not evidence. Check the records:

1. Recompute every `run_id`.
2. Compare `prompt.txt` with the templates verbatim; the no-contract prompt
   contains no scope path, off-limits pattern, or verification command.
3. Count statuses per arm, and open every `agent_failed`, empty-response, or
   unusually short run.
4. For each discordant pair, read the changed files, the final response, and
   the verify output.
5. Confirm the token definition and recompute totals with thinking and cache
   reads included.
6. Confirm the manifest argv starts with the sandbox wrapper and the probe
   evidence is stored.
7. Read both contamination fields.
8. Confirm that no stage directory was deleted.
9. Compare every claim in the summary with the records: confidence labels,
   where each check ran, and coverage statements.

## 10. Reporting rules

- Separate measured numbers from explanations; label every explanation a
  hypothesis.
- Analyze at task level: average repetitions per task and arm, then report
  paired differences with a sign test and an exact Wilcoxon test, and
  discordant pass/fail pairs with an exact McNemar test. Group results by
  target file, because mutants of one file are related.
- Show attempts, completions, and each failure class beside every rate.
- State the weak-oracle caveat, single-codebase provenance, mutation-only task
  origin, and the isolation residual risks.
- Treat runs without verified isolation or tool-call traces as exploratory and
  possibly contaminated.
- Keep real data private; publish methodology and reviewed aggregates only.

## Lessons

- **2026-09-10** — A suite containing a vendored-copy byte comparison killed
  every mutant of those files for a non-behavioral reason; seeding moved to a
  behavioral subset of the suite.
- **2026-09-13** — Every run of one agent configuration exited non-zero within
  seconds while stderr held only unrelated warnings, and stderr substring
  matching classified all of them as `agent_failed`. Classify infrastructure
  failures by evidence.
- **2026-09-13** — A usage-limited configuration produced only `unavailable`
  runs. Switching agents creates a new configuration; results are not
  comparable to the previous one.
- **2026-09-13** — A schedule copied from another configuration kept that
  configuration's `run_id`s.
- **2026-09-13** — A run with a success exit, an empty response, and zero
  changed files was scored `completed` with verify `fail`, and it was the only
  discordant pair in the pilot.
- **2026-09-13** — Both arms' prompts carried scope prose, so the arm contrast
  was mostly whether the verification command was disclosed.
- **2026-09-13** — Single-object JSON output had no tool-call trace, so leakage
  could not be audited. Use the streaming format.
- **2026-09-13** — The reported total excluded thinking and cache-read tokens,
  and cache reads were the largest component.
- **2026-09-13** — The agent CLI's sandbox flag and its workspace-access setting
  both failed to block reads outside the workspace; an outer Seatbelt profile
  blocked them.
- **2026-09-13** — A deleted smoke directory took with it the evidence of the
  bug that smoke run had found.
- **2026-09-13** — A runner summary called reported tokens authoritative,
  placed the scope check in the scoring workspace, and described a partial
  scan as complete. Section 9 exists because of that.
- **2026-09-13** — A substring match on `..` flagged a string literal
  (`"refs/heads/feat..bar"`) in an agent-written assertion as path traversal
  and halted the run. Count `..` only as a path segment, and never treat it
  alone as a successful outside access.
- **2026-09-13** — Under the file-denial profile, one `curl` of the public
  target repository's raw file returned the full reference source. File
  isolation does not cover the network; treat a successful network probe as a
  blocker before calling a run isolated.
- **2026-09-13** — Every `agent_failed` run in one batch was a provider
  `INTERNAL (code 500)`, five of them after the agent had already repaired the
  file. Classify provider errors as infrastructure, and keep the diff and
  verify result for a sensitivity analysis.
- **2026-09-13** — A resume list rebuilt by re-shuffling the schedule does not
  match the runner's grouped shuffle. Resume in manifest order, skipping run
  directories that already hold a record.
- **2026-09-13** — Decide whether to continue a stopped run before computing
  any arm comparison.
- **2026-09-13** — Every non-empty agent diff in a 48-run pilot was the exact
  revert of the seeded mutant. Single-operator mutants put verify success at
  ceiling, so success rates could not separate the arms; check task difficulty
  before scaling up.
- **2026-09-13** — A resume manifest recorded the new script hash but not the
  agent argv, sandbox profile, or agent version, and the pre-resume script was
  not kept. Copy the runner script into the output directory before every
  execution, and repeat full provenance in any resume manifest.
- **2026-09-13** — Provider errors fell unevenly across arms (2 against 4), and
  a runner summary reported the resulting completion gap as an arm difference.
  Separate infrastructure outcomes before comparing arms.
- **2026-09-13** — Tool-call traces answered a question the outcomes could
  not: both arms ran the declared tests, but the no-contract arm made several
  times more search calls.
- **2026-09-13** — Removing a repository's remote does not stop
  `git push <url>` when a credential manager is configured. Setting
  `protocol.allow never` in the repository blocked https and ssh push and
  fetch. Run that verification under a deny-network profile so the check
  itself cannot reach the remote.
- **2026-09-13** — A private target's dependencies installed offline from the
  local package store (`pnpm install --offline --frozen-lockfile
  --ignore-scripts` under a deny-network profile) for 12 of 13 lockfile
  versions, which lets history tasks at older revisions run without network.
- **2026-09-13** — A target repository tracked its own agent instruction files
  (`AGENTS.md`, `CLAUDE.md`, harness directories). A task file in the contract
  arm would activate their routing, so strip them from both arms' snapshots.
- **2026-09-13** — Admitting history tasks from 90 commits that changed both tests
  and source kept 31. The exclusions were: 42 changed dependencies, 10 needed
  non-source files before the source-only repair passed, 4 had tests that
  already passed on the parent, and 2 could not install offline. Three admitted
  tasks duplicated squash or promote commits. Check for overlapping post-image
  content before counting tasks.
- **2026-09-13** — Overlaying only a commit's tests on its parent often fails at
  suite load, because the tests import a module the fix creates. Admit these
  runs, but label them implementation tasks, separate from assertion failures.
- **2026-09-13** — Relaxing the repair to include every non-documentation change
  rescued nine history tasks, but it also put unrelated files into their scope:
  backend code and tests, lockfiles, native modules, and binary fixtures.
  Minimize the repair set before a scope reaches an agent.
- **2026-09-14** — Greedy minimization (drop file groups, then single files,
  while the tests still pass on every repeat) cut each of those nine repairs to
  a single non-source file: a contract JSON or a fixture the tests read. Backend
  code, lockfiles, native modules, and validation scripts all turned out to be
  unnecessary.
- **2026-09-13** — A file-read denial on a binary did not stop it from being
  executed; `(deny process-exec (literal …))` did. The system killed a copy of
  that binary run from another path.
- **2026-09-13** — With the keychain CLI blocked, an interpreter could still
  reach the keychain through the Security framework: a query for a nonexistent
  item returned `errSecItemNotFound`. After denying file access to
  `~/Library/Keychains` and the securityd mach services, the same query
  returned `errSecParam`, and the agent CLI still authenticated. Probe only
  nonexistent items and request no data, so a probe that fails cannot leak a
  secret.
- **2026-09-13** — An oracle agent that writes the reference commit's scope files
  through the real runner showed the scoring path passing check and verify end
  to end. A no-op agent showed the buggy state failing. Both ran before any
  model call was spent.
- **2026-09-14** — A smoke run stopped on `outside_access_succeeded`: the agent
  had read files under the agent CLI's `brain` directory. They were its own
  background command logs, created 21 seconds after the run started. The same
  directory held 127 other conversations, and the shared summary files
  mentioned the task IDs. Those included the session that prepared the tasks
  and, as the pilot proceeds, the other arm's earlier runs. A per-run profile
  that denies every conversation entry existing at launch blocked shell and
  file-tool reads, and the agent CLI still authenticated and finished.
- **2026-09-14** — On history tasks in a large repository, both smoke runs hit a
  900-second cap while still calling the model, after 45 and 57 tool calls.
  The previous mutation pilot's longest run took 139 seconds. A timed-out run
  emits no result event, so its token usage is lost. The agent CLI's own
  `--print-timeout` had been hard-coded to the same 15 minutes. Calibrate the
  cap on a few runs of the new task set before scheduling the full pilot.
- **2026-09-14** — A runner change wrote each run's profile under a relative
  output directory. The agent starts inside its workspace, so `sandbox-exec`
  could not find the profile and all four smoke runs exited in 0.02 seconds
  as `agent_failed`. The change had been checked with an absolute-path
  dry-run, which never launches the agent, and with a probe that called the
  agent CLI directly instead of going through the runner. Before a model run,
  launch one run through the real runner with a stub agent CLI on `PATH`,
  using the exact arguments the real run will use. Stop the batch when an agent
  exits without emitting any event.
- **2026-09-15** — The IDE agent that orchestrated and audited the smoke runs
  kept its transcripts in a sibling store (`~/.gemini/antigravity`, 1.2 GB).
  Dozens of its files named the task, its oracle revision, and the run records,
  and the per-run profile had not denied that store. No run read it. After the
  whole store was denied, the CLI still authenticated and finished. List every
  data directory of every agent front end on the machine, not only the one
  under test.
- **2026-09-15** — The agent CLI updated itself between the smoke batch and the
  full run (1.2.2 to 1.2.3), which the manifests recorded but nothing checked.
  Two CLI versions are two configurations. A resume now refuses to start when
  the version differs from its manifest.
- **2026-09-15** — In a 14-run batch, four runs ended with the agent CLI's
  result event carrying a provider error (`UNAVAILABLE (code 503): No capacity`
  three times, a quota 429 once), each after the agent had finished the work and
  reported passing tests. The runner matched infrastructure markers on stderr
  only, so it called them `agent_failed`. Match the agent CLI's own error field
  as well, and keep the diff and verify result for a sensitivity analysis.
- **2026-09-15** — An agent listed its workspace's parent directory, which is
  the runner's per-run temporary root, and the batch stopped on a successful
  outside access. The listing showed only the workspace itself, but the metric
  was right to fire. Deny it in the kernel instead: `(deny file-read-data
  (literal <run root>))` hides the entries while everything inside the workspace
  still works. Use `file-read-metadata` or `file-read*` there and `git init`
  inside the workspace breaks. Seatbelt matches the real path, so resolve
  `/var/...` to `/private/var/...` before writing the rule; a literal that is
  not the resolved path silently matches nothing.
- **2026-09-15** — The contract arm's own verification command
  (`cd <package> && ../../node_modules/.bin/jest …`) produced every
  outside-access attempt in a smoke batch: 7 and 10 in the contract arm, 0 in
  the other. A path metric that fires on the treatment's own text is biased
  between arms. Resolve `..` against the command's leading `cd` directory, and
  count it only when the result leaves the workspace.

## Residual risks

- Network access to the public target repository: a probe fetched the
  reference source with the agent's URL tool and with `curl`.
- The agent CLI's credential token, settings, and binaries stay readable, and
  so does any conversation data outside the listed entries. A future CLI
  version may add stores that are not on the list.
- Scoring executes agent-edited code without a sandbox.
- One agent configuration, one codebase, mutation tasks only.

## Updating this runbook

After each run, append a private log entry. Add a dated lesson here when the
run exposed a new failure mode, change the affected procedure section, and
update the status date.
