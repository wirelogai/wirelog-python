#!/usr/bin/env bash
set -euo pipefail

readonly expected_origin_ssh="git@github.com:wirelogai/wirelog-python.git"
readonly expected_origin_https="https://github.com/wirelogai/wirelog-python.git"
readonly expected_origin_https_short="https://github.com/wirelogai/wirelog-python"
readonly max_file_bytes=$((5 * 1024 * 1024))

usage() {
  cat <<'USAGE'
Usage:
  ./publish.sh
  ./publish.sh --dry-run
  ./publish.sh --testpypi

Environment:
  PYPI_TOKEN     Optional. If set, used as a PyPI API token for upload.
                 Otherwise twine reads ~/.pypirc.

Safety:
  - Runs only at an exact, remotely published vX.Y.Z tag in the standalone
    wirelog-python public mirror.
  - Builds a disposable git archive, never the mutable checkout.
  - Rejects unsafe tree entries and scans both source and extracted artifacts.
  - --dry-run performs all content checks without authenticating or uploading.
USAGE
}

mode="${1:-}"
if [[ "$mode" != "" && "$mode" != "--dry-run" && "$mode" != "--testpypi" ]]; then
  usage
  exit 1
fi

for command in awk git gitleaks sed tar unzip uv; do
  if ! command -v "$command" >/dev/null 2>&1; then
    echo "ERROR: required command is not installed: $command" >&2
    exit 1
  fi
done

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="$(git -C "$script_dir" rev-parse --show-toplevel 2>/dev/null || true)"
if [[ -z "$repo_root" || "$(cd -- "$repo_root" && pwd -P)" != "$script_dir" ]]; then
  echo "ERROR: refusing to publish outside the standalone wirelog-python public mirror" >&2
  exit 1
fi
cd "$repo_root"

origin_url="$(git remote get-url origin 2>/dev/null || true)"
if [[ "$origin_url" != "$expected_origin_ssh" && \
      "$origin_url" != "$expected_origin_https" && \
      "$origin_url" != "$expected_origin_https_short" ]]; then
  echo "ERROR: refusing to publish from unexpected origin: $origin_url" >&2
  exit 1
fi
if [[ -n "$(git status --porcelain --untracked-files=all)" ]]; then
  echo "ERROR: public mirror worktree must be clean" >&2
  exit 1
fi

version="$(sed -n 's/^version = "\([^"]*\)"$/\1/p' pyproject.toml)"
if [[ -z "$version" ]]; then
  echo "ERROR: could not read the package version from pyproject.toml" >&2
  exit 1
fi
release_tag="v${version}"
source_commit="$(git rev-parse HEAD)"
tag_commit="$(git rev-parse --verify "refs/tags/${release_tag}^{commit}" 2>/dev/null || true)"
if [[ "$tag_commit" != "$source_commit" ]]; then
  echo "ERROR: HEAD must be the exact ${release_tag} release tag" >&2
  exit 1
fi
remote_tag_commit="$(git ls-remote origin "refs/tags/${release_tag}^{}" | awk 'NR == 1 {print $1}')"
if [[ -z "$remote_tag_commit" ]]; then
  remote_tag_commit="$(git ls-remote origin "refs/tags/${release_tag}" | awk 'NR == 1 {print $1}')"
fi
if [[ "$remote_tag_commit" != "$source_commit" ]]; then
  echo "ERROR: ${release_tag} is not published unchanged to origin" >&2
  exit 1
fi

inspected_entries=0
while IFS= read -r -d '' entry; do
  inspected_entries=$((inspected_entries + 1))
  metadata="${entry%%$'\t'*}"
  path="${entry#*$'\t'}"
  mode_bits="${metadata%% *}"
  object="${metadata##* }"
  lower_path="$(printf '%s' "$path" | tr '[:upper:]' '[:lower:]')"

  case "$path" in
    ""|/*|../*|*/../*|*/..)
      echo "ERROR: unsafe release path: $path" >&2
      exit 1
      ;;
  esac
  case "$mode_bits" in
    120000|160000)
      echo "ERROR: symlinks and submodules are forbidden in release trees: $path" >&2
      exit 1
      ;;
  esac
  case "/$lower_path" in
    */.env|*/.env.*|*/.npmrc|*/.pypirc|*/.netrc|*/credentials|*/credentials.*|\
    *.pem|*.key|*.p12|*.pfx|*.tfstate|*.tfstate.*|*/id_rsa|*/id_ed25519|*/.ds_store)
      case "/$lower_path" in
        */.env.example|*/.env.sample) ;;
        *)
          echo "ERROR: forbidden release filename: $path" >&2
          exit 1
          ;;
      esac
      ;;
  esac
  size="$(git cat-file -s "$object")"
  if ((size > max_file_bytes)); then
    echo "ERROR: release file exceeds ${max_file_bytes} bytes: $path" >&2
    exit 1
  fi
