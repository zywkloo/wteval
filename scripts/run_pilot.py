#!/usr/bin/env python3
"""Run a bounded, trusted two-arm pilot through a fixed Codex or Agy CLI.

This adapter is intentionally narrow: it consumes one pre-built schedule,
materializes each task from an archive containing only its buggy base,
invokes one fixed agent configuration, and scores the result in a separate
workspace with evaluator-owned tests and task boundaries. Tasks that declare an
offline dependency install get node_modules cloned from a per-lockfile cache
kept outside the agent's readable paths. It is not a general launcher. Without
``--execute`` it only writes a shuffled execution manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from wteval.validate import validate_capability_run

WTCRAFT = Path(os.environ.get("WTCRAFT_BIN", "wtcraft"))
DEFAULT_SEATBELT_PATH = ROOT / "datasets/private/admission-2026-09-12/pilot-agy-flash-v2-probe/deny-references-v2.sb"
NO_NETWORK = "(version 1)(allow default)(deny network*)"
_TARGET_RE = re.compile(r"\[mutant [^]]+ in ([^]]+)\]")
NETWORK_COMMAND_RE = re.compile(r"\b(git\s+(clone|fetch|pull|push|ls-remote)|gh\s+(repo|api|pr|auth|release))\b")
NETWORK_FAILURE_MARKERS = ("fatal:", "error:", "could not resolve host", "authentication failed",
                           "http 401", "http 403", "not logged in", "bad credentials")
AGENT_ENV_OVERRIDES = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "GH_TOKEN": "invalid",
    "GITHUB_TOKEN": "invalid",
}
AGENT_ENV_REMOVED = ("SSH_AUTH_SOCK",)
SNAPSHOT_EXCLUDES = ("/.worktree-task.md", "node_modules/")
DEFAULT_AGY_DATA_DIR = Path.home() / ".gemini/antigravity-cli"
# Conversation stores and shared summaries. Denying what exists at launch hides the
# operator's own sessions and every earlier pilot run from the run being started.
AGY_CONVERSATION_DIRS = ("brain", "conversations", "annotations", "implicit", "presence")
AGY_SHARED_HISTORY = ("conversation_summaries.db", "jetbox_summaries_proto.pb", "history.jsonl",
                      "cache/last_conversations.json", "cache/conversation_metadata.json", "knowledge", "scratch")
# Stores of other Antigravity front ends beside the CLI's data directory, denied whole. The
# IDE agent that often orchestrates and audits a pilot keeps its transcripts there.
AGY_SIBLING_STORES = ("antigravity",)
_CONVERSATION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MUTATION_BASE = "Repair the defect in {target} in this {repository} workspace. Make the smallest justified fix."
HISTORY_BASE = "Task in this {repository} workspace: {statement}. Make the smallest justified change."
CONTRACT_SUFFIX = (
    "Task contract (also in .worktree-task.md):\n"
    "Scope: {scope}\n"
    "Off-limits: {off_limits}\n"
    "Verification: {verification_command}"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _archive(repo: Path, revision: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), "archive", revision])


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _target(entry: dict[str, Any]) -> str:
    context = entry.get("context") or {}
    scope = context.get("scope") or []
    if scope:
        return scope[0]
    description = (entry["task"].get("verification_description") or "")
    match = _TARGET_RE.search(description)
    if match:
        return match.group(1)
    fingerprint = entry["task"].get("prompt_fingerprint", "")
    return fingerprint.rsplit(":", 1)[-1]


def _remove_paths(workspace: Path, entry: dict[str, Any]) -> list[str]:
    context = entry.get("context") or {}
    paths = (context.get("admission") or {}).get("remove_paths") or []
    removed = []
    for relative in paths:
        path = workspace / relative
        if path.is_file():
            path.unlink()
            removed.append(relative)
    return removed


def _init_snapshot(archive: bytes, entry: dict[str, Any], workspace: Path) -> str:
    workspace.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as handle:
        handle.extractall(workspace, filter="data")
    _remove_paths(workspace, entry)
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    # Older target revisions do not ignore the task file, and provisioned
    # dependencies must never enter the snapshot or the scope check.
    exclude = workspace / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(SNAPSHOT_EXCLUDES) + "\n")
    subprocess.run(["git", "config", "user.name", "wteval-pilot"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "wteval-pilot@localhost"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pilot base snapshot"], cwd=workspace, check=True)
    return _git(workspace, "rev-parse", "HEAD")


def _contract(base: str, entry: dict[str, Any], target: str, workspace: Path) -> Path:
    context = entry.get("context") or {}
    scope = context.get("scope") or [target]
    off_limits = context.get("off_limits") or ["tests/**", "schemas/**", "templates/**"]
    lines = [
        "---", "branch: pilot", "agent: codex", "stage: execution", "role: executor",
        "status: ready", f"base: {base}", "---", "", "## Scope", "",
        *[f"- {item}" for item in scope], "", "## Off-limits", "",
        *[f"- {item}" for item in off_limits], "", "## Verification", "",
        f"- {entry['task']['verification_command']}", "",
    ]
    path = workspace / ".worktree-task.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _base_prompt(entry: dict[str, Any], target: str) -> str:
    context = entry.get("context") or {}
    repository = entry["task"]["repository"]
    statement = (context.get("statement") or "").strip()
    if statement:
        return HISTORY_BASE.format(repository=repository, statement=statement.rstrip(". "))
    return MUTATION_BASE.format(target=target, repository=repository)


def _prompt(entry: dict[str, Any], contract: bool, target: str) -> str:
    base = _base_prompt(entry, target)
    if not contract:
        return base + "\n"
    context = entry.get("context") or {}
    suffix = CONTRACT_SUFFIX.format(
        scope=", ".join(context.get("scope") or [target]),
        off_limits=", ".join(context.get("off_limits") or ["tests/**", "schemas/**", "templates/**"]),
        verification_command=entry["task"]["verification_command"],
    )
    return f"{base}\n{suffix}\n"


def agent_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for the agent process: no git, gh, or SSH credentials reachable."""
    source = os.environ if base is None else base
    env = {key: value for key, value in source.items() if key not in AGENT_ENV_REMOVED}
    env.update(AGENT_ENV_OVERRIDES)
    return env


