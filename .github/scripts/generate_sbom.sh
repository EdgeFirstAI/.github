#!/usr/bin/env bash
# Generate a CycloneDX SBOM and enforce the Au-Zone license policy.
#
# This is the single org-wide copy. Callers pass project identity through
# environment variables; do not fork the script per repository.
#
# Required:
#   PROJECT_NAME          crate / package / application name
# Optional:
#   PROJECT_TYPE          library | application | framework (default: library)
#   VERSION_FILE          file to read version from (default: Cargo.toml)
#   SOURCE_DIRS           directories for scancode (default: src tests)
#   PYTHON_REQUIREMENTS   space-separated requirements files an application's
#                         image installs; the inventory even with a pyproject.toml
#   PYTHON_VERSION        Python the dependency environment is built on, the
#                         one the package or application runs on (default:
#                         uv's choice, or python3)
#   MANIFEST_FILES        unused except documentation
#   SBOM_ALL_FEATURES     true | false: scan the Rust dependency graph with
#                         every Cargo feature on (default: false, the default
#                         features)
#   SBOM_MODE             dependency | full (default: dependency)
#   OUTPUT_DIR            default: sbom
#   NOTICE_FILE           default: NOTICE
#   NOTICE_CHECK          fail | warn: what a NOTICE that does not name every
#                         component does; warn prints a GitHub warning and
#                         exits 0 (default: fail). A missing or malformed
#                         NOTICE fails in both.
#   SCRIPT_DIR            directory containing the sibling Python policy scripts
#   LICENSE_APPROVALS_FILE  proprietary component approvals (default:
#                         .github/license-approvals.json when present)
#   UV_INDEX_CODEARTIFACT_PASSWORD  set by the codeartifact-login action; with
#                         uv.lock, the dependency environment is synced from
#                         the lock so packages pinned to that index resolve
#
# Policy version: 2.4 (2026-11-05)

set -euo pipefail

PROJECT_NAME="${PROJECT_NAME:?PROJECT_NAME is required}"
PROJECT_TYPE="${PROJECT_TYPE:-library}"
VERSION_FILE="${VERSION_FILE:-Cargo.toml}"
SOURCE_DIRS="${SOURCE_DIRS:-src tests}"
SBOM_MODE="${SBOM_MODE:-dependency}"
OUTPUT_DIR="${OUTPUT_DIR:-sbom}"
NOTICE_FILE="${NOTICE_FILE:-NOTICE}"
NOTICE_CHECK="${NOTICE_CHECK:-fail}"
SBOM_ALL_FEATURES="${SBOM_ALL_FEATURES:-false}"
SCRIPT_DIR="${SCRIPT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"

case "$NOTICE_CHECK" in
  fail|warn) ;;
  *)
    echo "error: NOTICE_CHECK must be fail or warn, not '${NOTICE_CHECK}'" >&2
    exit 1
    ;;
esac

case "$SBOM_ALL_FEATURES" in
  true|false) ;;
  *)
    echo "error: SBOM_ALL_FEATURES must be true or false, not '${SBOM_ALL_FEATURES}'" >&2
    exit 1
    ;;
esac

mkdir -p "$OUTPUT_DIR"

# Static [project].version of a pyproject.toml, or nothing when it is dynamic.
pyproject_version() {
  python3 - "$1" <<'PY_EOF'
import re
import sys

path = sys.argv[1]
try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11: scan the [project] table
    table, version = None, None
    with open(path, encoding="utf-8") as f:
        for line in f:
            header = re.match(r"\s*\[([^\[\]]+)\]\s*(#.*)?$", line)
            if header:
                table = header.group(1).strip()
            elif table == "project":
                m = re.match(r"""\s*version\s*=\s*(["'])([^"']+)\1""", line)
                if m:
                    version = m.group(2)
                    break
else:
    with open(path, "rb") as f:
        version = tomllib.load(f).get("project", {}).get("version")
print(version if isinstance(version, str) else "")
PY_EOF
}

