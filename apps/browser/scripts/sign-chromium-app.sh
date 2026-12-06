#!/usr/bin/env bash
# 固定使用用户指定的 GCSA 证书，避免每轮临时签名改变钥匙串认可的身份。
# 此证书用于本机构建；不表示已完成 Developer ID 发行签名或公证。
set -euo pipefail

CS="${CODESIGN:-/usr/bin/codesign}"
SIGNING_IDENTITY="7C33B517942161311A087CE893D2F1CE9B204B44"
SIGNING_TEAM="R3JK7R29AC"
SIGNING_LABEL="固定 GCSA 证书"
# 仅限用户明确授权的独立本地验收，不改变默认团队签名身份。
LOCAL_ACCEPTANCE="${AEGIS_MACOS_LOCAL_ACCEPTANCE:-0}"
case "$LOCAL_ACCEPTANCE" in
  0) ;;
  1)
    SIGNING_IDENTITY="${AEGIS_MACOS_LOCAL_SIGNING_IDENTITY:-}"
    SIGNING_TEAM="${AEGIS_MACOS_LOCAL_SIGNING_TEAM:-}"
    if [[ ! "$SIGNING_IDENTITY" =~ ^[0-9A-Fa-f]{40}$ || ! "$SIGNING_TEAM" =~ ^[A-Z0-9]{10}$ ]]; then
      echo "本地验收需设置 AEGIS_MACOS_LOCAL_SIGNING_IDENTITY（40 位指纹）和 AEGIS_MACOS_LOCAL_SIGNING_TEAM（10 位 Team ID）" >&2
      exit 1
    fi
    SIGNING_LABEL="本机开发证书（仅独立本地验收）"
    ;;
  *) echo "AEGIS_MACOS_LOCAL_ACCEPTANCE 仅支持 0 或 1" >&2; exit 1 ;;
esac
SIGNING_REQUIREMENT="=anchor apple generic and certificate leaf = H\"$SIGNING_IDENTITY\" and certificate leaf[subject.OU] = \"$SIGNING_TEAM\""
APP="${1:-}"
OUT_DIR="${2:-}"

if [[ -z "$APP" || ! -d "$APP" ]]; then
  echo "Usage: $0 /path/to/browser.app [/optional/parent/for/Helper*.app]"
  exit 1
fi

PARENT="${OUT_DIR:-$(cd "$(dirname "$APP")" && pwd)}"
if [[ "$LOCAL_ACCEPTANCE" == 1 ]] && \
    ! grep -Eq '^is_official_build[[:space:]]*=[[:space:]]*false[[:space:]]*$' "$PARENT/args.gn"; then
  echo "本机开发证书仅允许用于明确关闭 official build 的本地验收目录" >&2
  exit 1
fi
APP_EXECUTABLE_NAME="$(basename "$APP" .app)"
INFO_PLIST="$APP/Contents/Info.plist"
if [[ -f "$INFO_PLIST" && -x /usr/libexec/PlistBuddy ]]; then
  configured_name="$(/usr/libexec/PlistBuddy \
    -c 'Print :CFBundleExecutable' "$INFO_PLIST" 2>/dev/null || true)"
  if [[ -n "$configured_name" ]]; then
    APP_EXECUTABLE_NAME="$configured_name"
  fi
