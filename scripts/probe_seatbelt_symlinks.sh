#!/bin/bash
# Probe how macOS Seatbelt matches deny rules against symlinks, firmlinks,
# Python file/stat operations, and (debug deny) unified logging.
#
# Profiles mirror the shape Bazel's darwin-sandbox renders:
#   (allow default) + (deny <op> (subpath|literal ...))
# Each probe accesses a target under a one-rule profile and reports whether the
# rule applied. See docs/seatbelt-symlink-probe.md for recorded results.
#
# Usage: scripts/probe_seatbelt_symlinks.sh      (macOS only, no sudo, ~3s)
# Writes only to fresh mktemp directories under /tmp and /var/tmp, removed on exit.
set -u

[ "$(uname -s)" = Darwin ] || { echo "macOS only"; exit 1; }
SBX=/usr/bin/sandbox-exec
"$SBX" -p '(version 1)(allow default)' /usr/bin/true 2>/dev/null \
  || { echo "sandbox-exec unusable here (already inside a sandbox?)"; exit 1; }
PY="$(command -v python3 || true)"

UNRES_TMP="$(mktemp -d /tmp/seatbelt-probe.XXXXXX)"        # spelled /tmp/...
RES_TMP="$(cd "$UNRES_TMP" && pwd -P)"                     # resolves to /private/tmp/...
UNRES_VARTMP="$(mktemp -d /var/tmp/seatbelt-probe.XXXXXX)" # spelled /var/tmp/...
RES_VARTMP="$(cd "$UNRES_VARTMP" && pwd -P)"               # resolves to /private/var/tmp/...
trap 'rm -rf "$RES_TMP" "$RES_VARTMP"' EXIT
SB="$RES_TMP/p.sb"

write_profile() {  # $1=op, $2=kind(subpath|literal), $3=path, $4=optional "(debug deny)"
  {
    echo "(version 1)"
    [ -n "${4:-}" ] && echo "$4"
    echo "(allow default)"
    printf '(deny %s (%s "%s"))\n' "$1" "$2" "$3"
  } > "$SB"
}

cat_result() {
  if "$SBX" -f "$SB" /bin/cat "$1" >/dev/null 2>&1; then
    echo "READ OK  <- rule did not apply"
  else
    echo "DENIED"
  fi
}

cat_short() {
  if "$SBX" -f "$SB" /bin/cat "$1" >/dev/null 2>&1; then echo "ALLOWED"; else echo "DENIED"; fi
}

probe_cat() {  # $1=label, $2=deny-path, $3=kind, $4=read-path
  write_profile "file-read*" "$3" "$2"
  printf '%-52s %s\n' "$1" "$(cat_result "$4")"
}

py_check() {  # $1=mode(open|stat|lstat|listdir), $2=path
  local code
  case "$1" in
    open)    code='import sys; open(sys.argv[1]).read()' ;;
    stat)    code='import os, sys; os.stat(sys.argv[1])' ;;
    lstat)   code='import os, sys; os.lstat(sys.argv[1])' ;;
    listdir) code='import os, sys; os.listdir(sys.argv[1])' ;;
  esac
  if "$SBX" -f "$SB" "$PY" -c "$code" "$2" >/dev/null 2>&1; then
    echo "ALLOWED"
  else
    echo "DENIED"
  fi
}

B_UNRES="$UNRES_TMP/blocked"
B_RES="$RES_TMP/blocked"

echo "== 1. /tmp -> /private/tmp =="
# Fallback case: profile rendered while the blocked directory does not exist yet.
write_profile "file-read*" subpath "$B_UNRES"
mkdir -p "$B_RES" && echo secret > "$B_RES/secret.txt"
printf '%-52s %s\n' "raw /tmp rule, dir created after rendering" "$(cat_result "$B_UNRES/secret.txt")"

