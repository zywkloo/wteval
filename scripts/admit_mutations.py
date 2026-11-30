#!/usr/bin/env python3
"""Revalidate a bounded pilot from an existing wtcraft mutation catalog.

Uses immutable Git archives, never the source worktree or branch contents.
Each attempt gets a fresh snapshot with exact reference source copies removed.
The original catalog command is frozen; annotations are never executed.
Outputs private admission evidence, exclusions and a selected task catalog.
This is oracle qualification, not agent execution or a semantic verdict.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_oracle(snapshot: bytes, removed: list[str], command: str, timeout: int,
               target: str, repair: bytes | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="wteval-admit-") as tmp:
        workspace = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(snapshot)) as archive:
            archive.extractall(workspace, filter="data")
        for relative in removed:
            (workspace / relative).unlink()
        if repair is not None:
            (workspace / target).write_bytes(repair)
        started = time.monotonic()
        proc = subprocess.Popen(
            ["bash", "-c", command], cwd=workspace,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            status = "pass" if proc.returncode == 0 else "fail"
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
            status = "timeout"
        return {"status": status, "exit_code": proc.returncode,
                "seconds": round(time.monotonic() - started, 3),
                "stdout": stdout, "stderr": stderr}


def decide(attempts: dict[str, list[dict]]) -> str:
    if any(a["status"] != "pass" for a in attempts["reference"]):
        return "reference_not_green"
    if any(a["status"] == "timeout" for arm in attempts.values() for a in arm):
        return "timeout_needs_triage"
    if any(a["status"] != "fail" for a in attempts["buggy"]):
        return "buggy_not_repeatably_failing"
    if any(a["status"] != "pass" for a in attempts["repaired"]):
        return "reference_repair_not_green"
    # Require an assertion diagnostic, not just a failed shell invocation or
    # an import/argument parser crash. Retain other failures for triage.
    if not all("[FAIL]" in a["stdout"] + a["stderr"] or
               "AssertionError" in a["stderr"] for a in attempts["buggy"]):
        return "failure_without_assertion_needs_triage"
    return "admitted"


def qualify(repo: Path, candidate: dict, command: str, repeats: int, timeout: int) -> dict:
    task = candidate["task"]
    base = git(repo, "rev-parse", "--verify", task["base_revision"] + "^{commit}").decode().strip()
    oracle = git(repo, "rev-parse", "--verify", task["oracle_revision"] + "^{commit}").decode().strip()
    target = candidate["mutation"]["file"]
    record = {"task_id": candidate["task_id"], "origin": "mutation", "base_revision": base,
              "oracle_revision": oracle, "target": target,
              "cluster": f"{oracle}:{target}:{candidate['mutation']['rule']}",
              "verification_command": command, "repetitions": repeats}
    changed = git(repo, "diff", "--name-only", oracle, base).decode().splitlines()
    if changed != [target]:
        return {**record, "status": "excluded", "reason": "unexpected_changeset", "changed": changed}
    original = git(repo, "show", f"{oracle}:{target}")
    mutated = git(repo, "show", f"{base}:{target}")
    if original.decode() != candidate["mutation"]["original"] or mutated.decode() != candidate["mutation"]["mutated"]:
        return {**record, "status": "excluded", "reason": "catalog_source_drift"}
    snapshots = {"reference": git(repo, "archive", oracle), "buggy": git(repo, "archive", base)}
    removed = []
    with tarfile.open(fileobj=io.BytesIO(snapshots["reference"])) as archive:
        for member in archive:
            if member.isfile() and member.name != target and archive.extractfile(member).read() == original:
                removed.append(member.name)
    record.update(removed_reference_copies=removed,
                  archive_sha256={key: digest(value) for key, value in snapshots.items()},
                  repair_sha256=digest(original))
    attempts = {}
    for arm in ("reference", "buggy", "repaired"):
        snapshot = snapshots["reference" if arm == "reference" else "buggy"]
        attempts[arm] = [run_oracle(snapshot, removed, command, timeout, target,
                                   original if arm == "repaired" else None) for _ in range(repeats)]
    reason = decide(attempts)
    return {**record, "status": "admitted" if reason == "admitted" else "excluded",
            "reason": reason, "attempts": attempts}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--out", required=True, help="New private output directory; refuses overwrite")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    if args.repeats < 2 or args.limit < 1 or args.timeout < 1:
        parser.error("repeats >= 2, limit >= 1 and timeout >= 1 required")
    repo = Path(args.repo).resolve()
    raw = Path(args.catalog).read_bytes()
    catalog = json.loads(raw)
    command = catalog["test_cmd"]
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    grouped = defaultdict(list)
    for candidate in catalog["tasks"]:
        grouped[candidate["mutation"]["file"]].append(candidate)
    # Counter single-file ordering in old catalogs; no difficulty selection.
    ordered = []
    for index in range(max(map(len, grouped.values()))):
        for group in grouped.values():
            if index < len(group):
                ordered.append(group[index])
    records, admitted = [], []
    for index, candidate in enumerate(ordered):
        if len(admitted) >= args.limit:
            records.append({"task_id": candidate["task_id"], "origin": "mutation",
                            "status": "not_attempted", "reason": "pilot_limit_reached"})
            continue
        print(f"qualifying {candidate['task_id']} ({index + 1}/{len(ordered)})", flush=True)
        try:
            record = qualify(repo, candidate, command, args.repeats, args.timeout)
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            record = {"task_id": candidate["task_id"], "origin": "mutation",
                      "status": "excluded", "reason": "setup_error", "diagnostic": str(exc)}
        records.append(record)
        (out / f"evidence-{index + 1:03}.json").write_text(json.dumps(record, indent=2) + "\n")
        print(f"  {record['status']}: {record['reason']}", flush=True)
        if record["status"] == "admitted":
            task = dict(candidate["task"])
            description = task.pop("verification", "Mutation candidate")
            task.update(verification_command=command, verification_description=description)
            admitted.append({"task_id": candidate["task_id"], "origin": "mutation", "task": task,
                             "admission": {"evidence": f"evidence-{index + 1:03}.json",
                                           "cluster": record["cluster"],
                                           "remove_paths": record["removed_reference_copies"]},
                             "scope": [record["target"]], "off_limits": ["tests/**", "schemas/**", "templates/**"]})
    payload = {"schema_version": 1, "tool": "admit_mutations", "catalog_sha256": digest(raw),
               "tool_sha256": digest(Path(__file__).read_bytes()), "python": sys.version,
               "platform": platform.platform(), "verification_command": command,
               "n_tasks": len(admitted), "tasks": admitted, "records": records}
    (out / "seed-tasks.json").write_text(json.dumps(payload, indent=2) + "\n")
    lines = ["# Mutation pilot admission", "",
             f"Admitted {len(admitted)} of {len(ordered)} candidates; repeat count {args.repeats}.", "",
             "Fresh Git archives; reference copies removed identically in all states. Each admitted task has",
             "reference-pass, buggy-fail and target-only repaired-pass on the same frozen command.", "",
             "This qualifies the declared oracle, not semantic correctness or agent effectiveness.",
             "Agent sandbox, prompts and configuration must be frozen before execution.", "",
             "| Task | Status | Reason |", "| --- | --- | --- |"]
    lines.extend(f"| {r['task_id']} | {r['status']} | {r['reason']} |" for r in records)
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print(f"admitted {len(admitted)} tasks -> {out}")
    return 0 if len(admitted) >= args.limit else 1


if __name__ == "__main__":
    raise SystemExit(main())