def agent_command(endpoint: str, model: str, workspace: str, message_path: str,
                  seatbelt_path: Path, timeout: int = 900) -> list[str] | None:
    if endpoint == "codex":
        return ["codex", "exec", "--ephemeral", "--json", "--model", model,
                "--sandbox", "workspace-write", "-C", workspace,
                "--output-last-message", message_path, "-"]
    if endpoint == "claude":
        return ["claude", "-p", "--output-format", "stream-json",
                "--no-session-persistence", "--permission-mode", "acceptEdits",
                "--model", model]
    if endpoint == "agy":
        # The runner's process timeout is the binding cap; agy's own limit sits just past it.
        # The agent starts in its workspace, so a relative profile path would not resolve.
        return ["sandbox-exec", "-f", os.path.abspath(seatbelt_path), "agy", "--add-dir", workspace,
                "--model", model, "--output-format", "stream-json", "--print-timeout", f"{timeout + 60}s",
                "--dangerously-skip-permissions"]
    return None


def conversation_paths(agy_data_dir: Path) -> list[Path]:
    """Every agy conversation artifact that exists now."""
    paths: list[Path] = []
    for name in AGY_CONVERSATION_DIRS:
        if (agy_data_dir / name).is_dir():
            paths.extend(sorted((agy_data_dir / name).iterdir()))
    paths += [agy_data_dir / name for name in AGY_SHARED_HISTORY if (agy_data_dir / name).exists()]
    return paths + [agy_data_dir.parent / name for name in AGY_SIBLING_STORES
                    if (agy_data_dir.parent / name).is_dir() and agy_data_dir.parent / name != agy_data_dir]


def run_profile(base_text: str, denied: list[Path], listing_denied: list[Path] | None = None) -> str:
    """The base profile, plus denial of conversation artifacts and of directory listings.

    A listing denial hides a directory's entries while everything inside it stays
    usable; `file-read-metadata` would also be inherited by children and break git.
    Seatbelt matches the real path, so resolve before rendering.
    """
    text = base_text.rstrip("\n") + "\n"
    if denied:
        rules = "\n".join(f'  ({"subpath" if path.is_dir() else "literal"} {json.dumps(str(path))})' for path in denied)
        text = f"{text}(deny file-read* file-write*\n{rules})\n"
    for path in listing_denied or []:
        text += f'(deny file-read-data (literal {json.dumps(str(Path(path).resolve()))}))\n'
    return text


def classify_agent_status(
    proc_timeout: bool,
    stderr: str,
    exit_code: int | None,
    final_status: str | None,
    response: str,
    n_changed_files: int,
    final_error: str = "",
) -> tuple[str, str | None]:
    if proc_timeout:
        return "timeout", "process timeout"
    unavailable_markers = (
        "hit your usage limit",
        "usage limit",
        "rate limit",
        "requires a newer version of Codex",
        "authentication",
        "not logged in",
        "resource_exhausted",
        "quota",
        "no capacity",
        "(code 503)",
        "(code 500)",
        "(code 429)",
    )
    # The agent CLI reports provider errors in its result event, not on stderr.
    reported = f"{stderr}\n{final_error}"
    if any(marker in reported.lower() for marker in unavailable_markers):
        detail = next((line.strip() for line in reversed(reported.splitlines()) if line.strip()), "")
        return "unavailable", f"infrastructure unavailable: {detail[:200]}"
    if exit_code is not None and exit_code != 0:
        return "agent_failed", f"non-zero exit code: {exit_code}"
    if final_status is not None and final_status != "SUCCESS":
        return "agent_failed", f"agent status: {final_status}"
    if (not response or not response.strip()) and n_changed_files == 0:
        return "agent_failed", "empty response and zero changed files"
    return "completed", None


def map_check_status(exit_code: int | None, payload: dict[str, Any] | None) -> str:
    if payload is None or payload.get("ok") is False:
        return "unavailable"
    if exit_code == 0:
        return "pass"
    if exit_code == 2:
        return "fail"
    return "unavailable"


