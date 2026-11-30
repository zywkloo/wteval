# Seatbelt deny rules and symlinked paths

> Status: recorded 2026-11-30 on macOS 27.0.1 (26A434). Probe:
> [`scripts/probe_seatbelt_symlinks.sh`](../scripts/probe_seatbelt_symlinks.sh).
> Context: [agent-isolation.md](agent-isolation.md) states that a rule matching
> nothing fails silently; this note pins that claim to a reproducible probe.

## Question

On macOS, `/tmp`, `/var`, and `/etc` are symlinks into `/private`. When a
Seatbelt profile denies a path spelled through one of those symlinks, does the
rule still apply?

## Method

Each probe renders a one-rule profile in the shape Bazel's darwin-sandbox uses —
`(allow default)` followed by `(deny file-read* (subpath|literal …))` — and runs
`sandbox-exec -f <profile> /bin/cat <file>`. A successful read means the deny
rule did not apply. The script needs no sudo, writes only to a fresh
`mktemp -d /tmp/…` directory, and removes it on exit.

## Results

| Deny rule path | Read path | Result |
| --- | --- | --- |
| `/tmp/…/blocked` | `/tmp/…/blocked/secret.txt` | **read succeeded — rule did not apply** |
| `/tmp/…/blocked` | `/private/tmp/…/blocked/secret.txt` | **read succeeded — rule did not apply** |
| `/private/tmp/…/blocked` | `/tmp/…/blocked/secret.txt` | denied |
| `/private/tmp/…/blocked` | `/private/tmp/…/blocked/secret.txt` | denied |
| `/etc/hosts` (literal) | `/etc/hosts` | **read succeeded — rule did not apply** |
| `/private/etc/hosts` (literal) | `/etc/hosts` | denied |
| `/tmp/…/blocked`, rendered before the directory existed | `/tmp/…/blocked/secret.txt` | **read succeeded — rule did not apply** |
| `/nonexistent` (control) | `/etc/hosts` | read succeeded |

`sandbox-exec` printed no warning for any of the rules that matched nothing.

## Conclusion

Seatbelt matches the resolved path only. A rule spelled through `/tmp` or
`/etc` is equivalent to no rule at all. A rule spelled with the `/private/…`
path denies the access whichever spelling the process uses to read. Render
every profile path through `realpath` before writing it, as
[`make_base_profile.py`](../scripts/make_base_profile.py) does.

## Comparison: Bazel's darwin-sandbox

Read from Bazel `master` at `24c5dcfbbad098703e26dfb75085ed852e007b7d`
(2026-11-28); Bazel itself was not run.

- `DarwinSandboxedSpawnRunner.writeConfig` renders `(allow default)`, denies
  `file-write*` outside an allowlist of writable directories, optionally denies
  `network*`, and adds `(deny file-read* …)` only for `--sandbox_block_path`.
  Reads are otherwise unrestricted; input hygiene comes from the symlinked
  execroot, not from denying reads. This is the opposite policy from wteval's,
  which exists to deny reads.
- Bazel resolves symlinks before rendering: writable directories go through
  `resolveSymbolicLinks()` only if they exist (`addPathToSetIfExists`), and the
  allowlist spells `/private/tmp` and `/private/var/tmp` explicitly.
- `SandboxOptions.getInaccessiblePaths` falls back to the unresolved path when
  resolution throws. By the results above, a `/tmp/…` or `/var/…` block path
  that takes this fallback denies nothing. Whether resolution throws for a
  missing path on macOS depends on the native `readlink` in `UnixFileSystem`,
  which was not checked. The exposure needs a blocked path that is missing when
  the action starts and appears before the action reads it, so it is an edge
  case, not a demonstrated Bazel bug.

## Not covered

- Only `file-read*` was probed; `file-write*` and `network*` rules were not.
- `/var` was not probed directly; it is the same kind of symlink as `/tmp` and
  `/etc`, and [agent-isolation.md](agent-isolation.md) records the same failure
  for a `/var/…` rule.
- One machine and one macOS build. Rerun the script after an OS upgrade.
