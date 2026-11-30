# Seatbelt deny rules, symlinks, firmlinks, and Bazel's `darwin-sandbox`

> Status: updated 2026-11-30 on macOS 27.0.1 (build `26A434`, arm64).
> Probe script: [`scripts/probe_seatbelt_symlinks.sh`](../scripts/probe_seatbelt_symlinks.sh).
> Bazel verification: Bazel `9.3.3` (via Bazelisk `1.31.0`) and source `bazelbuild/bazel@24c5dcfbbad098703e26dfb75085ed852e007b7d`.
> Context: [agent-isolation.md](agent-isolation.md) states that a Seatbelt rule matching nothing fails silently; this note pins that behavior to reproducible probes and a live Bazel experiment.

## Question

On macOS, `/tmp`, `/var`, and `/etc` are symlinks into `/private`, users create intermediate symlinks inside directories, and APFS firmlinks expose `/private` under `/System/Volumes/Data/private`. When a Seatbelt profile denies a path under `(allow default)`:

1. Which path spellings match and which silently fail open?
2. Does Python (`open()`, `os.stat()`, `os.listdir()`) or narrower rule scopes (`file-read-metadata`, `file-read-data`) behave differently?
3. Does `(debug deny)` plus macOS Unified Logging (`log show --predicate 'sender=="Sandbox"'`) report an ignored rule?
4. What does real Bazel `darwin-sandbox` emit in `sandbox.sb` for `--sandbox_block_path`?

## Method

`scripts/probe_seatbelt_symlinks.sh` renders one-rule Seatbelt profiles shaped like Bazel's `darwin-sandbox` — `(allow default)` followed by `(deny <op> (subpath|literal …))` — and exercises reads via `/bin/cat` and `python3` under `/usr/bin/sandbox-exec`. No `sudo` is required; the script writes only to fresh `mktemp -d` directories under `/tmp` and `/var/tmp` and deletes both on exit.

## Probe results (macOS 27.0.1, build `26A434`, 2026-11-30)

### 1. System symlinks (`/tmp`, `/var/tmp`, `/etc`)

| Deny rule path | Kind | Read path | Result |
| --- | --- | --- | --- |
| `/tmp/…/blocked` (rendered before dir existed) | `subpath` | `/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |
| `/tmp/…/blocked` | `subpath` | `/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |
| `/tmp/…/blocked` | `subpath` | `/private/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |
| `/private/tmp/…/blocked` | `subpath` | `/tmp/…/blocked/secret.txt` | DENIED |
| `/private/tmp/…/blocked` | `subpath` | `/private/tmp/…/blocked/secret.txt` | DENIED |
| `/var/tmp/…/blocked` | `subpath` | `/var/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |
| `/var/tmp/…/blocked` | `subpath` | `/private/var/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |
| `/private/var/tmp/…/blocked` | `subpath` | `/var/tmp/…/blocked/secret.txt` | DENIED |
| `/private/var/tmp/…/blocked` | `subpath` | `/private/var/tmp/…/blocked/secret.txt` | DENIED |
| `/etc/hosts` | `literal` | `/etc/hosts` | **READ OK — rule ignored** |
| `/private/etc/hosts` | `literal` | `/etc/hosts` | DENIED |
| `/nonexistent` (control) | `literal` | `/etc/hosts` | READ OK |

### 2. Intermediate user-created symlinks

Under `/private/tmp/…`, `mid_link -> /private/tmp/…/real_dir` (absolute) and `rel_link -> real_dir` (relative), with target file `real_dir/sub/secret.txt`:

| Deny rule (`file-read* subpath`) | Read via symlink | Read via `real_dir` |
| --- | --- | --- |
| `…/mid_link/sub` (absolute intermediate symlink) | **ALLOWED** | **ALLOWED** |
| `…/rel_link/sub` (relative intermediate symlink) | **ALLOWED** | **ALLOWED** |
| `…/mid_link` (symlink node itself) | DENIED | **ALLOWED** |
| `…/real_dir/sub` (resolved target) | DENIED | DENIED |

A rule whose path passes *through* a symlink matches nothing at all. A rule targeting the symlink node's own resolved path blocks traversing that symlink (because the kernel checks access to the symlink node), while leaving direct access to the target directory wide open.

### 3. APFS firmlinks (`/System/Volumes/Data`)

Per `/usr/share/firmlinks`, `/private` is firmlinked to `/System/Volumes/Data/private`. Notably, `os.path.realpath("/System/Volumes/Data/private/tmp/…")` returns `/System/Volumes/Data/private/tmp/…` unchanged — `realpath` does **not** strip firmlink prefixes.

| Deny rule (`file-read* subpath`) | Read path | Result |
| --- | --- | --- |
| `/private/tmp/…/blocked` | `/System/Volumes/Data/private/tmp/…/blocked/secret.txt` | DENIED |
| `/System/Volumes/Data/private/tmp/…/blocked` | `/private/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |
| `/System/Volumes/Data/private/tmp/…/blocked` | `/System/Volumes/Data/private/tmp/…/blocked/secret.txt` | **READ OK — rule ignored** |