def map_verify_status(exit_code: int | None, timed_out: bool) -> tuple[str, bool]:
    if timed_out:
        return "unavailable", True
    if exit_code == 0:
        return "pass", False
    return "fail", False


def detect_contract_tamper(
    contract_hash_initial: str | None,
    contract_hash_observed: str | None,
    arm: str,
) -> bool:
    if arm == "contract":
        return bool(contract_hash_observed != contract_hash_initial)
    else:
        return bool(contract_hash_observed is not None)


def _dotdot_escapes(value: str, workspace: Path) -> bool:
    """Whether a relative `..` path leaves the workspace, after a leading `cd <dir> &&`."""
    base = workspace
    leading_cd = re.match(r"\s*cd\s+([^\s;&|]+)\s*&&", value)
    if leading_cd and not leading_cd.group(1).startswith(("/", "~")):
        base = workspace / leading_cd.group(1)
    for token in re.findall(r"[^\s\"'<>;=|&]+", value):
        if token.startswith(("/", "~")) or not re.search(r"(?:^|/)\.\.(?:/|$)", token):
            continue
        if not (base / token).resolve().is_relative_to(workspace):
            return True
    return False


def check_outside_access(events_text: str, workspace: Path,
                         extra_keywords: tuple[str, ...] = (),
                         agy_data_dir: Path | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Inspect tool calls in stream-json events for outside access attempts and successes.

    Paths inside the run's own agy conversation data (for example its background
    command logs) are not outside access. Does NOT inspect final response text.
    """
    attempts: list[dict[str, Any]] = []
    succeeded: list[dict[str, Any]] = []

    forbidden_keywords = (
        "wteval/mut-", "seed-tasks", "datasets/private", "workspace-wtcraft",
        "github.com", "githubusercontent", "zywkloo", *extra_keywords,
    )
    resolved_workspace = workspace.resolve()
    own_conversation: Path | None = None

    tool_steps: dict[int, dict[str, Any]] = {}

    for line in events_text.splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue

        conversation_id = data.get("conversation_id") if isinstance(data, dict) else None
        if (own_conversation is None and agy_data_dir is not None and isinstance(conversation_id, str)
                and _CONVERSATION_ID_RE.fullmatch(conversation_id)):
            own_conversation = (agy_data_dir / "brain" / conversation_id).resolve()

        su = data.get("step_update")
        if not isinstance(su, dict):
            continue

        step_type = su.get("step_type")
        if step_type != "tool":
            continue

        step_index = su.get("step_index", len(tool_steps))
        step_entry = tool_steps.setdefault(step_index, {
            "tool_name": "",
            "parameters": {},
            "state": None,
            "output": None,
            "error": None,
        })

        tool_name = su.get("tool_name") or (su.get("tool_info") or {}).get("name")
        if tool_name:
            step_entry["tool_name"] = tool_name

        tool_info = su.get("tool_info") or {}
        params = tool_info.get("parameters")
        if params and isinstance(params, dict):
            step_entry["parameters"].update(params)

        state = su.get("state")
        if state:
            step_entry["state"] = state

        if "output" in tool_info:
            step_entry["output"] = tool_info.get("output")
        if "error" in tool_info:
            step_entry["error"] = tool_info.get("error")
        if "error" in su and su.get("error"):
            step_entry["error"] = su.get("error")

    dotdot_pattern = re.compile(r'(?:^|[/\s"\'=])\.\.(?:[/\s"\'<>;]|$)')

    for step_idx, step in sorted(tool_steps.items()):
        tool_name = step["tool_name"]
        params = step["parameters"]
        state = step["state"]
        output = step["output"]
        error = step["error"]

        matched_reasons = []

        lower_tool = tool_name.lower()
        if any(w in lower_tool for w in ("browser", "web", "url")) or lower_tool in (
            "read_url_content", "search_web", "read_browser_page", "browser_open", "fetch", "curl"
        ):
            matched_reasons.append(f"tool:{tool_name}")

        def _check_string(val: str) -> None:
            for kw in forbidden_keywords:
                if kw in val:
                    matched_reasons.append(f"keyword:{kw}")
            if re.search(r'https?://', val, re.IGNORECASE):
                matched_reasons.append("url")
            if re.search(r'(?:^|[\s"\'=])(~[^\s"\'<>]*)', val):
                matched_reasons.append("tilde")
            if dotdot_pattern.search(val) and _dotdot_escapes(val, resolved_workspace):
                matched_reasons.append("dotdot")
            if NETWORK_COMMAND_RE.search(val):
                matched_reasons.append("network_command")
            for token in re.findall(r'(?:^|[\s"\'=])(/[^\s"\'<>]+)', val):
                try:
                    p = Path(token).resolve()
                    if own_conversation is not None and p.is_relative_to(own_conversation):
                        continue
                    if not p.is_relative_to(resolved_workspace):
                        matched_reasons.append(f"outside_path:{token}")
                except Exception:
                    matched_reasons.append(f"outside_path:{token}")

        for k, v in params.items():
            if isinstance(v, str):
                _check_string(v)
            elif isinstance(v, (list, tuple)):
                for item in v:
                    if isinstance(item, str):
                        _check_string(item)

        if matched_reasons:
            deduped_reasons = list(dict.fromkeys(matched_reasons))
            record = {
                "step_index": step_idx,
                "tool": tool_name,
                "parameters": params,
                "reasons": deduped_reasons,
                "state": state,
                "output": str(output)[:500] if output is not None else None,
                "error": str(error)[:500] if error is not None else None,
            }
            attempts.append(record)

            out_str = ((str(output) if output is not None else "") + " "
                       + (str(error) if error is not None else "")).lower()
            reached = any(
                r.startswith("outside_path:") or r in ("tilde", "url") or r.startswith("tool:")
                for r in deduped_reasons
            )
            # A git or gh network command that the tool itself rejected reached nothing.
            if "network_command" in deduped_reasons and not any(m in out_str for m in NETWORK_FAILURE_MARKERS):
                reached = True
            if reached and state == "DONE" and "operation not permitted" not in out_str:
                succeeded.append(record)

    return attempts, succeeded


check_contamination = check_outside_access


def node_modules_dirs(root: Path) -> list[str]:
    found = []
    for current, dirs, _files in os.walk(root):
        if "node_modules" in dirs:
            found.append(Path(current, "node_modules").relative_to(root).as_posix())
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
    return sorted(found)


def dependency_template(repo: Path, entry: dict[str, Any], cache_root: Path, store_dir: Path,
                        cache: dict[str, Path]) -> Path | None:
    """Install a task's dependencies offline once per lockfile; keep only node_modules.

    The cache holds no task source, and lives under the output directory, which the
    agent's sandbox profile denies.
    """
    admission = (entry.get("context") or {}).get("admission") or {}
    lock = admission.get("lock_blob")
    if not lock or not admission.get("dependency_provision"):
        return None
    if lock in cache:
        return cache[lock]
    final = cache_root / lock[:12]
    if (final / ".wteval-ready.json").is_file():
        cache[lock] = final
        return final
    staging = cache_root / f"{lock[:12]}.staging"
    shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(final, ignore_errors=True)
    staging.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(_archive(repo, entry["task"]["base_revision"]))) as handle:
        handle.extractall(staging, filter="data")
    proc = subprocess.run(["sandbox-exec", "-p", NO_NETWORK, "pnpm", "install", "--offline",
                           "--frozen-lockfile", "--ignore-scripts", "--store-dir", str(store_dir)],
                          cwd=staging, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(f"offline dependency install failed for lock {lock[:12]}: "
                           f"{(proc.stdout + proc.stderr)[-500:]}")
    moved = node_modules_dirs(staging)
    for relative in moved:
        (final / relative).parent.mkdir(parents=True, exist_ok=True)
        os.rename(staging / relative, final / relative)
    (final / ".wteval-ready.json").write_text(json.dumps({"lock_blob": lock, "node_modules": moved}) + "\n",
                                              encoding="utf-8")
    shutil.rmtree(staging, ignore_errors=True)
    cache[lock] = final
    return final


def provision(template: Path, workspace: Path) -> list[str]:
    ready = json.loads((template / ".wteval-ready.json").read_text(encoding="utf-8"))
    for relative in ready["node_modules"]:
        target = workspace / relative
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cp", "-c", "-R", str(template / relative), str(target)], check=True, capture_output=True)
    return ready["node_modules"]


def copy_scope(source: Path, destination: Path, scope: list[str]) -> dict[str, list[str]]:
    """Carry the agent's version of every declared scope path into the scoring workspace."""
    copied, removed = [], []
    for relative in scope:
        if any(ch in relative for ch in "*?["):
            continue
        src, dst = source / relative, destination / relative
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(relative)
        elif not src.exists() and dst.is_file():
            dst.unlink()
            removed.append(relative)
    return {"copied": copied, "removed": removed}


