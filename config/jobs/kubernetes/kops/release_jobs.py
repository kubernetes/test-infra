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

"""Release coverage, upgrade, and marker publication jobs for kOps."""

import re

from build_vars import k8s_versions, upgrade_versions_list  # pylint: disable=import-error
from job_rendering import build_test, presubmit_test  # pylint: disable=import-error


def generate_presubmits_ai_conformance():
    results = []
    results.append(
        presubmit_test(
            cloud="aws",
            k8s_version="stable",
            kops_channel="alpha",
            name="pull-kops-ai-conformance",
            scenario="ai-conformance",
            optional=True,
            always_run=False,
        )
    )
    return results


def generate_conformance():
    results = []
    for version in k8s_versions:
        results.append(
            build_test(
                cloud="aws",
                k8s_version=version.replace("master", "ci"),
                kops_channel="alpha",
                name_override=f"kops-aws-conformance-{version.replace('.', '-')}",
                networking="calico",
                distro="u2404",
                extra_flags=[
                    "--node-size=t3.large",
                    "--control-plane-size=t3.large",
                    "--set=cluster.spec.updatePolicy=external",
                    "--set=cluster.spec.networking.calico.wireguardEnabled=false",
                ],
                test_parallelism=1,
                test_timeout_minutes=200,
                extra_dashboards=[
                    "kops-conformance",
                    "conformance-all",
                    "conformance-ec2",
                ],
                runs_per_day=1,
                focus_regex=r"\[Conformance\]",
                skip_regex=r"\[NoSkip\]",
            )
        )
        results.append(
            build_test(
                cloud="aws",
                k8s_version=version.replace("master", "ci"),
                kops_channel="alpha",
                name_override=f"kops-aws-conformance-arm64-{version.replace('.', '-')}",
                networking="calico",
                distro="u2404arm64",
                extra_flags=[
                    "--node-size=t4g.large,t4g.xlarge",
                    "--control-plane-size=t4g.large,t4g.xlarge",
                    "--set=cluster.spec.updatePolicy=external",
                    "--set=cluster.spec.networking.calico.wireguardEnabled=false",
                ],
                test_parallelism=1,
                test_timeout_minutes=200,
                extra_dashboards=[
                    "kops-conformance",
                    "conformance-all",
                    "conformance-arm64",
                    "conformance-ec2",
                ],
                runs_per_day=1,
                focus_regex=r"\[Conformance\]",
                skip_regex=r"\[NoSkip\]",
            )
        )
        results.append(
            build_test(
                cloud="azure",
                k8s_version=version.replace("master", "ci"),
                kops_channel="alpha",
                name_override=f"kops-azure-conformance-{version.replace('.', '-')}",
                networking="calico",
                distro="u2404",
                feature_flags=["Azure"],
                extra_flags=[
                    "--set=cluster.spec.updatePolicy=external",
                    "--set=cluster.spec.networking.calico.wireguardEnabled=false",
                ],
                test_parallelism=1,
                test_timeout_minutes=200,
                extra_dashboards=[
                    "kops-conformance",
                    "conformance-all",
                    "conformance-azure",
                ],
                runs_per_day=2,
                focus_regex=r"\[Conformance\]",
                skip_regex=r"\[NoSkip\]",
            )
        )

    results.append(
        build_test(
            cloud="aws",
            k8s_version="stable",
            kops_channel="alpha",
            name_override="kops-ai-conformance",
            scenario="ai-conformance",
            extra_dashboards=["kops-conformance", "conformance-all"],
            runs_per_day=3,
        )
    )

    return results


