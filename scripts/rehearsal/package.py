"""Acquire and verify the old bundle, and build the metadata-only rehearsal DMG."""

import json
import os
import plistlib
import re
import runpy
import stat
import struct
import subprocess
from contextlib import contextmanager
from hashlib import sha256 as hash_bytes
from pathlib import Path

from fixture import sha256

REPO = Path(__file__).resolve().parents[2]
APP = "Aegis Browser.app"
EXECUTABLE = Path("Contents/MacOS/Aegis Browser")
INFO = Path("Contents/Info.plist")
OLD_PRODUCT, OLD_BUNDLE, CHROMIUM = "7.5.0.345", "8127.89", "158.0.8127.89"
OLD_CDHASH = "d77aa5db12b341e0a075bfc2beed87a3447018d9"
OLD_LENGTH = 224_159_900
OLD_SHA = "fa24b56d4f73ff8025a55088adfe4c349555bc915dfcf3b23f61db0175ce3cac"
PRODUCT, SERIAL, BUNDLE = "9.2.1.1", 379, "9000.3.79"
IMAGE_NAME = f"GCSA-aegis-{PRODUCT}-mac-arm64.dmg"
RELEASE = "https://github.com/gcsagroup/aegis-browser/releases/download"
TAG = "candidate%2Fmacos%2F0.8.0-ad-hoc.1"
OLD_NAME = "GCSA-aegis-0.8.0-mac-arm64.dmg"
OLD_URL = f"{RELEASE}/{TAG}/{OLD_NAME}"
TAG_API = f"https://api.github.com/repos/gcsagroup/aegis-browser/releases/tags/{TAG}"


class RehearsalError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise RehearsalError(message)