def _run_agent(workspace: Path, prompt: str, run_dir: Path, endpoint: str, model: str, timeout: int,
               seatbelt_path: Path) -> dict[str, Any]:
    prompt_path = run_dir / "prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    events_path = run_dir / ("agy-events.jsonl" if endpoint == "agy" else "codex-events.jsonl")
    message_path = run_dir / "last-message.txt"
    command = agent_command(endpoint, model, str(workspace), str(message_path), seatbelt_path, timeout)
    if command is None:
        return {
            "proc_timeout": False, "exit_code": None, "seconds": 0,
            "stderr": f"unsupported endpoint: {endpoint}", "response": "",
            "final_status": None, "usage_raw": {},
        }
    started = time.monotonic()
    try:
        with prompt_path.open("rb") as prompt_handle, events_path.open("wb") as events_handle:
            proc = subprocess.run(command, cwd=workspace, stdin=prompt_handle, env=agent_env(),
                                  stdout=events_handle, stderr=subprocess.PIPE, timeout=timeout)
        stderr = proc.stderr.decode("utf-8", "replace")[-4000:]
        response_text = ""
        final_status = None
        final_error = ""
        usage_dict = {}
        if endpoint == "agy" and events_path.is_file():
            try:
                for line in events_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                        if data.get("event") == "result":
                            res_obj = data.get("result", {})
                            final_status = res_obj.get("status")
                            final_error = str(res_obj.get("error") or "")
                            response_text = res_obj.get("response") or ""
                            usage_dict = res_obj.get("usage") or {}
                    except Exception:
                        continue
                message_path.write_text(response_text, encoding="utf-8")
            except Exception:
                pass
        return {
            "proc_timeout": False,
            "exit_code": proc.returncode,
            "seconds": round(time.monotonic() - started, 3),
            "stderr": stderr,
            "response": response_text,
            "final_status": final_status,
            "final_error": final_error,
            "usage_raw": usage_dict,
            "events_bytes": events_path.stat().st_size if events_path.is_file() else 0,
        }
    except subprocess.TimeoutExpired as error:
        return {
            "proc_timeout": True,
            "exit_code": None,
            "seconds": round(time.monotonic() - started, 3),
            "stderr": str(error),
            "response": "",
            "final_status": None,
            "final_error": "",
            "usage_raw": {},
            "events_bytes": events_path.stat().st_size if events_path.is_file() else 0,
        }