def generate_upgrades():
    def shorten(version):
        version = re.sub(r"^v", "", version)
        version = re.sub(r"^(\d+\.\d+)\.\d+$", r"\g<1>", version)
        return version.replace(".", "")

    results = []
    for versions in upgrade_versions_list:
        kops_a = versions[0][0]
        k8s_a = versions[0][1]
        kops_b = versions[1][0]
        k8s_b = versions[1][1]
        job_name = (
            f"kops-aws-upgrade-k{shorten(k8s_a)}-ko{shorten(kops_a)}"
            f"-to-k{shorten(k8s_b)}-ko{shorten(kops_b)}"
        )
        runs_per_day = 3 if kops_b == "latest" else 1
        env = {
            "KOPS_VERSION_A": kops_a,
            "K8S_VERSION_A": k8s_a,
            "KOPS_VERSION_B": kops_b,
            "K8S_VERSION_B": k8s_b,
        }
        addonsenv = {
            "KOPS_VERSION_A": kops_a,
            "K8S_VERSION_A": k8s_a,
            "KOPS_VERSION_B": kops_b,
            "K8S_VERSION_B": k8s_b,
            "KOPS_SKIP_E2E": "1",
            "KOPS_TEMPLATE": "tests/e2e/templates/many-addons.yaml.tmpl",
            "KOPS_CONTROL_PLANE_COUNT": "3",
        }

        results.append(
            build_test(
                name_override=job_name,
                distro="u2204",
                networking="calico",
                k8s_version="stable",
                kops_channel="alpha",
                extra_dashboards=["kops-upgrades"],
                runs_per_day=runs_per_day,
                test_timeout_minutes=120,
                scenario="upgrade-ab",
                env=env,
            )
        )
        results.append(
            build_test(
                name_override=job_name + "-many-addons",
                distro="u2204",
                networking="calico",
                k8s_version="stable",
                kops_channel="alpha",
                extra_dashboards=["kops-upgrades-many-addons"],
                test_timeout_minutes=120,
                runs_per_day=runs_per_day,
                scenario="upgrade-ab",
                env=addonsenv,
            )
        )
    return results


def generate_versions():
    results = []
    for version in k8s_versions:
        results.extend(
            [
                build_test(
                    cloud="aws",
                    k8s_version=version.replace("master", "ci"),
                    kops_channel="alpha",
                    name_override=f"kops-aws-k8s-{version.replace('.', '-')}",
                    networking="calico",
                    extra_dashboards=["kops-versions"],
                    runs_per_day=8,
                ),
                build_test(
                    cloud="gce",
                    distro="u2604",
                    k8s_version=version.replace("master", "ci"),
                    kops_channel="alpha",
                    name_override=f"kops-gce-k8s-{version.replace('.', '-')}",
                    networking="gce",
                    extra_flags=[
                        "--gce-service-account=default"
                    ],  # Workaround for test-infra#24747
                    extra_dashboards=["kops-versions"],
                    runs_per_day=8,
                ),
            ]
        )
    return results


def generate_pipeline():
    results = []
    for version in ["master", "1.37", "1.36", "1.35", "1.34"]:
        branch = version if version == "master" else f"release-{version}"
        marker_path = f"k8s-staging-kops/kops/releases/markers/{branch}"
        publish_version_marker = f"gs://{marker_path}/latest-ci-updown-green.txt"
        kops_version = f"https://storage.googleapis.com/{marker_path}/latest-ci.txt"
        results.append(
            build_test(
                cloud="aws",
                k8s_version=version.replace("master", "ci"),
                kops_version=kops_version,
                kops_channel="alpha",
                name_override=f"kops-pipeline-updown-kops-{version.replace('.', '')}",
                networking="calico",
                extra_dashboards=["kops-versions"],
                runs_per_day=24,
                skip_regex=r"\[Slow\]|\[Serial\]",
                focus_regex=r"\[k8s.io\]\sNetworking.*\[Conformance\]",
                publish_version_marker=publish_version_marker,
            )
        )
    return results


def generate_presubmits_branch():
    results = []
    for version in ["1.37", "1.36", "1.35", "1.34", "1.33"]:
        results.extend(
            [
                presubmit_test(
                    name=f"pull-kops-e2e-k8s-aws-calico-{version.replace('.', '-')}",
                    tab_name=f"e2e-aws-cilium-{version.replace('.', '-')}",
                    branch=f"release-{version}",
                    cloud="aws",
                    k8s_version=version,
                    kops_channel="alpha",
                    networking="cilium",
                    always_run=True,
                ),
                presubmit_test(
                    name=f"pull-kops-e2e-k8s-gce-cilium-{version.replace('.', '-')}",
                    tab_name=f"e2e-gce-cilium-{version.replace('.', '-')}",
                    branch=f"release-{version}",
                    k8s_version=version,
                    cloud="gce",
                    kops_channel="alpha",
                    networking="cilium",
                    always_run=True,
                    extra_flags=[
                        "--gce-service-account=default"
                    ],  # Workaround for test-infra#24747
                ),
            ]
        )
    return results