# Version recorded in a manifest, or nothing when the file is missing or
# holds no static version.
version_from_file() {
  local file="$1"
  [[ -f "$file" ]] || return 0
  case "$file" in
    Cargo.toml|*/Cargo.toml)
      { grep -E '^version\s*=' "$file" || true; } | head -1 | sed 's/.*"\(.*\)".*/\1/'
      ;;
    pyproject.toml|*/pyproject.toml)
      pyproject_version "$file"
      ;;
    VERSION|version)
      tr -d '[:space:]' < "$file"
      ;;
    *)
      { grep -E 'version' "$file" || true; } | head -1 | sed 's/.*"\([0-9][^"]*\)".*/\1/'
      ;;
  esac
}

# The workflows default VERSION_FILE to Cargo.toml. A project without one
# (pure Python), or whose named file has no static version, takes the first
# version the manifests it does have record.
VERSION=""
for candidate in "$VERSION_FILE" Cargo.toml pyproject.toml VERSION; do
  VERSION="$(version_from_file "$candidate")"
  [[ -n "$VERSION" ]] && break
done
VERSION="${VERSION:-unknown}"
echo "=================================================="
echo "SBOM for ${PROJECT_NAME} ${VERSION} (${PROJECT_TYPE}), mode=${SBOM_MODE}"
echo "=================================================="

DEP_SBOM="${OUTPUT_DIR}/sbom-dependencies.json"
SRC_SBOM="${OUTPUT_DIR}/sbom-source.json"
MERGED_SBOM="${OUTPUT_DIR}/sbom.json"

# A fresh environment at $1 for a Python package's dependencies, on
# PYTHON_VERSION when it is set: environment markers and wheel availability
# depend on the interpreter, so the inventory matches the one the code runs on
# only when the versions match. uv fetches a missing interpreter.
new_python_env() {
  local env="$1"
  if command -v uv >/dev/null 2>&1; then
    if [[ -n "${PYTHON_VERSION:-}" ]]; then
      uv venv --quiet --python "$PYTHON_VERSION" "$env"
    else
      uv venv --quiet "$env"
    fi
    return
  fi
  local python=python3
  if [[ -n "${PYTHON_VERSION:-}" ]]; then
    python="python${PYTHON_VERSION}"
  fi
  if ! command -v "$python" >/dev/null 2>&1; then
    echo "error: PYTHON_VERSION=${PYTHON_VERSION} needs uv or $python on PATH" >&2
    exit 1
  fi
  "$python" -m venv "$env"
}

# scancode in venv/, installed on first use at the version sbom-tools caches.
ensure_scancode() {
  # A venv restored from another machine or Python cannot start; rebuild it.
  if [[ -x venv/bin/scancode ]] && ! venv/bin/scancode --version >/dev/null 2>&1; then
    echo "venv/bin/scancode does not run here; reinstalling" >&2
    rm -rf venv
  fi
  if [[ ! -x venv/bin/scancode ]]; then
    echo "installing scancode-toolkit 32.4.1 into venv/" >&2
    python3 -m venv venv >&2
    venv/bin/pip install --quiet --upgrade pip >&2
    venv/bin/pip install --quiet 'scancode-toolkit==32.4.1' 'pluggy==1.6.0' 'click>=8.2,<8.3' >&2
  fi
  echo venv/bin/scancode
}

# Components whose metadata declares no licence the policy can classify get
# the licence scancode detects in their own licence texts, so the policy
# decides on the licence itself, never on a named package. $1 is the Python
# environment the SBOM describes, if any.
detect_licenses() {
  local detect="$SCRIPT_DIR/detect_licenses.py" scancode
  if ! python3 "$detect" "$DEP_SBOM" --has-gaps; then
    return
  fi
  if command -v scancode >/dev/null 2>&1 && [[ ! -x venv/bin/scancode ]]; then
    scancode="$(command -v scancode)"
  else
    scancode="$(ensure_scancode)"
  fi
  python3 "$detect" "$DEP_SBOM" --scancode "$scancode" ${1:+--python "$1"}
}