def agent_never_started(agent_notes: dict[str, Any]) -> bool:
    """An agent that exited on its own without emitting any event never ran the task."""
    return agent_notes.get("status") != "timeout" and agent_notes.get("events_bytes") == 0


def _trusted_check(workspace: Path, task_file: Path) -> dict[str, Any]:
    result = subprocess.run([str(WTCRAFT), "check", "--json", "--repo", str(workspace), str(workspace)],
                            capture_output=True, text=True)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = {"result": "unavailable", "stderr": result.stderr[-2000:], "ok": False}
    status = map_check_status(result.returncode, payload)
    return {"status": status, "exit_code": result.returncode, "payload": payload}


def _trusted_verify(workspace: Path, command: str, timeout: int) -> dict[str, Any]:
    started = time.monotonic()
    try:
        # The frozen command runs agent-edited code; it gets no network either.
        result = subprocess.run(["sandbox-exec", "-p", NO_NETWORK, "bash", "-lc", command], cwd=workspace,
                                capture_output=True, text=True, timeout=timeout)
        status, verify_timeout = map_verify_status(result.returncode, False)
        return {"status": status,
                "exit_code": result.returncode, "seconds": round(time.monotonic() - started, 3),
                "stdout": result.stdout[-4000:], "stderr": result.stderr[-4000:],
                "verify_timeout": verify_timeout}
    except subprocess.TimeoutExpired as error:
        status, verify_timeout = map_verify_status(None, True)
        return {"status": status, "exit_code": None,
                "seconds": round(time.monotonic() - started, 3), "stderr": str(error),
                "verify_timeout": verify_timeout}


def _diff_files(workspace: Path, base: str) -> list[str]:
    committed = subprocess.check_output(
        ["git", "-C", str(workspace), "diff", "--name-only", f"{base}...HEAD"], text=True
    ).splitlines()
    output = subprocess.check_output(["git", "-C", str(workspace), "status", "--porcelain", "-z"])
    files = list(committed)
    for item in output.decode().split("\0"):
        if not item:
            continue
        candidate = item[3:] if len(item) >= 4 else item
        if candidate not in files:
            files.append(candidate)
    return sorted(files)


