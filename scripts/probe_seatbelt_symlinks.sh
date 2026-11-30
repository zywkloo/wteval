#!/bin/bash
# Does a Seatbelt deny rule written through a symlinked path (/tmp, /etc) match?
#
# Profiles mirror the shape Bazel's darwin-sandbox renders:
#   (allow default) + (deny file-read* (subpath|literal ...))
# Each probe reads a file under a one-rule profile and reports whether the rule
# applied. See docs/seatbelt-symlink-probe.md for the recorded results.
#
# Usage: scripts/probe_seatbelt_symlinks.sh      (macOS only, no sudo, ~1s)
# Writes only to a fresh mktemp directory under /tmp, removed on exit.
set -u

[ "$(uname -s)" = Darwin ] || { echo "macOS only"; exit 1; }
SBX=/usr/bin/sandbox-exec
"$SBX" -p '(version 1)(allow default)' /usr/bin/true 2>/dev/null \
  || { echo "sandbox-exec unusable here (already inside a sandbox?)"; exit 1; }

UNRES_ROOT="$(mktemp -d /tmp/seatbelt-probe.XXXXXX)"   # spelled /tmp/...
RES_ROOT="$(cd "$UNRES_ROOT" && pwd -P)"               # resolves to /private/tmp/...
trap 'rm -rf "$RES_ROOT"' EXIT
SB="$RES_ROOT/p.sb"

profile() {  # $1 = path to deny, $2 = rule kind (subpath|literal)
  printf '(version 1)\n(allow default)\n(deny file-read* (%s "%s"))\n' "$2" "$1"
}

result() {  # run cat under $SB; $1 = path to read
  if "$SBX" -f "$SB" /bin/cat "$1" >/dev/null 2>&1; then
    echo "READ OK  <- rule did not apply"
  else
    echo "DENIED"
  fi
}

probe() {  # $1 label, $2 deny-path, $3 kind, $4 read-path
  profile "$2" "$3" > "$SB"
  printf '%-46s %s\n' "$1" "$(result "$4")"
}

B_UNRES="$UNRES_ROOT/blocked"
B_RES="$RES_ROOT/blocked"

echo "== /tmp -> /private/tmp =="
# Fallback case: the profile is rendered while the blocked directory does not
# exist yet, so a renderer that cannot resolve it writes the raw /tmp spelling.
profile "$B_UNRES" subpath > "$SB"
mkdir -p "$B_RES" && echo secret > "$B_RES/secret.txt"
printf '%-46s %s\n' "raw /tmp rule, dir created after rendering" "$(result "$B_UNRES/secret.txt")"

probe "deny /tmp/...          read /tmp/..."         "$B_UNRES" subpath "$B_UNRES/secret.txt"
probe "deny /tmp/...          read /private/tmp/..." "$B_UNRES" subpath "$B_RES/secret.txt"
probe "deny /private/tmp/...  read /tmp/..."         "$B_RES"   subpath "$B_UNRES/secret.txt"
probe "deny /private/tmp/...  read /private/tmp/..." "$B_RES"   subpath "$B_RES/secret.txt"

echo "== /etc -> /private/etc =="
probe "deny /etc/hosts          read /etc/hosts"     /etc/hosts         literal /etc/hosts
probe "deny /private/etc/hosts  read /etc/hosts"     /private/etc/hosts literal /etc/hosts

echo "== control: rule matches nothing =="
probe "deny /nonexistent        read /etc/hosts"     /nonexistent       literal /etc/hosts

echo "macOS $(sw_vers -productVersion) ($(sw_vers -buildVersion))"