class Tools:
    def __init__(self, work):
        self.work = work
        self.env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(work / "home"), "CFFIXED_USER_HOME": str(work / "home"),
            "CFPREFERENCES_AVOID_DAEMON": "1", "TMPDIR": str(work / "tmp") + "/",
            "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8",
        }

    def run(self, command, *args, timeout=30, check=True, data=None):
        try:
            result = subprocess.run([command, *args], cwd=self.work, env=self.env,
                                    input=b"" if data is None else data, capture_output=True,
                                    timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RehearsalError(f"{Path(command).name} timed out") from None
        if check:
            require(result.returncode == 0, f"{Path(command).name} exited {result.returncode}")
        return result

    def copy(self, source, destination):
        require(not destination.exists() and not destination.is_symlink(), "Copy destination exists")
        self.run("/usr/bin/ditto", "--rsrc", "--extattr", "--qtn", source, destination, timeout=60)

    def detach(self):
        point = self.work / "mount"
        if point.is_mount():
            try:
                self.run("/usr/bin/hdiutil", "detach", point, timeout=7, check=False)
            except RehearsalError:
                pass  # A timed-out detach can still have released the volume.
            finally:
                # Retry only the private mount if a normal detach did not finish.
                if point.is_mount():
                    self.run("/usr/bin/hdiutil", "detach", "-force", point, timeout=7)
            require(not point.is_mount(), "Private DMG mount did not detach")

    @contextmanager
    def mount(self, image, *, read_only=True):
        point = self.work / "mount"
        require(not point.is_mount() and not any(point.iterdir()), "Private mount point is busy")
        flags = ("-readonly",) if read_only else ()
        try:
            result = self.run("/usr/bin/hdiutil", "attach", "-plist", "-nobrowse", "-noautoopen",
                              *flags, "-mountpoint", point, image, timeout=60)
            entities = plistlib.loads(result.stdout)["system-entities"]
            points = [entity["mount-point"] for entity in entities if "mount-point" in entity]
            require(points == [str(point)] and point.is_mount(), "DMG did not mount at the private path")
            require(bool(os.statvfs(point).f_flag & os.ST_RDONLY) == read_only,
                    "Unexpected DMG mount access mode")
            yield point
        finally:
            self.detach()


def fetch_old(tools, diagnostics):
    image = tools.work / OLD_NAME

    def curl(url, length, timeout, *options):
        return tools.run(
            "/usr/bin/curl", "-q", "--fail", "--location", "--silent", "--show-error",
            "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "5",
            "--connect-timeout", "10", "--max-time", str(timeout),
            "--max-filesize", str(length), *options, url, timeout=timeout + 3, check=False,
        )

    result = curl(OLD_URL, OLD_LENGTH, 75, "--output", image)
    diagnostics["direct_curl_exit"] = result.returncode
    if result.returncode:
        release = curl(TAG_API, 2 * 1024**2, 20, "--header", "Accept: application/vnd.github+json")
        diagnostics["public_api_curl_exit"] = release.returncode
        require(release.returncode == 0, "Public GitHub tag request failed")
        assets = [asset for asset in json.loads(release.stdout)["assets"] if asset["name"] == OLD_NAME]
        require(len(assets) == 1 and assets[0]["size"] == OLD_LENGTH, "Public GitHub asset metadata differs")
        url = assets[0]["browser_download_url"]
        require(url in (OLD_URL, f"{RELEASE}/{TAG.replace('%2F', '/')}/{OLD_NAME}"),
                "Unexpected browser_download_url for the sealed asset")
        result = curl(url, OLD_LENGTH, 75, "--output", image)
        diagnostics["asset_curl_exit"] = result.returncode
    require(result.returncode == 0, "Public DMG download failed")
    require(image.stat().st_size == OLD_LENGTH and sha256(image) == OLD_SHA, "Public DMG seal differs")
    return image


def verify_app(tools, app, *, stamped=False):
    require(app.is_dir() and not app.is_symlink() and all(
        (app / item).is_file() and (app / item).resolve() == app / item for item in (INFO, EXECUTABLE)
    ), "Unexpected app bundle paths")
    info = plistlib.loads((app / INFO).read_bytes())
    expected = {
        "CFBundleIdentifier": "app.gcsa.aegis",
        "CFBundleExecutable": EXECUTABLE.name,
        "LSFileQuarantineEnabled": True,
        "CFBundleShortVersionString": "0.8.0" if stamped else CHROMIUM,
        "CFBundleVersion": BUNDLE if stamped else OLD_BUNDLE,
        "AegisProductVersion": PRODUCT if stamped else OLD_PRODUCT,
    }
    if stamped:
        expected.update(AegisChromiumVersion=CHROMIUM, AegisMacInstallSerial=SERIAL)
    for key, value in expected.items():
        require(type(info.get(key)) is type(value) and info[key] == value, f"Unexpected {key} in app plist")
    tools.run("/usr/bin/codesign", "--verify", "--deep", "--strict", "--arch", "arm64", app, timeout=40)
    seal = tools.run("/usr/bin/codesign", "--display", "--arch", "arm64", "--verbose=4", app).stderr
    code = re.search(rb"^CDHash=([0-9a-f]{40})$", seal, re.M)
    require(code and re.search(rb"^Format=.*\barm64\b", seal, re.M)
            and b"\nSignature=adhoc\n" in seal and b"\nTeamIdentifier=not set\n" in seal,
            "Unexpected arm64 ad-hoc code signature")
    cdhash = code[1].decode("ascii")
    require((cdhash != OLD_CDHASH) if stamped else (cdhash == OLD_CDHASH), "Unexpected app CDHash")
    return {**expected, "cdhash": cdhash, "signature": "adhoc", "verify": "arm64 deep strict"}


def payload(app):
    """Fingerprint the bundle with only the outer plist and outer seal excluded."""
    digest = hash_bytes()
    for path in sorted(app.rglob("*")):
        name = path.relative_to(app).as_posix()
        if name == INFO.as_posix() or name == "Contents/_CodeSignature" or name.startswith("Contents/_CodeSignature/"):
            continue
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            require(not os.path.isabs(target) and path.resolve(strict=True).is_relative_to(app),
                    "A bundle symlink escapes the app")
            entry = ["link", target]
        elif stat.S_ISDIR(mode):
            entry = ["directory"]
        elif name == EXECUTABLE.as_posix():
            data = path.read_bytes()
            magic, _, _, _, count, *_ = struct.unpack_from("<8I", data)
            require(magic == 0xFEEDFACF, "Expected a thin Mach-O executable")
            offset = 32
            for _ in range(count):
                command, size = struct.unpack_from("<II", data, offset)
                if command == 0x1D:  # LC_CODE_SIGNATURE
                    start, length = struct.unpack_from("<II", data, offset + 8)
                    require(start >= offset + size and start + length == len(data), "Invalid Mach-O signature range")
                    entry = ["outer executable before signature", hash_bytes(data[:start]).hexdigest()]
                    break
                offset += size
            else:
                raise RehearsalError("Outer executable lacks an embedded signature")
        else:
            require(stat.S_ISREG(mode), "Unexpected bundle entry type")
            entry = ["file", sha256(path)]
        digest.update(json.dumps([name, *entry]).encode("ascii") + b"\n")
    return digest.hexdigest()


def stamp(tools, installed, staged):
    sparkle = runpy.run_path(str(REPO / "apps/browser/scripts/macos_sparkle.py"))
    packaging = runpy.run_path(str(REPO / "scripts/release/macos-dmg.py"))
    require(sparkle["bundle_version"](PRODUCT, SERIAL) == BUNDLE, "Production install version mapping differs")
    tools.copy(installed, staged)
    previous = payload(installed)
    plist = staged / INFO
    info = plistlib.loads(plist.read_bytes())
    info["AegisProductVersion"] = PRODUCT
    info[sparkle["SERIAL_KEY"]] = SERIAL
    plist.write_bytes(plistlib.dumps(info))
    sparkle["stamp_app"](staged)
    sign = packaging["sign_plan"](staged, "-")[-2]
    require(sign == ["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(staged)],
            "Production outer ad-hoc signing plan differs")
    tools.run(*sign[:-1], "--preserve-metadata=identifier,entitlements,flags,runtime", sign[-1])
    identity = verify_app(tools, staged, stamped=True)
    require(payload(staged) == previous, "Stamped app payload changed outside the outer plist and signature")
    return identity, previous, packaging["dmg_plan"]


def create_dmg(tools, plan_for_dmg, stage, image):
    plan = plan_for_dmg(stage, image)
    require(plan[:3] == ["/usr/bin/hdiutil", "create", "-volname"]
            and plan[4:8] == ["-srcfolder", str(stage), "-ov", "-format"] and plan[9:] == [str(image)],
            "Unexpected production DMG plan")
    command, _, _, volume, *_ = plan
    raw = tools.work / "private-volume.sparseimage"
    # Use the plan's volume name and format, with an explicit private mount for population.
    tree_size = sum(path.lstat().st_size for path in stage.rglob("*") if stat.S_ISREG(path.lstat().st_mode))
    size_mb = (tree_size + 1024**2 - 1) // 1024**2 + 256
    tools.run(command, "create", "-size", f"{size_mb}m", "-fs", "APFS", "-volname", volume,
              "-type", "SPARSE", raw, timeout=60)
    with tools.mount(raw, read_only=False) as mount:
        tools.run("/usr/bin/ditto", "--rsrc", "--extattr", "--qtn", stage, mount, timeout=60)
    tools.run(command, "convert", raw, "-format", plan[8], "-o", image, timeout=120)
    raw.unlink()
    return {"volume": volume, "format": plan[8], "private_population_mount": True}