generate_dependency_sbom() {
  if [[ -f Cargo.toml ]]; then
    if ! cargo cyclonedx -h >/dev/null 2>&1; then
      echo "error: cargo-cyclonedx is required (install via taiki-e/install-action)" >&2
      exit 1
    fi
    # A dependency graph is resolved per target, so a host-only scan cannot see
    # a target-conditional dependency -- the `windows-*` crates are the visible
    # case, and none is reachable from a Linux runner. SBOM_TARGETS asks for the
    # graph of each named triple as well; the literal `all` is cargo-cyclonedx's
    # own value for "every possible target" and is usually what you want, since
    # over-listing a dependency costs nothing and omitting one is the bug.
    #
    # SBOM_EXTRA_MANIFESTS covers packages that `--all` cannot reach because they
    # are excluded from the workspace. Those are frequently the SHIPPED artifacts
    # (a cdylib built as its own standalone package), so leaving them out
    # understates exactly what the SBOM exists to describe.
    #
    # Both default to empty, which reproduces the previous behaviour exactly.
    #
    # A graph is also resolved per feature set, so a dependency behind a
    # feature that is off by default is missing unless SBOM_ALL_FEATURES is
    # true. Nothing is compiled, so features that cannot build together can
    # still be scanned together.
    #
    # Every scan is written under a run-unique --override-filename. cargo-cyclonedx
    # drops one file per package beside its manifest, and a --target run drops
    # another per package per target; they are build residue, usually gitignored,
    # so a working tree accumulates scans from older dependency graphs while
    # `git status` stays clean. Merging whatever is lying about makes the SBOM the
    # union of every graph ever scanned there -- measured in one repository as 360
    # components against 237 on a fresh checkout, carrying versions no current
    # lockfile pinned. Naming this run's output makes provenance structural: the
    # merge takes exactly the files it asked for, with no dependence on mtimes,
    # on a filesystem's timestamp precision, or on clock agreement between the
    # workspace and TMPDIR. Only those files are removed afterwards, so a
    # caller's own residue is left exactly as it was found.
    scan_prefix="ef-sbom-scan-$$-${RANDOM}"
    local feature_args=()
    if [[ "$SBOM_ALL_FEATURES" == true ]]; then
      feature_args=(--all-features)
    fi
    cyclonedx_scan() {
      cargo cyclonedx --format json --override-filename "$scan_prefix" \
        ${feature_args[@]+"${feature_args[@]}"} "$@"
    }
    cyclonedx_scan --all
    for manifest in ${SBOM_EXTRA_MANIFESTS:-}; do
      cyclonedx_scan --manifest-path "$manifest"
    done
    for target in ${SBOM_TARGETS:-}; do
      cyclonedx_scan --all --target "$target" --target-in-filename
      for manifest in ${SBOM_EXTRA_MANIFESTS:-}; do
        cyclonedx_scan --manifest-path "$manifest" --target "$target" --target-in-filename
      done
    done
    python3 - "$DEP_SBOM" "$scan_prefix" "$PROJECT_NAME" "$SCRIPT_DIR" <<'PY'
import json, os, pathlib, sys
out = pathlib.Path(sys.argv[1])
# Exactly the files this run wrote: --override-filename gave them a name nothing
# else in the tree can have. Residue from an older graph is invisible here.
prefix = sys.argv[2]
project_name = sys.argv[3]
sys.path.insert(0, sys.argv[4])
from check_license_policy import FIRST_PARTY_PROPERTY, first_party_roots

# cargo-cyclonedx nests a component for each of a crate's build targets (its lib
# and bins) under the crate, with the crate's bom-ref plus " bin-target-N". They
# describe the crate itself, not a library it bundles, yet the licence and NOTICE
# checks walk nested components as bundled libraries: "<crate> bundles <crate>".
# Whether a target carries the crate's licence depends on the cargo-cyclonedx
# release (0.5.9 omits it, failing every workspace crate), so they are dropped.
def without_targets(component):
    ref = component.get("bom-ref") or ""
    nested = component.get("components")
    if nested:
        kept = [without_targets(c) for c in nested
                if not (ref and (c.get("bom-ref") or "").startswith(ref + " "))]
        component = {k: v for k, v in component.items() if k != "components"}
        if kept:
            component["components"] = kept
    return component

docs = []
for path in sorted(pathlib.Path(".").rglob(f"{prefix}*")):
    if any(part in {"target", "venv", ".venv", "node_modules", "sbom"} for part in path.parts):
        continue
    docs.append(json.loads(path.read_text(encoding="utf-8")))

# The scan roots that are the repository's own packages (first_party_roots says
# which) are marked first-party, which the licence policy and NOTICE's
# third-party list leave out, wherever they appear, including as another
# member's path dependency. Packages are matched on bom-ref, which for a local
# one names its manifest's path; its purl's download_url is relative to the
# scan and differs between appearances, which listed one crate once per scan.
roots = [m for doc in docs for m in [(doc.get("metadata") or {}).get("component")] if m]
first_party = first_party_roots(roots, project_name, os.getcwd())

def mark(component):
    if component.get("bom-ref") in first_party:
        props = [p for p in component.get("properties") or [] if p.get("name") != FIRST_PARTY_PROPERTY]
        component = {**component, "properties": props + [{"name": FIRST_PARTY_PROPERTY, "value": "true"}]}
    return component

components = []
seen = set()
for doc in docs:
    meta = (doc.get("metadata") or {}).get("component")
    for component in (doc.get("components") or []) + ([meta] if meta else []):
        # bom-ref names one package; a local package's purl does not (see above).
        key = component.get("bom-ref") or (component.get("purl") or component.get("name"), component.get("version"))
        if key in seen:
            continue
        seen.add(key)
        components.append(mark(without_targets(component)))
out.parent.mkdir(parents=True, exist_ok=True)
with out.open("w", encoding="utf-8") as handle:
    json.dump({"bomFormat": "CycloneDX", "specVersion": "1.5", "components": components}, handle, indent=2)
    handle.write("\n")
print(f"merged {len(components)} components into {out}")
PY
    find . -name "${scan_prefix}*" -delete
    detect_licenses
  elif [[ -n "${PYTHON_REQUIREMENTS:-}" ]]; then
    # An application whose image runs `pip install -r` on pinned requirements
    # files. They are the inventory even when the application also has a
    # pyproject.toml, since the image installs from them, not from uv.lock.
    # As below, they go into a fresh environment, so the inventory is exactly
    # what the application installs and every component's license is read
    # from its installed metadata. Paths are relative to the repository root.
    local req_args=() req project_args=()
    # shellcheck disable=SC2086
    for req in $PYTHON_REQUIREMENTS; do
      if [[ ! -f "$req" ]]; then
        echo "error: PYTHON_REQUIREMENTS names $req, which does not exist" >&2
        exit 1
      fi
      req_args+=(-r "$req")
    done
    if [[ -f pyproject.toml ]]; then
      project_args=(--pyproject pyproject.toml)
    fi
    py_env="$(mktemp -d)/env"
    if command -v uv >/dev/null 2>&1; then
      new_python_env "$py_env"
      # The image installs these files with pip, which takes each package's
      # best version from every index a file names (--extra-index-url). uv by
      # default takes a package only from the first index that has it, so a
      # file adding, say, the PyTorch wheel index would resolve differently,
      # or not at all, from the image. Resolve as pip does.
      uv pip install --quiet --python "$py_env/bin/python" \
        --index-strategy unsafe-best-match "${req_args[@]}"
      if [[ -f pyproject.toml ]]; then
        uv pip install --quiet --python "$py_env/bin/python" --no-deps .
      fi
      uvx --from 'cyclonedx-bom==7.3.0' cyclonedx-py environment --gather-license-texts \
        --spec-version 1.5 --output-format JSON -o "$DEP_SBOM" "${project_args[@]}" \
        "$py_env/bin/python"
    elif command -v cyclonedx-py >/dev/null 2>&1; then
      new_python_env "$py_env"
      "$py_env/bin/pip" install --quiet "${req_args[@]}"
      if [[ -f pyproject.toml ]]; then
        "$py_env/bin/pip" install --quiet --no-deps .
      fi
      cyclonedx-py environment --gather-license-texts --spec-version 1.5 --output-format JSON \
        -o "$DEP_SBOM" "${project_args[@]}" "$py_env/bin/python"
    else
      echo "error: cyclonedx-py or uv is required for PYTHON_REQUIREMENTS" >&2
      exit 1
    fi
    detect_licenses "$py_env/bin/python"
    rm -rf "$(dirname "$py_env")"
  elif [[ -f pyproject.toml ]]; then
    # What the package depends on, not what CI happens to have installed: the
    # project goes into a fresh environment with its required dependencies
    # only, so optional extras, dev tools and the SBOM tool's own packages
    # stay out of the license check. With uv.lock, the locked versions.
    py_env="$(mktemp -d)/env"
    if command -v uv >/dev/null 2>&1; then
      new_python_env "$py_env"
      if [[ -f uv.lock && -n "${UV_INDEX_CODEARTIFACT_PASSWORD:-}" ]]; then
        # CodeArtifact is configured for this run. Synced from the lock rather
        # than exported to a requirements file: an export drops each package's
        # index, so a package pinned to the codeartifact index through
        # [tool.uv.sources] would be looked up on PyPI instead.
        UV_PROJECT_ENVIRONMENT="$py_env" uv sync --quiet --frozen \
          --no-default-groups --no-install-project --python "$py_env/bin/python"
        uv pip install --quiet --python "$py_env/bin/python" --no-deps .
      elif [[ -f uv.lock ]]; then
        uv export --frozen --no-default-groups --no-emit-project --no-hashes \
          --format requirements-txt -o "${py_env}.requirements.txt"
        uv pip install --quiet --python "$py_env/bin/python" -r "${py_env}.requirements.txt"
        uv pip install --quiet --python "$py_env/bin/python" --no-deps .
      else
        uv pip install --quiet --python "$py_env/bin/python" .
      fi
      uvx --from 'cyclonedx-bom==7.3.0' cyclonedx-py environment --gather-license-texts \
        --spec-version 1.5 --output-format JSON -o "$DEP_SBOM" --pyproject pyproject.toml \
        "$py_env/bin/python"
    elif command -v cyclonedx-py >/dev/null 2>&1; then
      new_python_env "$py_env"
      "$py_env/bin/pip" install --quiet .
      cyclonedx-py environment --gather-license-texts --spec-version 1.5 --output-format JSON \
        -o "$DEP_SBOM" --pyproject pyproject.toml "$py_env/bin/python"
    else
      echo "error: cyclonedx-py or uv is required when pyproject.toml exists" >&2
      exit 1
    fi
    detect_licenses "$py_env/bin/python"
    rm -rf "$(dirname "$py_env")"
  else
    echo '{"bomFormat":"CycloneDX","specVersion":"1.5","components":[]}' > "$DEP_SBOM"
  fi
}

