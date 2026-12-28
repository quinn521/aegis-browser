#!/usr/bin/env bash
# Package an existing Mac .app as an unnotarized internal DMG.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

VERSION="${1:-0.8.0}"
ARCH="${2:-arm64}"
if [[ "$ARCH" != arm64 ]]; then
  printf 'This release runner/build supports arm64 only.\n' >&2
  exit 2
fi
if [[ -n "${GITHUB_REPOSITORY:-}" && "${GITHUB_REPOSITORY}" != gcsagroup/aegis-browser ]]; then
  printf 'macOS internal DMG is limited to canonical upstream.\n' >&2
  exit 2
fi

is_mac_app() {
  local candidate="$1"
  [[ -d "$candidate/Contents/MacOS" && -f "$candidate/Contents/Info.plist" && ! -L "$candidate" ]]
}

find_app() {
  local root candidate
  local roots=()
  local names=('Aegis Browser.app' 'GCSA Aegis.app' 'GCSA-aegis.app' 'Aegis.app')
  [[ -n "${AEGIS_MACOS_APP_ROOT:-}" ]] && roots+=("$AEGIS_MACOS_APP_ROOT")
  roots+=(
    "$HOME/Projects/GCSA-aegis-build/macos/src/out/AegisRelease"
    "$HOME/Projects/GCSA-aegis-build/macos/src/out/Aegis"
    "$HOME/src/aegis-browser/src/out/AegisRelease"
    "$HOME/src/aegis-browser/src/out/Aegis"
    "/Volumes/CI/Git/gsca/aegis-browser/src/out/AegisRelease"
    "/Volumes/CI/Git/gsca/aegis-browser/src/out/Aegis"
  )
  for root in "${roots[@]}"; do
    [[ -d "$root" ]] || continue
    for candidate in "${names[@]}"; do
      if is_mac_app "$root/$candidate"; then
        printf '%s\n' "$root/$candidate"
        return 0
      fi
    done
  done
  roots+=(
    "$HOME/Projects"
    "$HOME/src"
    "$HOME/Developer"
    "/Volumes/CI"
    "/Volumes/ExternalSSD"
    "/Volumes/CI/Codex"
  )
  local name
  for name in "${names[@]}"; do
    for root in "${roots[@]}"; do
      [[ -d "$root" ]] || continue
      while IFS= read -r candidate; do
        if is_mac_app "$candidate"; then
          printf '%s\n' "$candidate"
          return 0
        fi
      done < <(find "$root" -maxdepth 8 -name "$name" -type d -prune 2>/dev/null | head -n 5)
    done
  done
  return 1
}

APP="$(find_app || true)"
if [[ -z "$APP" ]]; then
  printf 'No Aegis Browser.app with Contents/MacOS under the Mac release output. Refusing to invent a DMG.\n' >&2
  report_roots=(
    "${AEGIS_MACOS_APP_ROOT:-}"
    "$HOME/Projects/GCSA-aegis-build/macos/src/out/AegisRelease"
    "$HOME/Projects/GCSA-aegis-build/macos/src/out/Aegis"
    "$HOME/src/aegis-browser/src/out/AegisRelease"
    "$HOME/src/aegis-browser/src/out/Aegis"
    "/Volumes/CI/Git/gsca/aegis-browser/src/out/AegisRelease"
    "/Volumes/CI/Git/gsca/aegis-browser/src/out/Aegis"
  )
  for root in "${report_roots[@]}"; do
    [[ -n "$root" ]] || continue
    if [[ ! -d "$root" ]]; then
      printf 'missing %s\n' "$root" >&2
      continue
    fi
    printf 'exists %s\n' "$root" >&2
    for name in "Aegis Browser.app" "GCSA Aegis.app" "GCSA-aegis.app" "Aegis.app"; do
      if [[ -d "$root/$name" ]]; then
        if [[ -d "$root/$name/Contents/MacOS" && ! -L "$root/$name" ]]; then
          printf 'present %s/%s Contents/MacOS=yes\n' "$root" "$name" >&2
        else
          printf 'present %s/%s Contents/MacOS=no\n' "$root" "$name" >&2
        fi
      fi
    done
    if [[ -d "$root/src/out" ]]; then
      printf 'out %s/src/out\n' "$root" >&2
      find "$root/src/out" -maxdepth 2 \( -name '*.app' -o -type d \) -print 2>/dev/null | head -n 40 >&2
    fi
  done
  for root in \
    "$HOME/Projects" \
    "$HOME/Projects/GCSA-aegis-build" \
    "$HOME/Projects/GCSA-aegis-build/macos" \
    "/Volumes/CI" \
    "/Volumes/CI/Git" \
    "/Volumes/CI/Git/gsca" \
    "/Volumes/CI/Git/gsca/aegis-browser" \
    "/Volumes/CI/Codex"
  do
    if [[ -d "$root" ]]; then
      printf 'exists %s\n' "$root" >&2
    else
      printf 'missing %s\n' "$root" >&2
    fi
  done
  exit 3