probe_cat "deny /tmp/...              read /tmp/..."         "$B_UNRES" subpath "$B_UNRES/secret.txt"
probe_cat "deny /tmp/...              read /private/tmp/..." "$B_UNRES" subpath "$B_RES/secret.txt"
probe_cat "deny /private/tmp/...      read /tmp/..."         "$B_RES"   subpath "$B_UNRES/secret.txt"
probe_cat "deny /private/tmp/...      read /private/tmp/..." "$B_RES"   subpath "$B_RES/secret.txt"

echo "== 2. /var/tmp -> /private/var/tmp =="
V_UNRES="$UNRES_VARTMP/blocked"
V_RES="$RES_VARTMP/blocked"
mkdir -p "$V_RES" && echo secret > "$V_RES/secret.txt"
probe_cat "deny /var/tmp/...          read /var/tmp/..."         "$V_UNRES" subpath "$V_UNRES/secret.txt"
probe_cat "deny /var/tmp/...          read /private/var/tmp/..." "$V_UNRES" subpath "$V_RES/secret.txt"
probe_cat "deny /private/var/tmp/...  read /var/tmp/..."         "$V_RES"   subpath "$V_UNRES/secret.txt"
probe_cat "deny /private/var/tmp/...  read /private/var/tmp/..." "$V_RES"   subpath "$V_RES/secret.txt"

echo "== 3. /etc -> /private/etc =="
probe_cat "deny /etc/hosts            read /etc/hosts"     /etc/hosts         literal /etc/hosts
probe_cat "deny /private/etc/hosts    read /etc/hosts"     /private/etc/hosts literal /etc/hosts

echo "== 4. Intermediate user-created symlink =="
mkdir -p "$RES_TMP/real_dir/sub"
echo secret > "$RES_TMP/real_dir/sub/secret.txt"
ln -s "$RES_TMP/real_dir" "$RES_TMP/mid_link"
ln -s "real_dir" "$RES_TMP/rel_link"

write_profile "file-read*" subpath "$RES_TMP/mid_link/sub"
printf '%-52s via-link=%-7s via-real=%-7s\n' \
  "deny .../mid_link/sub (abs intermediate symlink)" \
  "$(cat_short "$RES_TMP/mid_link/sub/secret.txt")" \
  "$(cat_short "$RES_TMP/real_dir/sub/secret.txt")"

write_profile "file-read*" subpath "$RES_TMP/rel_link/sub"
printf '%-52s via-link=%-7s via-real=%-7s\n' \
  "deny .../rel_link/sub (rel intermediate symlink)" \
  "$(cat_short "$RES_TMP/rel_link/sub/secret.txt")" \
  "$(cat_short "$RES_TMP/real_dir/sub/secret.txt")"

write_profile "file-read*" subpath "$RES_TMP/mid_link"
printf '%-52s via-link=%-7s via-real=%-7s\n' \
  "deny .../mid_link (symlink node itself)" \
  "$(cat_short "$RES_TMP/mid_link/sub/secret.txt")" \
  "$(cat_short "$RES_TMP/real_dir/sub/secret.txt")"

write_profile "file-read*" subpath "$RES_TMP/real_dir/sub"
printf '%-52s via-link=%-7s via-real=%-7s\n' \
  "deny .../real_dir/sub (resolved target)" \
  "$(cat_short "$RES_TMP/mid_link/sub/secret.txt")" \
  "$(cat_short "$RES_TMP/real_dir/sub/secret.txt")"

echo "== 5. Firmlink (/System/Volumes/Data) =="
DATA_BLOCKED="/System/Volumes/Data${B_RES}"
if [ -f "$DATA_BLOCKED/secret.txt" ]; then
  probe_cat "deny /private/tmp/...      read /System/Volumes/Data/..." "$B_RES"       subpath "$DATA_BLOCKED/secret.txt"
  probe_cat "deny /System/Volumes/Data/ read /private/tmp/..."         "$DATA_BLOCKED" subpath "$B_RES/secret.txt"
  probe_cat "deny /System/Volumes/Data/ read /System/Volumes/Data/..." "$DATA_BLOCKED" subpath "$DATA_BLOCKED/secret.txt"
