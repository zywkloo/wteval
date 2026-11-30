#!/usr/bin/env python3
"""Qualify history-derived tasks from an offline mirror of a target repository.

A candidate is a non-merge commit C, with first parent P, that changes runnable
tests under the package root and JS/TS source, and no dependency manifest.
States are built from immutable Git trees:

- reference: C's tree; the candidate's test files must pass;
- buggy:     P's tree plus C's test-side changes; the tests must fail;
- repaired:  the buggy tree plus C's source changes only; the tests must pass.
  When that fails, a second repair adds C's other non-documentation changes,
  and the task is labeled accordingly.

With --from-catalog, an existing catalog is refined instead: each task whose
repair needed non-source files is minimized by dropping file groups, then single
files, while the tests still pass on every repeat.

Each state is extracted with `git archive`, stripped of agent instruction files,
given dependencies cloned from a per-lockfile offline install, and tested under
a deny-network sandbox profile. Tasks above --max-scope-files are excluded, and
admitted tasks whose content is contained in another are dropped as duplicates.
The buggy state of every kept task is recorded as refs/heads/wteval/hist-<commit>
in the mirror so runners can archive it. This qualifies the oracle only; it is
not agent execution or a semantic verdict.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

NO_NETWORK = "(version 1)(allow default)(deny network*)"
TEST_RE = re.compile(r"(^|/)__tests__/|\.(test|spec)\.(ts|tsx|js|jsx)$")
RUNNABLE_RE = re.compile(r"\.(test|spec)\.(ts|tsx|js|jsx)$")
HELPER_RE = re.compile(r"(^|/)__tests__/(.*/)?helpers/")
SOURCE_RE = re.compile(r"^(apps|packages)/[^/]+/.*\.(ts|tsx|js|jsx)$")
DEPENDENCY_RE = re.compile(r"(^|/)(package\.json|pnpm-lock\.yaml|pnpm-workspace\.yaml|\.npmrc)$|^patches/")
DOC_RE = re.compile(r"\.(md|mdx)$", re.IGNORECASE)
STRIP_RE = re.compile(r"(^|/)(AGENTS\.md|CLAUDE\.md|GEMINI\.md)$|^\.(agent-harness|claude|agents)/")
AGGREGATE_RE = re.compile(r"\b(promote|merge|release)\b", re.IGNORECASE)
PREFIX_RE = re.compile(r"^\s*[\w-]+(\([^)]*\))?!?:\s*")
PR_SUFFIX_RE = re.compile(r"(\s*\(#\d+\))+\s*$")
EMPTY_BLOB = "0" * 40
REPAIRS = (("repaired", "source_only"), ("repaired_extended", "with_non_source_files"))
# Minimization drops these groups of non-source repair files in order. Targets
# with their own layout pass --extension-groups (a JSON list of [name, regex]).
DEFAULT_EXTENSION_GROUPS = (
    ("native", re.compile(r"(^|/)(android|ios)/")),
    ("fixtures", re.compile(r"(^|/)(fixtures|__fixtures__)/|\.(bin|hex)$")),
    ("lock_and_config", re.compile(r"(^|/)([^/]*\.lock|pyproject\.toml|\.gitignore|[^/]*\.(toml|ya?ml|cfg|ini|example))$"
                                   r"|^\.github/")),
    ("contracts", re.compile(r"^contracts/")),
)
PER_FILE_LIMIT = 6

Change = tuple[str, str, "str | None"]
Groups = "tuple[tuple[str, re.Pattern[str]], ...]"


def load_extension_groups(path: str | None) -> Any:
    if not path:
        return DEFAULT_EXTENSION_GROUPS
    return tuple((name, re.compile(pattern)) for name, pattern in json.loads(Path(path).read_text(encoding="utf-8")))


def git(mirror: Path, *args: str, text: bool = True, env: dict[str, str] | None = None,
        stdin: str | None = None) -> Any:
    proc = subprocess.run(["git", "-C", str(mirror), *args], capture_output=True, text=text,
                          env=env, input=stdin)
    if proc.returncode != 0:
        detail = proc.stderr if text else proc.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"git {' '.join(args[:3])}: {detail.strip()[:300]}")
    return proc.stdout


def parse_changes(name_status: str) -> list[Change]:
    """Return (status, path, old_path) from `git diff-tree --name-status -M`."""
    changes = []
    for line in name_status.splitlines():
        fields = line.split("\t")
        status = fields[0][:1]
        if status in ("R", "C"):
            changes.append((status, fields[2], fields[1]))
        else:
            changes.append((status, fields[1], None))
    return changes


def partition(changes: list[Change], package_root: str) -> dict[str, Any]:
    tests, sources, others, dependencies = [], [], [], []
    for change in changes:
        status, path, old = change
        paths = [path] + ([old] if old else [])
        if any(DEPENDENCY_RE.search(p) for p in paths):
            dependencies.append(change)
        elif any(TEST_RE.search(p) for p in paths):
            tests.append(change)
        elif SOURCE_RE.search(path):
            sources.append(change)
        else:
            others.append(change)
    prefix = package_root.rstrip("/") + "/"
    runnable = sorted(path for status, path, _ in tests
                      if status != "D" and path.startswith(prefix)
                      and RUNNABLE_RE.search(path) and not HELPER_RE.search(path))
    extension = [c for c in others if not DOC_RE.search(c[1])]
    return {"tests": tests, "sources": sources, "others": others, "extension": extension,
            "dependencies": dependencies, "runnable": runnable}


def candidate_reason(parts: dict[str, Any]) -> str | None:
    if parts["dependencies"]:
        return "dependency_change"
    if not parts["runnable"]:
        return "no_runnable_test_in_package_root"
    return None


def task_statement(subject: str) -> str:
    """Turn a commit subject into an issue-style task statement."""
    text = PR_SUFFIX_RE.sub("", PREFIX_RE.sub("", subject, count=1)).strip()
    if not text:
        return subject.strip()
    return text[0].upper() + text[1:]


def verification_command(package_root: str, tests: list[str]) -> str:
    root = Path(package_root)
    up = "/".join([".."] * len(root.parts))
    relative = [Path(test).relative_to(root).as_posix() for test in tests]
    return (f"cd {shlex.quote(root.as_posix())} && CI=1 NODE_ENV=test {up}/node_modules/.bin/jest "
            f"--ci --watchman=false --runTestsByPath " + " ".join(shlex.quote(p) for p in relative))


def summarize_jest(payload: dict[str, Any] | None, exit_code: int | None,
                   timed_out: bool = False) -> dict[str, Any]:
    if timed_out:
        return {"status": "timeout", "kind": "timeout", "exit_code": exit_code}
    if payload is None:
        return {"status": "error", "kind": "no_report", "exit_code": exit_code}
    total = payload.get("numTotalTests", 0)
    failed = payload.get("numFailedTests", 0)
    runtime_errors = payload.get("numRuntimeErrorTestSuites", 0)
    failed_suites = payload.get("numFailedTestSuites", 0)
    results = payload.get("testResults", [])
    failing = [a.get("fullName") for r in results for a in r.get("assertionResults", [])
               if a.get("status") == "failed"]
    suite_messages = [(r.get("message") or "")[:600] for r in results
                      if r.get("status") == "failed"
                      and not any(a.get("status") == "failed" for a in r.get("assertionResults", []))]
    if payload.get("success") and total > 0 and not (failed or runtime_errors or failed_suites):
        status, kind = "pass", "pass"
    elif total == 0 and not (runtime_errors or failed_suites):
        status, kind = "error", "no_tests"
    elif runtime_errors or (failed_suites and not failed):
        status, kind = "fail", "suite_error"
    else:
        status, kind = "fail", "assertion"
    return {"status": status, "kind": kind, "exit_code": exit_code, "total": total, "failed": failed,
            "runtime_error_suites": runtime_errors, "failing_tests": failing[:20],
            "suite_messages": suite_messages[:2]}


def decide(attempts: dict[str, list[dict[str, Any]]], repeats: int) -> tuple[str, str | None, str | None]:
    """Return (reason, buggy failure kind, repair scope)."""
    every = [a for state in attempts.values() for a in state]
    if any(a["status"] == "error" for a in every):
        return "harness_error", None, None
    if any(a["status"] == "timeout" for a in every):
        return "timeout_needs_triage", None, None
    if any(a["status"] != "pass" for a in attempts.get("reference", [])):
        return "reference_not_green", None, None
    if any(a["status"] != "fail" for a in attempts.get("buggy", [])):
        return "buggy_not_repeatably_failing", None, None
    if any(len(attempts.get(state, [])) != repeats for state in ("reference", "buggy")):
        return "incomplete", None, None
    kinds = {a["kind"] for a in attempts["buggy"]}
    if len(kinds) != 1:
        return "buggy_failure_unstable", None, None
    kind = kinds.pop()
    for state, scope in REPAIRS:
        runs = attempts.get(state, [])
        if len(runs) == repeats and all(a["status"] == "pass" for a in runs):
            return "admitted", kind, scope
    return "repair_not_green", None, None


def group_extension(extension: list[Change], rules: Any = DEFAULT_EXTENSION_GROUPS) -> list[tuple[str, list[Change]]]:
    groups: dict[str, list[Change]] = {}
    for change in extension:
        name = next((n for n, rule in rules if rule.search(change[1])), "other")
        groups.setdefault(name, []).append(change)
    order = [n for n, _ in rules] + ["other"]
    return [(name, groups[name]) for name in order if name in groups]


def minimize_extension(extension: list[Change], passes: Callable[[list[Change]], bool],
                       per_file_limit: int = PER_FILE_LIMIT,
                       rules: Any = DEFAULT_EXTENSION_GROUPS) -> tuple[list[Change], list[dict[str, Any]]]:
    """Greedily drop non-source repair files while `passes` still holds.

    Groups are tried first, then single files when few remain. A trial that would
    leave no non-source files is skipped: that is the source-only repair, which
    already failed during admission.
    """
    kept = list(extension)
    trials: list[dict[str, Any]] = []
    for name, group in group_extension(kept, rules):
        subset = [c for c in kept if c not in group]
        if not subset:
            trials.append({"drop": name, "paths": [c[1] for c in group], "passed": None})
            continue
        ok = passes(subset)
        trials.append({"drop": name, "paths": [c[1] for c in group], "passed": ok})
        if ok:
            kept = subset
    if len(kept) <= per_file_limit:
        for change in list(kept):
            subset = [c for c in kept if c != change]
            if not subset:
                break
            ok = passes(subset)
            trials.append({"drop": change[1], "paths": [change[1]], "passed": ok})
            if ok:
                kept = subset
    return kept, trials


def repair_changes(parts: dict[str, Any], scope: str | None, kept_extension: list[str] | None = None) -> list[Change]:
    if scope != "with_non_source_files":
        return parts["sources"]
    extension = parts["extension"]
    if kept_extension is not None:
        keep = set(kept_extension)
        extension = [c for c in extension if c[1] in keep]
    return parts["sources"] + extension


def scope_paths(changes: list[Change]) -> list[str]:
    return sorted({path for _s, path, _o in changes} | {old for _s, _p, old in changes if old})


def find_duplicates(records: list[dict[str, Any]]) -> dict[str, str]:
    """Map each dropped admitted commit to the admitted commit that contains or equals it.

    Content is the set of path:blob pairs for runnable tests and repair files at
    the oracle commit. Of an overlapping pair, keep the non-aggregate commit
    (not a promote/merge/release), then the smaller one, then the earlier one.
    """
    admitted = [r for r in records if r.get("status") == "admitted" and r.get("content_signature")]

    def rank(record: dict[str, Any]) -> tuple[bool, int, str, str]:
        return (bool(AGGREGATE_RE.search(record["subject"])), len(record["content_signature"]),
                record["date"], record["commit"])

    dropped: dict[str, str] = {}
    for i, first in enumerate(admitted):
        for second in admitted[i + 1:]:
            a, b = set(first["content_signature"]), set(second["content_signature"])
            if not (a <= b or b <= a):
                continue
            keep, drop = sorted((first, second), key=rank)
            if keep["commit"] in dropped or drop["commit"] in dropped:
                continue
            dropped[drop["commit"]] = keep["commit"]
    return dropped


def enumerate_candidates(mirror: Path, refs: list[str], package_root: str) -> list[dict[str, Any]]:
    seen: set[str] = set()
    candidates = []
    log = git(mirror, "log", *refs, "--no-merges", "--format=%H%x1f%P%x1f%cI%x1f%s")
    for line in log.splitlines():
        commit, parents, date, subject = line.split("\x1f", 3)
        if commit in seen or not parents:
            continue
        seen.add(commit)
        parent = parents.split()[0]
        changes = parse_changes(git(mirror, "diff-tree", "--no-commit-id", "-r", "--name-status",
                                    "-M", parent, commit))
        parts = partition(changes, package_root)
        if not parts["tests"] or not parts["sources"]:
            continue
        candidates.append({"commit": commit, "parent": parent, "date": date, "subject": subject,
                           "parts": parts, "reason": candidate_reason(parts)})
    return candidates


def synthetic_commit(mirror: Path, parent: str, oracle: str, changes: list[Change],
                     message: str, date: str) -> str:
    """Commit `parent` plus `changes` taken from `oracle`, deterministically."""
    with tempfile.TemporaryDirectory(prefix="wteval-index-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index"),
               "GIT_AUTHOR_NAME": "wteval", "GIT_AUTHOR_EMAIL": "wteval@localhost",
               "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_NAME": "wteval",
               "GIT_COMMITTER_EMAIL": "wteval@localhost", "GIT_COMMITTER_DATE": date}
        git(mirror, "read-tree", parent, env=env)
        lines = []
        for status, path, old in changes:
            if old and status == "R":
                lines.append(f"0 {EMPTY_BLOB}\t{old}")
            if status == "D":
                lines.append(f"0 {EMPTY_BLOB}\t{path}")
                continue
            entry = git(mirror, "ls-tree", oracle, "--", path).split("\t")[0].split()
            lines.append(f"{entry[0]} {entry[2]}\t{path}")
        if lines:
            git(mirror, "update-index", "--index-info", env=env, stdin="\n".join(lines) + "\n")
        tree = git(mirror, "write-tree", env=env).strip()
        return git(mirror, "commit-tree", tree, "-p", parent, "-m", message, env=env).strip()


def content_signature(mirror: Path, commit: str, paths: list[str]) -> list[str]:
    pairs = []
    for path in sorted(set(paths)):
        entry = git(mirror, "ls-tree", commit, "--", path).split("\t")[0].split()
        if len(entry) >= 3:
            pairs.append(f"{path}:{entry[2]}")
    return pairs


def extract(mirror: Path, revision: str, dest: Path) -> list[str]:
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(git(mirror, "archive", revision, text=False))) as archive:
        archive.extractall(dest, filter="data")
    stripped = [p for p in git(mirror, "ls-tree", "-r", "--name-only", revision).splitlines()
                if STRIP_RE.search(p)]
    for path in stripped:
        (dest / path).unlink(missing_ok=True)
    return stripped


def node_modules_dirs(root: Path) -> list[str]:
    found = []
    for current, dirs, _files in os.walk(root):
        if "node_modules" in dirs:
            found.append(Path(current, "node_modules").relative_to(root).as_posix())
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
    return sorted(found)


def dependency_template(mirror: Path, revision: str, lock_blob: str, deps_root: Path,
                        store_dir: Path, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if lock_blob in cache:
        return cache[lock_blob]
    dest = deps_root / lock_blob[:12]
    extract(mirror, revision, dest)
    started = time.monotonic()
    proc = subprocess.run(["sandbox-exec", "-p", NO_NETWORK, "pnpm", "install", "--offline",
                           "--frozen-lockfile", "--ignore-scripts", "--store-dir", str(store_dir)],
                          cwd=dest, capture_output=True, text=True, timeout=900)
    template = {"path": str(dest), "ok": proc.returncode == 0,
                "seconds": round(time.monotonic() - started, 1),
                "log_tail": (proc.stdout + proc.stderr)[-1500:]}
    template["node_modules"] = node_modules_dirs(dest) if template["ok"] else []
    cache[lock_blob] = template
    return template


def provision(template: dict[str, Any], dest: Path) -> None:
    for relative in template["node_modules"]:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cp", "-c", "-R", str(Path(template["path"]) / relative), str(target)],
                       check=True, capture_output=True)


def run_tests(state: Path, package_root: str, tests: list[str], timeout: int, scratch: Path) -> dict[str, Any]:
    report = scratch / "jest.json"
    relative = [Path(test).relative_to(package_root).as_posix() for test in tests]
    command = ["sandbox-exec", "-p", NO_NETWORK, str(state / "node_modules" / ".bin" / "jest"),
               "--ci", "--watchman=false", f"--cacheDirectory={scratch / 'jest-cache'}",
               "--json", f"--outputFile={report}", "--runTestsByPath", *relative]
    started = time.monotonic()
    proc = subprocess.Popen(command, cwd=state / package_root, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True,
                            env={**os.environ, "CI": "1", "NODE_ENV": "test"})
    timed_out = False
    try:
        _stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        _stdout, stderr = proc.communicate()
        timed_out = True
    payload = None
    if report.is_file():
        try:
            payload = json.loads(report.read_text(encoding="utf-8"))
        except ValueError:
            payload = None
    result = summarize_jest(payload, proc.returncode, timed_out)
    result["seconds"] = round(time.monotonic() - started, 2)
    if result["status"] in ("error", "timeout"):
        result["stderr_tail"] = stderr[-1500:]
    return result


def run_revision(mirror: Path, revision: str, label: str, expected: str, template: dict[str, Any],
                 tests: list[str], args: argparse.Namespace, work: Path) -> tuple[bool, list[dict[str, Any]], list[str]]:
    """Test one tree on every repeat; stop at the first attempt that misses `expected`."""
    state_dir = work / label
    stripped = extract(mirror, revision, state_dir)
    provision(template, state_dir)
    attempts: list[dict[str, Any]] = []
    met = True
    for attempt in range(args.repeats):
        scratch = work / f"{label}-{attempt}"
        scratch.mkdir()
        result = run_tests(state_dir, args.package_root, tests, args.timeout, scratch)
        shutil.rmtree(scratch, ignore_errors=True)
        attempts.append(result)
        if result["status"] != expected:
            met = False
            break
    shutil.rmtree(state_dir, ignore_errors=True)
    return met, attempts, stripped


def build_task(candidate: dict[str, Any], record: dict[str, Any], evidence: str,
               args: argparse.Namespace) -> dict[str, Any]:
    parts = candidate["parts"]
    commit = candidate["commit"]
    repairs = repair_changes(parts, record["repair_scope"], record.get("repair_extension_kept"))
    tests = scope_paths(parts["tests"])
    root = args.package_root.rstrip("/")
    return {
        "task_id": f"hist-{commit[:12]}",
        "origin": "history",
        "statement": task_statement(candidate["subject"]),
        "task": {
            "repository": args.repository,
            "base_revision": record["base_revision"],
            "oracle_revision": commit,
            "prompt_fingerprint": f"history:{commit[:12]}",
            "verification_declared": True,
            "origin": "history",
            "verification_command": verification_command(root, parts["runnable"]),
            "verification_description": f"History task from {commit[:12]}: {candidate['subject'][:100]}",
        },
        "admission": {
            "evidence": evidence,
            "cluster": commit,
            "failure_kind": record["failure_kind"],
            "repair_scope": record["repair_scope"],
            "remove_paths": record.get("stripped_at_base", []),
            "lock_blob": record["lock_blob"],
            "dependency_provision": "pnpm install --offline --frozen-lockfile --ignore-scripts",
            "other_changed_files": sorted(path for _s, path, _o in parts["others"]),
        },
        "scope": scope_paths(repairs),
        "off_limits": sorted(set(tests) | {"package.json", "pnpm-lock.yaml", f"{root}/package.json",
                                           "**/__tests__/**"}),
    }


def qualify(mirror: Path, candidate: dict[str, Any], args: argparse.Namespace, work: Path,
            templates: dict[str, dict[str, Any]]) -> dict[str, Any]:
    commit, parent = candidate["commit"], candidate["parent"]
    parts = candidate["parts"]
    record: dict[str, Any] = {"lock_blob": git(mirror, "rev-parse", f"{parent}:pnpm-lock.yaml").strip()}
    template = dependency_template(mirror, parent, record["lock_blob"], work / "deps",
                                   Path(args.store_dir).expanduser(), templates)
    if not template["ok"]:
        return {**record, "status": "excluded", "reason": "offline_install_failed",
                "diagnostic": template["log_tail"][-400:]}
    date = candidate["date"]
    base = synthetic_commit(mirror, parent, commit, parts["tests"],
                            f"wteval history base for {commit}: parent plus test-side changes", date)
    record["base_revision"] = base
    attempts: dict[str, list[dict[str, Any]]] = {}

    def run_state(state: str, revision: str, expected: str) -> bool:
        met, attempts[state], stripped = run_revision(mirror, revision, f"{commit[:12]}-{state}", expected,
                                                      template, parts["runnable"], args, work)
        if state == "buggy":
            record["stripped_at_base"] = stripped
        return met

    if run_state("reference", commit, "pass") and run_state("buggy", base, "fail"):
        repaired = synthetic_commit(mirror, base, commit, parts["sources"],
                                    f"wteval history repair for {commit}: source changes only", date)
        record["repaired_revision"] = repaired
        if not run_state("repaired", repaired, "pass") and parts["extension"]:
            extended = synthetic_commit(mirror, repaired, commit, parts["extension"],
                                        f"wteval history repair for {commit}: plus non-source changes", date)
            record["repaired_extended_revision"] = extended
            run_state("repaired_extended", extended, "pass")
    reason, kind, scope = decide(attempts, args.repeats)
    record.update(status="admitted" if reason == "admitted" else "excluded", reason=reason,
                  failure_kind=kind, repair_scope=scope, attempts=attempts)
    return record


def minimize_record(mirror: Path, candidate: dict[str, Any], record: dict[str, Any], args: argparse.Namespace,
                    work: Path, templates: dict[str, dict[str, Any]]) -> None:
    commit = candidate["commit"]
    parts = candidate["parts"]
    template = dependency_template(mirror, candidate["parent"], record["lock_blob"], work / "deps",
                                   Path(args.store_dir).expanduser(), templates)
    if not template["ok"]:
        raise RuntimeError(f"offline install failed for lock {record['lock_blob'][:12]}")
    runs: list[dict[str, Any]] = []

    def passes(subset: list[Change]) -> bool:
        revision = synthetic_commit(mirror, record["base_revision"], commit, parts["sources"] + subset,
                                    f"wteval history repair trial for {commit}", candidate["date"])
        met, attempts, _ = run_revision(mirror, revision, f"{commit[:12]}-min-{len(runs)}", "pass",
                                        template, parts["runnable"], args, work)
        runs.append({"extension": [c[1] for c in subset], "passed": met, "attempts": attempts})
        return met

    kept, trials = minimize_extension(parts["extension"], passes, rules=args.groups)
    record["repair_extension_kept"] = [c[1] for c in kept]
    record["minimization"] = {"extension_before": [c[1] for c in parts["extension"]], "trials": trials, "runs": runs}


def finalize(args: argparse.Namespace, mirror: Path, out: Path, records: list[dict[str, Any]],
             candidates: dict[str, dict[str, Any]], evidence: dict[str, str], n_candidates: int,
             templates: dict[str, dict[str, Any]], extra: dict[str, Any]) -> int:
    for record in records:
        if record.get("status") != "admitted":
            continue
        candidate = candidates[record["commit"]]
        repairs = repair_changes(candidate["parts"], record["repair_scope"], record.get("repair_extension_kept"))
        record["scope_size"] = len(scope_paths(repairs))
        if args.max_scope_files and record["scope_size"] > args.max_scope_files:
            record.update(status="excluded", reason="scope_too_large")
            continue
        record["content_signature"] = content_signature(
            mirror, record["commit"], candidate["parts"]["runnable"] + [p for s, p, _o in repairs if s != "D"])
    duplicates = find_duplicates(records)
    tasks = []
    for record in records:
        commit = record["commit"]
        if commit in duplicates:
            record.update(status="excluded", reason="duplicate", duplicate_of=duplicates[commit])
        (out / evidence[commit]).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        if record["status"] == "admitted":
            git(mirror, "update-ref", f"refs/heads/wteval/hist-{commit[:12]}", record["base_revision"])
            tasks.append(build_task(candidates[commit], record, evidence[commit], args))
    pruned = []
    if args.prune_stale_refs:
        keep = {f"refs/heads/wteval/hist-{t['task']['oracle_revision'][:12]}" for t in tasks}
        for ref in git(mirror, "for-each-ref", "--format=%(refname)", "refs/heads/wteval/").splitlines():
            if ref.startswith("refs/heads/wteval/hist-") and ref not in keep:
                git(mirror, "update-ref", "-d", ref)
                pruned.append(ref)

    summaries = [{k: v for k, v in r.items() if k not in ("attempts", "content_signature", "minimization")}
                 for r in records]
    reasons = Counter(r["reason"] for r in records)
    payload = {
        "schema_version": 1, "tool": "admit_history",
        "tool_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "mirror": str(mirror), "refs": args.refs, "package_root": args.package_root,
        "extension_groups": [[name, rule.pattern] for name, rule in args.groups],
        "repeats": args.repeats, "timeout": args.timeout, "max_scope_files": args.max_scope_files,
        "python": sys.version, "platform": platform.platform(),
        "node": subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip(),
        "pnpm": subprocess.run(["pnpm", "--version"], capture_output=True, text=True).stdout.strip(),
        "dependency_templates": {k[:12]: {kk: vv for kk, vv in v.items() if kk != "log_tail"} for k, v in templates.items()},
        **extra,
        "n_candidates": n_candidates, "n_tasks": len(tasks), "reasons": dict(reasons),
        "duplicates": duplicates, "pruned_refs": pruned, "tasks": tasks, "records": summaries,
    }
    (out / "seed-tasks.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    lines = ["# History task admission", "",
             f"Admitted {len(tasks)} of {n_candidates} candidates; {args.repeats} repeats per state.", "",
             "Reference must pass and buggy (parent plus test-side changes) must fail on every repeat, offline.",
             "A repair adds the commit's source changes, or when that fails, the minimal set of its",
             "non-documentation changes that still passes; it must pass on every repeat.",
             "This qualifies the oracle, not agents.", "",
             "| Reason | Count |", "| --- | --- |", *[f"| {r} | {n} |" for r, n in reasons.most_common()], "",
             "| Task | Failure kind | Repair scope | Scope files | Statement |",
             "| --- | --- | --- | --- | --- |"]
    for task in tasks:
        lines.append(f"| {task['task_id']} | {task['admission']['failure_kind']} | {task['admission']['repair_scope']} | "
                     f"{len(task['scope'])} | {task['statement'][:70]} |")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"admitted {len(tasks)} of {n_candidates} ({len(duplicates)} duplicates dropped, "
          f"{reasons.get('scope_too_large', 0)} above scope limit) -> {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mirror", required=True, help="offline bare mirror of the target repository")
    parser.add_argument("--out", required=True, help="new private output directory; refuses overwrite")
    parser.add_argument("--repository", required=True, help="repository name recorded in tasks")
    parser.add_argument("--refs", nargs="+", default=["main", "develop"])
    parser.add_argument("--package-root", required=True, help="directory holding jest.config")
    parser.add_argument("--extension-groups", default=None,
                        help="JSON list of [name, regex] groups tried in order during minimization")
    parser.add_argument("--store-dir", default="~/Library/pnpm/store/v3")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-scope-files", type=int, default=0, help="exclude tasks whose scope exceeds this; 0 = no limit")
    parser.add_argument("--from-catalog", default=None,
                        help="refine an existing catalog: minimize non-source repairs, apply limits, re-deduplicate")
    parser.add_argument("--only", nargs="*", default=[], help="commit prefixes to qualify")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--list", action="store_true", help="print candidates and exit")
    parser.add_argument("--prune-stale-refs", action="store_true",
                        help="delete refs/heads/wteval/hist-* that are not tasks of this run")
    parser.add_argument("--work-dir", default=None, help="parent directory for temporary states")
    args = parser.parse_args()
    if args.repeats < 2 or args.timeout < 1:
        parser.error("repeats >= 2 and timeout >= 1 required")
    if args.prune_stale_refs and (args.only or args.limit):
        parser.error("--prune-stale-refs requires a full run")

    mirror = Path(args.mirror).resolve()
    args.groups = load_extension_groups(args.extension_groups)
    candidates = enumerate_candidates(mirror, args.refs, args.package_root)
    if args.only:
        candidates = [c for c in candidates if any(c["commit"].startswith(p) for p in args.only)]
    if args.limit:
        candidates = candidates[:args.limit]
    if args.list:
        for c in candidates:
            parts = c["parts"]
            print(f"{c['commit'][:12]} {c['date'][:10]} reason={c['reason'] or '-'} tests={len(parts['runnable'])} "
                  f"sources={len(parts['sources'])} others={len(parts['others'])} | {c['subject'][:80]}")
        print(f"{len(candidates)} candidates, {sum(1 for c in candidates if not c['reason'])} eligible")
        return 0

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    (out / "evidence").mkdir()
    work = Path(tempfile.mkdtemp(prefix="wteval-history-", dir=args.work_dir))
    templates: dict[str, dict[str, Any]] = {}
    by_commit = {c["commit"]: c for c in candidates}
    records: list[dict[str, Any]] = []
    evidence: dict[str, str] = {}
    extra: dict[str, Any] = {}
    try:
        if args.from_catalog:
            source_path = Path(args.from_catalog).resolve()
            source = json.loads(source_path.read_text(encoding="utf-8"))
            extra = {"source_catalog": str(source_path),
                     "source_catalog_sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
                     "source_tool_sha256": source.get("tool_sha256")}
            source_records = {r["commit"]: r for r in source["records"]}
            items = [t["task"]["oracle_revision"] for t in source["tasks"]]
            n_candidates = len(items)
            for index, commit in enumerate(items, start=1):
                record = dict(source_records[commit])
                evidence[commit] = f"evidence/{commit[:12]}.json"
                print(f"[{index}/{len(items)}] {commit[:12]} {record['repair_scope']} {record['subject'][:60]}", flush=True)
                if record["repair_scope"] == "with_non_source_files":
                    try:
                        minimize_record(mirror, by_commit[commit], record, args, work, templates)
                        print(f"    kept {len(record['repair_extension_kept'])} of "
                              f"{len(record['minimization']['extension_before'])} non-source files", flush=True)
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        record.update(status="excluded", reason="minimization_error", diagnostic=str(exc)[:500])
                records.append(record)
        else:
            n_candidates = len(candidates)
            for index, candidate in enumerate(candidates, start=1):
                commit = candidate["commit"]
                evidence[commit] = f"evidence/{commit[:12]}.json"
                base_record = {"commit": commit, "parent": candidate["parent"], "date": candidate["date"],
                               "subject": candidate["subject"], "runnable_tests": candidate["parts"]["runnable"],
                               "sources": [p for _s, p, _o in candidate["parts"]["sources"]],
                               "other_changed_files": [p for _s, p, _o in candidate["parts"]["others"]]}
                print(f"[{index}/{len(candidates)}] {commit[:12]} {candidate['subject'][:60]}", flush=True)
                if candidate["reason"]:
                    record = {**base_record, "status": "excluded", "reason": candidate["reason"]}
                else:
                    try:
                        record = {**base_record, **qualify(mirror, candidate, args, work, templates)}
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        record = {**base_record, "status": "excluded", "reason": "setup_error", "diagnostic": str(exc)[:500]}
                (out / evidence[commit]).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
                print(f"    {record['status']}: {record['reason']}"
                      + (f" ({record['failure_kind']}, {record['repair_scope']})" if record["status"] == "admitted" else ""),
                      flush=True)
                records.append(record)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return finalize(args, mirror, out, records, by_commit, evidence, n_candidates, templates, extra)


if __name__ == "__main__":
    raise SystemExit(main())
