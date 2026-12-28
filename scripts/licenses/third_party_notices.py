#!/usr/bin/env python3
"""Offline generation and package checks for Aegis-added third-party notices.

Chromium's generated chrome://credits remains required separately. This is not
a complete SBOM, a linker inventory, or a release-qualification decision.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import struct
import subprocess  # nosec B404 - fixed /usr/bin/codesign verification with argument list.
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
ENHANCEMENTS = "apps/browser/overlay/chrome/browser/resources/aegis/enhancements_shared/vendor"
FILE_VIEWER = "apps/browser/overlay/chrome/browser/resources/aegis/file_viewer/vendor"
FILE_VIEWER_NOTICES = ["NOTICE.txt", "Mammoth-LICENSE.txt", "SheetJS-LICENSE.txt"]
LOCAL_AI = "apps/browser/overlay/chrome/browser/resources/aegis_agent/local_ai"
RULES = "apps/ios/BrowserKit/Resources"
SDK = "scripts/licenses/sdk-licenses"
ACCESS = "scripts/licenses/access-core"
IOS_CORE = "apps/ios/EmbeddedCore"
MAC_CORE = "apps/browser/access-owned-core"
MAC_CORE_LOCK = f"{MAC_CORE}/owned-core-lock.json"
MAC_CORE_HELPER_REL = "Helpers/xray"
MAC_CORE_MANIFEST_REL = "Resources/AegisAccessCore/core-manifest.json"
MAC_CORE_BUILD_CERT_SHA1 = "7C33B517942161311A087CE893D2F1CE9B204B44"
MAC_CORE_BUILD_TEAM_ID = "R3JK7R29AC"
MAC_CORE_DEFAULT_BUILD_REQUIREMENT = (
    f'=anchor apple generic and certificate leaf = H"{MAC_CORE_BUILD_CERT_SHA1}" '
    f'and certificate leaf[subject.OU] = "{MAC_CORE_BUILD_TEAM_ID}"'
)
MAC_CORE_DEVELOPER_ID_SCRIPT = "scripts/release/macos-developer-id.py"
MAC_CORE_DEVELOPER_ID_TYPE_CLAUSE = "certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
MACHO_LC_CODE_SIGNATURE = 0x1d
CSMAGIC_EMBEDDED_SIGNATURE = 0xfade0cc0
CSMAGIC_CODEDIRECTORY = 0xfade0c02
MAC_CORE_REQUIRED_FLAGS = (
    "exclusiveLoopbackTcp",
    "parentExitWatch",
    "parentHeldListenerLease",
    "systemAllocatedTcpPort",
    "localHttpNoAuth",
    "localSocks5NoAuth",
)
GPLV3 = "scripts/licenses/geosite/xtls-gpl-3.0.txt"
MEDIA_LICENSES = "scripts/licenses/media"
FFMPEG_LGPL = f"{MEDIA_LICENSES}/ffmpeg-lgpl-2.1.txt"
GO_COMPANION_LICENSES = {
    "github.com/juju/ratelimit": (
        "GNU GPL v3 (accompanies the LGPLv3 under section 4(b))", GPLV3),
    "github.com/klauspost/compress": ("Finite State Entropy (BSD terms)", f"{ACCESS}/finite-state-entropy-BSD.txt"),
    "github.com/molecule-man/go-brrr": ("Arm Optimized Routines (MIT terms)", f"{ACCESS}/arm-optimized-routines-MIT.txt"),
    "github.com/refraction-networking/utls": ("quic-go (MIT terms)", f"{ACCESS}/quic-go-MIT.txt"),
}
IOS_OUTPUT = "apps/ios/AegisApp/ThirdPartyNotices.txt"
MAC_OUTPUT = "apps/browser/MACOS_THIRD_PARTY_NOTICES.txt"
JS_LICENSES = ["markdown-it-LICENSE", "DOMPurify-LICENSE", "task-lists-LICENSE",
               "acorn-LICENSE", "highlight-LICENSE"]
SOURCE_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GITHUB_REMOTE_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)
MAC_RELEASE_GN = "apps/browser/args/aegis-release.gn"
PROVENANCE_HEADER_LINE = "Build source and FFmpeg LGPL v2.1 Section 6 provenance"
FORBIDDEN_BASE_PROVENANCE_MARKERS = (
    b"\n" + PROVENANCE_HEADER_LINE.encode("ascii") + b"\n",
    b"\nWritten offer (LGPL v2.1 Section 6(c)):",
    b"\nPinned source snapshot:",
    b"\nProduct repository:",
)
_SOURCE_BINDING_TOKEN = object()
_GN_TOKEN_RE = re.compile(
    r'""|[{}()\[\],.;]|==|!=|<=|>=|\+=|-=|&&|\|\||[=!<>+\-*/]|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|\S'
)
_GN_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_source_repository(repository):
    if (
        not isinstance(repository, str)
        or not SOURCE_REPO_RE.fullmatch(repository)
        or ".." in repository
        or repository.split("/", 1)[1] in (".", "..")
    ):
        raise ValueError("Invalid source repository slug")
    return repository


def validate_source_commit(commit):
    if not isinstance(commit, str) or not COMMIT_SHA_RE.fullmatch(commit):
        raise ValueError("Invalid source commit SHA")
    return commit


def parse_github_remote_repository(url):
    if not isinstance(url, str):
        return None
    match = GITHUB_REMOTE_RE.fullmatch(url.strip())
    if not match:
        return None
    try:
        return validate_source_repository(match.group(1))
    except ValueError:
        return None


def _sanitized_git_env():
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }


def read_local_origin_repository(checkout_root, *, runner=subprocess.run):
    """Read remote.origin.url strictly from the checkout's local git config without URL rewrites."""
    try:
        url = runner(
            ["git", "-C", str(checkout_root), "config", "--local", "--get", "remote.origin.url"],
            capture_output=True, text=True, check=True, timeout=30, env=_sanitized_git_env(),
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_github_remote_repository(url)


def _verify_checkout_state(resolved_checkout, commit_sha, repository, *, require_clean=False, runner=subprocess.run):
    """Verify worktree root, HEAD, local remote.origin.url, and optional clean status."""
    sanitized_env = _sanitized_git_env()
    try:
        toplevel = runner(
            ["git", "-C", str(resolved_checkout), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True, timeout=30, env=sanitized_env,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("Failed to read checkout Git worktree top-level directory") from error
    if not toplevel or Path(toplevel).resolve() != resolved_checkout:
        raise ValueError("Checkout path must be the Git worktree top-level directory")
    try:
        head_sha = runner(
            ["git", "-C", str(resolved_checkout), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=30, env=sanitized_env,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("Failed to read checkout HEAD SHA") from error
    if head_sha != commit_sha:
        raise ValueError("Checkout HEAD does not match the verified product commit")
    if read_local_origin_repository(resolved_checkout, runner=runner) != repository:
        raise ValueError("Checkout local remote.origin.url does not match the requested repository")
    if require_clean:
        try:
            status = runner(
                ["git", "-C", str(resolved_checkout), "status", "--porcelain", "--untracked-files=normal"],
                capture_output=True, text=True, check=True, timeout=30, env=sanitized_env,
            ).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("Failed to inspect checkout working tree status") from error
        if status.strip():
            raise ValueError(
                "Checkout working tree is dirty; cannot emit a clean-commit snapshot URL or written offer"
            )


class VerifiedSourceBinding:
    """Opaque proof of a verified GitHub Actions same-checkout repository and commit."""

    __slots__ = ("repository", "commit", "root", "_runner")

    def __init__(self, repository, commit, root, *, _token=None, _runner=subprocess.run):
        if _token is not _SOURCE_BINDING_TOKEN:
            raise ValueError(
                "VerifiedSourceBinding must be created by verify_github_actions_checkout_repository"
            )
        object.__setattr__(self, "repository", validate_source_repository(repository))
        object.__setattr__(self, "commit", validate_source_commit(commit))
        object.__setattr__(self, "root", Path(root).resolve())
        object.__setattr__(self, "_runner", _runner)

    def __setattr__(self, name, value):
        raise AttributeError("VerifiedSourceBinding is immutable")


def verify_github_actions_checkout_repository(
    checkout_root,
    commit_sha,
    repository,
    environment,
    *,
    expected_root=None,
    runner=subprocess.run,
):
    """Verify repository+commit binding from trusted GitHub Actions same-checkout metadata.

    Never trusts cached refs/remotes, synthesized local wrapper defaults, or
    external git URL-rewrite config.
    """
    validate_source_repository(repository)
    validate_source_commit(commit_sha)
    if environment.get("AEGIS_SYNTHETIC_GITHUB_ENV"):
        raise ValueError("Synthesized local GitHub environment variables cannot verify repository attribution")
    if environment.get("GITHUB_ACTIONS") != "true":
        raise ValueError("Repository attribution requires a GitHub Actions workflow checkout")
    run_id = environment.get("GITHUB_RUN_ID", "")
    run_attempt = environment.get("GITHUB_RUN_ATTEMPT", "")
    if not (
        run_id.isascii() and run_id.isdigit() and int(run_id) > 0
        and run_attempt.isascii() and run_attempt.isdigit() and int(run_attempt) > 0
    ):
        raise ValueError("Repository attribution requires positive numeric GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT")
    if environment.get("GITHUB_REPOSITORY") != repository:
        raise ValueError("GITHUB_REPOSITORY does not match the requested product repository")
    if environment.get("GITHUB_SHA") != commit_sha:
        raise ValueError("GITHUB_SHA does not match the verified product commit")
    explicit = environment.get("MACOS_PRODUCT_CHECKOUT")
    if explicit and (expected_root is None or Path(explicit).resolve() != Path(expected_root).resolve()):
        raise ValueError("Separate MACOS_PRODUCT_CHECKOUT cannot be bound to a GitHub repository offline")
    resolved_checkout = Path(checkout_root).resolve()
    if expected_root is not None and resolved_checkout != Path(expected_root).resolve():
        raise ValueError("Product checkout differs from the workflow wrapper checkout")
    _verify_checkout_state(resolved_checkout, commit_sha, repository, require_clean=False, runner=runner)
    return VerifiedSourceBinding(repository, commit_sha, resolved_checkout, _token=_SOURCE_BINDING_TOKEN, _runner=runner)


def _tokenize_gn(text):
    """Strip # comments and replace quoted strings with '\"\"' tokens, returning (tokens, string_values) or None."""
    cleaned_lines = []
    captured = []
    for line in text.splitlines():
        out = []
        in_string = False
        escaped = False
        buf = []
        nonliteral = False
        for ch in line:
            if in_string:
                if escaped:
                    buf.append(ch)
                    escaped = False
                elif ch == "\\":
                    nonliteral = True
                    escaped = True
                elif ch == '"':
                    in_string = False
                    captured.append(None if nonliteral else "".join(buf))
                else:
                    if ch == "$":
                        nonliteral = True
                    buf.append(ch)
                continue
            if ch == "#":
                break
            if ch == '"':
                in_string = True
                buf = []
                nonliteral = False
                out.append(' "" ')
                continue
            out.append(ch)
        if in_string:
            return None
        cleaned_lines.append("".join(out))
    tokens = _GN_TOKEN_RE.findall("\n".join(cleaned_lines))
    str_iter = iter(captured)
    string_values = [next(str_iter) if tok == '""' else None for tok in tokens]
    return tokens, string_values


def _read_gn_literal_state(path, name, kind):
    """Return ('value', val), ('unset', None), or ('unknown', None) for a top-level literal GN assignment."""
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        return ("unknown", None)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ("unknown", None)
    tokenized = _tokenize_gn(text)
    if tokenized is None:
        return ("unknown", None)
    return _gn_literal_state(*tokenized, name, kind)


def _gn_literal_state(tokens, string_values, name, kind):
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0
    values = []
    total = len(tokens)
    for index, token in enumerate(tokens):
        if token == "{":
            brace_depth += 1
            continue
        if token == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return ("unknown", None)
            continue
        if token == "(":
            paren_depth += 1
            continue
        if token == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return ("unknown", None)
            continue
        if token == "[":
            bracket_depth += 1
            continue
        if token == "]":
            bracket_depth -= 1
            if bracket_depth < 0:
                return ("unknown", None)
            continue
        if token in ("import", "forward_variables_from") and index + 1 < total and tokens[index + 1] == "(":
            return ("unknown", None)
        if token == name and index + 1 < total and tokens[index + 1] in ("=", "+=", "-="):
            if brace_depth or paren_depth or bracket_depth or tokens[index + 1] != "=":
                return ("unknown", None)
            if index > 0:
                prev = tokens[index - 1]
                if prev not in ("}", ")", "]", '""') and not _GN_IDENT_RE.fullmatch(prev) and not prev.isdigit():
                    return ("unknown", None)
            if index + 2 >= total:
                return ("unknown", None)
            if index + 3 < total and (
                not _GN_IDENT_RE.fullmatch(tokens[index + 3]) or tokens[index + 3] in ("true", "false")
            ):
                return ("unknown", None)
            if kind == "bool":
                if tokens[index + 2] not in ("true", "false"):
                    return ("unknown", None)
                values.append(tokens[index + 2] == "true")
            else:
                if tokens[index + 2] != '""' or string_values[index + 2] is None:
                    return ("unknown", None)
                values.append(string_values[index + 2])
    if brace_depth or paren_depth or bracket_depth or len(values) > 1:
        return ("unknown", None)
    if not values:
        return ("unset", None)
    return ("value", values[0])


def read_gn_bool_state(path, name):
    """Return True, False, 'unset', or 'unknown' for a boolean GN assignment."""
    status, value = _read_gn_literal_state(path, name, "bool")
    return value if status == "value" else status


def read_gn_string_state(path, name):
    """Return ('value', str), ('unset', None), or ('unknown', None) for a string GN assignment."""
    return _read_gn_literal_state(path, name, "string")


def read_gn_bool(path, name):
    """Read a single unambiguous top-level boolean GN assignment, returning None otherwise."""
    state = read_gn_bool_state(path, name)
    return state if isinstance(state, bool) else None


def _validate_gn_bool_state(name, value):
    if value is None or isinstance(value, bool) or value in ("unset", "unknown"):
        return
    raise ValueError(f"{name} must be a boolean, 'unset', 'unknown', or None")


def render_macos_provenance(
    *,
    source_binding=None,
    source_commit=None,
    source_dirty=False,
    component_build=None,
    component_ffmpeg=None,
    official_build=None,
    generate_about_credits=None,
):
    if source_binding is not None and not isinstance(source_binding, VerifiedSourceBinding):
        raise ValueError("source_binding must be a VerifiedSourceBinding from verify_github_actions_checkout_repository")
    if not isinstance(source_dirty, bool):
        raise ValueError("source_dirty must be a boolean")
    if source_binding is not None:
        if source_commit is not None and source_binding.commit != source_commit:
            raise ValueError("source_binding commit does not match source_commit")
        _verify_checkout_state(
            source_binding.root,
            source_binding.commit,
            source_binding.repository,
            require_clean=not source_dirty,
            runner=source_binding._runner,
        )
        source_repository = source_binding.repository
        source_commit = source_binding.commit
    else:
        source_repository = None
    lines = [
        "=" * 72,
        PROVENANCE_HEADER_LINE,
        "",
    ]
    if source_repository is not None:
        validate_source_repository(source_repository)
        lines.append(f"Product repository: {source_repository}")
        if source_commit is not None:
            validate_source_commit(source_commit)
            if source_dirty:
                lines.append(f"Base product commit: {source_commit} (dirty working tree)")
                lines.append(
                    "Corresponding source: packaged from a dirty local checkout; the commit above "
                    "alone does not reproduce this binary. Obtain the matching modified source "
                    "directly from the build workspace before any redistribution."
                )
            else:
                lines.append(f"Product commit: {source_commit}")
                lines.append(f"Pinned source snapshot: https://github.com/{source_repository}/tree/{source_commit}")
                lines.append(
                    "Written offer (LGPL v2.1 Section 6(c)): valid for at least three years from "
                    "distribution, at a charge no more than the cost of performing the distribution, "
                    "the distributor will provide upon request the complete corresponding "
                    "machine-readable source code for FFmpeg and the corresponding Aegis/Chromium "
                    "source and build materials needed to relink a modified FFmpeg for commit "
                    f"{source_commit} in {source_repository}. Request via "
                    f"https://github.com/{source_repository}/issues (referencing the commit above)."
                )
        elif source_dirty:
            lines.append(
                "Working tree: dirty (local diagnostic build; commit not recorded; obtain matching "
                "source directly from the build workspace before any redistribution)."
            )
        else:
            lines.append("Product commit: not recorded at packaging time.")
    else:
        lines.append(
            "Product repository: not verified at packaging time (separate checkout or offline "
            "diagnostic/internal package; do not assume the upstream repository matches this "
            "build, and do not redistribute without accompanying the matching source or a valid "
            "LGPL v2.1 Section 6(c) written offer)."
        )
        if source_commit is not None:
            validate_source_commit(source_commit)
            if source_dirty:
                lines.append(f"Base product commit: {source_commit} (dirty working tree)")
                lines.append(
                    "Corresponding source: packaged from a dirty local checkout; the commit above "
                    "alone does not reproduce this binary."
                )
            else:
                lines.append(f"Product commit: {source_commit}")
                lines.append(
                    "Corresponding source: obtain the matching source from the repository hosting "
                    "the commit above, and accompany any redistribution with the matching source "
                    "or LGPL v2.1 Section 6(c) written offer."
                )
        elif source_dirty:
            lines.append("Working tree: dirty (local diagnostic build; commit not recorded).")
        else:
            lines.append("Product commit: not recorded at packaging time.")

    if component_ffmpeg is True:
        lines.append(
            "FFmpeg linking mode: shared component library (is_component_ffmpeg = true; FFmpeg is "
            "not statically linked into a single self-contained browser binary)."
        )
    elif component_ffmpeg is False:
        if component_build is False:
            lines.append(
                "FFmpeg linking mode: non-component build (is_component_ffmpeg = false; FFmpeg is "
                "statically linked in Chromium's non-component macOS layout)."
            )
        elif component_build is True:
            lines.append(
                "FFmpeg linking mode: static library target (is_component_ffmpeg = false explicitly "
                "overrides the is_component_build = true default; verify the packaged binary directly)."
            )
        else:
            lines.append(
                "FFmpeg linking mode: static library target (is_component_ffmpeg = false; "
                "verify the packaged binary directly)."
            )
    elif component_ffmpeg == "unknown":
        lines.append(
            "FFmpeg linking mode: could not be statically determined at packaging time "
            "(is_component_ffmpeg is conditional, non-literal, duplicated, or unrecorded; "
            "verify the packaged binary directly)."
        )
    elif component_build is True:
        lines.append(
            "FFmpeg linking mode: component build (is_component_build = true; developer-only "
            "layout; FFmpeg defaults to a separate shared library unless overridden by "
            "is_component_ffmpeg = false)."
        )
    elif component_build is False and component_ffmpeg in ("unset", None):
        lines.append(
            "FFmpeg linking mode: non-component build (is_component_build = false; FFmpeg is "
            "statically linked in Chromium's non-component macOS layout unless overridden by "
            "is_component_ffmpeg = true)."
        )
    else:
        lines.append(
            "FFmpeg linking mode: not statically determined at packaging time "
            "(depends on is_component_build and is_component_ffmpeg in args.gn)."
        )

    if generate_about_credits is True:
        lines.append(
            "Chromium chrome://credits: configured to generate full Chromium third-party credits "
            "(generate_about_credits = true; verify the packaged binary directly)."
        )
    elif generate_about_credits is False:
        lines.append(
            "Chromium chrome://credits: NOT guaranteed to contain full file-level credits in this "
            "build (generate_about_credits = false explicitly overrides the default; Chromium "
            "embeds sample_credits.html by default)."
        )
    elif generate_about_credits == "unset":
        if official_build is True:
            lines.append(
                "Chromium chrome://credits: configured to generate full Chromium third-party credits "
                "(is_official_build = true with generate_about_credits unset; verify the packaged binary directly)."
            )
        elif official_build in (False, "unset"):
            lines.append(
                "Chromium chrome://credits: NOT guaranteed to contain full file-level credits in this "
                "build (is_official_build is false/unset with generate_about_credits unset; Chromium "
                "embeds sample_credits.html by default)."
            )
        else:
            lines.append(
                "Chromium chrome://credits: could not be statically determined from args.gn "
                "(is_official_build is conditional, non-literal, duplicated, or unrecorded; "
                "verify the packaged binary directly)."
            )
    else:
        lines.append(
            "Chromium chrome://credits: could not be statically determined at packaging time "
            "(generate_about_credits is conditional, non-literal, duplicated, or unrecorded; "
            "verify the packaged binary directly)."
        )

    return "\n".join(lines) + "\n"


def read(root, relative):
    path = root / relative
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or symlinked notice input: {relative}")
    return path.read_bytes()


def sdk_records(root):
    records = json.loads(read(root, f"{SDK}/manifest.json"))
    pins = json.loads(read(root, "apps/ios/Aegis.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"))["pins"]
    expected = {(p["identity"], p["state"]["version"], p["state"]["revision"], p["location"]) for p in pins}
    actual = {(p["identity"], p["version"], p["revision"], p["repository"]) for p in records}
    if expected != actual or len(records) != len(expected):
        raise ValueError("Swift Package pins changed; refresh the SDK license inventory")
    for item in records:
        for notice in [item, *item.get("additionalNotices", [])]:
            name = notice["file"]
            if Path(name).name != name:
                raise ValueError("Invalid SDK license filename")
            if hashlib.sha256(read(root, f"{SDK}/{name}")).hexdigest() != notice["sha256"]:
                raise ValueError(f"SDK license hash mismatch: {item['identity']} / {name}")
    return records


def access_core_records(root):
    records = json.loads(read(root, f"{ACCESS}/manifest.json"))
    if not records:
        raise ValueError("Access-core license inventory is empty")
    for item in records:
        name = item["file"]
        if Path(name).name != name:
            raise ValueError("Invalid access-core license filename")
        if hashlib.sha256(read(root, f"{ACCESS}/{name}")).hexdigest() != item["sha256"]:
            raise ValueError(f"Access-core license hash mismatch: {item['identity']}")
        for key in ("identity", "version", "license", "commit", "repository", "url"):
            if not item.get(key):
                raise ValueError(f"Access-core license missing {key}: {name}")
    return records


def go_runtime_records(root, platform, build_info=None):
    inventory = json.loads(read(root, f"{ACCESS}/go-runtime.json"))
    if platform == "android":
        # 从实际链接的 ELF 读取依赖。Go 的 replace 使用替代模块的版本。
        inventory["goVersion"] = inventory["androidGoVersion"]
        go_version = build_info["GoVersion"].removeprefix("go")
        available = {(item["module"], item["version"]): item
                     for item in inventory["modules"] + inventory["androidModules"]}
        modules = []
        for dep in build_info["Deps"]:
            if dep["Path"] == "aegis.browser/ios/embeddedcore":
                continue
            module = dep.get("Replace", dep)
            modules.append(available[module["Path"], module["Version"]])
    elif platform == "ios":
        lock = json.loads(read(root, f"{IOS_CORE}/embedded-core-lock.json"))
        go_version = lock["toolchain"]["go"]
        for name in ("go.mod", "go.sum"):
            actual = hashlib.sha256(read(root, f"{IOS_CORE}/bridge/{name}")).hexdigest()
            if actual != inventory["iosInputs"][name]:
                raise ValueError(f"iOS Go pins changed in {name}; refresh the Access runtime license inventory")
    else:
        raw_lock = read(root, MAC_CORE_LOCK)
        if hashlib.sha256(raw_lock).hexdigest() != inventory["macosLockSha256"]:
            raise ValueError("macOS core pins changed; refresh the Access runtime license inventory")
        go_version = json.loads(raw_lock)["toolchain"]["go"]
    if go_version != inventory["goVersion"]:
        raise ValueError("Go toolchain changed; refresh the Access runtime license inventory")
    if platform != "android":
        modules = [item for item in inventory["modules"] if platform == "ios" or item["macos"]]
    paths = [item["module"] for item in modules]
    if len(paths) != len(set(paths)) or "github.com/xtls/xray-core" not in paths:
        raise ValueError("Invalid Access runtime license inventory")
    for records in [inventory["goNotices"], *(item["notices"] for item in modules)]:
        if not records:
            raise ValueError("Missing Access runtime license materials")
        for notice in records:
            name = notice["file"]
            if Path(name).name != name:
                raise ValueError("Invalid Access runtime license filename")
            if hashlib.sha256(read(root, f"{ACCESS}/{name}")).hexdigest() != notice["sha256"]:
                raise ValueError(f"Access runtime license hash mismatch: {name}")
    return inventory, modules


def verify_go_notice_sources(root, materials, upstream):
    for item in materials:
        relative = PurePosixPath(item["upstreamFile"])
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"Invalid upstream notice path: {relative}")
        source = read(upstream, relative)
        if lines := item.get("lines"):
            first, last = lines
            if not 1 <= first <= last <= len(source.splitlines()):
                raise ValueError(f"Invalid notice line range: {relative}")
            source = b"".join(source.splitlines(keepends=True)[first - 1:last])
        if source != read(root, f"{ACCESS}/{item['file']}"):
            raise ValueError(f"Access runtime notice differs from its pinned source: {relative} in {upstream.name}")


def notice_section(root, title, path, attribution=""):
    return (f"\n{'=' * 72}\n{title}\nSource file: {path}\n\n" + attribution
            + read(root, path).decode("utf-8").rstrip() + "\n")


def render_access_runtime(platform, root=ROOT, *, build_info=None):
    sections = ["\nAccess runtime open-source notices\n"]

    def append_license(label, path):
        sections.append(f"\n{label}:\n\n" + read(root, path).decode("utf-8").rstrip() + "\n")

    def include_go(title, materials, source):
        first, *rest = materials
        # Keep each dependency's source and primary license together in the
        # existing per-component notice view. Preserve additional notice texts.
        sections.append(notice_section(root, title, f"{ACCESS}/{first['file']}", source + "\n\n"))
        for item in rest:
            append_license(f"Upstream {item['upstreamFile']}", f"{ACCESS}/{item['file']}")

    inventory, modules = go_runtime_records(root, platform, build_info)
    xray = next(item for item in access_core_records(root) if item["identity"] == "Xray-core")
    for item in modules:
        title = f"{item['module']} {item['version']}"
        source = f"Source code for this version: {item['source']}"
        if archive := item.get("sourceArchive"):
            source += f"\nGo module source archive: {archive}"
        if item["module"] == "github.com/xtls/xray-core":
            if xray["commit"][:12] != item["version"].rsplit("-", 1)[-1]:
                raise ValueError("Xray notice version differs from the Go module pin")
            title = f"Xray-core {xray['version']} — {xray['license']}"
            if platform == "macos":
                source += ("\nThe macOS binary uses the above upstream revision plus the Aegis patch.\n"
                           "The covered source, including the modified files, is available under MPL-2.0.\n"
                           f"Patch, source lock and build instructions: {inventory['macosSourceSnapshot']}")
        include_go(title, item["notices"], source)
        if companion := GO_COMPANION_LICENSES.get(item["module"]):
            append_license(*companion)
    include_go(f"Go {inventory['goVersion']} — runtime and standard library", inventory["goNotices"],
               f"Source code for this version: https://go.dev/dl/go{inventory['goVersion']}.src.tar.gz")
    return "\n".join(sections)


def macos_ffmpeg_section(root):
    return notice_section(
        root,
        "FFmpeg (Chromium media library) — LGPL-2.1-or-later",
        FFMPEG_LGPL,
        "In verified non-component macOS release builds (is_component_build = false), Chromium statically\n"
        "links its fork of FFmpeg by default (unless overridden by is_component_ffmpeg = true) for\n"
        "open-format media (for example Opus, Vorbis, FLAC), configured with\n"
        "proprietary_codecs = true and ffmpeg_branding = \"Chromium\" — without GPL, non-free, or LGPL-3\n"
        "options (CONFIG_GPL=0, CONFIG_NONFREE=0, CONFIG_VERSION3=0) — under the GNU Lesser General Public\n"
        "License version 2.1 or later. Developer-only component builds (is_component_build = true) link\n"
        "FFmpeg as a separate shared library by default unless overridden by is_component_ffmpeg = false.\n"
        "Full file-level notices (third_party/ffmpeg/CREDITS.chromium) are generated into chrome://credits\n"
        "only when generate_about_credits = true, or when is_official_build = true and\n"
        "generate_about_credits is not set to false; builds without generated credits embed Chromium's\n"
        "sample_credits.html placeholder instead.\n"
        "Upstream FFmpeg source: https://chromium.googlesource.com/chromium/third_party/ffmpeg.git\n"
        "The exact FFmpeg revision is pinned in Chromium's DEPS at apps/browser/CHROMIUM_COMMIT.\n"
        "Corresponding Aegis source and relinking (LGPL v2.1 Section 6): for the exact product repository,\n"
        "commit, immutable source snapshot URL, build mode, and written offer (valid for at least three\n"
        "years from distribution, at a charge no more than the cost of performing the distribution) for a\n"
        "packaged copy, see the 'Build source and FFmpeg LGPL v2.1 Section 6 provenance' section appended\n"
        "by the macOS packager below, or the build's accompanying release metadata. This base notice file\n"
        "alone does not identify a specific build's repository or commit, and fork or local builds may\n"
        "differ from the upstream repository.\n"
        "Modification and debugging permission (LGPL v2.1 Section 6): notwithstanding any other terms, you\n"
        "may modify the combined work containing the Library for your own use and reverse engineer it to\n"
        "the extent required for debugging such modifications.\n"
        "IJG acknowledgment: per Chromium's third_party/ffmpeg/CREDITS.chromium, portions of FFmpeg\n"
        "(libavcodec/jfdctfst.c, libavcodec/jfdctint_template.c, libavcodec/jrevdct.c) are based in part on\n"
        "the work of the Independent JPEG Group (IJG).\n"
        "macOS profiles set aegis_prefer_platform_decoders = true for H.264 and AAC, with\n"
        "media_use_openh264 = false and enable_ffmpeg_video_decoders = false. FFmpeg can still\n"
        "demux media. Playback depends on available system decoders and supported profiles.\n"
        "The LGPL grants no patent license for any patented media format.\n\n",
    )


def validate_macos_codec_preset(root):
    """Select only the known flat VideoToolbox branch, without executing product GN."""
    path = root / MAC_RELEASE_GN
    if path.resolve() != root.resolve() / MAC_RELEASE_GN:
        raise ValueError("Symlink in product release preset")
    parsed = _tokenize_gn(read(root, MAC_RELEASE_GN).decode("utf-8"))
    if parsed is None:
        raise ValueError("Invalid product release preset")
    tokens, strings = parsed
    guard = ["if", "(", "path_exists", "(", '""', ")", ")", "{"]
    framework = "/System/Library/Frameworks/VideoToolbox.framework"
    if "path_exists" in tokens:
        start = tokens.index("path_exists") - 2
        body = start + len(guard)
        if (tokens.count("path_exists") != 1 or tokens[start:body] != guard
                or strings[start + 4] != framework or (start and tokens[start - 1] == "else")
                or tokens[:start].count("{") != tokens[:start].count("}")):
            raise ValueError("Ambiguous macOS codec guard")
        try:
            end = tokens.index("}", body)
            fallback_end = tokens.index("}", end + 1)
        except ValueError as error:
            raise ValueError("Incomplete macOS codec branches") from error
        if (tokens[end:end + 3] != ["}", "else", "{"]
                or "{" in tokens[body:end] or "{" in tokens[end + 3:fallback_end]):
            raise ValueError("Ambiguous macOS codec branches")
        # Keep surrounding assignments so duplicates and imports still fail closed.
        for stream in (tokens, strings):
            stream[start:fallback_end + 1] = stream[body:end]

    for name, expected in (
        ("ffmpeg_branding", "Chromium"),
        ("proprietary_codecs", True),
        ("aegis_prefer_platform_decoders", True),
        ("media_use_openh264", False),
        ("enable_ffmpeg_video_decoders", False),
    ):
        kind = "string" if isinstance(expected, str) else "bool"
        if _gn_literal_state(tokens, strings, name, kind) != ("value", expected):
            raise ValueError(f"Product release preset conflicts with FFmpeg disclosure: {name}")


def render(platform, root=ROOT, *, bundled_xray=False):
    sections = ["GCSA Aegis — Third-party licenses and acknowledgements\n",
                "Third-party works retain their own licenses. These notices do not change those licenses.\n"]

    def include(title, path, attribution=""):
        sections.append(notice_section(root, title, path, attribution))

    include("Web enhancements — component versions and sources", f"{ENHANCEMENTS}/NOTICE.txt")
    for name in JS_LICENSES:
        include(name, f"{ENHANCEMENTS}/{name}")
    for name in FILE_VIEWER_NOTICES:
        include(f"离线文件查看器 — {name}", f"{FILE_VIEWER}/{name}")
    if platform == "macos":
        sections.append("\nChromium and its bundled dependencies: open chrome://credits in Aegis.\n"
                        "The following notices supplement, and do not replace, Chromium's generated credits.\n")
        sections.append(macos_ffmpeg_section(root))
        include("libtorrent-rasterbar 2.1.1 — BSD-3-Clause — https://www.libtorrent.org/",
                "apps/browser/overlay/third_party/aegis_libtorrent/LICENSE")
        for title, name in [("libtorrent upstream complete license and component notices", "UPSTREAM_LICENSE.txt"),
                            ("Apple Public Source License 2.0", "APSL-2.0.txt"),
                            ("Bundled routing-header source availability", "SOURCE_OFFER.txt")]:
            include(title, f"apps/browser/overlay/third_party/aegis_libtorrent/{name}")
        include("Boost headers used by the libtorrent integration — Boost Software License 1.0",
                "apps/browser/overlay/third_party/aegis_libtorrent/BOOST_LICENSE_1_0.txt")
        for title, name in [("libtorrent bundled try_signal — BSD-3-Clause", "TRY_SIGNAL_LICENSE.txt"),
                            ("libtorrent bundled ed25519 — public-domain and zlib declarations", "ED25519_LICENSE.txt")]:
            include(title, f"apps/browser/overlay/third_party/aegis_libtorrent/{name}")
        include("Local translation and model runtime — sources and modifications", f"{LOCAL_AI}/NOTICE.txt")
        for name in ["bergamot/LICENSE", "vendor/fzstd-LICENSE", "vendor/js-md5-LICENSE", "vendor/onnxruntime-web-LICENSE", "vendor/onnxruntime-web-NOTICES"]:
            include(name, f"{LOCAL_AI}/{name}")
        sections.append("\nBergamot modified source is distributed in the Aegis source repository:\n"
                        "https://github.com/gcsagroup/aegis-browser/tree/ea594be84df63c0514b94f9ab3873b36a2af3752/"
                        "apps/browser/overlay/chrome/browser/resources/aegis_agent/local_ai/bergamot\n"
                        "Downloaded model weights have separate notices and are not covered by this inventory.\n")
        if bundled_xray:
            sections.append(render_access_runtime("macos", root))
    elif platform == "ios":
        include(
            "GeoSite standard data — sources and licenses",
            GPLV3,
            "The unmodified standard geosite.dat is shipped in the iOS app. It provides the domestic and overseas rule inputs.\n"
            "Distribution: https://github.com/XTLS/Xray-rules-dat/releases/tag/20261203192555\n"
            "Pinned converter source, included input data, and input download scripts: "
            "https://github.com/XTLS/Xray-rules-dat/tree/71449413dd268821143695c5bf3720545f392e63\n"
            "Upstream release workflow: "
            "https://github.com/XTLS/Xray-rules-dat/blob/20261203192555/.github/workflows/release.yml\n"
            "The release identifies the converter revision. It does not include a snapshot of every downloaded rule input.\n"
            "The GeoSite tools have their own MIT terms. The data comes from the following sources.\n"
            "V2Fly Domain List Community — MIT — https://github.com/v2fly/domain-list-community\n"
            "GFWList data — LGPL-2.1 — https://github.com/gfwlist/gfwlist/blob/master/list.txt\n"
            "Iran-v2ray-rules — GPL-3.0 — https://github.com/Chocolate4U/Iran-v2ray-rules\n"
            "DynX-AntiBan-Domains — MIT — https://github.com/MrDevAnony/DynX-AntiBan-Domains\n"
            "Re:filter lists — https://github.com/1andrevich/Re-filter-lists\n"
            "Iran sanctioned domains — https://github.com/armanlife/iran-sanctioned-domains\n"
            "RunetFreedom domains — https://github.com/runetfreedom/russia-domains-list\n"
            "Antifilter.Download community list — https://community.antifilter.download/list/domains.lst\n\n"
            "XTLS project license — GPL-3.0 — https://github.com/XTLS/Xray-rules-dat/blob/20261203192555/LICENSE\n\n",
        )
        include("V2Fly Domain List Community and inherited GeoSite tools — MIT",
                f"{ACCESS}/v2fly-domain-list-community.txt",
                "Inherited license: https://github.com/XTLS/Xray-rules-dat/blob/71449413dd268821143695c5bf3720545f392e63/LICENSE-inherited\n\n")
        include("GFWList data — LGPL-2.1", "scripts/licenses/geosite/gfwlist-lgpl-2.1.txt",
                "Source project: https://github.com/gfwlist/gfwlist\n"
                "The encoding and conversion scripts are available in the XTLS source linked above.\n\n")
        include("EasyList and EasyPrivacy — The EasyList authors", f"{RULES}/FILTER-LICENSE.txt")
        include("NoCoin — Hosh — https://github.com/hoshsadiq/adblock-nocoin-list", f"{RULES}/nocoin-LICENSE.txt")
        include("Phishing Block List — The Block List Project", f"{RULES}/phishing-LICENSE.txt")
        include("Rule snapshot provenance", f"{RULES}/security-rules-sources.json")
        sections.append("\nPublic Suffix List — MPL-2.0\n"
                        "The unmodified source list is included in AegisPolicyKit.framework/public_suffix_list.dat.\n"
                        "Source snapshot: https://github.com/publicsuffix/list/blob/"
                        "3929462652695bad04f0a27afb600974014a3c8b/public_suffix_list.dat\n")
        include("Mozilla Public License 2.0 (Public Suffix List)", f"{LOCAL_AI}/bergamot/LICENSE")
        sections.append(render_access_runtime("ios", root))
        reference = next(item for item in access_core_records(root) if item["identity"] == "libXray")
        include(f"libXray {reference['version']} — {reference['license']} (reference only)",
                f"{ACCESS}/{reference['file']}",
                f"Source reference: {reference['repository']}/tree/{reference['commit']}\n"
                "The iOS app links the Aegis bridge to Xray-core. It does not link libXray.\n\n")
        sections.append("\nSwift Package SDK notices\n"
                        "This section preserves the repository license for every resolved package, including optional dependencies.\n"
                        "It is not an assertion that each package is linked into this app.\n"
                        "Repository source licenses do not establish the license of precompiled SDK binaries.\n"
                        "Google Analytics is not open source; use is also subject to Google's applicable SDK/service terms:\n"
                        "https://developers.google.com/terms and https://firebase.google.com/terms/analytics\n")
        for item in sdk_records(root):
            include(f"{item['identity']} {item['version']}\n{item['url']}", f"{SDK}/{item['file']}")
            for notice in item.get("additionalNotices", []):
                include(f"{notice['component']}\n{notice['url']}", f"{SDK}/{notice['file']}")
    else:
        raise ValueError("Unsupported notice platform")
    return "\n".join(sections).encode("utf-8")


def check_outputs(root=ROOT):
    for platform, path in [("ios", IOS_OUTPUT), ("macos", MAC_OUTPUT)]:
        if read(root, path) != render(platform, root):
            raise ValueError(f"Stale generated notices: {path}; run scripts/licenses/third_party_notices.py generate")
    go_runtime_records(root, "macos")


def ipa_members(root=ROOT):
    """License resources which must survive Xcode's archive/export steps."""
    members = {"Payload/Aegis.app/ThirdPartyNotices.txt": render("ios", root)}
    framework = "Payload/Aegis.app/Frameworks/BrowserKit.framework/"
    for name in ["FILTER-LICENSE.txt", "nocoin-LICENSE.txt", "phishing-LICENSE.txt", "security-rules-sources.json"]:
        members[framework + name] = read(root, f"{RULES}/{name}")
    for name in [*JS_LICENSES, "NOTICE.txt"]:
        members[framework + "enhancements_shared/vendor/" + name] = read(root, f"{ENHANCEMENTS}/{name}")
    for name in [*FILE_VIEWER_NOTICES, "markdown-it-LICENSE", "DOMPurify-LICENSE"]:
        members["Payload/Aegis.app/file_viewer/vendor/" + name] = read(root, f"{FILE_VIEWER}/{name}")
    members["Payload/Aegis.app/Frameworks/AegisPolicyKit.framework/public_suffix_list.dat"] = read(root, "apps/ios/AegisPolicyKit/Resources/public_suffix_list.dat")
    return members


def verify_ipa(archive, root=ROOT):
    if len(archive.namelist()) != len(set(archive.namelist())):
        raise ValueError("Ambiguous IPA members")
    for name, content in ipa_members(root).items():
        try:
            info = archive.getinfo(name)
        except KeyError as exc:
            raise ValueError(f"Missing IPA license resource: {name}") from exc
        if info.file_size != len(content) or archive.read(info) != content:
            raise ValueError(f"IPA license resource differs from source: {name}")


def _is_macho_header(header):
    if header[:4] in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
                      b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe"):
        return True
    byte_order = {
        b"\xca\xfe\xba\xbe": "big",
        b"\xbe\xba\xfe\xca": "little",
        b"\xca\xfe\xba\xbf": "big",
        b"\xbf\xba\xfe\xca": "little",
    }.get(header[:4])
    return bool(byte_order and len(header) == 8 and 1 <= int.from_bytes(header[4:], byte_order) <= 16)


def _has_macho_slice_code_signature(data, offset=0, size=None):
    if size is None:
        size = len(data) - offset
    if size < 28 or offset < 0 or offset + size > len(data):
        return False
    magic = data[offset:offset + 4]
    if magic == b"\xcf\xfa\xed\xfe":
        endian, header_size = "<", 32
    elif magic == b"\xfe\xed\xfa\xcf":
        endian, header_size = ">", 32
    elif magic == b"\xce\xfa\xed\xfe":
        endian, header_size = "<", 28
    elif magic == b"\xfe\xed\xfa\xce":
        endian, header_size = ">", 28
    else:
        return False
    if size < header_size:
        return False
    ncmds, sizeofcmds = struct.unpack_from(endian + "II", data, offset + 16)
    cmds_end = offset + header_size + sizeofcmds
    if cmds_end > offset + size:
        return False
    pos = offset + header_size
    sig_loc = None
    for _ in range(ncmds):
        if pos + 8 > cmds_end:
            return False
        cmd, cmdsize = struct.unpack_from(endian + "II", data, pos)
        if cmdsize < 8 or pos + cmdsize > cmds_end:
            return False
        if cmd == MACHO_LC_CODE_SIGNATURE:
            if cmdsize != 16 or sig_loc is not None:
                return False
            dataoff, datasize = struct.unpack_from(endian + "II", data, pos + 8)
            sig_loc = (dataoff, datasize)
        pos += cmdsize
    if sig_loc is None:
        return False
    dataoff, datasize = sig_loc
    if dataoff < header_size + sizeofcmds or datasize < 12 or dataoff + datasize > size:
        return False
    sb_start = offset + dataoff
    sb_magic, sb_len, sb_count = struct.unpack_from(">III", data, sb_start)
    if sb_magic != CSMAGIC_EMBEDDED_SIGNATURE or sb_len < 12 or sb_len > datasize:
        return False
    if sb_count == 0 or 12 + sb_count * 8 > sb_len:
        return False
    has_code_directory = False
    for index in range(sb_count):
        slot_type, blob_off = struct.unpack_from(">II", data, sb_start + 12 + index * 8)
        if blob_off < 12 + sb_count * 8 or blob_off + 8 > sb_len:
            return False
        if slot_type == 0:
            cd_magic, cd_len = struct.unpack_from(">II", data, sb_start + blob_off)
            if cd_magic != CSMAGIC_CODEDIRECTORY or cd_len < 8 or blob_off + cd_len > sb_len:
                return False
            has_code_directory = True
    return has_code_directory


def has_macho_code_signature(data):
    if len(data) < 8:
        return False
    magic = data[:4]
    if magic in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
                 b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"):
        is_64 = magic in (b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca")
        endian = ">" if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf") else "<"
        nfat = struct.unpack_from(endian + "I", data, 4)[0]
        if not 1 <= nfat <= 16:
            return False
        arch_size = 32 if is_64 else 20
        if 8 + nfat * arch_size > len(data):
            return False
        for index in range(nfat):
            base = 8 + index * arch_size
            if is_64:
                slice_off, slice_size = struct.unpack_from(endian + "QQ", data, base + 8)
            else:
                slice_off, slice_size = struct.unpack_from(endian + "II", data, base + 8)
            if not _has_macho_slice_code_signature(data, slice_off, slice_size):
                return False
        return True
    return _has_macho_slice_code_signature(data)


def _validate_framework_xray_manifest(
    manifest_path,
    actual_sha256,
    expected_source_sha256,
    *,
    require_source_field=True,
):
    manifest = json.loads(manifest_path.read_text("utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Bundled macOS Xray has no matching license and source record")
    source_value = (manifest.get("sourceArtifactSha256")
                    if require_source_field
                    else manifest.get("sourceArtifactSha256", expected_source_sha256))
    if (manifest.get("schemaVersion") != 2 or
            manifest.get("binaryRelativePath") != MAC_CORE_HELPER_REL or
            "binaryPath" in manifest or
            manifest.get("binarySha256") != actual_sha256 or
            source_value != expected_source_sha256 or
            not all(manifest.get(flag) is True for flag in MAC_CORE_REQUIRED_FLAGS)):
        raise ValueError("Bundled macOS Xray has no matching license and source record")


def build_signing_requirement(identity, team):
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9A-Fa-f]{40}", identity):
        raise ValueError("Invalid signing identity fingerprint")
    if not isinstance(team, str) or not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise ValueError("Invalid signing team identifier")
    return (
        f'=anchor apple generic and certificate leaf = H"{identity.upper()}" '
        f'and certificate leaf[subject.OU] = "{team}"'
    )


def _load_pinned_developer_id_requirement(root=ROOT):
    base = Path(root)
    script = base / MAC_CORE_DEVELOPER_ID_SCRIPT
    if (
        (base / "scripts").is_symlink()
        or script.parent.is_symlink()
        or script.is_symlink()
        or not script.is_file()
    ):
        raise ValueError("Missing pinned macOS Developer ID signing policy")
    try:
        namespace = runpy.run_path(str(script))
    except (OSError, ValueError, SyntaxError, RuntimeError) as error:
        raise ValueError("Invalid pinned macOS Developer ID signing policy") from error
    identity = namespace.get("DEVELOPER_ID_SHA1")
    team = namespace.get("DEVELOPER_ID_TEAM")
    requirement = namespace.get("DEVELOPER_ID_REQUIREMENT")
    if (
        not isinstance(identity, str)
        or identity != identity.upper()
        or not isinstance(team, str)
        or not isinstance(requirement, str)
    ):
        raise ValueError("Invalid pinned macOS Developer ID signing policy")
    expected = f"{build_signing_requirement(identity, team)} and {MAC_CORE_DEVELOPER_ID_TYPE_CLAUSE}"
    if requirement != expected:
        raise ValueError("Invalid pinned macOS Developer ID signing policy")
    return requirement


def default_build_signing_requirements(root=ROOT):
    developer_id_requirement = _load_pinned_developer_id_requirement(root)
    if developer_id_requirement == MAC_CORE_DEFAULT_BUILD_REQUIREMENT:
        return (MAC_CORE_DEFAULT_BUILD_REQUIREMENT,)
    return (developer_id_requirement, MAC_CORE_DEFAULT_BUILD_REQUIREMENT)


def verify_framework_xray_codesign(
    version_dir,
    binary,
    requirements=None,
    *,
    codesign_bin="/usr/bin/codesign",
):
    if requirements is not None and isinstance(requirements, (str, bytes)):
        raise ValueError("Bundled macOS Xray has no authenticated signing provenance")
    codesign_path = Path(codesign_bin)
    if not codesign_path.is_absolute() or not codesign_path.is_file():
        raise ValueError("Bundled macOS Xray has no authenticated signing provenance")
    versions_dir = version_dir.parent
    framework_dir = versions_dir.parent
    if (versions_dir.name != "Versions" or versions_dir.is_symlink() or
            not framework_dir.name.endswith(".framework") or
            framework_dir.is_symlink() or not framework_dir.is_dir()):
        raise ValueError("Invalid bundled macOS Xray path")
    if requirements is None:
        requirements = default_build_signing_requirements(ROOT)
    for requirement in requirements:
        if not isinstance(requirement, str) or not requirement:
            continue
        ok = True
        for target in (binary, framework_dir):
            # Fixed codesign verification with explicit argument arrays; shell disabled.
            # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args
            result = subprocess.run(  # nosec B603
                [str(codesign_path), "--verify", "--deep", "--strict",
                 "--test-requirement", requirement, str(target)],
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            if result.returncode != 0:
                ok = False
                break
        if ok:
            return
    raise ValueError("Bundled macOS Xray has no authenticated signing provenance")


def discover_framework_xray_helpers(bundle):
    contents = bundle / "Contents"
    if contents.is_symlink() or not contents.is_dir():
        return []
    frameworks_dir = contents / "Frameworks"
    admitted_versions = set()
    entries = []
    if frameworks_dir.is_symlink():
        raise ValueError("Invalid bundled macOS Xray path")
    if frameworks_dir.is_dir():
        for framework in sorted(frameworks_dir.iterdir()):
            if not framework.name.endswith(".framework"):
                continue
            if framework.is_symlink() or not framework.is_dir():
                raise ValueError("Invalid bundled macOS Xray path")
            versions_dir = framework / "Versions"
            if versions_dir.is_symlink():
                raise ValueError("Invalid bundled macOS Xray path")
            if not versions_dir.is_dir():
                continue
            for version_dir in sorted(versions_dir.iterdir()):
                if version_dir.name == "Current" and version_dir.is_symlink():
                    continue
                if version_dir.is_symlink() or not version_dir.is_dir():
                    raise ValueError("Invalid bundled macOS Xray path")
                helpers_dir = version_dir / "Helpers"
                resources_dir = version_dir / "Resources"
                core_dir = resources_dir / "AegisAccessCore"
                binary = helpers_dir / "xray"
                manifest = core_dir / "core-manifest.json"
                for candidate in (helpers_dir, resources_dir, core_dir, binary, manifest):
                    if candidate.is_symlink():
                        raise ValueError("Invalid bundled macOS Xray path")
                has_core_files = binary.exists() or manifest.exists() or core_dir.exists()
                if not has_core_files:
                    continue
                if not binary.is_file():
                    raise ValueError("Invalid bundled macOS Xray path")
                admitted_versions.add(version_dir.resolve())
                entries.append((version_dir, binary, manifest))
    # Reject any misplaced Helpers/xray or AegisAccessCore outside an admitted
    # Framework version directory so packaging cannot omit notices or signing.
    for dirpath, dirnames, filenames in os.walk(contents, followlinks=False):
        current = Path(dirpath)
        kept = []
        for name in dirnames:
            child = current / name
            if child.is_symlink():
                if name in ("AegisAccessCore", "AegisAlphaAccess"):
                    raise ValueError("Invalid bundled macOS Xray path")
                continue
            kept.append(name)
            if name == "AegisAccessCore" and child.parent.parent.resolve() not in admitted_versions:
                raise ValueError("Invalid bundled macOS Xray path")
        dirnames[:] = kept
        for name in filenames:
            if name == "xray" and current.name == "Helpers":
                if current.parent.resolve() not in admitted_versions:
                    raise ValueError("Invalid bundled macOS Xray path")
    return entries


def verify_framework_xray_helper(
    version_dir,
    binary,
    manifest_path,
    expected_source_sha256,
    *,
    allow_signed=False,
    require_manifest=False,
    signed_provenance_verifier=None,
):
    for candidate in (version_dir, version_dir / "Helpers", binary,
                      version_dir / "Resources", version_dir / "Resources/AegisAccessCore",
                      manifest_path):
        if candidate.is_symlink():
            raise ValueError("Invalid bundled macOS Xray path")
    if not binary.is_file():
        raise ValueError("Invalid bundled macOS Xray path")
    payload = binary.read_bytes()
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if actual_sha256 == expected_source_sha256:
        if manifest_path.exists():
            if not manifest_path.is_file():
                raise ValueError("Invalid bundled macOS Xray path")
            _validate_framework_xray_manifest(
                manifest_path, actual_sha256, expected_source_sha256, require_source_field=False
            )
        elif require_manifest:
            raise ValueError("Missing sealed runtime manifest for bundled Helpers/xray")
        return actual_sha256
    if not allow_signed:
        raise ValueError("Bundled macOS Xray has no matching license and source record")
    if not has_macho_code_signature(payload) or not manifest_path.is_file():
        raise ValueError("Bundled macOS Xray has no matching license and source record")
    _validate_framework_xray_manifest(
        manifest_path, actual_sha256, expected_source_sha256, require_source_field=True
    )
    verifier = signed_provenance_verifier or verify_framework_xray_codesign
    verifier(version_dir, binary)
    return actual_sha256


def seal_framework_xray_manifest(version_dir, expected_source_sha256):
    helpers_dir = version_dir / "Helpers"
    binary = helpers_dir / "xray"
    resources_dir = version_dir / "Resources"
    core_dir = resources_dir / "AegisAccessCore"
    manifest_path = core_dir / "core-manifest.json"
    for candidate in (version_dir, helpers_dir, binary, resources_dir, core_dir, manifest_path):
        if candidate.is_symlink():
            raise ValueError("Invalid bundled macOS Xray path")
    if not binary.is_file():
        raise ValueError("Invalid bundled macOS Xray path")
    payload = binary.read_bytes()
    if not has_macho_code_signature(payload):
        raise ValueError("Bundled macOS Xray helper is not a signed Mach-O executable")
    signed_sha256 = hashlib.sha256(payload).hexdigest()
    resources_dir.mkdir(exist_ok=True)
    core_dir.mkdir(exist_ok=True)
    manifest = {
        "schemaVersion": 2,
        "binaryRelativePath": MAC_CORE_HELPER_REL,
        "binarySha256": signed_sha256,
        "sourceArtifactSha256": expected_source_sha256,
        "exclusiveLoopbackTcp": True,
        "parentExitWatch": True,
        "parentHeldListenerLease": True,
        "systemAllocatedTcpPort": True,
        "localHttpNoAuth": True,
        "localSocks5NoAuth": True,
    }
    manifest_path.write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return manifest_path


def bundled_macos_xray(bundle, root, *, allow_signed=False, signed_provenance_verifier=None):
    assets = list((bundle / "Contents").rglob("AegisAlphaAccess"))
    framework_helpers = discover_framework_xray_helpers(bundle)
    if not assets and not framework_helpers:
        return False
    lock = json.loads(read(root, MAC_CORE_LOCK))
    expected_sha256 = lock["artifact"]["sha256"]
    for directory in assets:
        binary = directory / "xray"
        if directory.is_symlink() or binary.is_symlink() or not binary.is_file():
            raise ValueError("Invalid bundled macOS Xray path")
        if hashlib.sha256(binary.read_bytes()).hexdigest() != expected_sha256:
            raise ValueError("Bundled macOS Xray has no matching license and source record")
    for version_dir, binary, manifest_path in framework_helpers:
        verify_framework_xray_helper(
            version_dir,
            binary,
            manifest_path,
            expected_sha256,
            allow_signed=allow_signed,
            signed_provenance_verifier=signed_provenance_verifier,
        )
    return True


def install_macos(
    bundle,
    root=ROOT,
    *,
    verified_product=False,
    allow_signed_xray=False,
    signed_provenance_verifier=None,
    source_binding=None,
    source_commit=None,
    source_dirty=False,
    component_build=None,
    component_ffmpeg=None,
    official_build=None,
    generate_about_credits=None,
):
    if source_binding is not None and not isinstance(source_binding, VerifiedSourceBinding):
        raise ValueError("source_binding must be a VerifiedSourceBinding from verify_github_actions_checkout_repository")
    if source_commit is not None:
        validate_source_commit(source_commit)
    if not isinstance(source_dirty, bool):
        raise ValueError("source_dirty must be a boolean")
    if source_binding is not None:
        if source_commit is not None and source_binding.commit != source_commit:
            raise ValueError("source_binding commit does not match source_commit")
        if source_binding.root != Path(root).resolve():
            raise ValueError("source_binding checkout does not match product root")
        _verify_checkout_state(
            source_binding.root,
            source_binding.commit,
            source_binding.repository,
            require_clean=not source_dirty,
            runner=source_binding._runner,
        )
        source_repository = source_binding.repository
        source_commit = source_binding.commit
    else:
        source_repository = None
    if component_build is not None and not isinstance(component_build, bool):
        raise ValueError("component_build must be a boolean or None")
    for flag_name, flag_value in (
        ("component_ffmpeg", component_ffmpeg),
        ("official_build", official_build),
        ("generate_about_credits", generate_about_credits),
    ):
        _validate_gn_bool_state(flag_name, flag_value)
    if bundle.is_symlink():
        raise ValueError("Symlink in staged macOS application path")
    # macOS temporary directories may have the system /var -> /private/var alias.
    # Resolve the chosen bundle, then reject symlinks inside that bundle.
    bundle = bundle.resolve()
    directory = bundle / "Contents/Resources"
    output = directory / "AegisThirdPartyNotices.txt"
    source_output = directory / "AegisLibtorrentRouteSource.txt"
    for path in [output, source_output, directory, bundle / "Contents"]:
        if path.is_symlink():
            raise ValueError(f"Symlink in bundle notice path: {path}")
    if not bundle.is_dir():
        raise ValueError("Missing staged macOS application")
    has_xray = bundled_macos_xray(
        bundle,
        root,
        allow_signed=allow_signed_xray,
        signed_provenance_verifier=signed_provenance_verifier,
    )
    base = read(root, MAC_OUTPUT)
    if not verified_product and render("macos", root) != base:
        raise ValueError("Stale generated macOS notices at the product revision")
    prefixed_base = b"\n" + base
    normalized_base = b"\n" + base.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if any(marker in normalized_base for marker in FORBIDDEN_BASE_PROVENANCE_MARKERS):
        raise ValueError("Product checkout macOS notices must not already contain a build provenance section")
    if verified_product:
        delimiter = b"\n" + b"=" * 72 + b"\n"
        sections = [part.rstrip() for part in prefixed_base.split(delimiter)
                    if part.startswith(b"FFmpeg (Chromium media library)")]
        expected = macos_ffmpeg_section(ROOT).encode().removeprefix(delimiter).rstrip()
        if sections != [expected]:
            raise ValueError("Product checkout macOS notices are missing required FFmpeg LGPL v2.1 disclosures")
    validate_macos_codec_preset(root)
    contents = base
    if has_xray:
        runtime_root = root
        inventory = root / ACCESS / "go-runtime.json"
        if verified_product and not inventory.exists() and not inventory.is_symlink():
            if read(root, MAC_CORE_LOCK) != read(ROOT, MAC_CORE_LOCK):
                raise ValueError("Bundled macOS Xray has no matching license and source record")
            runtime_root = ROOT
        contents += ("\n" + render_access_runtime("macos", runtime_root)).encode("utf-8")
    has_provenance = (
        source_repository is not None
        or source_commit is not None
        or source_dirty
        or component_build is not None
        or component_ffmpeg is not None
        or official_build is not None
        or generate_about_credits is not None
    )
    if has_provenance:
        separator = b"\n" if contents.endswith(b"\n") else b"\n\n"
        contents += separator + render_macos_provenance(
            source_binding=source_binding,
            source_commit=source_commit,
            source_dirty=source_dirty,
            component_build=component_build,
            component_ffmpeg=component_ffmpeg,
            official_build=official_build,
            generate_about_credits=generate_about_credits,
        ).encode("utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    output.write_bytes(contents)
    source_output.write_bytes(read(root, "apps/browser/overlay/third_party/aegis_libtorrent/UPSTREAM_ROUTE_H.txt"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["generate", "check", "install-macos", "verify-ipa", "android-runtime"])
    parser.add_argument("artifact", type=Path, nargs="?")
    parser.add_argument("--allow-signed-xray", action="store_true",
                        help="Accept a previously signed Helpers/xray after codesign provenance verification")
    parser.add_argument("--signing-identity", default=None,
                        help="40-hex leaf certificate SHA-1 fingerprint for --allow-signed-xray")
    parser.add_argument("--signing-team", default=None,
                        help="10-character Apple Team ID for --allow-signed-xray")
    parser.add_argument("--source-repository", default=None,
                        help="GitHub owner/repo slug that produced the packaged macOS build")
    parser.add_argument("--source-commit", default=None,
                        help="40-hex lowercase Git commit SHA that produced the packaged macOS build")
    parser.add_argument("--source-dirty", action="store_true",
                        help="Mark the packaged macOS build as coming from a dirty working tree")
    parser.add_argument("--component-build", action="store_true",
                        help="Record is_component_build = true (developer-only layout)")
    parser.add_argument("--non-component-build", action="store_true",
                        help="Record is_component_build = false (self-contained layout)")
    parser.add_argument("--gn-args", type=Path, default=None,
                        help="Path to the build's args.gn file to record official/credits/component flags")
    args = parser.parse_intermixed_args(argv)
    if args.operation != "install-macos" and (
        args.allow_signed_xray or args.signing_identity is not None or args.signing_team is not None
        or args.source_repository is not None or args.source_commit is not None or args.source_dirty
        or args.component_build or args.non_component_build or args.gn_args is not None
    ):
        parser.error("install-macos options are only valid with install-macos")
    if args.component_build and args.non_component_build:
        parser.error("--component-build and --non-component-build are mutually exclusive")
    if (args.signing_identity is None) != (args.signing_team is None):
        parser.error("--signing-identity and --signing-team must be provided together")
    if args.signing_identity is not None and not args.allow_signed_xray:
        parser.error("--signing-identity and --signing-team require --allow-signed-xray")
    if args.operation == "generate":
        for platform, path in [("ios", IOS_OUTPUT), ("macos", MAC_OUTPUT)]:
            (ROOT / path).write_bytes(render(platform))
    elif args.operation == "check":
        check_outputs()
    elif args.artifact is None:
        parser.error("artifact is required")
    elif args.operation == "android-runtime":
        build_info = json.loads(args.artifact.read_bytes())
        sys.stdout.write(render_access_runtime("android", build_info=build_info))
        return
    elif args.operation == "install-macos":
        verifier = None
        if args.allow_signed_xray and args.signing_identity is not None:
            requirement = build_signing_requirement(args.signing_identity, args.signing_team)
            verifier = lambda version_dir, binary: verify_framework_xray_codesign(
                version_dir, binary, (requirement,)
            )
        component_build = True if args.component_build else (False if args.non_component_build else None)
        component_ffmpeg = None
        official_build = None
        generate_about_credits = None
        if args.gn_args is not None:
            if args.gn_args.is_symlink() or not args.gn_args.is_file():
                raise ValueError(f"Invalid GN args file: {args.gn_args}")
            gn_component = read_gn_bool_state(args.gn_args, "is_component_build")
            if isinstance(gn_component, bool) and component_build is not None and component_build != gn_component:
                raise ValueError("Conflicting component-build flag and GN args")
            if gn_component == "unknown":
                component_build = None
            elif component_build is None and isinstance(gn_component, bool):
                component_build = gn_component
            component_ffmpeg = read_gn_bool_state(args.gn_args, "is_component_ffmpeg")
            official_build = read_gn_bool_state(args.gn_args, "is_official_build")
            generate_about_credits = read_gn_bool_state(args.gn_args, "generate_about_credits")
        source_binding = None
        if args.source_repository is not None:
            if args.source_commit is None:
                raise ValueError("--source-repository requires --source-commit")
            source_binding = verify_github_actions_checkout_repository(
                ROOT, args.source_commit, args.source_repository, os.environ, expected_root=ROOT,
            )
        install_macos(
            args.artifact,
            ROOT,
            allow_signed_xray=args.allow_signed_xray,
            signed_provenance_verifier=verifier,
            source_binding=source_binding,
            source_commit=args.source_commit,
            source_dirty=args.source_dirty,
            component_build=component_build,
            component_ffmpeg=component_ffmpeg,
            official_build=official_build,
            generate_about_credits=generate_about_credits,
        )
    else:
        with zipfile.ZipFile(args.artifact) as archive:
            verify_ipa(archive)
    print("Aegis third-party notice check passed (not full release acceptance)")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        sys.exit(str(error))
