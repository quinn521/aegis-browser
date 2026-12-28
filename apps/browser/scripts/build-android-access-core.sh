#!/usr/bin/env bash
# 编译 Android arm64 代理核心，并按实际链接的 Go 模块生成随包许可。
set -euo pipefail

case "$#:${3:-}:${6:-}" in
  2::|3:--cleanup:|4:--ndk:|5:--product:|6:--product:--cleanup) ;;
  *)
    echo '用法：build-android-access-core.sh <Chromium src> <GN 输出目录> [--ndk <完整 Android NDK> | --cleanup]' >&2
    exit 2
    ;;
esac
umask "$(printf '%04o' "$(( $(umask) | 0022 ))")"
source_dir="$(cd -P -- "$1" && pwd)"
export GIT_NO_LAZY_FETCH=1
build_dir="$2"
if [[ "$2" == "$1/"* ]]; then build_dir="$source_dir/${2#"$1"/}"; fi
shift 2
if [[ ${1:-} == --product ]]; then
  product_root="$2"
  commit="$3"
  shift 3
else
  product_root="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
  commit="$(git --no-replace-objects -C "$product_root" rev-parse --verify HEAD)"
fi
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || exit 2
inputs=(apps/browser/scripts/ci/android_cipd.py)
if [[ ${1:-} != --cleanup ]]; then
  inputs+=(apps/browser/access-android-core apps/ios/EmbeddedCore/bridge
           scripts/licenses/access-core scripts/licenses/geosite scripts/licenses/third_party_notices.py)
fi
product="$(mktemp -d "${TMPDIR:-/tmp}/aegis-access.XXXXXXXX")"
trap 'rm -rf -- "$product"' EXIT
python3 -ISB - "$product_root" "$commit" "$product" "${inputs[@]}" <<'PY'
import io
from pathlib import Path
import re
import subprocess
import sys

repo, commit, destination, *selected = sys.argv[1:]
git = ["git", "--no-replace-objects", "-C", repo]
tree = subprocess.check_output([*git, "ls-tree", "-rz", "--full-tree", commit, "--", *selected])
if not tree.endswith(b"\0"):
    raise ValueError("Missing or truncated Android Access tree")
entries = []
missing = set(selected)
for record in tree[:-1].split(b"\0"):
    header, raw = record.split(b"\t", 1)
    match = re.fullmatch(rb"(100644|100755) blob ([0-9a-f]{40})", header)
    name = raw.decode("utf-8")
    selection = next((item for item in selected if name == item or name.startswith(item + "/")), None)
    if (not match or not selection or "\\" in name
            or any(part in ("", ".", "..", ".git") for part in name.split("/"))):
        raise ValueError(f"Unsafe Android Access tree entry: {record!r}")
    missing.discard(selection)
    entries.append((Path(destination) / name, *match.groups()))
if missing:
    raise ValueError(f"Missing Android Access inputs: {sorted(missing)}")

requests = b"".join(oid + b"\n" for _, _, oid in entries)
objects = io.BytesIO(subprocess.check_output([*git, "cat-file", "--batch"], input=requests))
for path, mode, oid in entries:
    header = re.fullmatch(oid + rb" blob ([0-9]+)\n", objects.readline())
    if not header:
        raise ValueError(f"Unexpected Android Access object for {path}")
    size = int(header[1])
    data = objects.read(size)
    if len(data) != size or objects.read(1) != b"\n":
        raise ValueError(f"Truncated Android Access object for {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as output:
        output.write(data)
    if mode == b"100755":
        path.chmod(0o755)
if objects.read(1):
    raise ValueError("Trailing Android Access object data")
PY

output="$(python3 -ISB - "$product" "$source_dir" "$build_dir" "${1:-}" <<'PY'
import runpy, sys
from pathlib import Path
product, src, build = map(Path, sys.argv[1:4])
# Anchor at the caller without collapsing ".." across a possible symlink.
if not build.is_absolute():
    build = Path.cwd() / build
if build.parent != src / "out" or build.name in ("..", ".aegis-access-input") or "\n" in build.name:
    raise ValueError("Expected a direct child of Chromium src/out")
directory = build.parent / ".aegis-access-input" / build.name
guard = runpy.run_path(str(product / "apps/browser/scripts/ci/android_cipd.py"))
if sys.argv[4] == "--cleanup":
    guard["retire_android_access_inputs"](src.parent, src, build)
else:
    guard["require_legacy_android_output"](src.parent, src, directory, access_inputs=True)
    if build.is_symlink():
        raise ValueError("Expected a physical GN output")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    build.mkdir(exist_ok=True)
    print(directory)
PY
)"
if [[ ${1:-} == --cleanup ]]; then exit 0; fi
module="$product/apps/browser/access-android-core"
go_binary="$(type -P go)"
if [[ "$go_binary" != /* || ! -x "$go_binary" ]]; then
  echo '需要构建机绝对工具目录里的 Go 可执行文件。' >&2
  exit 1
fi

host=linux
if [[ ${1:-} == --ndk ]]; then
  if [[ "$(uname -s)" == Darwin ]]; then host=darwin; fi
  ndk="$(cd -P -- "$2" && pwd)"
  compiler="$ndk/toolchains/llvm/prebuilt/$host-x86_64/bin/aarch64-linux-android29-clang"
  cc_args=("$compiler")
else
  compiler="$source_dir/third_party/llvm-build/Release+Asserts/bin/clang"
  sysroot="$source_dir/third_party/android_toolchain/ndk/toolchains/llvm/prebuilt/linux-x86_64/sysroot"
  # 裁剪版 NDK 未提供 libunwind。这个 Go/C 核心不使用 C++ 异常展开。
  cc_args=("$compiler" --target=aarch64-linux-android29 "--sysroot=$sysroot" -fuse-ld=lld --unwindlib=none -Qunused-arguments)
fi
if [[ ! -x "$compiler" ]]; then
  echo "找不到 Android 编译器 $compiler" >&2
  exit 1
fi
go_version="$(awk '$1 == "go" {print $2; exit}' "$module/go.mod")"
export GOWORK=off GOTOOLCHAIN="go$go_version" GOOS=android GOARCH=arm64 CGO_ENABLED=1
# Go 的 CC 是单个字符串。使用其支持的引号编码，保留含空格的工具和 sysroot 路径。
CC="$(python3 -c 'import shlex,sys; print(shlex.join(sys.argv[1:]))' "${cc_args[@]}")"
export CC

# GN 的 copy 目标以这个独立目录为输入，并在 APK 与 AAB 之间复用核心。
library=libaegis_android_access_core.so
staging="$(mktemp -d "$output/.build.XXXXXXXX")"
cleanup_build() {
  rm -f -- "$staging/$library" "$staging/libaegis_android_access_core.h" \
    "$staging/AegisAccessNotices.txt" "$staging/modules.json"
  rmdir "$staging"
  rm -rf -- "$product"
}
trap cleanup_build EXIT
cd -- "$module"
"$go_binary" build -mod=readonly -trimpath -buildvcs=false -buildmode=c-shared \
  '-ldflags=-s -w -extldflags=-Wl,-z,defs,-z,max-page-size=16384' -o "$staging/$library" .
"$go_binary" version -m -json "$staging/$library" > "$staging/modules.json"
python3 -ISB "$product/scripts/licenses/third_party_notices.py" android-runtime "$staging/modules.json" > "$staging/AegisAccessNotices.txt"
mv -f -- "$staging/AegisAccessNotices.txt" "$output/AegisAccessNotices.txt"
mv -f -- "$staging/$library" "$output/$library"
