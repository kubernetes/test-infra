#!/usr/bin/env bash
# Copyright 2026 The Kubernetes Authors.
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

# Points the pull-kind-e2e-kubernetes-1-N presubmits at the newest
# KIND_K8S_VERSION_COUNT Kubernetes minor releases that have shipped GA
# (a v1.N.0 tag exists), then regenerates the job file.
#
# The default of 3 matches the upstream support window: a minor release
# reaches end of life before the third release after it ships.
#
# Run from the root of the test-infra repo. Requires git, python3, and Jinja2.

set -o errexit
set -o nounset
set -o pipefail

count="${KIND_K8S_VERSION_COUNT:-3}"
dir=config/jobs/kubernetes-sigs/kind
conf="${dir}/kind-e2e-kubernetes.generate.conf"
marker='rewrites everything below this line'

mapfile -t versions < <(
  git ls-remote --tags --refs https://github.com/kubernetes/kubernetes 'v1.*' |
    sed -nE 's|.*refs/tags/v(1\.[0-9]+)\.0$|\1|p' |
    sort -rV |
    head -n "${count}"
)
if [[ "${#versions[@]}" -ne "${count}" ]]; then
  echo "expected ${count} GA versions, found ${#versions[@]}: ${versions[*]}" >&2
  exit 1
fi

# Each version needs a krte image variant, or the generated job pulls a tag
# that was never published.
for v in "${versions[@]}"; do
  if ! grep -q "^  '${v}':" images/krte/variants.yaml; then
    echo "images/krte/variants.yaml has no '${v}' variant" >&2
    exit 1
  fi
done

{
  sed "/${marker}/q" "${conf}"
  printf '[%s]\n' "${versions[@]}"
} > "${conf}.tmp"
mv "${conf}.tmp" "${conf}"

python3 hack/generate-jobs.py "${conf}"
