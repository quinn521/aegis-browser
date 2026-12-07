#!/usr/bin/env python3
"""Build the pinned macOS Access owned core and write its DEV runtime manifest."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess  # nosec B404 - only git and go are launched using argument lists.
import sys
import tempfile


ROOT = Path(__file__).resolve().parent


def verify_digest(path, expected):
    with path.open("rb") as source:
        actual = hashlib.file_digest(source, "sha256").hexdigest()
    require(actual == expected, f"{path.name} SHA-256 mismatch ({actual})")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run_tool(tool, *args, cwd=None, env=None, capture=False):
    require(tool in {"git", "go"}, "Unsupported build tool")
    search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    executable = shutil.which(tool, path=search)
    require(executable is not None, f"Cannot locate {tool} on the toolchain PATH")
    # The build selects the tool and its flags. Paths are separate arguments.
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args
    result = subprocess.run([executable, *args], shell=False, check=True,  # nosec B603
                            cwd=cwd, env=env, stdout=subprocess.PIPE if capture else None,
                            text=True)
    if capture:
        return result.stdout.strip()


def prepare(output, local_source):
    lock = json.loads((ROOT / "owned-core-lock.json").read_text())
    require(lock["schemaVersion"] == 1, "Unsupported owned-core lock version")
    source = lock["source"]
    for patch in lock["patches"]:
        verify_digest(ROOT / patch["path"], patch["sha256"])

    go_version = "go" + lock["toolchain"]["go"]
    build = lock["build"]
    go_env = dict(os.environ, GOTOOLCHAIN=go_version, GOENV="off", GOFLAGS="",
                  GOEXPERIMENT="", GOWORK="off", GOOS=build["goos"], GOARCH=build["goarch"],
                  GOARM64="v8.0", GOFIPS140=build["gofips140"], CGO_ENABLED="0")
    go_env.pop("GOROOT", None)
    version = run_tool("go", "env", "GOVERSION", env=go_env, capture=True)
    require(version == go_version, f"Expected {go_version}, got {version}")

    output.mkdir(parents=True)
    binary = output / "xray"
    with tempfile.TemporaryDirectory(prefix="xray-build-", dir=output) as work:
        repo = Path(work) / "source"
        upstream = str(local_source) if local_source is not None else source["repository"]
        run_tool("git", "clone", "--no-local", "--depth", "1", "--branch",
                 source["tag"], "--no-checkout", "--", upstream, repo)
        ref = "refs/tags/" + source["tag"]
        commit, tree = run_tool(
            "git", "rev-parse", ref + "^{commit}", ref + "^{tree}", cwd=repo, capture=True
        ).splitlines()
        require(commit == source["commit"], f"Xray tag commit mismatch ({commit})")
        require(tree == source["tree"], f"Xray source tree mismatch ({tree})")
        run_tool("git", "-c", "advice.detachedHead=false", "checkout", "--detach",
                 commit, cwd=repo)
        for patch in lock["patches"]:
            run_tool("git", "apply", "--index", "--whitespace=error",
                     ROOT / patch["path"], cwd=repo)
        tree = run_tool("git", "write-tree", cwd=repo, capture=True)
        require(tree == lock["patchedTree"], f"Patched Xray tree mismatch ({tree})")
        for path, digest in lock["goModules"].items():
            verify_digest(repo / path, digest)
        run_tool("go", "mod", "verify", cwd=repo, env=go_env)
        built = Path(work) / "xray"
        run_tool("go", "build", "-mod=readonly", "-tags=" + build["tags"],
                 "-trimpath", "-buildvcs=false", "-ldflags=" + build["ldflags"],
                 "-o", built, "./main", cwd=repo, env=go_env)
        verify_digest(built, lock["artifact"]["sha256"])
        require(built.stat().st_size == lock["artifact"]["bytes"], "Xray size mismatch")
        built.rename(binary)

    manifest = {
        "schemaVersion": 2,
        "binaryPath": str(binary),
        "binarySha256": lock["artifact"]["sha256"],
        "sourceArtifactSha256": lock["artifact"]["sha256"],
        "exclusiveLoopbackTcp": True,
        "parentExitWatch": True,
        "parentHeldListenerLease": True,
        "systemAllocatedTcpPort": True,
        "localHttpNoAuth": True,
        "localSocks5NoAuth": True,
    }
    manifest_path = output / "core-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(manifest_path)


def find_framework_version_dirs(app_bundle):
    require(app_bundle.is_dir() and not app_bundle.is_symlink() and app_bundle.name.endswith(".app"),
            "Expected a real .app bundle directory")
    contents = app_bundle / "Contents"
    frameworks_dir = contents / "Frameworks"
    for entry in (contents, frameworks_dir):
        require(entry.is_dir() and not entry.is_symlink(), f"Invalid bundle directory: {entry}")
    frameworks = [p for p in sorted(frameworks_dir.iterdir())
                  if p.name.endswith(".framework") and p.is_dir() and not p.is_symlink()]
    require(len(frameworks) == 1, "Expected exactly one real Framework bundle in Contents/Frameworks")
    versions_dir = frameworks[0] / "Versions"
    require(versions_dir.is_dir() and not versions_dir.is_symlink(), "Missing real Framework Versions directory")
    versions = [p for p in sorted(versions_dir.iterdir())
                if p.name != "Current" and p.is_dir() and not p.is_symlink()]
    require(len(versions) == 1, "Expected exactly one real Framework version directory")
    return versions


def stage_into_bundle(binary_path, app_bundle):
    lock = json.loads((ROOT / "owned-core-lock.json").read_text())
    require(lock["schemaVersion"] == 1, "Unsupported owned-core lock version")
    require(binary_path.is_file() and not binary_path.is_symlink(), "Core binary must be a regular file")
    expected_sha256 = lock["artifact"]["sha256"]
    verify_digest(binary_path, expected_sha256)
    require(binary_path.stat().st_size == lock["artifact"]["bytes"], "Xray size mismatch")
    payload = binary_path.read_bytes()

    version_dir = find_framework_version_dirs(app_bundle)[0]
    helpers_dir = version_dir / "Helpers"
    resources_dir = version_dir / "Resources"
    core_dir = resources_dir / "AegisAccessCore"
    for directory in (helpers_dir, resources_dir, core_dir):
        require(not directory.is_symlink(), f"Refusing symlink in Framework layout: {directory}")
    helpers_dir.mkdir(exist_ok=True)
    resources_dir.mkdir(exist_ok=True)
    core_dir.mkdir(exist_ok=True)

    target_binary = helpers_dir / "xray"
    manifest_path = core_dir / "core-manifest.json"
    for target in (target_binary, manifest_path):
        require(not target.is_symlink(), f"Refusing symlink target in Framework layout: {target}")

    with tempfile.NamedTemporaryFile(dir=helpers_dir, prefix=".xray-", delete=False) as staged:
        temp_binary = Path(staged.name)
        staged.write(payload)
    os.chmod(temp_binary, 0o755)
    os.replace(temp_binary, target_binary)

    manifest = {
        "schemaVersion": 2,
        "binaryRelativePath": "Helpers/xray",
        "binarySha256": expected_sha256,
        "sourceArtifactSha256": expected_sha256,
        "exclusiveLoopbackTcp": True,
        "parentExitWatch": True,
        "parentHeldListenerLease": True,
        "systemAllocatedTcpPort": True,
        "localHttpNoAuth": True,
        "localSocks5NoAuth": True,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=core_dir, prefix=".manifest-", delete=False) as staged_manifest:
        temp_manifest = Path(staged_manifest.name)
        staged_manifest.write(manifest_bytes)
    os.chmod(temp_manifest, 0o644)
    os.replace(temp_manifest, manifest_path)
    print(manifest_path)
    return manifest_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, help="New directory for the verified core")
    parser.add_argument("--source", type=Path, help="Use a local clone of Xray-core")
    parser.add_argument("--stage-app", type=Path, help="Stage a lock-verified xray binary into a macOS .app bundle")
    parser.add_argument("--binary", type=Path, help="Verified xray binary for --stage-app")
    args = parser.parse_args()
    try:
        if args.stage_app is not None:
            require(args.output is None and args.source is None and args.binary is not None,
                    "--stage-app requires --binary and cannot be combined with positional output or --source")
            stage_into_bundle(args.binary.resolve(), args.stage_app.resolve())
        else:
            require(args.output is not None and args.binary is None,
                    "Specify a new output directory or use --stage-app with --binary")
            prepare(args.output.resolve(), args.source.resolve() if args.source else None)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Preparing macOS Access owned core failed: {error}")


if __name__ == "__main__":
    main()
