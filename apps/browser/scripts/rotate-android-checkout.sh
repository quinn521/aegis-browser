#!/usr/bin/env bash
# Exchange src with the operator's prepared src.next, keeping both checkouts.
set -euo pipefail
: "${CHROMIUM_ROOT:?Set CHROMIUM_ROOT to the registered Android site}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
if [[ $# != 0 || "$(uname -s)" != Linux ]]; then
  echo "Usage on the Linux runner: CHROMIUM_ROOT=<site> bash rotate-android-checkout.sh" >&2
  exit 2
fi
cd -P -- "$CHROMIUM_ROOT"
CHROMIUM_ROOT=. lock_chromium_checkout_for_change
python3 -ISB - "$ROOT_DIR/scripts/ci/android_cipd.py" <<'PY'
import ctypes
import os
from pathlib import Path
from runpy import run_path
import stat
import sys

for name in ("src", "src.next"):
    checkout = Path(name)
    if not stat.S_ISDIR(checkout.lstat().st_mode) or not stat.S_ISDIR((checkout / ".git").lstat().st_mode):
        raise SystemExit(f"Expected a standalone Git checkout at {checkout}")
# The incoming checkout must also be writable and free of legacy deliveries
# once it takes the active name. Preserve both names if admission fails.
root = Path.cwd()
guards = run_path(sys.argv[1])
guards["require_writable_site"](root, checkout="src.next")
guards["require_sync_solutions"](root, ["src.next"])
guards["require_unreserved_checkout"](root, checkout="src.next")
guards["require_rotation_registrations"](root)
if not os.path.samestat(os.fstat(8), os.lstat(".aegis-cipd.lock")):
    raise SystemExit("Chromium site lock changed before rotation")

# One filesystem operation keeps both names usable even if the caller exits.
libc = ctypes.CDLL(None, use_errno=True)
if not hasattr(libc, "renameat2"):
    raise SystemExit("Checkout rotation requires Linux renameat2(RENAME_EXCHANGE)")
site = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
try:
    if libc.renameat2(site, b"src", site, b"src.next", 2) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
finally:
    os.close(site)
print("Rotated src and retained the previous checkout at src.next")
PY