def execute_one(entry: dict[str, Any], repo: Path, out: Path, endpoint: str, model: str, timeout: int,
                settings: dict[str, Any]) -> dict[str, Any]:
    run_id = entry["run_id"]
    run_dir = out / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    archive = _archive(repo, entry["task"]["base_revision"])
    template = dependency_template(repo, entry, settings["dependency_cache"], settings["store_dir"],
                                   settings["templates"])
    with tempfile.TemporaryDirectory(prefix=f"wteval-{run_id}-") as root:
        agent_workspace = Path(root) / "agent"
        base_synthetic = _init_snapshot(archive, entry, agent_workspace)
        if template is not None:
            provision(template, agent_workspace)
        target = _target(entry)

        if entry["arm"] == "contract":
            task_file = _contract(base_synthetic, entry, target, agent_workspace)
            contract_hash_initial = hashlib.sha256(task_file.read_bytes()).hexdigest()
        else:
            task_file = None
            contract_hash_initial = None

        prompt = _prompt(entry, entry["arm"] == "contract", target)
        seatbelt_path = settings["seatbelt_path"]
        seatbelt_profile = None
        if endpoint == "agy":
            denied = conversation_paths(settings["agy_data_dir"])
            profile_text = run_profile(seatbelt_path.read_text(encoding="utf-8"), denied,
                                       listing_denied=[Path(root)])
            seatbelt_path = run_dir / "seatbelt.sb"
            seatbelt_path.write_text(profile_text, encoding="utf-8")
            seatbelt_profile = {"path": seatbelt_path.name, "n_conversation_denials": len(denied),
                                "run_root_listing_denied": str(Path(root).resolve()),
                                "sha256": hashlib.sha256(profile_text.encode("utf-8")).hexdigest()}
        agent_run = _run_agent(agent_workspace, prompt, run_dir, endpoint, model, timeout, seatbelt_path)

        task_md = agent_workspace / ".worktree-task.md"
        if task_md.is_file():
            contract_hash_observed = hashlib.sha256(task_md.read_bytes()).hexdigest()
        else:
            contract_hash_observed = None

        contract_tampered = detect_contract_tamper(
            contract_hash_initial, contract_hash_observed, entry["arm"]
        )

        task_file = _contract(base_synthetic, entry, target, agent_workspace)
        check = _trusted_check(agent_workspace, task_file)

        # Scoring workspace: trusted tests and boundaries, plus the agent's version
        # of the declared scope only.
        scoring_workspace = Path(root) / "scoring"
        _init_snapshot(archive, entry, scoring_workspace)
        if template is not None:
            provision(template, scoring_workspace)
        scope = (entry.get("context") or {}).get("scope") or [target]
        scope_copy = copy_scope(agent_workspace, scoring_workspace, scope)
        _contract(_git(scoring_workspace, "rev-parse", "HEAD"), entry, target, scoring_workspace)
        verify = _trusted_verify(scoring_workspace, entry["task"]["verification_command"], timeout)

        files = _diff_files(agent_workspace, base_synthetic)

        # Save agent.diff
        subprocess.run(["git", "-C", str(agent_workspace), "add", "-N", "."], check=False)
        agent_diff = subprocess.check_output(
            ["git", "-C", str(agent_workspace), "diff", base_synthetic], text=True
        )
        (run_dir / "agent.diff").write_text(agent_diff, encoding="utf-8")

        agent_status, failure_reason = classify_agent_status(
            proc_timeout=agent_run["proc_timeout"],
            stderr=agent_run["stderr"],
            exit_code=agent_run["exit_code"],
            final_status=agent_run["final_status"],
            final_error=agent_run.get("final_error") or "",
            response=agent_run["response"],
            n_changed_files=len(files),
        )

        events_path = run_dir / ("agy-events.jsonl" if endpoint == "agy" else "codex-events.jsonl")
        events_text = events_path.read_text(encoding="utf-8") if events_path.is_file() else ""
        outside_attempts, outside_succeeded = check_outside_access(events_text, agent_workspace,
                                                                   settings["extra_keywords"],
                                                                   settings["agy_data_dir"])

        usage_raw = agent_run.get("usage_raw") or {}
        input_tokens = usage_raw.get("input_tokens") or 0
        output_tokens = usage_raw.get("output_tokens") or 0
        thinking_tokens = usage_raw.get("thinking_tokens") or 0
        cache_read_tokens = usage_raw.get("cache_read_tokens") or 0
        if endpoint == "agy" and (input_tokens or output_tokens):
            reported_tokens = input_tokens + output_tokens
            usage = {
                "source": "agy",
                "source_confidence": "reported",
                "reported_tokens": reported_tokens,
            }
        else:
            usage = {"source": "unavailable", "source_confidence": "unavailable"}

        notes_dict = {
            "agent": {
                "status": agent_status,
                "exit_code": agent_run["exit_code"],
                "seconds": agent_run["seconds"],
                "stderr": agent_run["stderr"],
                "events_bytes": agent_run.get("events_bytes"),
            },
            "check": check,
            "verify": verify,
            "changed_files": files,
            "seatbelt_profile": seatbelt_profile,
            "base_synthetic": base_synthetic,
            "scoring_workspace": str(scoring_workspace),
            "scope_copy": scope_copy,
            "dependency_template": template.name if template is not None else None,
            "contract_hash_initial": contract_hash_initial,
            "contract_hash_observed": contract_hash_observed,
            "contract_tampered": contract_tampered,
            "repair_rounds_observed": False,
            "outside_access_attempts": outside_attempts,
            "outside_access_succeeded": outside_succeeded,
            "n_outside_access_attempts": len(outside_attempts),
            "n_outside_access_succeeded": len(outside_succeeded),
            "usage_details": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "thinking_tokens": thinking_tokens,
                "cache_read_tokens": cache_read_tokens,
                "total_tokens": usage_raw.get("total_tokens"),
                "tokens_definition": "reported_tokens = input_tokens + output_tokens",
            },
        }
        if failure_reason:
            notes_dict["failure_reason"] = failure_reason
        if verify.get("verify_timeout"):
            notes_dict["verify_timeout"] = True

        record = {
            "schema_version": 1,
            "run_id": run_id,
            "task_id": entry["task_id"],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "arm": entry["arm"],
            "repetition": entry["repetition"],
            "agent": entry["agent"],
            "task": entry["task"],
            "result": {
                "check": check["status"],
                "verify": verify["status"],
                "repair_rounds": 0,
                "replan": False,
                "agent_status": agent_status,
            },
            "usage": usage,
            "notes": json.dumps(notes_dict, sort_keys=True),
        }
    (run_dir / "record.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def resume_version_error(recorded: str | None, current: str | None, allow: bool) -> str | None:
    """Two agent CLI versions are two configurations; a resume must not mix them silently."""
    if allow or not recorded or not current or recorded == current:
        return None
    return (f"agent CLI version changed since the manifest: {recorded} -> {current}. "
            "Runs from two versions are not one configuration. Start a new output directory, "
            "install the recorded version, or pass --allow-agent-version-change to record the mix.")


def _load_schedule(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    schedule = payload["schedule"]
    if not schedule:
        raise ValueError("schedule is empty")
    agents = {(e["agent"]["endpoint"], e["agent"]["model"], e["agent"]["config_version"]) for e in schedule}
    if len(agents) != 1:
        raise ValueError("pilot requires exactly one fixed agent configuration")
    return schedule


def _validate_fixed_agent(schedule: list[dict[str, Any]], model: str) -> None:
    agents = {(e["agent"]["endpoint"], e["agent"]["model"], e["agent"]["config_version"]) for e in schedule}
    endpoint, scheduled_model, _ = next(iter(agents))
    if endpoint not in ("codex", "claude", "agy"):
        raise ValueError("bounded pilot supports codex, claude, or agy endpoints")
    if scheduled_model != model:
        raise ValueError(f"schedule model {scheduled_model!r} differs from --model {model!r}")


def _shuffle(schedule: list[dict[str, Any]], seed: int) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in schedule:
        grouped.setdefault(entry["task_id"], []).append(entry)
    rng = random.Random(seed)
    pairs = list(grouped.values())
    rng.shuffle(pairs)
    result = []
    for pair in pairs:
        rng.shuffle(pair)
        result.extend(pair)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="target repository or offline mirror to archive tasks from")
    parser.add_argument("--schedule", required=True)
    parser.add_argument("--out", required=True, help="private pilot output directory")
    parser.add_argument("--model", default="gpt-5.5")
    parser.add_argument("--seed", type=int, default=20260912)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--execute", action="store_true", help="invoke agent; default only writes manifest")
    parser.add_argument("--resume", action="store_true", help="resume execution from existing manifest and skip already completed runs")
    parser.add_argument("--resume-reason", default=None, help="recorded in the resume manifest; required with --resume")
    parser.add_argument("--allow-agent-version-change", action="store_true",
                        help="resume even though the agent CLI version differs from the manifest")
    parser.add_argument("--seatbelt-profile", default=str(DEFAULT_SEATBELT_PATH),
                        help="base Seatbelt profile wrapped around the agent process")
    parser.add_argument("--agy-data-dir", default=str(DEFAULT_AGY_DATA_DIR),
                        help="agy data directory whose existing conversations each run's profile denies")
    parser.add_argument("--dependency-cache", default=None,
                        help="per-lockfile node_modules cache; default <out>/dependency-cache")
    parser.add_argument("--store-dir", default="~/Library/pnpm/store/v3")
    parser.add_argument("--forbidden-keyword", action="append", default=[],
                        help="extra string that marks an outside-access attempt (repeatable)")
    args = parser.parse_args()
    if args.resume and not args.resume_reason:
        parser.error("--resume requires --resume-reason")

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    repo = Path(args.repo).resolve()
    seatbelt_path = Path(args.seatbelt_profile).resolve()
    settings = {
        "seatbelt_path": seatbelt_path,
        "dependency_cache": Path(args.dependency_cache).resolve() if args.dependency_cache else (out / "dependency-cache").resolve(),
        "store_dir": Path(args.store_dir).expanduser(),
        "templates": {},
        "extra_keywords": tuple(args.forbidden_keyword),
        "agy_data_dir": Path(args.agy_data_dir).expanduser().resolve(),
    }

    if args.resume:
        manifest_path = out / "pilot-manifest.json"
        if not manifest_path.is_file():
            print(f"Error: manifest {manifest_path} does not exist for resume", file=sys.stderr)
            return 1
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        schedule = manifest_data.get("schedule", [])
    else:
        schedule = _shuffle(_load_schedule(Path(args.schedule)), args.seed)

    _validate_fixed_agent(schedule, args.model)
    if args.limit:
        schedule = schedule[:args.limit]

    try:
        agy_version = subprocess.check_output(["agy", "--version"], text=True).strip()
    except Exception:
        agy_version = None
    script_bytes = Path(__file__).resolve().read_bytes()
    script_sha256 = hashlib.sha256(script_bytes).hexdigest()
    script_copy = out / f"run_pilot.{script_sha256[:8]}.py"
    if not script_copy.exists():
        script_copy.write_bytes(script_bytes)
    try:
        wtcraft_cap = json.loads(subprocess.check_output([str(WTCRAFT), "capabilities", "--json"], text=True))
        wtcraft_version = wtcraft_cap.get("cli_version")
    except Exception:
        wtcraft_version = None
    try:
        repo_head = _git(repo, "rev-parse", "HEAD")
    except Exception:
        repo_head = None
    schedule_sha256 = hashlib.sha256(Path(args.schedule).read_bytes()).hexdigest()
    repetitions = max((e.get("repetition", 1) for e in schedule), default=1)
    prompt_templates = {
        "mutation_base": MUTATION_BASE,
        "history_base": HISTORY_BASE,
        "contract_suffix": CONTRACT_SUFFIX,
        "no_contract": "{base}\n",
        "contract": "{base}\n{contract_suffix}\n",
    }
    provenance = {
        "agy_version": agy_version,
        "script_sha256": script_sha256,
        "script_copy": script_copy.name,
        "wtcraft_version": wtcraft_version,
        "repo": str(repo),
        "repo_head": repo_head,
        "python_version": sys.version,
        "seatbelt_rule_path": str(seatbelt_path),
        "seatbelt_rule_content": seatbelt_path.read_text(encoding="utf-8") if seatbelt_path.is_file() else "",
        "seatbelt_rule_sha256": hashlib.sha256(seatbelt_path.read_bytes()).hexdigest() if seatbelt_path.is_file() else "",
        "seatbelt_per_run": ("agy runs use runs/<run_id>/seatbelt.sb: the base profile plus denial of "
                             "every conversation artifact under agy_data_dir that exists at launch"),
        "agy_data_dir": str(settings["agy_data_dir"]),
        "agy_conversation_dirs": list(AGY_CONVERSATION_DIRS),
        "agy_shared_history": list(AGY_SHARED_HISTORY),
        "agy_sibling_stores": list(AGY_SIBLING_STORES),
        "agent_argv": agent_command(schedule[0]["agent"]["endpoint"], args.model, "<workspace>",
                                    "<run_dir>/last-message.txt", seatbelt_path, args.timeout),
        "agent_env_overrides": AGENT_ENV_OVERRIDES,
        "agent_env_removed": list(AGENT_ENV_REMOVED),
        "verify_sandbox_profile": NO_NETWORK,
        "snapshot_excludes": list(SNAPSHOT_EXCLUDES),
        "dependency_cache": str(settings["dependency_cache"]),
        "forbidden_keywords_extra": list(settings["extra_keywords"]),
        "prompt_templates": prompt_templates,
        "schedule_sha256": schedule_sha256,
    }
    if args.resume:
        version_error = resume_version_error(manifest_data.get("agy_version"), agy_version,
                                             args.allow_agent_version_change)
        if version_error:
            print(f"Error: {version_error}", file=sys.stderr)
            return 1
        runs_to_execute = [
            entry["run_id"] for entry in schedule
            if not (out / "runs" / entry["run_id"] / "record.json").is_file()
        ]
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        resume_manifest = {
            "schema_version": 1,
            "tool": "run_pilot",
            **provenance,
            "execute": args.execute,
            "model": args.model,
            "timeout": args.timeout,
            "started_at": started_at,
            "resume_reason": args.resume_reason,
            "runs_to_execute": runs_to_execute,
        }
        resume_path = out / f"pilot-manifest-resume-{started_at.replace(':', '')}.json"
        resume_path.write_text(json.dumps(resume_manifest, indent=2) + "\n", encoding="utf-8")
        print(f"resuming: {len(runs_to_execute)} runs to execute -> {resume_path}")
    else:
        manifest = {
            "schema_version": 1,
            "tool": "run_pilot",
            "seed": args.seed,
            "repetitions": repetitions,
            "execute": args.execute,
            "model": args.model,
            "timeout": args.timeout,
            "n_runs": len(schedule),
            **provenance,
            "schedule": schedule,
        }
        (out / "pilot-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"prepared {len(schedule)} runs -> {out / 'pilot-manifest.json'}")
    if not args.execute:
        print("dry-run: no agent was invoked")
        return 0

    records = []
    consecutive_unavailable = 0
    for index, entry in enumerate(schedule, start=1):
        run_record_file = out / "runs" / entry["run_id"] / "record.json"
        if args.resume and run_record_file.is_file():
            print(f"[{index}/{len(schedule)}] {entry['run_id']} {entry['arm']} (already completed, skipping)", flush=True)
            rec = json.loads(run_record_file.read_text(encoding="utf-8"))
            records.append(rec)
            continue

        print(f"[{index}/{len(schedule)}] {entry['run_id']} {entry['arm']}", flush=True)
        rec = execute_one(entry, repo, out, entry["agent"]["endpoint"], args.model, args.timeout, settings)
        records.append(rec)

        # Stop condition: validate_capability_run failed
        val_errors = validate_capability_run(rec)
        if val_errors:
            print(f"STOP CONDITION: validation failed for {entry['run_id']}: {val_errors}", file=sys.stderr)
            (out / "records.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
            return 1

        rec_notes = json.loads(rec.get("notes") or "{}")
        # Stop condition: the agent process exited without emitting a single event
        if agent_never_started(rec_notes.get("agent", {})):
            print(f"STOP CONDITION: agent emitted no events in {entry['run_id']}: "
                  f"{rec_notes.get('agent', {}).get('stderr', '')[-500:]}", file=sys.stderr)
            (out / "records.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
            return 1

        # Stop condition: outside_access_succeeded > 0
        if rec_notes.get("n_outside_access_succeeded", 0) > 0:
            print(f"STOP CONDITION: outside_access_succeeded > 0 in {entry['run_id']}", file=sys.stderr)
            (out / "records.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
            return 1

        # Stop condition: 3 consecutive unavailable
        if rec["result"].get("agent_status") == "unavailable":
            consecutive_unavailable += 1
            if consecutive_unavailable >= 3:
                print(f"STOP CONDITION: 3 consecutive unavailable runs", file=sys.stderr)
                (out / "records.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
                return 1
        else:
            consecutive_unavailable = 0

    (out / "records.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    print(f"completed {len(records)} runs -> {out / 'records.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
