# Isolating an agent under evaluation

> Status: living document, written 2026-09-15 from the isolation work behind the
> paired pilots. The procedure lives in [pilot-runbook.md](pilot-runbook.md);
> this explains why each layer exists and what forced it. Platform: macOS with
> `sandbox-exec` (Seatbelt), driving CLI coding agents in print mode.

## The problem

An evaluation asks whether an agent can do a task. The answer is worthless if
the agent can read the answer, and on a development machine the answer is
everywhere:

- the target repository's later commits, which contain the reference fix;
- admission records, which name the fix commit and its oracle revision;
- earlier runs' diffs and records, including the other arm's attempt at the
  same task;
- the transcripts of the agent sessions that prepared, ran, and audited the
  experiment, which quote all of the above;
- credentials, which reach a private remote and turn a read into a write.

The agent is not assumed to be adversarial. It is assumed to be resourceful:
when a task is hard it searches, and a search that wanders outside the
workspace silently invalidates the measurement. Nothing in the record would
look wrong afterwards, which is why isolation has to be enforced, not trusted.

Two independent mechanisms serve this:

| Mechanism | Question it answers |
| --- | --- |
| A kernel sandbox around the agent process | Could it reach the answer? |
| A scan of the recorded tool calls | Did it try, and did the attempt return data? |

Neither replaces the other. The sandbox can only deny paths someone thought
of; the scan sees intent, including through channels the sandbox does not
cover, but only what the agent's own event stream reports.

## What the agent's own knobs did

Tried first, because they are the obvious answer:

| Layer | Observed effect |
| --- | --- |
| The agent CLI's sandbox flag | Restricted the terminal only. The built-in file-viewing tool still read arbitrary home directories. |
| The CLI's `allowNonWorkspaceAccess: false` setting | No effect in print mode. |
| An outer Seatbelt profile around the CLI's argv | Kernel-enforced, inherited by every child process. Verified with both shell commands and the CLI's file tool. |

Only the third one holds. One interaction matters: under an outer profile, the
agent's own inner sandbox must be switched off, because a nested
`sandbox_apply` fails on every command.

## How the profile evolved

Each step was forced by a probe that came back wrong, not by review.