else
  echo "(skipped: /System/Volumes/Data firmlink path not present on this OS)"
fi

echo "== 6. Python open(), stat(), listdir() & file-read-metadata =="
if [ -n "$PY" ]; then
  for spec in "unres:/tmp:$B_UNRES" "res:/private/tmp:$B_RES"; do
    lbl="${spec%%:*}"
    rpath="${spec#*:*:}"
    for op in "file-read*" "file-read-metadata" "file-read-data"; do
      write_profile "$op" subpath "$rpath"
      printf '%-42s open=%-7s stat=%-7s listdir=%-7s\n' \
        "$op ($lbl)" \
        "$(py_check open "$B_UNRES/secret.txt")" \
        "$(py_check stat "$B_UNRES/secret.txt")" \
        "$(py_check listdir "$B_UNRES")"
    done
  done
  for op in "file-read-data" "file-read-metadata" "file-read*"; do
    write_profile "$op" literal "$B_RES"
    printf '%-42s stat(dir)=%-7s listdir(dir)=%-7s open(child)=%-7s\n' \
      "parent literal $op" \
      "$(py_check stat "$B_RES")" \
      "$(py_check listdir "$B_RES")" \
      "$(py_check open "$B_RES/secret.txt")"
  done
else
  echo "(skipped: python3 not found)"
fi

echo "== 7. (debug deny) + unified log (sender==Sandbox) =="
TOK_IGN="sbxprobe-ign-$$"
TOK_DEN="sbxprobe-den-$$"
mkdir -p "$RES_TMP/$TOK_IGN" "$RES_TMP/$TOK_DEN"
echo secret > "$RES_TMP/$TOK_IGN/f.txt"
echo secret > "$RES_TMP/$TOK_DEN/f.txt"

write_profile "file-read*" subpath "$UNRES_TMP/$TOK_IGN" "(debug deny)"
if IGN_ERR="$("$SBX" -f "$SB" /bin/cat "$UNRES_TMP/$TOK_IGN/f.txt" 2>&1 >/dev/null)"; then
  IGN_RES="ALLOWED"
else
  IGN_RES="DENIED"
fi

write_profile "file-read*" subpath "$RES_TMP/$TOK_DEN" "(debug deny)"
if DEN_ERR="$("$SBX" -f "$SB" /bin/cat "$RES_TMP/$TOK_DEN/f.txt" 2>&1 >/dev/null)"; then
  DEN_RES="ALLOWED"
else
  DEN_RES="DENIED"
fi

if [ -x /usr/bin/log ]; then
  LOG_OUT="$(/usr/bin/log show --last 2m --predicate 'sender=="Sandbox"' 2>/dev/null || true)"
  IGN_HITS="$(printf '%s\n' "$LOG_OUT" | grep -cF "$TOK_IGN" || true)"
  DEN_HITS="$(printf '%s\n' "$LOG_OUT" | grep -cF "$TOK_DEN" || true)"
  printf '%-52s result=%-7s stderr=%-5s log_hits=%s\n' \
    "ignored /tmp rule with (debug deny)" "$IGN_RES" "$([ -n "$IGN_ERR" ] && echo yes || echo none)" "$IGN_HITS"
  printf '%-52s result=%-7s stderr=%-5s log_hits=%s\n' \
    "matched /private/tmp rule with (debug deny)" "$DEN_RES" "$([ -n "$DEN_ERR" ] && echo yes || echo none)" "$DEN_HITS"
else
  echo "(skipped: /usr/bin/log not available)"
fi

echo "== 8. Control: rule matches nothing =="
probe_cat "deny /nonexistent          read /etc/hosts"     /nonexistent       literal /etc/hosts

echo "macOS $(sw_vers -productVersion) ($(sw_vers -buildVersion))"
