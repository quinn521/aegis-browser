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

registration = guards["site_registration"](root, android=False)
record = ""
next_identity = None
if registration is not None:
    import re

    sync_uid = registration["syncUid"]
    next_fd = os.open("src.next", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        next_stat = os.fstat(next_fd)
        next_identity = (next_stat.st_dev, next_stat.st_ino, next_stat.st_gid)
        git_fd = os.open(".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=next_fd)
        try:
            try:
                rec_fd = os.open(
                    "aegis-android-sync-architecture",
                    os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                    dir_fd=git_fd,
                )
            except FileNotFoundError:
                rec_fd = None
            if rec_fd is not None:
                with os.fdopen(rec_fd, "rb") as rec_stream:
                    rec_stat = os.fstat(rec_stream.fileno())
                    if (not stat.S_ISREG(rec_stat.st_mode) or rec_stat.st_nlink != 1
                            or rec_stat.st_uid != sync_uid or rec_stat.st_size > 256):
                        raise SystemExit("Invalid sync architecture record in incoming src.next/.git")
                    raw = rec_stream.read(257)
                if len(raw) > 256:
                    raise SystemExit("Sync architecture record exceeds maximum length")
                text = raw.decode("ascii", errors="strict").strip()
                matched = re.fullmatch(r"v3 x64 [0-9a-f]{40} (\d+):(\d+) [0-9a-f]{64}", text)
                if not matched or (int(matched.group(1)), int(matched.group(2))) != (next_stat.st_dev, next_stat.st_ino):
                    raise SystemExit("Incoming src.next/.git sync architecture record does not match checkout inode")
                record = text + "\n"
        finally:
            os.close(git_fd)
    finally:
        os.close(next_fd)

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

if registration is not None:
    import tempfile

    active_stat = os.lstat("src")
    if (active_stat.st_dev, active_stat.st_ino) != next_identity[:2]:
        raise SystemExit("Active src inode changed unexpectedly during rotation")
    site_marker = root / ".aegis-android-sync-architecture"
    updated_in_place = False
    try:
        m_fd = os.open(site_marker, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        m_fd = None
    except PermissionError:
        if os.geteuid() != 0:
            raise
        m_fd = None
    if m_fd is not None:
        with os.fdopen(m_fd, "w", encoding="ascii") as handle:
            meta = os.fstat(handle.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
                    or meta.st_uid not in (0, sync_uid)):
                raise SystemExit("Registered Android sync architecture marker must be a single-link regular file")
            os.ftruncate(handle.fileno(), 0)
            if os.geteuid() == 0 and meta.st_uid != sync_uid:
                os.fchown(handle.fileno(), sync_uid, next_identity[2])
                os.fchmod(handle.fileno(), 0o644)
            handle.write(record)
            handle.flush()
            os.fsync(handle.fileno())
        updated_in_place = True

    if not updated_in_place and record:
        fd, temp_name = tempfile.mkstemp(prefix=".sync-architecture.", dir=root)
        try:
            os.fchmod(fd, 0o644)
            if os.geteuid() == 0:
                os.fchown(fd, sync_uid, next_identity[2])
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                fd = None
                handle.write(record)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, site_marker)
        except BaseException:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise
    elif not updated_in_place:
        site_marker.unlink(missing_ok=True)

print("Rotated src and retained the previous checkout at src.next")
PY
