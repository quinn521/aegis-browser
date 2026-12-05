#!/usr/bin/env bash
# 给现有 checkout 打开 Android 依赖。只应在 Linux 上跑，避免撑爆这台 Mac 的磁盘。
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

enable_android_gclient() (
  if [[ "$(uname -s)" != "Linux" ]]; then
    echo "不要在 macOS 上给这份 checkout 加 target_os=android。"
    echo "会再拉数十 GB 依赖，且仍然编不出 APK。见 apps/browser/docs/android.md"
    return 2
  fi

  case "$#:${1:-}" in
    0:|1:--verified-sync) ;;
    *) echo "Usage: enable-android-gclient.sh [--verified-sync]" >&2; return 2 ;;
  esac
  if [[ "${GCLIENT_FILE-.gclient}" != .gclient ]]; then
    echo "Android setup requires GCLIENT_FILE=.gclient." >&2
    return 1
  fi
  local verified_site_state=""
  if [[ "${1:-}" == --verified-sync ]]; then
    verified_site_state="$(python3 -ISB -c 'import json
from runpy import run_path
import sys
print(json.dumps(run_path(sys.argv[1])["verified_sync_site"](sys.argv[2])))' \
        "$ROOT_DIR/scripts/ci/android_cipd.py" "$CHROMIUM_ROOT")" || return 1
    CHROMIUM_ROOT="$(python3 -ISB -c 'import json, sys
print(json.loads(sys.argv[1])["path"])' "$verified_site_state")" || return 1
  fi
  cd -P -- "$CHROMIUM_ROOT" || return 1
  if [[ "${1:-}" == --verified-sync && "$CHROMIUM_ROOT" != "$PWD" ]]; then
    echo "Verified Chromium site path changed during migration" >&2
    return 1
  fi
  CHROMIUM_ROOT="$PWD"
  CHROMIUM_ROOT=. lock_chromium_checkout_for_change || return 1
  if [[ ! -f .gclient || -L .gclient ]]; then
    echo "没有 $CHROMIUM_ROOT/.gclient — 先 fetch。"
    return 1
  fi

# Configure the src solution without evaluating Python from a runner checkout.
  python3 -ISB - "$CHROMIUM_ROOT" "${1:-}" "$ROOT_DIR/scripts/ci/android_cipd.py" "$verified_site_state" <<'PY' || return 1
import ast
import errno
import io
import json
import os
from runpy import run_path
import secrets
import stat
from pathlib import Path
import sys
import tokenize

site = Path(sys.argv[1])
config = Path(".gclient")
verified = sys.argv[2] == "--verified-sync"
guards = run_path(sys.argv[3]) if verified else None
expected_site = json.loads(sys.argv[4]) if verified else None
acl_name = "system.posix_acl_access"

def require_current_site():
    if verified:
        if guards["verified_sync_site"](site) != expected_site:
            sys.exit("Chromium site registration changed during migration")
        guards["check_site_lock"](site, 8)

def read_access_acl(fd):
    try:
        return os.getxattr(fd, acl_name)
    except OSError as error:
        if error.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
        return None

