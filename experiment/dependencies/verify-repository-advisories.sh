#!/usr/bin/env bash

# Copyright The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Verify that every published repository security advisory that is missing from
# the GitHub Advisory Database, and that may apply to a Go dependency, is tracked
# in hack/advisories-allowlist.json. Scanners that read the database
# (govulncheck, OSV) cannot see these advisories.
# Usage: ./verify-repository-advisories.sh [path/to/kubernetes]

set -euo pipefail

K8S_DIR="${1:-.}"
K8S_DIR="$(cd "$K8S_DIR" && pwd)"
ALLOWLIST_FILE="${K8S_DIR}/hack/advisories-allowlist.json"
[[ -f "$ALLOWLIST_FILE" ]] || { echo "ERROR: ${ALLOWLIST_FILE} not found."; exit 1; }

TOKEN_PATH="/etc/github/token"
DEPSTAT_TOKEN_ARGS=()
if [[ -f "$TOKEN_PATH" ]]; then
  DEPSTAT_TOKEN_ARGS=(--github-token-path "$TOKEN_PATH")
elif [[ -z "${GITHUB_TOKEN:-}" ]]; then
  echo "ERROR: GitHub token required. Place at ${TOKEN_PATH} or set GITHUB_TOKEN."; exit 1
fi

go install github.com/kubernetes-sigs/depstat@latest
JSON_OUTPUT=$(depstat advisories --json --dir="$K8S_DIR" "${DEPSTAT_TOKEN_ARGS[@]}")

# out-of-range and not-a-dependency advisories need no action.
FLAGGED='.advisories[] | select(.status == "in-range" or .status == "below-patched" or .status == "unknown")'

FAILURES=0
while IFS=$'\t' read -r id status url modules; do
  reason=$(jq -r --arg id "$id" '.[$id] // empty' "$ALLOWLIST_FILE")
  if [[ -z "$reason" ]]; then
    echo "FAIL: ${id} (${status}: ${modules}) at ${url} is not in advisories-allowlist.json"
    FAILURES=$((FAILURES + 1))
  else
    echo "OK:   ${id} (${reason})"
  fi
done < <(echo "$JSON_OUTPUT" | jq -r "${FLAGGED}"' | .status as $s | [.ghsaId, .status, .url, ([.findings[] | select(.status == $s) | "\(.module) \(.version)"] | unique | join(", "))] | @tsv')

while IFS= read -r id; do
  echo "STALE: ${id} no longer needs an entry in advisories-allowlist.json"
done < <(echo "$JSON_OUTPUT" | jq -r --slurpfile allow "$ALLOWLIST_FILE" '($allow[0] | keys) - ['"${FLAGGED}"' | .ghsaId] | .[]')

if [[ "$FAILURES" -gt 0 ]]; then
  echo "FAILED: ${FAILURES} repository advisory(ies) not tracked in advisories-allowlist.json"
  exit 1
fi
echo "PASSED: All repository advisories that may apply are tracked."