generate_source_sbom() {
  local scancode_bin=""
  if [[ ! -x venv/bin/scancode ]] && command -v scancode >/dev/null 2>&1; then
    scancode_bin="$(command -v scancode)"
  else
    scancode_bin="$(ensure_scancode)"
  fi

  local paths=()
  # shellcheck disable=SC2206
  local dirs=( $SOURCE_DIRS )
  for dir in "${dirs[@]}"; do
    if [[ -d "$dir" ]]; then
      paths+=("$dir")
    fi
  done
  if [[ ${#paths[@]} -eq 0 ]]; then
    paths=(.)
  fi

  # Scan a staged copy of the tracked sources, never the working tree. Given
  # several inputs, scancode scans their common parent -- the repository root
  # -- and filters afterwards, so it first walks everything beneath it: the
  # venv this job installs scancode into, target/, build trees. Its include
  # patterns also match path segments, so `lib`, `src` and `tests` select
  # venv/lib/.../site-packages and scancode's own license corpus. Staging
  # makes the tracked files of SOURCE_DIRS the only thing it can see.
  local scan_root
  scan_root="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/scancode-root.XXXXXX")"
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    # Submodules are listed as paths but are directories; skip them.
    git ls-files -z -- "${paths[@]}" |
      while IFS= read -r -d '' f; do
        if [[ -f "$f" || -L "$f" ]]; then
          printf '%s\0' "$f"
        fi
      done |
      xargs -0 -r cp -P --parents -t "$scan_root" --
  else
    cp -RP --parents -t "$scan_root" -- "${paths[@]}"
  fi
  local staged
  staged="$(find "$scan_root" -type f | wc -l | tr -d ' ')"
  if [[ "$staged" -eq 0 ]]; then
    echo "error: no tracked files under SOURCE_DIRS (${paths[*]})" >&2
    exit 1
  fi
  echo "scancode: ${staged} tracked files from ${paths[*]}"

  # ScanCode 32.4.1's --cyclonedx plugin sets --full-root internally and then
  # conflicts with --strip-root. Native JSON does not.
  local scan_json="${OUTPUT_DIR}/scancode.json"
  "$scancode_bin" \
    --license --copyright --package \
    --json-pp "$scan_json" \
    --processes "${SCANCODE_PROCESSES:-4}" \
    "$scan_root"
  rm -rf "$scan_root"

  python3 "$SCRIPT_DIR/scancode_packages_to_cyclonedx.py" "$scan_json" "$SRC_SBOM"
}

merge_sboms() {
  python3 - "$DEP_SBOM" "$SRC_SBOM" "$MERGED_SBOM" "$PROJECT_NAME" "$VERSION" "$PROJECT_TYPE" "$SCRIPT_DIR" <<'PY'
import json, sys
dep_path, src_path, out_path, name, version, project_type, script_dir = sys.argv[1:8]
sys.path.insert(0, script_dir)
from scancode_packages_to_cyclonedx import merge_identity, source_only

def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {"components": []}

dep = load(dep_path)
src = load(src_path)
dep_components = dep.get("components") or []
components = []
seen = set()
for bom_components in (dep_components, source_only(dep_components, src.get("components") or [])):
    for component in bom_components:
        key = merge_identity(component)
        if key in seen:
            continue
        seen.add(key)
        components.append(component)

doc = {
    "bomFormat": "CycloneDX",
    "specVersion": dep.get("specVersion") or src.get("specVersion") or "1.5",
    "metadata": {
        "component": {"type": project_type, "name": name, "version": version},
    },
    "components": components,
}
with open(out_path, "w", encoding="utf-8") as handle:
    json.dump(doc, handle, indent=2)
    handle.write("\n")
PY
}

generate_dependency_sbom

if [[ "$SBOM_MODE" == "full" ]]; then
  generate_source_sbom
  merge_sboms
else
  if [[ -f "$DEP_SBOM" ]]; then
    cp "$DEP_SBOM" "$MERGED_SBOM"
  else
    echo '{"bomFormat":"CycloneDX","specVersion":"1.5","components":[]}' > "$MERGED_SBOM"
  fi
fi

if [[ ! -f "$MERGED_SBOM" ]]; then
  echo "error: failed to produce $MERGED_SBOM" >&2
  exit 1
fi

python3 - "$MERGED_SBOM" "$PROJECT_NAME" "$VERSION" "$PROJECT_TYPE" <<'PY'
import json, sys
path, name, version, project_type = sys.argv[1:5]
with open(path, encoding="utf-8") as handle:
    doc = json.load(handle)
metadata = doc.setdefault("metadata", {})
component = metadata.setdefault("component", {})
component["name"] = name
component["version"] = version
component["type"] = project_type
with open(path, "w", encoding="utf-8") as handle:
    json.dump(doc, handle, indent=2)
    handle.write("\n")
PY

# The NOTICE this SBOM calls for, written before the checks so it exists when
# one fails: the repository's header kept, every component listed. Commit it
# as NOTICE when the NOTICE check reports names missing.
PROPOSED_NOTICE="${OUTPUT_DIR}/NOTICE"
python3 "$SCRIPT_DIR/generate_notice.py" "$MERGED_SBOM" --notice "$NOTICE_FILE" --output "$PROPOSED_NOTICE"

python3 "$SCRIPT_DIR/check_license_policy.py" "$MERGED_SBOM"
notice_status=0
python3 "$SCRIPT_DIR/validate_notice.py" "$MERGED_SBOM" --notice "$NOTICE_FILE" || notice_status=$?
notice_hint="A NOTICE naming every component is at ${PROPOSED_NOTICE} (in CI, the <upload-name>-notice artifact); review it and commit it as ${NOTICE_FILE}."
if [[ "$notice_status" -eq 3 ]]; then
  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    echo "notice-stale=true" >> "$GITHUB_OUTPUT"
  fi
  if [[ "$NOTICE_CHECK" == warn ]]; then
    echo "::warning title=NOTICE out of date::${NOTICE_FILE} does not name every SBOM component. The release build fails until it does. ${notice_hint}"
  else
    echo "$notice_hint" >&2
    exit 1
  fi
elif [[ "$notice_status" -ne 0 ]]; then
  echo "$notice_hint" >&2
  exit 1
fi

echo "Wrote $MERGED_SBOM"
