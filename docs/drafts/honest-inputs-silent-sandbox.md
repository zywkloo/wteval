# Honest Inputs, Silent Sandboxes

> **Draft** — 2026-11-30. Not reviewed, not published.
> Evidence: [seatbelt-symlink-probe.md](../seatbelt-symlink-probe.md),
> [agent-isolation.md](../agent-isolation.md), Bazel `master` @ `24c5dcf`.
> Items marked **TODO** must be checked before publishing.

## 1. A cache is a promise

A build cache promises: *same declared inputs → same output*. An action that
reads an input it never declared breaks that promise without any error. What
comes out is a stale artifact that looks correct.

```mermaid
flowchart LR
  D["Declared inputs<br/>srcs, deps, toolchain"] --> H["hash = cache key"]
  D --> A["Action"]
  U["Undeclared input<br/>/usr/include, $HOME, network"] -. "read, but not hashed" .-> A
  H --> C{"Cache hit?"}
  C -- yes --> S["Reuse old output"]
  C -- no --> A
  A --> O["New output"]
  U -. "changes" .-> X["Key unchanged → stale hit<br/>nobody is told"]
```

Bazel's sandbox is there to keep the cache key honest. Security is a side
effect. When an action reads something it didn't declare, the sandbox makes it
fail on the spot instead of quietly serving a wrong answer six months later.

## 2. Who pays for strictness

Being strict costs a team engineers and friction. What it saves grows with
team size, and grows faster than the cost does.

| Term | Meaning | Scales as |
| --- | --- | --- |
| `N` | engineers sharing the build | — |
| `Δ(N)` | time saved per build vs. native tooling | grows with graph size ≈ `N` |
| **Benefit** | `N × builds/day × Δ(N)` | **≈ N²** |
| **Cost** | build team `F` + friction tax `τ·N` | **≈ N** |

Because one side grows as N² and the other as N, there is always a size at
which strictness pays for itself. The numbers below are illustrative and assume
15 builds per engineer per day:

| Team | Assumed Δ | Saved per day | Strict-build cost | Verdict |
| --- | --- | --- | --- | --- |
| 10 | 5 s | ~12 min | ~1 FTE (upkeep + friction) | loses |
| 100 | 60 s | ~25 h ≈ 3 FTE | ~2–3 FTE team + ~5 FTE friction | break-even at best |
| 1000 | 5 min | ~1250 h ≈ 150 FTE | ~20–30 FTE team + ~50 FTE friction | wins clearly |

Real teams sit where the table predicts:

| | Small (≤20) | Mid (50–500) | Large (1000+, polyglot monorepo) |
| --- | --- | --- | --- |
| Tooling | npm/pnpm, Cargo, Go, Gradle, Xcode; Make/just; CI cache keyed on lockfile | Nx, Turborepo, Gradle remote cache; Docker/Nix for environments | Bazel, Buck2; remote execution |
| Inputs kept honest by | lockfiles + pinned toolchains + convention | declared inputs → hash; reads not enforced by the OS | declared inputs + sandbox + remote execution |
| Cache scope | one machine, coarse CI cache | team-wide remote cache | company-wide, per action |
| A dishonest key costs | `rm -rf node_modules` | a flushed cache | wrong artifacts for everyone |

**TODO:** check how much local isolation Pants and Buck2 actually do before
publishing the Large column.

## 3. An evaluation score is a cache key too

I ran into the same problem while evaluating coding agents. In that setting the
undeclared input is the answer itself.

| Build system | Agent evaluation |
| --- | --- |
| Declared inputs | Task statement + workspace at the base commit |
| Undeclared input | Reference fix, later commits, earlier runs, other sessions' transcripts |
| Cache key | The score |
| Stale hit | A pass the agent didn't earn |
| Symptom | None. The record looks clean. |

The agent doesn't have to be adversarial for this to happen, only resourceful.
When a task is hard, the agent searches, and a search that wanders outside the
workspace invalidates the measurement without leaving any trace.

## 4. Two ways to keep an input out

| | **Absence** | **Prohibition** |
| --- | --- | --- |
| Mechanism | The file isn't in the world the process can see | The file is there; a rule says no |
| Bazel | symlinked execroot; remote execution workers | `--sandbox_block_path` |
| Agent eval | separate checkout, private target repo | Seatbelt `deny` rules |
| Failure mode | missing input → loud error | rule matches nothing → **silent** |

```mermaid
flowchart TB
  subgraph Absence
    P1["process"] --> F1["open secret"] --> E1["ENOENT — loud"]
  end
  subgraph Prohibition
    P2["process"] --> F2["open secret"] --> R{"rule matches<br/>resolved path?"}
    R -- yes --> E2["EPERM — loud"]
    R -- no --> E3["allowed — silent"]
  end
```

Absence is the stronger guarantee. A coding agent needs a home directory,
credentials for its provider, and a working toolchain, though, so for agents
prohibition is unavoidable. That puts all the weight on the bottom-right box.

## 5. Building the agent's profile

The agent CLI's own isolation options went first, because they are the obvious
answer:

| Layer | What the probe showed |
| --- | --- |
| The CLI's sandbox flag | Restricted the terminal only; the file tool still read the home directory |
| The CLI's workspace-only setting | No effect in print mode |
| Outer Seatbelt profile around the whole argv | Kernel-enforced, inherited by every child; holds |