**Update to earlier conclusion:** Previously this note concluded that running paths through `realpath` alone is sufficient. The firmlink probe shows an asymmetry:
- Reading via `/System/Volumes/Data/…` does **not** bypass a `/private/…` deny rule (the kernel canonicalizes the firmlink downward).
- Writing a deny rule with a `/System/Volumes/Data/…` prefix fails open for **both** spellings, and `realpath` will not fix it. Profile generators must both resolve symlinks (`realpath`) and strip any `/System/Volumes/Data` firmlink prefix.

### 4. Python `open()`, `os.stat()`, `os.listdir()` and `file-read-metadata`

Probed via `python3` against `/tmp/…/blocked/secret.txt`:

| Rule (`subpath`) | `open()` | `os.stat()` | `os.listdir()` |
| --- | --- | --- | --- |
| `file-read*` (unresolved `/tmp/…`) | **ALLOWED** | **ALLOWED** | **ALLOWED** |
| `file-read-metadata` (unresolved `/tmp/…`) | **ALLOWED** | **ALLOWED** | **ALLOWED** |
| `file-read-data` (unresolved `/tmp/…`) | **ALLOWED** | **ALLOWED** | **ALLOWED** |
| `file-read*` (resolved `/private/tmp/…`) | DENIED | DENIED | DENIED |
| `file-read-metadata` (resolved `/private/tmp/…`) | **ALLOWED** | DENIED | **ALLOWED** |
| `file-read-data` (resolved `/private/tmp/…`) | DENIED | **ALLOWED** | DENIED |

Parent-directory `(literal "/private/tmp/…/blocked")` rules:

| Rule on parent dir (`literal`) | `os.stat(dir)` | `os.listdir(dir)` | `open(child)` | `git init` in child |
| --- | --- | --- | --- | --- |
| `file-read-data` | ALLOWED | DENIED | ALLOWED | succeeds (`rc=0`) |
| `file-read-metadata` | DENIED | ALLOWED | ALLOWED | fails (`rc=128`, `Operation not permitted`) |
| `file-read*` | DENIED | DENIED | ALLOWED | fails (`rc=128`, `Operation not permitted`) |

This confirms [agent-isolation.md](agent-isolation.md): hiding a parent directory's listing without breaking `git init` inside child workspaces requires `(deny file-read-data (literal <dir>))`, not `file-read-metadata` or `file-read*`.

### 5. `(debug deny)` and macOS Unified Logging

Probed with `(debug deny)` in the profile and checked with `log show --last 2m --predicate 'sender=="Sandbox"'`:

| Case | Read result | `stderr` | Unified Log (`sender=="Sandbox"`) |
| --- | --- | --- | --- |
| Ignored rule (`/tmp/…`) with `(debug deny)` | **ALLOWED** | none | **0 entries** |
| Matched rule (`/private/tmp/…`) with `(debug deny)` | DENIED | `Operation not permitted` | **Logged** (`kernel: (Sandbox) Sandbox: cat(<pid>) deny(1) file-read-data /private/tmp/…`) |

**Update to earlier wording:** Matched denials *are* logged to macOS Unified Logging (`sender=="Sandbox"`, both with and without `(debug deny)`). Unmatched/ignored rules produce neither stderr output nor Unified Log entries even with `(debug deny)` enabled, because the access falls through to `(allow default)` rather than triggering a deny.

## Comparison and live verification: Bazel's `darwin-sandbox`

Source read from `bazelbuild/bazel@24c5dcfbbad098703e26dfb75085ed852e007b7d` and tested live with **Bazel 9.3.3** (`--spawn_strategy=darwin-sandbox --sandbox_debug`) on macOS 27.0.1 (`26A434`), 2026-11-30.

### Source-level trace of `--sandbox_block_path`

