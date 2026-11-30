#!/usr/bin/env python3
"""Render the base Seatbelt profile for the machine it runs on.

Seatbelt matches real paths and silently ignores a rule that matches nothing, so
a profile carried between machines can look right and deny nothing. Generate it
here instead: every path is expanded against this machine's home directory and
resolved through symlinks, and paths that do not exist are reported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

# Reference solutions, target checkouts, other agents' stores, and credentials.
DEFAULT_DENY_DIRS = ("~/Documents", "~/Desktop", "~/.claude", "~/.codex", "~/.ssh", "~/.config/gh",
                     "~/Library/Keychains", "/usr/local/share/gcm-core")
DEFAULT_DENY_FILES = ("~/.gitconfig", "~/.git-credentials")
# The keychain CLI, and the services that reach the keychain without it.
DENY_EXEC = ("/usr/bin/security",)
DENY_MACH = ("com.apple.SecurityServer", "com.apple.securityd.xpc", "com.apple.securityd", "com.apple.secd")


def resolve(path: str, home: Path) -> Path:
    expanded = Path(path.replace("~", str(home), 1)) if path.startswith("~") else Path(path)
    return Path(os.path.realpath(expanded))


def base_profile(deny_dirs: list[Path], deny_files: list[Path]) -> str:
    lines = ["(version 1)", "(allow default)", "(deny file-read* file-write*"]
    lines += [f"  (subpath {json.dumps(str(path))})" for path in deny_dirs]
    lines += [f"  (literal {json.dumps(str(path))})" for path in deny_files]
    lines[-1] += ")"
    lines += [f"(deny process-exec (literal {json.dumps(path)}))" for path in DENY_EXEC]
    lines.append("(deny mach-lookup " + " ".join(f"(global-name {json.dumps(name)})" for name in DENY_MACH) + ")")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--deny-dir", action="append", default=[], help="extra directory to deny (repeatable)")
    parser.add_argument("--deny-file", action="append", default=[], help="extra file to deny (repeatable)")
    args = parser.parse_args()

    home = Path(args.home).expanduser()
    dirs = [resolve(p, home) for p in (*DEFAULT_DENY_DIRS, *args.deny_dir)]
    files = [resolve(p, home) for p in (*DEFAULT_DENY_FILES, *args.deny_file)]
    text = base_profile(dirs, files)
    Path(args.out).write_text(text, encoding="utf-8")
    missing = [str(p) for p in (*dirs, *files) if not p.exists()]
    print(f"wrote {args.out}  sha256 {hashlib.sha256(text.encode()).hexdigest()}")
    print(f"denied: {len(dirs)} directories, {len(files)} files")
    if missing:
        print("absent on this machine (kept in the profile, but they deny nothing here):")
        for path in missing:
            print(f"  {path}")
    print("Probe the profile with the real runner before any model run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