require_current_site()
with os.fdopen(os.open(config, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
    initial = os.fstat(stream.fileno())
    if not stat.S_ISREG(initial.st_mode):
        sys.exit("Expected a regular .gclient configuration")
    if verified:
        if initial.st_nlink != 1:
            sys.exit("Verified sync requires a physical, single-link .gclient configuration")
        if initial.st_uid != os.geteuid() or initial.st_mode & 0o022:
            sys.exit(f"Verified sync requires exclusive write access for the sync account: {config}")
    original = stream.read()
    if sys.platform.startswith("linux"):
        original_acl = read_access_acl(stream.fileno())

def require_current_config():
    require_current_site()
    current = config.lstat()
    if (not os.path.samefile(".", site) or not os.path.samestat(os.fstat(8), os.lstat(".aegis-cipd.lock"))
            or not os.path.samestat(initial, current) or initial.st_ctime_ns != current.st_ctime_ns):
        sys.exit("Chromium site, lock or gclient configuration changed during migration")

require_current_config()
tree = ast.parse(original)
assignments = {target.id: stmt.value for stmt in tree.body if isinstance(stmt, ast.Assign)
               for target in stmt.targets if isinstance(target, ast.Name)}
solutions = assignments.get("solutions")
def sequence_parts(node):
    if isinstance(node, (ast.List, ast.Tuple)):
        return [node]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = sequence_parts(node.left) + sequence_parts(node.right)
        if all(type(part) is type(parts[0]) for part in parts):
            return parts
    sys.exit("Expected a literal list or tuple, optionally concatenated, in .gclient")

def config_literal(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Tuple):
        return tuple(map(config_literal, node.elts))
    if isinstance(node, ast.List):
        return list(map(config_literal, node.elts))
    if isinstance(node, ast.Dict):
        return {config_literal(k): config_literal(v) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return config_literal(node.left) + config_literal(node.right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return config_literal(node.left) % config_literal(node.right)
    sys.exit("Expected a literal .gclient expression")

legacy = {
    "src/buildtools/third_party/mold/cipd",
    "src/buildtools/third_party/mold/cipd:chromium/buildtools/third_party/mold/mold",
    "src/third_party/gperf/cipd",
    "src/android_webview/tools/orderfiles/arm64:chromium/android_webview/tools/orderfiles/arm64",
}

optional = (
    "src/third_party/wayland-protocols/gtk",
    "src/third_party/wayland-protocols/kde",
    "src/third_party/gperf/cipd:infra/3pp/tools/gperf/linux-arm64",
    "src/android_webview/tools/cts_archive/cipd:chromium/android_webview/tools/cts_archive",
    "src/android_webview/tools/orderfiles/arm64:chromium/android_webview/tools/orderfiles/arm64_webview_pgo",
    "src/chrome/android/orderfiles/arm64:chromium/chrome/android/orderfiles/arm64",
)

# gclient executes the entire file. For a sync, admit only data assignments for
# the dedicated Android solution. Plain migration still preserves other sites.
if verified:
    values = {}
    for stmt in tree.body:
        if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
            sys.exit("Verified sync requires data assignments in .gclient")
        name = stmt.targets[0].id
        if name in values or name not in {"solutions", "target_os", "target_os_only", "target_cpu", "target_cpu_only"}:
            sys.exit(f"Unexpected .gclient assignment for verified sync: {name}")
        values[name] = config_literal(stmt.value)
    # x64 Linux is the gclient host. Do not add other platform dependencies
    # or omit the host supplies when this configuration is used for verification.
    for kind, allowed, host in (("os", {"android", "linux", "unix"}, {"linux", "unix"}),
                                ("cpu", {"arm64", "x64"}, {"x64"})):
        field = f"target_{kind}"
        selected = values.get(field, [])
        only = values.get(f"{field}_only", False)
        if (not isinstance(selected, (list, tuple)) or
                any(not isinstance(value, str) or value not in allowed for value in selected) or
                not isinstance(only, bool) or (only and not host.intersection(selected))):
            sys.exit(f"Verified sync requires Android targets and Linux x64 host dependencies: {field}")
    configured = values.get("solutions")
    if not isinstance(configured, (list, tuple)) or len(configured) != 1 or not isinstance(configured[0], dict):
        sys.exit("Verified sync requires a single Chromium solution")
    sol = configured[0]
    chromium_remotes = {
        "https://chromium.googlesource.com/chromium/src",
        "https://chromium.googlesource.com/chromium/src.git",
        "https://github.com/chromium/chromium.git",
    }
    if (sol.get("name") != "src" or sol.get("url") not in chromium_remotes
            or not isinstance(sol.get("managed", True), bool) or sol.get("deps_file", "DEPS") != "DEPS"
            or set(sol) - {"name", "url", "managed", "custom_deps", "custom_vars", "custom_hooks", "deps_file"}
            or sol.get("custom_hooks") or sol.get("custom_vars")):
        sys.exit("Verified sync requires the pinned Chromium solution without hooks or variable overrides")
    overrides = sol.get("custom_deps", {})
    if not isinstance(overrides, dict) or any(value is not None for value in overrides.values()):
        sys.exit("Verified sync cannot substitute dependency sources")
    if set(overrides) - set(optional) - legacy:
        sys.exit("Verified sync cannot exclude required Chromium dependencies")

def string_literal(node):
    value = config_literal(node)
    if not isinstance(value, str):
        sys.exit("Expected a .gclient string")
    return value

def fields(node):
    entries = {}
    for key, value in zip(node.keys, node.values):
        name = string_literal(key)
        if name in entries:
            sys.exit(f"Duplicate .gclient dictionary key: {name}")
        entries[name] = value
    return entries

sources = [item for part in sequence_parts(solutions) for item in part.elts if isinstance(item, ast.Dict)
           and string_literal(fields(item).get("name")) == "src"]
if len(sources) != 1:
    sys.exit("Expected exactly one src solution")
source = sources[0]
source_fields = fields(source)
variables = source_fields.get("custom_vars")
if variables is not None and not (isinstance(variables, ast.Constant) and variables.value is None):
    if not isinstance(variables, ast.Dict):
        sys.exit("Use a literal src custom_vars dictionary before enabling Android")
    selection = fields(variables).get("checkout_android")
    if selection is not None:
        value = config_literal(selection)
        if value is not True and value != "True":
            sys.exit("Remove or enable src custom_vars.checkout_android before enabling Android")
deps = source_fields.get("custom_deps")
if deps is not None and not isinstance(deps, ast.Dict):
    sys.exit("Expected a literal src custom_deps dictionary")

# AST columns are UTF-8 byte offsets. Keep unrelated configuration text intact.
offsets = [0]
for line in original.splitlines(keepends=True):
    offsets.append(offsets[-1] + len(line))

def start(node):
    return offsets[node.lineno - 1] + node.col_offset

edits = []
if deps is not None:
    # AST locations omit parentheses. Token positions delimit each full entry
    # without treating a comma or a parenthesis in a comment as syntax.
    lines = original.decode("utf-8").splitlines(keepends=True)
    def byte_offset(position):
        row, column = position
        return offsets[row - 1] + len(lines[row - 1][:column].encode("utf-8"))

    tokens = [(t.string, byte_offset(t.start), byte_offset(t.end))
              for t in tokenize.tokenize(io.BytesIO(original).readline)
              if t.type in (tokenize.OP, tokenize.STRING, tokenize.NAME, tokenize.NUMBER)]
    token_at = {begin: index for index, (_, begin, _) in enumerate(tokens)}
    for key, value in zip(deps.keys, deps.values):
        if (string_literal(key) in legacy
                and isinstance(value, ast.Constant) and value.value is None):
            left, right = token_at[start(key)], token_at[start(value)]
            while tokens[left - 1][0] == "(":
                left -= 1
            while tokens[right + 1][0] == ")":
                right += 1
            if tokens[right + 1][0] == ",":
                right += 1
            edits.append((tokens[left][1], tokens[right][2], b""))

existing = fields(deps) if deps is not None else {}
entries = "".join(f'\n      "{path}": None,' for path in optional if path not in existing)
if entries:
    if deps is None:
        pos = start(source) + 1
        addition = '"custom_deps": {' + entries + '\n    }, '
    else:
        pos = start(deps) + 1
        addition = entries + '\n    '
    edits.append((pos, pos, addition.encode()))

targets = assignments.get("target_os")
if targets is None:
    edits.append((len(original), len(original), b'\ntarget_os = ["android"]\n'))
else:
    parts = sequence_parts(targets)
    names = [string_literal(item) for part in parts for item in part.elts]
    if "android" not in names:
        targets = parts[0]
        if isinstance(targets, ast.Tuple):
            # A tuple may be bare or parenthesized. Retain its type in both forms.
            end = offsets[targets.end_lineno - 1] + targets.end_col_offset
            edits.append((start(targets), end, repr(("android", *(string_literal(item) for item in targets.elts))).encode()))
        else:
            pos = start(targets) + 1
            edits.append((pos, pos, b'"android", '))

updated = original
for begin, end, replacement in sorted(edits, reverse=True):
    updated = updated[:begin] + replacement + updated[end:]
if updated != original:
    ast.parse(updated)
    require_current_config()
    # Use relative names in the locked cwd so rotating the site cannot
    # redirect either the temporary file or the final rename to its replacement.
    staging = Path(".gclient.aegis-" + secrets.token_hex(12))
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        try:
            stream.write(updated)
            stream.flush()
            owner = os.fstat(stream.fileno())
            if (owner.st_uid, owner.st_gid) != (initial.st_uid, initial.st_gid):
                os.fchown(stream.fileno(), initial.st_uid, initial.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(initial.st_mode))
            # A new file may inherit the parent directory's default ACL.
            if sys.platform.startswith("linux") and read_access_acl(fd) != original_acl:
                if original_acl is None:
                    os.removexattr(fd, acl_name)
                else:
                    os.setxattr(fd, acl_name, original_acl)
                if read_access_acl(fd) != original_acl or stat.S_IMODE(os.fstat(fd).st_mode) != stat.S_IMODE(initial.st_mode):
                    sys.exit("Cannot preserve the existing .gclient access ACL")
            require_current_config()
            staging.replace(config)
        finally:
            staging.unlink(missing_ok=True)
    print("已更新 .gclient")
else:
    require_current_config()
    print(".gclient 已是 Android 配置")
PY

  echo "下一步：按 apps/browser/docs/android.md 的 Verify CIPD tool payloads 步骤，用 x64 gclient 同步 Android 固定版本。"
)

enable_android_gclient "$@"