fi
if [[ -z "$APP_EXECUTABLE_NAME" || "$APP_EXECUTABLE_NAME" == . || \
      "$APP_EXECUTABLE_NAME" == .. || "$APP_EXECUTABLE_NAME" == */* ]]; then
  echo "Unsafe or missing CFBundleExecutable: $APP_EXECUTABLE_NAME" >&2
  exit 1
fi
FRAMEWORK_NAME="$APP_EXECUTABLE_NAME Framework"
SIBLING_HELPER_PREFIX="$APP_EXECUTABLE_NAME Helper"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

has_bundled_xray_entries() {
  local versions_dir="$APP/Contents/Frameworks/$FRAMEWORK_NAME.framework/Versions"
  [[ -d "$versions_dir" && ! -L "$versions_dir" ]] || return 1
  shopt -s nullglob
  local entry
  for entry in "$versions_dir"/*; do
    [[ "$(basename "$entry")" == Current && -L "$entry" ]] && continue
    if [[ -L "$entry" || -e "$entry/Helpers/xray" || -L "$entry/Helpers/xray" || \
          -e "$entry/Resources/AegisAccessCore" || -L "$entry/Resources/AegisAccessCore" ]]; then
      shopt -u nullglob
      return 0
    fi
  done
  shopt -u nullglob
  return 1
}

verify_bundled_xray_helpers() {
  local mode="$1"
  has_bundled_xray_entries || return 0
  python3 - "$APP" "$SCRIPT_DIR/../../../scripts/licenses" "$mode" "${AEGIS_OWNED_CORE_LOCK_FOR_TEST:-}" <<'PY'
import json
from pathlib import Path
import sys

app = Path(sys.argv[1])
licenses_dir = Path(sys.argv[2]).resolve()
mode = sys.argv[3]
lock_override = sys.argv[4]
sys.path.insert(0, str(licenses_dir))
import third_party_notices as notices

helpers = notices.discover_framework_xray_helpers(app)
if not helpers:
    raise SystemExit(0)
lock_path = Path(lock_override) if lock_override else (notices.ROOT / notices.MAC_CORE_LOCK)
source_sha = json.loads(lock_path.read_bytes())["artifact"]["sha256"]
for version_dir, binary, manifest_path in helpers:
    notices.verify_framework_xray_helper(version_dir, binary, manifest_path, source_sha)
    if mode == "require-manifest" and not manifest_path.is_file():
        raise SystemExit("Missing sealed runtime manifest for bundled Helpers/xray")
PY
}

seal_bundled_xray_helper() {
  local ver_dir="$1"
  python3 - "$ver_dir" "$SCRIPT_DIR/../../../scripts/licenses" "${AEGIS_OWNED_CORE_LOCK_FOR_TEST:-}" <<'PY'
import json
from pathlib import Path
import sys

version_dir = Path(sys.argv[1])
licenses_dir = Path(sys.argv[2]).resolve()
lock_override = sys.argv[3]
sys.path.insert(0, str(licenses_dir))
import third_party_notices as notices

lock_path = Path(lock_override) if lock_override else (notices.ROOT / notices.MAC_CORE_LOCK)
source_sha = json.loads(lock_path.read_bytes())["artifact"]["sha256"]
notices.seal_framework_xray_manifest(version_dir, source_sha)
PY
}

verify_package() {
  "$CS" --verify --deep --strict --test-requirement "$SIGNING_REQUIREMENT" \
    "$APP" >/dev/null 2>&1 || return 1
  local versions_dir="$APP/Contents/Frameworks/$FRAMEWORK_NAME.framework/Versions"
  if [[ -d "$versions_dir" && ! -L "$versions_dir" ]]; then
    shopt -s nullglob
    local ver_dir
    for ver_dir in "$versions_dir"/*; do
      [[ -L "$ver_dir" || ! -d "$ver_dir" || "$(basename "$ver_dir")" == Current ]] && continue
      if [[ -f "$ver_dir/Helpers/xray" || -L "$ver_dir/Helpers/xray" ]]; then
        if ! "$CS" --verify --deep --strict --test-requirement "$SIGNING_REQUIREMENT" \
            "$ver_dir/Helpers/xray" >/dev/null 2>&1; then
          shopt -u nullglob
          return 1
        fi
      fi
    done
    shopt -u nullglob
  fi
  verify_bundled_xray_helpers require-manifest >/dev/null 2>&1 || return 1
  shopt -s nullglob
  local helper
  for helper in "$PARENT"/"$SIBLING_HELPER_PREFIX"*.app; do
    if ! "$CS" --verify --deep --strict --test-requirement "$SIGNING_REQUIREMENT" \
      "$helper" >/dev/null 2>&1; then
      shopt -u nullglob
      return 1
    fi
  done
  shopt -u nullglob
}

sign_one() {
  local path="$1"
  # 证书缺失、私钥不可访问或签名失败时直接停止，不回退到临时签名。
  "$CS" --force --sign "$SIGNING_IDENTITY" --timestamp=none "$path"
}

echo "使用${SIGNING_LABEL}签名 $APP …"

# 只有整包 strict/deep 验证通过时才允许跳过。Chromium 的 linker-signed
# 顶层经常能通过浅层 verify，但资源封装仍然无效。
if verify_package; then
  echo "整包及固定证书验证通过，保留现有签名。"
  if [[ "$LOCAL_ACCEPTANCE" == 0 ]] && command -v xattr >/dev/null 2>&1; then
    xattr -cr "$APP" 2>/dev/null || true
  fi
  exit 0
fi

verify_bundled_xray_helpers pre-sign

VERSIONS_DIR="$APP/Contents/Frameworks/$FRAMEWORK_NAME.framework/Versions"
if [[ -d "$VERSIONS_DIR" && ! -L "$VERSIONS_DIR" ]]; then
  shopt -s nullglob
  for ver_dir in "$VERSIONS_DIR"/*; do
    [[ -L "$ver_dir" || ! -d "$ver_dir" || "$(basename "$ver_dir")" == Current ]] && continue
    if [[ -f "$ver_dir/Helpers/xray" ]]; then
      sign_one "$ver_dir/Helpers/xray"
      seal_bundled_xray_helper "$ver_dir"
    fi
  done
  shopt -u nullglob
fi

HELPERS="$APP/Contents/Frameworks/$FRAMEWORK_NAME.framework/Versions/Current/Helpers"
if [[ -d "$HELPERS" ]]; then
  shopt -s nullglob
  for h in "$HELPERS"/*.app; do
    sign_one "$h"
  done
  # crashpad / other Mach-O helpers
  for bin in "$HELPERS"/chrome_crashpad_handler "$HELPERS"/app_mode_loader \
             "$HELPERS"/web_app_shortcut_copier; do
    [[ -x "$bin" ]] && sign_one "$bin"
  done
  shopt -u nullglob
fi

FRAME_BIN="$APP/Contents/Frameworks/$FRAMEWORK_NAME.framework/Versions/Current/$FRAMEWORK_NAME"
[[ -f "$FRAME_BIN" ]] && sign_one "$FRAME_BIN"
FRAME="$APP/Contents/Frameworks/$FRAMEWORK_NAME.framework"
[[ -d "$FRAME" ]] && sign_one "$FRAME"

shopt -s nullglob
for h in "$PARENT"/"$SIBLING_HELPER_PREFIX"*.app; do
  sign_one "$h"
done
shopt -u nullglob

"$CS" --force --deep --sign "$SIGNING_IDENTITY" --timestamp=none "$APP"

if ! verify_package; then
  echo "固定证书签名后校验失败：$APP" >&2
  exit 1
fi
"$CS" --verify --deep --strict --test-requirement "$SIGNING_REQUIREMENT" \
  --verbose=2 "$APP"

# Drop quarantine so Finder double-click works for local builds.
if [[ "$LOCAL_ACCEPTANCE" == 0 ]] && command -v xattr >/dev/null 2>&1; then
  xattr -cr "$APP" 2>/dev/null || true
  shopt -s nullglob
  for h in "$PARENT"/"$SIBLING_HELPER_PREFIX"*.app; do
    xattr -cr "$h" 2>/dev/null || true
  done
  shopt -u nullglob
fi

echo "${SIGNING_LABEL}签名通过（${SIGNING_TEAM}，严格整包校验）。"
echo "此结果不代表 Developer ID 签名或公证。"