The outer profile was then shaped by one failing probe after another:

| Probe came back wrong | Fix |
| --- | --- |
| Keychain query answered `errSecItemNotFound` (so the keychain was reachable) | Deny `~/Library/Keychains` **and** the `securityd` mach services |
| Keychain CLI still executed despite a read denial | `deny process-exec`, not just `file-read` |
| Agent read its own CLI's store of 127 other conversations | Profile generated **per run**: deny every conversation present at launch |
| An IDE agent's store held the orchestrating sessions' transcripts | Enumerate every agent front end on the machine |
| Agent listed its run's parent directory | `deny file-read-data` on that directory; `file-read*` breaks `git init` |
| A profile copied from another machine denied nothing | Render paths on the machine that runs the profile |

## 6. The silent failure

On macOS, `/tmp`, `/var`, and `/etc` are symlinks into `/private`. Seatbelt
checks a rule against the resolved path:

```mermaid
flowchart LR
  O["open /tmp/x/secret"] --> K["kernel resolves<br/>/private/tmp/x/secret"]
  K --> A{"rule /tmp/x"}
  K --> B{"rule /private/tmp/x"}
  A -- "no match → allow default" --> L["read succeeds"]
  B -- match --> D["Operation not permitted"]
```

Measured on macOS 27.0.1 with a one-rule profile shaped like Bazel's, read via
`/bin/cat`:

| Deny rule | Read via | Result |
| --- | --- | --- |
| `/tmp/…/blocked` | `/tmp/…` | **read — rule ignored** |
| `/tmp/…/blocked` | `/private/tmp/…` | **read — rule ignored** |
| `/private/tmp/…/blocked` | `/tmp/…` | denied |
| `/private/tmp/…/blocked` | `/private/tmp/…` | denied |
| `/etc/hosts` | `/etc/hosts` | **read — rule ignored** |
| `/private/etc/hosts` | `/etc/hosts` | denied |
| `/tmp/…`, rendered before the dir existed | `/tmp/…` | **read — rule ignored** |

`sandbox-exec` printed no warning for any of the ignored rules. A rule that
matches nothing behaves exactly like no rule at all.

The fix is a single step at render time:

```mermaid
flowchart LR
  L["deny list"] --> R["realpath each entry"]
  R --> M{"exists on<br/>this machine?"}
  M -- yes --> P["write resolved path to .sb"]
  M -- no --> W["report it — never write it silently"]
  P --> T["probe: expected denial must fail"]
```

## 7. Bazel landed on the same fix

From `DarwinSandboxedSpawnRunner.writeConfig` and `SandboxOptions`:

| | Bazel darwin-sandbox | Agent-eval profile |
| --- | --- | --- |
| Base | `(allow default)` | `(allow default)` |
| Writes | denied except an allowlist | allowed except the enumerated list |
| Reads | **unrestricted** unless `--sandbox_block_path` | **denied** for an enumerated list |
| Other | `/bin/ps` exec outside the sandbox | `deny process-exec` (keychain CLI), `deny mach-lookup` (`securityd`) |
| Network | `deny network*` when not allowed; localhost kept | not yet blocked for the agent |
| Inputs kept honest by | absence (execroot) | prohibition (deny rules) |
| Path handling | `resolveSymbolicLinks()`; spells `/private/tmp`, `/private/var/tmp` | `realpath`; reports missing paths |

Bazel arrived at the same discipline: it resolves paths before writing them
into the profile. There is one edge case. When resolving a block path throws,
Bazel writes the raw path into the profile. Per the table in §6, a raw `/tmp/…`
or `/var/…` rule denies nothing. This only bites if the blocked path doesn't
exist when the action starts and appears before the action reads it. It is a
narrow window, not a demonstrated bug.

**TODO:** confirm whether native `readlink` throws for a missing path on macOS
(`UnixFileSystem.resolveOneLink`), and capture a real `sandbox.sb` with
`bazel build --sandbox_debug`.

## 8. What the sandbox still doesn't cover

| Gap | Current mitigation |
| --- | --- |
| Network: one `curl` fetched the public reference source | Private target repo; a property of the task set, not the sandbox |
| Scoring runs agent-edited code on the host | Separate workspace, evaluator's tests, deny-network profile |
| The agent's own credential token stays readable | Needed to authenticate; accepted |
| A deny list covers only what someone enumerated | Re-probe after every CLI upgrade |
| `sandbox-exec` is deprecated by Apple | None available to a command wrapper |

## 9. Checklist

| Do | Because |
| --- | --- |
| Resolve every rule path with `realpath` | Unresolved rules match nothing |
| Report rule paths that don't exist | A missing path is a rule that does nothing |
| Probe the expected **denial**, not only success | A passing run proves nothing about isolation |
| Probe both the shell and the agent's file tool | One has held while the other leaked |
| Record profile text + hash in provenance | Unreconstructable isolation isn't evidence |
| Re-probe after OS, profile, runner, or CLI changes | Each has silently broken isolation once |

## Reproduce

```bash
scripts/probe_seatbelt_symlinks.sh
```

macOS only, no sudo, about one second; writes only to a temporary directory
that it removes.