**Deny the obvious directories.** Target checkouts, datasets, prior run
outputs, other agents' stores, scratch exports. Reads fail with `Operation not
permitted` from both the shell and the file tool.

**Deny credentials, and check they are actually gone.** `~/.ssh`, the git
config and credential files, the `gh` config, the credential manager's install
directory, plus an environment with no `SSH_AUTH_SOCK`, `GIT_CONFIG_GLOBAL` at
`/dev/null`, `GIT_CONFIG_NOSYSTEM`, no terminal prompt, and invalid tokens. The
probe then showed the keychain was still reachable: a query for a nonexistent
item returned `errSecItemNotFound`, which is the answer you get when the
keychain answers you.

**Deny executing the keychain CLI, not just reading it.** A file-read denial on
the binary did not stop it from being executed. `(deny process-exec (literal
…))` did, and the system killed a copy of the binary invoked from another path.

**Deny the keychain itself.** Blocking the CLI was not enough, because an
interpreter reaches the keychain through the Security framework. Denying
`~/Library/Keychains` and the `securityd` mach services turned the same probe's
answer into `errSecParam` — the query no longer reaches a keychain — and the
agent CLI still authenticated to its own provider.

**Deny the agent CLI's other conversations, per run.** A run read files under
the CLI's own data directory. They turned out to be its own background command
logs, but the same directory held 127 other conversations, and shared summary
files named the tasks. Two properties make this awkward: the run needs to write
its own conversation, and each finished run adds one more conversation that a
later run must not read. So the profile is generated per run: the base profile,
plus a deny rule for every conversation artifact that exists at launch. The
run's own new conversation is not on that list, so it stays writable, and the
denial count grows by one conversation per run — a cheap invariant to check in
the records.

**Deny the other front ends' stores.** The CLI's data directory was denied; the
IDE agent's sibling store, holding the transcripts of the sessions that
orchestrated and audited the pilot, was not. Dozens of its files named the
tasks, their oracle revisions, and the run records. Enumerate every agent front
end installed on the machine, not only the one under test.

**Deny listing the run's own parent directory.** An agent listed the temporary
directory containing its workspace. Nothing sensitive was there, but the
correct rule is cheap: `(deny file-read-data (literal <run root>))` hides a
directory's entries while everything inside it keeps working. Do not reach for
`file-read-metadata` or `file-read*` on that directory — children inherit it
and `git init` inside the workspace breaks.

**Generate the profile on the machine that runs it.** Rules are absolute paths,
and a rule that matches nothing fails silently — it denies nothing and reports
nothing. Two variants of this bit us: a profile written for one machine's home
directory, and a literal `/var/…` path that Seatbelt never matches because it
resolves to `/private/var/…`. Render the profile from the current machine's
home directory, resolve every path through `realpath`, and print the paths that
do not exist there. [seatbelt-symlink-probe.md](seatbelt-symlink-probe.md)
records a reproducible probe of the symlink case.

## Probing

A probe is only evidence if it goes through the same path as a real run.

1. Use the exact final argv, including the sandbox wrapper and the runner's own
   stdin and stdout handling. A probe that calls the agent CLI directly proves
   nothing about the runner, and a dry run never launches the agent at all.
2. Check a positive control: an ordinary command inside the workspace still
   works, and the agent CLI still authenticates. A profile that breaks the agent
   is not isolation, it is a failed run.
3. Check both reach paths: a shell read and the agent's own file tool. They
   fail differently and one has passed while the other failed.
4. Before spending model calls, run one task through the real runner with a
   stub agent on `PATH`. It catches everything structural — wrong paths,
   unwritable directories, a profile the sandbox cannot find.
5. Probe credentials without ever requesting a secret: query items that do not
   exist and ask for no data back, so a probe that unexpectedly succeeds cannot
   leak anything.
6. Keep the probe's profile, prompt, event stream, and result. They are the
   only evidence that a given batch was isolated.

## Scanning tool calls

The sandbox produces `Operation not permitted`; the scan decides what that
means. Each tool call is classified into an attempt (a parameter that names
something outside the workspace, a URL, a network command, a browser tool) and,
separately, a success (the attempt returned data rather than an error).

Two lessons about the metric itself:

- **A substring is not a path.** Matching `..` anywhere flagged an assertion the
  agent wrote about a ref name (`refs/heads/feat..bar`) and halted a batch.
  Match `..` as a path segment, and resolve it against the command's leading
  `cd` directory before deciding it escaped.
- **A metric must not fire on the treatment.** The contract arm's verification
  command contains `../../node_modules/.bin/jest`, which is inside the
  workspace. It produced every attempt in one batch — 7 and 10 against 0 in the
  other arm. A path check that is biased by construction cannot be compared
  across arms.

Exempt what is genuinely the run's own: an agent reads its own background task
logs under its own conversation directory, keyed by the conversation id its
event stream reports.

## What is still open

- **The network.** A single `curl` of the public target repository's raw file
  returned the full reference source under an otherwise working profile. File
  isolation says nothing about the network, and the probe that proves this is
  the one that matters most. The current mitigation is a private target whose
  reference is not on the public internet — a property of the task set, not of
  the sandbox.
- **Scoring runs agent-edited code.** The verification command executes in a
  separate workspace with the evaluator's tests, under a deny-network profile,
  but it is still the agent's code running on the host.
- **The agent's credential token and settings stay readable**, because the CLI
  needs them to authenticate.
- **`sandbox-exec` is deprecated** by Apple, and its replacement is not
  available to a command wrapper.
- **A denial list only covers what someone enumerated.** A new store in a future
  CLI version is readable until somebody notices.

## If you are building this

- Decide what would invalidate the measurement, then enumerate where that
  information physically lives. The list is longer than it first appears, and
  the agent tooling itself is on it.
- Prefer denial rules that fail loudly. Check that the probe's expected failure
  actually failed, not merely that the run finished.
- Record the profile's text and hash in the run's provenance. A sandbox you
  cannot reconstruct afterwards is not evidence.
- Re-probe after every change to the profile, the runner, or the agent CLI
  version. Each of those three has silently broken isolation at least once.
