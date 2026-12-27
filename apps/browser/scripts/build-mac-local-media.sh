#!/usr/bin/env bash
# 复用本机已经验证的 Mac 构建参数，单独生成可对比的媒体测试包。
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

CHROMIUM_ROOT="$(CDPATH= cd -P -- "$CHROMIUM_ROOT" && pwd -P)"
export CHROMIUM_ROOT
cd "$CHROMIUM_ROOT/src"
base_args=out/AegisRelease/args.gn
if [[ "$(uname -s)" != Darwin || ! -f "$base_args" ]]; then
  echo "需要在 macOS 上准备好 Chromium 源码和 out/AegisRelease/args.gn。" >&2
  exit 1
fi

out=out/AegisMediaLocal
if [[ -L out || -L "$out" || -L "$out/.local-media-build.lock" || -L "$out/$AEGIS_MAC_APP_BUNDLE_NAME" ]]; then
  echo "本地媒体输出必须是独立目录。" >&2
  exit 1
fi
mkdir -p "$out"
if [[ "${1:-}" != --locked ]]; then
  exec /usr/bin/lockf -t 0 "$out/.local-media-build.lock" /bin/bash \
    "$ROOT_DIR/scripts/build-mac-local-media.sh" --locked
fi

python3 -B "$ROOT_DIR/scripts/verify-build-source.py" --source "$PWD"

# 从正式输出克隆对象文件时，保留旧清单供回查，移出正式身份所在位置。
if [[ -e "$out/.aegis" || -L "$out/.aegis" ]]; then
  archive="$(mktemp -d "$out/.cloned-release-inputs.XXXXXX")"
  mv "$out/.aegis" "$archive/release-identity"
fi

ensure_depot_tools_on_path
media_args="$ROOT_DIR/args/aegis-mac-local-media.gn"
jobs="${AEGIS_MAC_LOCAL_MEDIA_JOBS:-10}"
if [[ ! "$jobs" =~ ^[1-9][0-9]*$ ]]; then
  echo "AEGIS_MAC_LOCAL_MEDIA_JOBS 必须是正整数。" >&2
  exit 1
fi
buildtools/mac/gn gen "$out" --args="$(cat "$base_args" "$media_args")"
third_party/ninja/ninja -C "$out" -j "$jobs" chrome
python3 -B "$ROOT_DIR/scripts/verify-file-viewer-resources.py" --product --src "$PWD" --out "$out" "$out/$AEGIS_MAC_APP_BUNDLE_NAME"

python3 - "$out/$AEGIS_MAC_APP_BUNDLE_NAME" "$REPO_ROOT" <<'PY'
import plistlib
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile

source = Path.cwd() / sys.argv[1]
if any(path.is_symlink() for path in (source.parent.parent, source.parent, source)) or not source.is_dir():
    raise SystemExit('本地媒体输出必须是独立目录。')
repo = Path(sys.argv[2])
header = Path('chrome/browser/ui/webui/help/aegis_github_update.h')
read_version = runpy.run_path('chrome/tools/build/aegis_product_plist.py')['product_version']
expected = read_version((repo / 'apps/browser/overlay' / header).read_text())
info = plistlib.loads((source / 'Contents/Info.plist').read_bytes())
actual = (info.get('AegisProductVersion'), info.get('AegisProductVersionLabel'))
if read_version(header.read_text()) != expected or actual != expected:
    raise SystemExit(f'版本不匹配，产品仓库为 {expected}，编译产物为 {actual}')

# 复用项目的嵌套签名顺序，全程只使用本机临时身份。
delivery = runpy.run_path(str(repo / 'scripts/release/macos-dmg.py'))
verifier = delivery['xray_provenance_verifier']({'signing_mode': 'ad-hoc'})
# Ninja 可能复用原包中的受信任核心和清单。每次只签名独立副本。
output = Path(tempfile.mkdtemp(prefix='signed-local-', dir=source.parent))
try:
    app = shutil.copytree(source, output / source.name, symlinks=True)
    for path in app.rglob('*'):
        if path.is_symlink() and not path.resolve(strict=True).is_relative_to(app):
            raise SystemExit(f'本地媒体包链接指向包外：{path}')
    delivery['run_sign_commands'](
        app, delivery['sign_plan'](app, '-'), lambda command: subprocess.run(command, check=True),
        product_root=repo, allow_presigned=True, signed_provenance_verifier=verifier,
    )
    subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)], check=True)
except BaseException:
    shutil.rmtree(output)
    raise
print(f'{actual[1]} 本机临时签名验证通过：{app}')
print(f'每次构建保留一份签名副本。无需此副本时，仅删除目录：{output}')
PY