1. `DarwinSandboxedSpawnRunner.writeConfig` ([L275–L325](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/sandbox/DarwinSandboxedSpawnRunner.java#L275-L325)) renders `(version 1)`, `(debug deny)`, `(allow default)`, denies `file-write*` outside an allowlist (which explicitly resolves `/tmp` and spells `/private/tmp`, `/private/var/tmp`), omits `(deny network*)` unless `--sandbox_default_allow_network=false` (`SandboxOptions.java` [L290–L298](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/sandbox/SandboxOptions.java#L290-L298)), and emits `(deny file-read* (subpath …))` only for `--sandbox_block_path`.
2. `SandboxOptions.getInaccessiblePaths` ([L219–L232](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/sandbox/SandboxOptions.java#L219-L232)) calls `blockedPath.resolveSymbolicLinks()`, catching `IOException` and falling back to the raw `blockedPath`.
3. `FileSystem.resolveSymbolicLinks` ([L485–L493](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/vfs/FileSystem.java#L485-L493)) resolves parents recursively and calls `appendSegment` ([L417–L446](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/vfs/FileSystem.java#L417-L446)) → `UnixFileSystem.resolveOneLink` ([L72–L85](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/unix/UnixFileSystem.java#L72-L85)) → JNI `NativePosixFiles_readlink` ([`src/main/native/unix_jni.cc#L271-L290`](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/native/unix_jni.cc#L271-L290)).
4. In `unix_jni.cc`, `readlink(2)` returns `-1` with `errno == EINVAL` for an existing non-symlink (returned as `nullptr`), whereas for a missing path `readlink(2)` returns `errno == ENOENT`, triggering `POST_EXCEPTION_FROM_ERRNO` → `NativePosixFilesException(ENOENT)` → `FileNotFoundException` (`UnixFileSystem.java` [L472–L473](https://github.com/bazelbuild/bazel/blob/24c5dcfbbad098703e26dfb75085ed852e007b7d/src/main/java/com/google/devtools/build/lib/unix/UnixFileSystem.java#L472-L473)). `SandboxOptions.getInaccessiblePaths` catches that `IOException`, discards the already-resolved `/private/tmp` prefix, and writes the raw `/tmp/…` spelling into `sandbox.sb`. (By contrast, Python's `os.path.realpath("/tmp/does-not-exist/f")` resolves the existing prefix and returns `/private/tmp/does-not-exist/f`.)

### Live Bazel 9.3.3 results

Tested with a minimal `genrule` workspace under `/tmp` using `--spawn_strategy=darwin-sandbox --sandbox_debug`:

| Flag | Rule written to `sandbox.sb` | Action result |
| --- | --- | --- |
| *(none — default)* | *(no `deny file-read*`, no `deny network*`)* | Read `/tmp/…/existing_dir/secret.txt` **succeeded** |
| `--sandbox_block_path=/tmp/…/existing_dir` (exists) | `(subpath "/private/tmp/…/existing_dir")` | Read **DENIED** |
| `--sandbox_block_path=/tmp/…/missing_dir` (missing before build) | `(subpath "/tmp/…/missing_dir")` | Action created dir (since `/private/tmp` is writable) and read it: **succeeded** |
| `--sandbox_block_path=/tmp/…/dangling_link` (dangling symlink exists) | `(subpath "/tmp/…/dangling_link")` | `readlink` **succeeded**; creating target and reading through link **succeeded** |

Excerpt of captured `sandbox.sb` from Bazel 9.3.3 for the missing-path case (home/user temp paths redacted):

```scheme
(version 1)
(debug deny)
(allow default)
(allow process-exec (with no-sandbox) (literal "/bin/ps"))
(deny file-write*)
(allow file-write*
    (subpath "/dev")
    (subpath "<HOME>/Library/Caches")
    (subpath "<DARWIN_USER_TEMP_DIR>")
    (subpath "/private/var/tmp")
    (subpath "<HOME>/Library/Developer")
    (subpath "<HOME>/Library/Logs")
    (subpath "/private/tmp/.../execroot/_main")
    (subpath "/private/tmp")
    (subpath "<DARWIN_USER_CACHE_DIR>")
    (literal "/private/tmp/.../stats.out")
)
(deny file-read*
    (subpath "/tmp/.../missing_dir")
)
```

**Scope of this finding:** For existing host paths (the normal use case for `--sandbox_block_path`), Bazel resolves symlinks cleanly and blocks access as intended. The fallback only fails open when a blocked path under a symlinked prefix (`/tmp`, `/var`, etc.) either does not yet exist at spawn time or is a dangling symlink — in the dangling-symlink case, the behavior contradicts the comment at `SandboxOptions.java:226–227` (*"we'll just make the symlink itself inaccessible"*).

## Not covered

- `file-write*` and `network*` symlink/firmlink rules were not independently probed (note `DarwinSandboxedSpawnRunner.java:287–294` documents a separate Seatbelt quirk where filtering `network-inbound` on a remote address compiles with no effect).
- Single machine and single macOS build (`27.0.1 / 26A434`). Rerun `scripts/probe_seatbelt_symlinks.sh` after OS upgrades.