done < <(git ls-tree -r -z HEAD)
if ((inspected_entries == 0)); then
  echo "ERROR: release tree is empty or could not be inspected" >&2
  exit 1
fi

pypi_token="${PYPI_TOKEN:-}"
unset PYPI_TOKEN TWINE_USERNAME TWINE_PASSWORD

tmp_root="$(mktemp -d "${TMPDIR:-/tmp}/wirelog-python-publish.XXXXXX")"
cleanup() {
  if [[ -n "${tmp_root:-}" && -d "$tmp_root" ]]; then
    rm -rf -- "$tmp_root"
  fi
}
trap cleanup EXIT INT TERM

source_dir="${tmp_root}/source"
artifact_scan_dir="${tmp_root}/artifact-scan"
tools_dir="${tmp_root}/tools"
mkdir -p "$source_dir" "$artifact_scan_dir"
git archive HEAD | tar -x -C "$source_dir"

# Rules inside the snapshot could switch the scan off.
if [[ -n "$(git ls-files '.gitleaks*' '*/.gitleaks*')" ]]; then
  echo "ERROR: the package must not hold gitleaks settings" >&2
  exit 1
fi
cat >"${tmp_root}/gitleaks.toml" <<'RULES'
[extend]
useDefault = true
[[rules]]
id = "wirelog-key"
regex = '''\b(?:(?:sk|ak)_[0-9a-z]{32}|aat_[0-9a-z]{40})\b'''
keywords = ["sk_", "ak_", "aat_"]
RULES
scan() {
  gitleaks dir --no-banner --redact --exit-code 1 --ignore-gitleaks-allow \
    --config "${tmp_root}/gitleaks.toml" "$1"
}

echo "Scanning committed source snapshot..."
scan "$source_dir"

echo "Building source and wheel distributions..."
(
  cd "$source_dir"
  uv build --build-constraints requirements-publish.txt --require-hashes
)
# The upload tool sees the PyPI token, so it comes from the locked list too.
uv venv --quiet "$tools_dir"
uv pip install --quiet --python "${tools_dir}/bin/python" --require-hashes \
  -r "${source_dir}/requirements-publish.txt"
"${tools_dir}/bin/twine" check "$source_dir"/dist/*

artifact_count=0
for artifact in "$source_dir"/dist/*; do
  artifact_count=$((artifact_count + 1))
  artifact_dir="${artifact_scan_dir}/${artifact_count}"
  mkdir -p "$artifact_dir"
  case "$artifact" in
    *.whl)
      unzip -qq "$artifact" -d "$artifact_dir"
      ;;
    *.tar.gz)
      tar -xzf "$artifact" -C "$artifact_dir"
      ;;
    *)
      echo "ERROR: unexpected distribution artifact: $artifact" >&2
      exit 1
      ;;
  esac
done
if ((artifact_count == 0)); then
  echo "ERROR: build produced no distribution artifacts" >&2
  exit 1
fi

echo "Scanning exact extracted distribution contents..."
scan "$artifact_scan_dir"

if [[ "$mode" == "--dry-run" ]]; then
  echo "Dry run complete for ${release_tag}. Skipping authentication and upload."
  exit 0
fi

if [[ -n "$pypi_token" ]]; then
  export TWINE_USERNAME="__token__"
  export TWINE_PASSWORD="$pypi_token"
fi

upload_cmd=("${tools_dir}/bin/twine" upload)
if [[ "$mode" == "--testpypi" ]]; then
  upload_cmd+=(--repository-url "https://test.pypi.org/legacy/")
fi
upload_cmd+=("$source_dir"/dist/*)

echo "Uploading distributions from committed ${release_tag} snapshot..."
"${upload_cmd[@]}"