fi

APP_ROOT="$(cd "$(dirname "$APP")" && pwd -P)"
APP="$(cd "$(dirname "$APP")" && pwd -P)/$(basename "$APP")"
OUTPUT="${MACOS_OUTPUT_DIR:-${RUNNER_TEMP:-/tmp}/aegis-macos-internal-${VERSION}-$$}"
if [[ -e "$OUTPUT" || -L "$OUTPUT" ]]; then
  printf 'Refusing to overwrite existing package output: %s\n' "$OUTPUT" >&2
  exit 2
fi

caller_github_actions="${GITHUB_ACTIONS:-}"
if [[ -z "${GITHUB_REPOSITORY:-}" || -z "${GITHUB_EVENT_NAME:-}" || -z "${GITHUB_SHA:-}" ]]; then
  # Local defaults must never masquerade as verified GitHub Actions metadata.
  export AEGIS_SYNTHETIC_GITHUB_ENV=1
  unset GITHUB_ACTIONS
fi
export GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-}"
export GITHUB_EVENT_NAME="${GITHUB_EVENT_NAME:-workflow_dispatch}"
export GITHUB_SHA="${GITHUB_SHA:-$(git rev-parse HEAD)}"
export MACOS_OPERATION=package
export MACOS_VERSION="$VERSION"
export MACOS_ARCH="$ARCH"
export MACOS_APP_PATH="$APP"
export AEGIS_MACOS_APP_ROOT="$APP_ROOT"
export MACOS_ACTUAL_ARCH="$(uname -m)"
export MACOS_OUTPUT_DIR="$OUTPUT"
# Only non-Actions local internal drills default to ad-hoc. Any GitHub Actions
# environment (even with incomplete or synthetic-marked metadata) keeps
# developer-id so downstream provenance verification fails closed instead of
# silently downgrading; callers must pass MACOS_SIGNING_MODE=ad-hoc explicitly.
in_actions=0
if [[ "$caller_github_actions" == true || -n "${GITHUB_RUN_ID:-}" || -n "${GITHUB_RUN_ATTEMPT:-}" || \
      -n "${GITHUB_WORKFLOW:-}" || -n "${GITHUB_WORKFLOW_REF:-}" || -n "${GITHUB_JOB:-}" || \
      -n "${GITHUB_EVENT_PATH:-}" || -n "${GITHUB_REPOSITORY_ID:-}" || \
      "${RUNNER_ENVIRONMENT:-}" == github-hosted || "${RUNNER_ENVIRONMENT:-}" == self-hosted ]]; then
  in_actions=1
fi
default_signing=ad-hoc
if [[ "$in_actions" == 1 ]]; then
  default_signing=developer-id
fi
signing="${MACOS_SIGNING_MODE:-$default_signing}"
if [[ "$signing" != ad-hoc && "$signing" != developer-id ]]; then
  printf 'Unsupported DMG signing mode: %s\n' "$signing" >&2
  exit 2
fi
export MACOS_NOTARIZE=false
export MACOS_SIGNING_MODE="$signing"

package_args=(package)
if [[ "$in_actions" == 0 && -z "${GITHUB_REPOSITORY:-}" && "$signing" == ad-hoc ]]; then
  package_args=(package --local-ad-hoc)
fi
python3 scripts/release/macos-dmg.py "${package_args[@]}"
echo "MACOS_INTERNAL_DMG=$OUTPUT"
