# Copyright 2020 The Kubernetes Authors.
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

# pylint: disable=line-too-long,too-many-branches
import argparse
import difflib
import itertools
import os
import pathlib
import re
import sys
import tempfile

from helpers import distro_shortener, script_dir  # pylint: disable=import-error
from job_rendering import (  # pylint: disable=import-error
    build_test,
    presubmit_test,
)

from build_vars import ( # pylint: disable=import-error, no-name-in-module
    gce_distro_options,
    aws_distro_options,
    k8s_versions,
    network_plugins_periodics,
    network_plugins_presubmits,
    upgrade_versions_list,
)

# Common flags applied to every AWS VPC CNI job. Without prefix
# delegation, even modest instance types (t3.large = 33 pod IPs)
# run out of pod IPs with  --parallel=25, causing flakes.
AMAZON_VPC_ENV_FLAGS = [
    "--set=cluster.spec.networking.amazonVPC.env=ENABLE_PREFIX_DELEGATION=true",
    "--set=cluster.spec.networking.amazonVPC.env=MINIMUM_IP_TARGET=80",
    "--set=cluster.spec.networking.amazonVPC.env=WARM_IP_TARGET=10",
]

# Common flags applied to every Cilium ENI job. Mirrors the AWS VPC CNI
# tuning above: enable IPv4 prefix delegation and raise per-node IP
# watermarks so a t3.large doesn't run out of pod IPs under --parallel=25.
CILIUM_ENI_EXTRA_CONFIG_FLAGS = [
    "--set=cluster.spec.networking.cilium.extraConfig=aws-enable-prefix-delegation=true",
    "--set=cluster.spec.networking.cilium.extraConfig=ipam-min-allocate=80",
    "--set=cluster.spec.networking.cilium.extraConfig=ipam-pre-allocate=10",
]



_NETWORKING_ALIASES = {'amazon-vpc': 'amazonvpc', 'kuberouter': 'kube-router'}


def _aws_network_flags(networking, *, disable_calico_wireguard=False):
    """Return additional AWS flags for this kOps networking mode."""
    networking = _NETWORKING_ALIASES.get(networking, networking)
    if networking == 'amazonvpc':
        return tuple(AMAZON_VPC_ENV_FLAGS)
    if networking == 'cilium-eni':
        return tuple(CILIUM_ENI_EXTRA_CONFIG_FLAGS)
    if networking == 'kubenet':
        return ('--topology=public',)
    if networking == 'calico' and disable_calico_wireguard:
        return ('--set=cluster.spec.networking.calico.wireguardEnabled=false',)
    return ()


############################
# kops-periodics-grid.yaml #
############################
def _nftables_grid_flags(networking):
    """Return native nftables settings for RHEL 10 and Rocky Linux 10."""
    flags = ['--set=cluster.spec.kubeProxy.proxyMode=nftables']
    if networking == 'calico':
        # Felix loses BGP session state through the nft_compat shim.
        # https://github.com/kubernetes/kops/issues/17915
        flags.append('--set=cluster.spec.networking.calico.nftablesMode=Enabled')
    elif 'cilium' in networking:
        flags.append('--set=cluster.spec.networking.cilium.enableBPFMasquerade=true')
    return flags


def _aws_grid_flags(networking, distro, kops_version):
    """Return AWS grid flags, or None for an unsupported combination."""
    # kOps 1.35 lacks the CCM update that fixes a kubenet route race.
    # https://github.com/kubernetes/kops/pull/18649
    if networking == 'kubenet' and kops_version == '1.35':
        return None

    needs_nftables = 'rhel10' in distro or 'rocky10' in distro
    if needs_nftables:
        # These kernels lack xt_comment and xt_conntrack needed by AWS VPC CNI.
        if networking == 'amazon-vpc':
            return None
        # Older kOps releases do not support native nftables in kube-router.
        if networking == 'kuberouter' and kops_version in ('1.35', '1.36'):
            return None

    flags = []
    uses_eni = networking in ('cilium-eni', 'amazon-vpc')
    if 'arm64' in distro:
        sizes = 't4g.large,t4g.xlarge' if uses_eni else 'm6g.large,m6g.xlarge'
        flags.extend([f'--node-size={sizes}', f'--control-plane-size={sizes}'])
    elif uses_eni:
        flags.append('--node-size=t3.large')

    flags.extend(_aws_network_flags(networking))

    if needs_nftables:
        if networking == 'kuberouter':
            # https://github.com/cloudnativelabs/kube-router/issues/2034
            flags.append(
                '--set=cluster.spec.networking.kubeRouter.useNFTablesForNetpol=true'
            )
        else:
            flags.extend(_nftables_grid_flags(networking))
    return flags


def _gce_grid_flags(networking, distro, kops_version):
    """Return GCE grid flags, or None for an unsupported combination."""
    # GCE support for cilium-etcd was added in kOps 1.36.
    if networking == 'cilium-etcd' and kops_version == '1.35':
        return None

    flags = ['--gce-service-account=default']  # Workaround for test-infra#24747.
    if 'arm64' in distro:
        flags.extend([
            '--node-size=t2a-standard-2',
            '--control-plane-size=t2a-standard-2',
            '--zones=us-central1-a',
        ])
    if not distro.startswith(('ubuntu', 'cos')):
        # Images other than Ubuntu and COS need the startup script instead of cloud-init.
        flags.append('--set=cluster.spec.cloudProvider.gce.useStartupScript=true')
    if 'rhel10' in distro or 'rocky10' in distro:
        flags.extend(_nftables_grid_flags(networking))
    return flags


def generate_grid():
    """Render supported AWS and GCE grid jobs in matrix order."""
    providers = (
        ('aws', aws_distro_options, _aws_grid_flags),
        ('gce', gce_distro_options, _gce_grid_flags),
    )
    grid_k8s_versions = [version for version in k8s_versions if version != 'master']
    results = []
    for cloud, distro_options, grid_flags in providers:
        for networking in network_plugins_periodics[f'supports_{cloud}']:
            networking_arg = _NETWORKING_ALIASES.get(networking, networking)
            for distro, kops_versions in distro_options.items():
                # Ubuntu 26.10 is only tested by the dedicated distro jobs.
                if distro.startswith('ubuntu2610'):
                    continue
                distro_short = distro_shortener(distro)
                for k8s_version, kops_version in itertools.product(grid_k8s_versions, kops_versions):
                    extra_flags = grid_flags(networking, distro, kops_version)
                    if extra_flags is None:
                        continue
                    results.append(build_test(
                        cloud=cloud,
                        distro=distro_short,
                        extra_dashboards=['kops-grid'],
                        k8s_version=k8s_version,
                        kops_version=kops_version,
                        networking=networking_arg,
                        extra_flags=extra_flags,
                    ))
    return filter(None, results)

#############################
# kops-periodics-misc2.yaml #
#############################
def generate_misc():
    results = [
        # A one-off scenario testing AWS EKS Pod Identity
        build_test(name_override="kops-aws-eks-pod-identity",
                   runs_per_day=3,
                   cloud="aws",
                   k8s_version='stable',
                   extra_dashboards=['sig-k8s-infra-canaries'],
                   scenario='smoketest',
                   env={
                       'KOPS_BASE_URL': "https://artifacts.k8s.io/binaries/kops/1.33.1/",
                       'KOPS_VERSION': "v1.33.1",
                       'K8S_VERSION': "v1.33.5",
                       'KOPS_SKIP_E2E': '1',
                       'KOPS_CONTROL_PLANE_COUNT': '3',
                   }),

        # Test Cilium against ci k8s test suite
        build_test(name_override="kops-aws-cni-cilium-k8s-ci",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="ci",
                   networking="cilium",
                   runs_per_day=1,
                   extra_flags=["--node-size=m6g.large,m6g.xlarge",
                                "--control-plane-size=m6g.large,m6g.xlarge"],
                   extra_dashboards=['kops-network-plugins']),
        build_test(name_override="kops-gce-cni-cilium-k8s-ci",
                   cloud="gce",
                   k8s_version="ci",
                   networking="cilium",
                   runs_per_day=1,
                   extra_flags=["--gce-service-account=default"],
                   extra_dashboards=['kops-network-plugins']),

        # A special test for IPv6 using Calico CNI
        build_test(name_override="kops-aws-cni-calico-ipv6",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="calico",
                   runs_per_day=3,
                   extra_flags=['--ipv6',
                                '--topology=private',
                                '--dns=public',
                                '--bastion',
                                ],
                   extra_dashboards=['kops-network-plugins', 'kops-ipv6']),
        # A special test for IPv6 using Cilium CNI
        build_test(name_override="kops-aws-cni-cilium-ipv6",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="cilium",
                   runs_per_day=3,
                   extra_flags=['--ipv6',
                                '--topology=private',
                                '--dns=public',
                                '--bastion',
                                ],
                   extra_dashboards=['kops-network-plugins', 'kops-ipv6']),
        # A special test for IPv6 using Kindnet CNI
        build_test(name_override="kops-aws-cni-kindnet-ipv6",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="kindnet",
                   runs_per_day=3,
                   extra_flags=['--ipv6',
                                '--topology=private',
                                '--dns=public',
                                '--bastion',
                                ],
                   extra_dashboards=['kops-network-plugins', 'kops-ipv6']),
        # A special test for IPv6 on GCE using Kindnet CNI.
        # GCE IPv6 support in kOps is still a work in progress (kubernetes/kops#17840),
        # so this job is a canary tracking that effort.
        build_test(name_override="kops-gce-cni-kindnet-ipv6",
                   cloud="gce",
                   k8s_version="stable",
                   networking="kindnet",
                   runs_per_day=3,
                   extra_flags=['--ipv6',
                                '--topology=private',
                                '--gce-service-account=default',
                                ],
                   extra_dashboards=['kops-network-plugins', 'kops-ipv6']),
        # A special test for IPv6 on Flatcar
        build_test(name_override="kops-aws-ipv6-flatcar",
                   cloud="aws",
                   distro="flatcararm64",
                   k8s_version="stable",
                   runs_per_day=3,
                   extra_flags=['--ipv6',
                                '--topology=private',
                                '--dns=public',
                                '--bastion',
                                ],
                   extra_dashboards=['kops-distros', 'kops-ipv6']),
        # A special test for IPv6 using Calico on Flatcar
        build_test(name_override="kops-aws-cni-calico-ipv6-flatcar",
                   cloud="aws",
                   distro="flatcararm64",
                   k8s_version="stable",
                   networking="calico",
                   runs_per_day=3,
                   extra_flags=['--ipv6',
                                '--topology=private',
                                '--dns=public',
                                '--bastion',
                                ],
                   extra_dashboards=['kops-distros', 'kops-network-plugins', 'kops-ipv6']),

        # A special test for warm pool
        build_test(name_override="kops-warm-pool",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   runs_per_day=3,
                   networking="cilium",
                   extra_flags=['--api-loadbalancer-type=public',
                                '--set=cluster.spec.cloudProvider.aws.warmPool.minSize=1'
                                ],
                   extra_dashboards=['kops-misc']),

        # A special test for IP-based node names
        build_test(name_override="kops-aws-ip-based-node-names",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   runs_per_day=3,
                   networking="cilium",
                   extra_flags=['--set=cluster.spec.cloudProvider.aws.useIPBasedNodeNames=true'],
                   extra_dashboards=['kops-misc']),

        # Run the e2e suite with the cgroupfs cgroup driver for the kubelet and containerd
        build_test(name_override="kops-aws-cgroupfs",
                   cloud="aws",
                   runs_per_day=1,
                   extra_flags=['--set=cluster.spec.kubelet.cgroupDriver=cgroupfs'],
                   extra_dashboards=['kops-misc']),

        build_test(name_override="kops-scenario-terraform",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   runs_per_day=1,
                   terraform_version="1.5.5",
                   extra_flags=[
                       "--dns=public",
                   ],
                   extra_dashboards=['kops-misc']),
        build_test(name_override="kops-scenario-ipv6-terraform",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   runs_per_day=1,
                   terraform_version="1.5.5",
                   extra_flags=[
                       '--ipv6',
                       '--topology=private',
                       '--bastion',
                       "--dns=public",
                   ],
                   extra_dashboards=['kops-misc', 'kops-ipv6']),

        build_test(name_override="kops-aws-ha-euwest1",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="calico",
                   kops_channel="alpha",
                   runs_per_day=3,
                   extra_flags=[
                       "--control-plane-count=3",
                   ],
                   extra_dashboards=["kops-misc"]),

        build_test(name_override="kops-aws-aws-load-balancer-controller",
                   cloud="aws",
                   networking="cilium",
                   kops_channel="alpha",
                   k8s_version="stable",
                   runs_per_day=3,
                   scenario="aws-lb-controller",
                   extra_dashboards=['kops-misc']),

        build_test(name_override="kops-aws-keypair-rotation-ha",
                   cloud="aws",
                   kops_channel="alpha",
                   k8s_version="stable",
                   runs_per_day=1,
                   test_timeout_minutes=240,
                   scenario="keypair-rotation",
                   env={'KOPS_CONTROL_PLANE_COUNT': '3'},
                   extra_dashboards=['kops-misc']),

        build_test(name_override="kops-aws-metrics-server",
                   cloud="aws",
                   networking="cilium",
                   kops_channel="alpha",
                   k8s_version="stable",
                   runs_per_day=3,
                   scenario="metrics-server",
                   extra_refs=[
                        {
                            'org': 'kubernetes-sigs',
                            'repo': 'metrics-server',
                            'base_ref': 'master',
                            'path_alias': 'sigs.k8s.io/metrics-server',
                        }
                   ],
                   extra_dashboards=['kops-misc'],
                   ),

        build_test(name_override="kops-aws-pod-identity-webhook",
                   cloud="aws",
                   networking="cilium",
                   kops_channel="alpha",
                   k8s_version="stable",
                   runs_per_day=3,
                   scenario="podidentitywebhook",
                   extra_dashboards=['kops-misc']),

        build_test(name_override="kops-aws-addon-resource-tracking",
                   cloud="aws",
                   networking="cilium",
                   kops_channel="alpha",
                   k8s_version="stable",
                   runs_per_day=3,
                   scenario="addon-resource-tracking",
                   extra_dashboards=['kops-misc']),

        build_test(name_override="kops-aws-external-dns",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="cilium",
                   kops_channel="alpha",
                   runs_per_day=3,
                   extra_flags=[
                       "--set=cluster.spec.externalDNS.provider=external-dns",
                       "--dns=public",
                   ],
                   extra_dashboards=['kops-misc']),

        build_test(name_override="kops-aws-ipv6-external-dns",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="cilium",
                   kops_channel="alpha",
                   runs_per_day=3,
                   extra_flags=[
                       '--ipv6',
                       '--bastion',
                       "--set=cluster.spec.externalDNS.provider=external-dns",
                       "--dns=public",
                   ],
                   extra_dashboards=['kops-misc', 'kops-ipv6']),

        build_test(name_override="kops-aws-apiserver-nodes",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   runs_per_day=3,
                   template_path="/home/prow/go/src/k8s.io/kops/tests/e2e/templates/apiserver.yaml.tmpl",
                   extra_dashboards=['kops-misc'],
                   feature_flags=['APIServerNodes']),

        build_test(name_override="kops-aws-karpenter",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="cilium",
                   kops_channel="alpha",
                   runs_per_day=1,
                   scenario="karpenter",
                   extra_dashboards=["kops-misc"]),

        build_test(name_override="kops-aws-ipv6-karpenter",
                   cloud="aws",
                   distro="u2404arm64",
                   k8s_version="stable",
                   networking="cilium",
                   kops_channel="alpha",
                   runs_per_day=1,
                   scenario="karpenter",
                   extra_flags=["--ipv6", "--topology=private", "--bastion"],
                   extra_dashboards=["kops-misc", "kops-ipv6"]),

        # [sig-storage, @jsafrane] Test SELinux features, because kops
        # is the only way how to get Kubernetes on a Linux with SELinux in enforcing mode in CI.
        # Test the latest kops and CI build of Kubernetes (=almost master).
        build_test(name_override="kops-aws-selinux",
                   # RHEL9 VM image is enforcing SELinux by default.
                   cloud="aws",
                   distro="rhel9",
                   networking="cilium",
                   k8s_version="ci",
                   kops_channel="alpha",
                   feature_flags=['SELinuxMount'],
                   extra_flags=[
                       "--set=cluster.spec.containerd.selinuxEnabled=true",
                       # Run all default controllers ("*") + selinux-warning-controller.
                       "--set=cluster.spec.kubeControllerManager.controllers=*",
                       "--set=cluster.spec.kubeControllerManager.controllers=selinux-warning-controller"
                   ],
                   focus_regex=r"\[Feature:SELinux\]",
                   # Skip:
                   # - Feature:Volumes: skips iSCSI and Ceph tests, they don't have client tools
                   #   installed on nodes.
                   # - Driver: nfs: NFS does not have client tools installed on nodes.
                   # - Driver: local: this is optimization only, the volume plugin does not
                   #   support SELinux and there are several subvariants of local volumes
                   #   that multiply nr. of tests.
                   # - Feature:SELinuxMountReadWriteOncePodOnly: these tests require SELinuxMount
                   #   feature gate off.
                   skip_regex=r"\[Feature:Volumes\]|\[Driver:.nfs\]|\[Driver:.nfs3\]|\[Driver:.local\]|\[Feature:SELinuxMountReadWriteOncePodOnly\]",
                   # [Serial] and [Disruptive] are intentionally not skipped, therefore run
                   # everything as serial.
                   test_parallelism=1,
                   # there is no "--node-os-distro=rhel", "custom" is as close as we can get here.
                   test_args="--master-os-distro=custom --node-os-distro=custom",
                   # Serial and Disruptive tests can be slow.
                   test_timeout_minutes=120,
                   runs_per_day=3,
                   alert_email="kubernetes-sig-storage-test-failures@googlegroups.com",
                   alert_num_failures=10),

        # [sig-network, @aojea] Experimental jobs for KEP-6313 (NetworkIsolatedPods)
        # beta CNI compatibility (Cilium, Calico, and Kindnet) using a pinned containerd
        # main build containing containerd/containerd#14265 (POD_NETWORK_ISOLATED).
        # Pin a commit already superseded on main; ci-containerd-build overwrites
        # the current HEAD tarball in place every 12h with a new sha256.
        # Pin --control-plane-size and --node-size to amd64 types because
        # kubetest2-kops checks strings.Contains(CreateArgs, "arm64"), which
        # matches the urlArm64 containerd tarball URL and defaults to c6g.large.
        build_test(name_override="kops-aws-sig-network-isolated-cilium",
                   cloud="aws",
                   distro="u2404",
                   networking="cilium",
                   k8s_version="ci",
                   kops_channel="alpha",
                   kubernetes_feature_gates="NetworkIsolatedPods",
                   extra_flags=[
                       "--control-plane-size=c5.large",
                       "--node-size=t3.large",
                       "--set=cluster.spec.containerd.version=2.4.0-496-g4480c2277",
                       "--set=cluster.spec.containerd.runc.version=1.5.1",
                       "--set=cluster.spec.containerd.packages.urlAmd64=https://storage.googleapis.com/k8s-staging-cri-tools/containerd/main/containerd-cni-2.4.0-496-g4480c2277.linux-amd64.tar.gz",
                       "--set=cluster.spec.containerd.packages.hashAmd64=4421089b00753f1e2c990a0bf9e11805bd49bb9fb51dabb2a9df63b022681630",
                       "--set=cluster.spec.containerd.packages.urlArm64=https://storage.googleapis.com/k8s-staging-cri-tools/containerd/main/containerd-cni-2.4.0-496-g4480c2277.linux-arm64.tar.gz",
                       "--set=cluster.spec.containerd.packages.hashArm64=9ef53f921831b9daaca2978371b3f5cf630234a43887059308d300ff7d09dd9c",
                   ],
                   focus_regex=r"\[Feature:NetworkIsolatedPodsSupport\]",
                   skip_regex=r"\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]",
                   test_timeout_minutes=120,
                   runs_per_day=3,
                   extra_dashboards=['kops-misc', 'kops-network-plugins']),

        build_test(name_override="kops-aws-sig-network-isolated-calico",
                   cloud="aws",
                   distro="u2404",
                   networking="calico",
                   k8s_version="ci",
                   kops_channel="alpha",
                   kubernetes_feature_gates="NetworkIsolatedPods",
                   extra_flags=[
                       "--control-plane-size=c5.large",
                       "--node-size=t3.large",
                       "--set=cluster.spec.containerd.version=2.4.0-496-g4480c2277",
                       "--set=cluster.spec.containerd.runc.version=1.5.1",
                       "--set=cluster.spec.containerd.packages.urlAmd64=https://storage.googleapis.com/k8s-staging-cri-tools/containerd/main/containerd-cni-2.4.0-496-g4480c2277.linux-amd64.tar.gz",
                       "--set=cluster.spec.containerd.packages.hashAmd64=4421089b00753f1e2c990a0bf9e11805bd49bb9fb51dabb2a9df63b022681630",
                       "--set=cluster.spec.containerd.packages.urlArm64=https://storage.googleapis.com/k8s-staging-cri-tools/containerd/main/containerd-cni-2.4.0-496-g4480c2277.linux-arm64.tar.gz",
                       "--set=cluster.spec.containerd.packages.hashArm64=9ef53f921831b9daaca2978371b3f5cf630234a43887059308d300ff7d09dd9c",
                   ],
                   focus_regex=r"\[Feature:NetworkIsolatedPodsSupport\]",
                   skip_regex=r"\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]",
                   test_timeout_minutes=120,
                   runs_per_day=3,
                   extra_dashboards=['kops-misc', 'kops-network-plugins']),

        build_test(name_override="kops-aws-sig-network-isolated-kindnet",
                   cloud="aws",
                   distro="u2404",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   kubernetes_feature_gates="NetworkIsolatedPods",
                   extra_flags=[
                       "--control-plane-size=c5.large",
                       "--node-size=t3.large",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=cluster.spec.containerd.version=2.4.0-496-g4480c2277",
                       "--set=cluster.spec.containerd.runc.version=1.5.1",
                       "--set=cluster.spec.containerd.packages.urlAmd64=https://storage.googleapis.com/k8s-staging-cri-tools/containerd/main/containerd-cni-2.4.0-496-g4480c2277.linux-amd64.tar.gz",
                       "--set=cluster.spec.containerd.packages.hashAmd64=4421089b00753f1e2c990a0bf9e11805bd49bb9fb51dabb2a9df63b022681630",
                       "--set=cluster.spec.containerd.packages.urlArm64=https://storage.googleapis.com/k8s-staging-cri-tools/containerd/main/containerd-cni-2.4.0-496-g4480c2277.linux-arm64.tar.gz",
                       "--set=cluster.spec.containerd.packages.hashArm64=9ef53f921831b9daaca2978371b3f5cf630234a43887059308d300ff7d09dd9c",
                   ],
                   focus_regex=r"\[Conformance\]|\[Feature:NetworkIsolatedPodsSupport\]",
                   skip_regex=r"\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]",
                   test_timeout_minutes=120,
                   runs_per_day=3,
                   extra_dashboards=['kops-misc', 'kops-network-plugins']),

        # test kube-up to kops jobs migration
        build_test(name_override="ci-kubernetes-kops-cos-gce-canary",
                   cloud="gce",
                   distro="cos129",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.nodeProblemDetector.enabled=true",
                       "--gce-service-account=default",
                   ],
                   skip_regex=r'\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]|\[KubeUp\]',
                   test_timeout_minutes=60,
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=8),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="kubenet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.nodeProblemDetector.enabled=true",
                       "--set=spec.packages=nfs-utils",
                   ],
                   skip_regex=r'\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]',
                   test_timeout_minutes=60,
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=8),

        build_test(name_override="ci-kubernetes-kops-ubuntu-aws-canary",
                   cloud="aws",
                   distro="u2204",
                   networking="kubenet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.nodeProblemDetector.enabled=true",
                       "--set=spec.packages=nfs-common",
                   ],
                   skip_regex=r'\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]',
                   test_timeout_minutes=60,
                   test_args="--master-os-distro=ubuntu --node-os-distro=ubuntu",
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=8),

        build_test(name_override="ci-kubernetes-kops-cos-gce-slow-canary",
                   cloud="gce",
                   distro="cos129",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.networking.networkID=default",
                       "--gce-service-account=default",
                   ],
                   focus_regex=r'\[Slow\]',
                   skip_regex=r'\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]|\[KubeUp\]',
                   test_timeout_minutes=150,
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-slow-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="kubenet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   build_cluster="k8s-infra-kops-prow-build",
                   extra_flags=[
                       "--set=spec.packages=nfs-utils",
                   ],
                   focus_regex=r'\[Slow\]',
                   skip_regex=r'\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]',
                   test_timeout_minutes=150,
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-cos-gce-conformance-canary",
                   cloud="gce",
                   distro="cos129",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                       "--gce-service-account=default",
                   ],
                   focus_regex=r'\[Conformance\]',
                   skip_regex=r'\[FOOBAR\]', # leaving it empty will allow kops to add extra skips
                   test_timeout_minutes=400,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=3),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-conformance-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="kubenet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                   ],
                   focus_regex=r'\[Conformance\]',
                   skip_regex=r'\[FOOBAR\]', # leaving it empty will allow kops to add extra skips
                   test_timeout_minutes=200,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-conformance-aws-cni",
                   cloud="aws",
                   distro="al2023",
                   networking="amazonvpc",
                   k8s_version="stable",
                   kops_channel="alpha",
                   extra_flags=[
                       "--node-size=r5d.xlarge,r5d.2xlarge",
                       "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                       *AMAZON_VPC_ENV_FLAGS,
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                   ],
                   focus_regex=r'\[Conformance\]',
                   skip_regex=r'\[FOOBAR\]', # leaving it empty will allow kops to add extra skips
                   test_timeout_minutes=200,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-conformance-aws-cni-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="amazonvpc",
                   k8s_version="ci",
                   kops_channel="alpha",
                   build_cluster="k8s-infra-kops-prow-build",
                   extra_flags=[
                       "--node-size=r5d.xlarge,r5d.2xlarge",
                       "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                       *AMAZON_VPC_ENV_FLAGS,
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                   ],
                   focus_regex=r'\[Conformance\]',
                   skip_regex=r'\[FOOBAR\]', # leaving it empty will allow kops to add extra skips
                   test_timeout_minutes=200,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-conformance-cilium-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="cilium",
                   k8s_version="ci",
                   kops_channel="alpha",
                   build_cluster="k8s-infra-kops-prow-build",
                   extra_flags=[
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeProxy.enabled=false",
                       "--set=spec.networking.cilium.enableNodePort=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                   ],
                   focus_regex=r'\[Conformance\]',
                   skip_regex=r'should.serve.endpoints.on.same.port.and.different.protocols|same.hostPort.but.different.hostIP.and.protocol',
                   # https://github.com/cilium/cilium/pull/29524
                   test_timeout_minutes=200,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-cos-gce-disruptive-canary",
                   cloud="gce",
                   distro="cos129",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--node-count=3",
                       "--gce-service-account=default",
                   ],
                   focus_regex=r'\[Disruptive\]',
                   skip_regex=r'\[Flaky\]|\[Feature:.+\]|\[KubeUp\]',
                   test_timeout_minutes=600,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=3),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-disruptive-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="amazonvpc",
                   k8s_version="ci",
                   kops_channel="alpha",
                   build_cluster="k8s-infra-kops-prow-build",
                   extra_flags=[
                       "--node-size=r5d.xlarge,r5d.2xlarge",
                       "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                       *AMAZON_VPC_ENV_FLAGS,
                       "--set=cluster.spec.containerd.installCriCtl=true",
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                   ],
                   focus_regex=r'\[Disruptive\]',
                   skip_regex=r'\[Flaky\]|\[Feature:.+\]',
                   test_timeout_minutes=500,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=3),

        build_test(name_override="ci-kubernetes-kops-cos-gce-serial-canary",
                   cloud="gce",
                   distro="cos129",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=cluster.spec.cloudConfig.manageStorageClasses=false",
                       "--node-volume-size=100",
                       "--gce-service-account=default",
                   ],
                   storage_e2e_cred=True,
                   focus_regex=r'\[Serial\]',
                   skip_regex=r'\[Flaky\]|\[Feature:.+\]|\[KubeUp\]',
                   test_timeout_minutes=600,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=4),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-serial-canary",
                   cloud="aws",
                   distro="al2023",
                   networking="kubenet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   build_cluster="k8s-infra-kops-prow-build",
                   extra_flags=[
                       "--node-volume-size=100",
                       "--set=spec.packages=nfs-utils",
                       "--set=spec.packages=git",
                   ],
                   focus_regex=r'\[Serial\]',
                   skip_regex=r'\[Flaky\]|\[Feature:.+\]',
                   test_timeout_minutes=600,
                   test_parallelism=1, # serial tests
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=4),

        build_test(name_override="ci-kubernetes-kops-al2023-aws-alpha-features",
                   cloud="aws",
                   distro="al2023",
                   networking="kubenet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   build_cluster="k8s-infra-kops-prow-build",
                   extra_flags=[
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                       "--set=spec.kubeAPIServer.runtimeConfig=api/all=true"
                   ],
                   kubernetes_feature_gates="AllAlpha,AllBeta,-EventedPLEG",
                   focus_regex=r'\[Feature:(AdmissionWebhookMatchConditions|InPlacePodVerticalScaling|StorageVersionAPI|PodPreset|StatefulSetAutoDeletePVC)\]|Networking',
                   skip_regex=r'\[Feature:(SCTPConnectivity|Volumes|Networking-Performance)\]|IPv6|csi-hostpath-v0',
                   test_timeout_minutes=240,
                   test_parallelism=4,
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops", "amazon-ec2-kops"],
                   runs_per_day=6),

        build_test(name_override="ci-kubernetes-kops-cos-gce-alpha-features",
                   cloud="gce",
                   distro="cos129",
                   networking="kindnet",
                   k8s_version="ci",
                   kops_channel="alpha",
                   extra_flags=[
                       "--set=spec.kubeAPIServer.logLevel=4",
                       "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                       "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                       "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
                       "--set=spec.kubeAPIServer.runtimeConfig=api/all=true",
                       "--gce-service-account=default",
                   ],
                   kubernetes_feature_gates="AllAlpha,AllBeta,-EventedPLEG",
                   focus_regex=r'\[Feature:(AdmissionWebhookMatchConditions|InPlacePodVerticalScaling|StorageVersionAPI|PodPreset|StatefulSetAutoDeletePVC)\]|Networking',
                   skip_regex=r'\[Feature:(SCTPConnectivity|Volumes|Networking-Performance)\]|IPv6|csi-hostpath-v0',
                   test_timeout_minutes=240,
                   test_parallelism=4,
                   extra_dashboards=["sig-cluster-lifecycle-kubeup-to-kops"],
                   runs_per_day=6),
    ]

    for cloud in ['aws', 'azure', 'gce']:
        for cgroup_driver in ['systemd', 'cgroupfs']:
            results.append(
                build_test(name_override=f"kops-{cloud}-agent-sandbox-benchmark-{cgroup_driver}",
                           cloud=cloud,
                           networking='cilium',
                           k8s_version='stable',
                           feature_flags=['Azure'] if cloud == 'azure' else (),
                           scenario='agent-sandbox',
                           runs_per_day=3,
                           test_timeout_minutes=120,
                           extra_dashboards=['kops-misc'],
                           env={
                               'CGROUP_DRIVER': cgroup_driver,
                           },
                           resources={
                               'requests': {'cpu': 7, 'memory': '14Gi'},
                               'limits': {'cpu': 7, 'memory': '14Gi'},
                           }),
            )
    return results


#######################################
# kops-presubmits-ai-conformance.yaml #
#######################################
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

################################
# kops-periodics-versions.yaml #
################################
def generate_conformance():
    results = []
    for version in k8s_versions:
        results.append(
            build_test(
                cloud='aws',
                k8s_version=version.replace('master', 'ci'),
                kops_channel='alpha',
                name_override=f"kops-aws-conformance-{version.replace('.', '-')}",
                networking='calico',
                distro="u2404",
                extra_flags=["--node-size=t3.large",
                             "--control-plane-size=t3.large",
                             "--set=cluster.spec.updatePolicy=external",
                             "--set=cluster.spec.networking.calico.wireguardEnabled=false"],
                test_parallelism=1,
                test_timeout_minutes=200,
                extra_dashboards=['kops-conformance', 'conformance-all', 'conformance-ec2'],
                runs_per_day=1,
                focus_regex=r'\[Conformance\]',
                skip_regex=r'\[NoSkip\]'
            )
        )
        results.append(
            build_test(
                cloud='aws',
                k8s_version=version.replace('master', 'ci'),
                kops_channel='alpha',
                name_override=f"kops-aws-conformance-arm64-{version.replace('.', '-')}",
                networking='calico',
                distro="u2404arm64",
                extra_flags=["--node-size=t4g.large,t4g.xlarge",
                             "--control-plane-size=t4g.large,t4g.xlarge",
                             "--set=cluster.spec.updatePolicy=external",
                             "--set=cluster.spec.networking.calico.wireguardEnabled=false"],
                test_parallelism=1,
                test_timeout_minutes=200,
                extra_dashboards=['kops-conformance', 'conformance-all', 'conformance-arm64', 'conformance-ec2'],
                runs_per_day=1,
                focus_regex=r'\[Conformance\]',
                skip_regex=r'\[NoSkip\]'
            )
        )
        results.append(
            build_test(
                cloud='azure',
                k8s_version=version.replace('master', 'ci'),
                kops_channel='alpha',
                name_override=f"kops-azure-conformance-{version.replace('.', '-')}",
                networking='calico',
                distro="u2404",
                feature_flags=['Azure'],
                extra_flags=["--set=cluster.spec.updatePolicy=external",
                             "--set=cluster.spec.networking.calico.wireguardEnabled=false"],
                test_parallelism=1,
                test_timeout_minutes=200,
                extra_dashboards=['kops-conformance', 'conformance-all', 'conformance-azure'],
                runs_per_day=2,
                focus_regex=r'\[Conformance\]',
                skip_regex=r'\[NoSkip\]'
            )
        )

    results.append(
        build_test(
            cloud="aws",
            k8s_version="stable",
            kops_channel="alpha",
            name_override="kops-ai-conformance",
            scenario="ai-conformance",
            extra_dashboards=["kops-conformance", 'conformance-all'],
            runs_per_day=3,
        )
    )

    return results

###############################
# kops-periodics-distros.yaml #
###############################
def generate_distros():
    results = []
    for distro, distro_kops_versions in aws_distro_options.items():
        if None not in distro_kops_versions:
            continue
        distro_short = distro_shortener(distro)
        extra_flags = []
        if 'arm64' in distro:
            extra_flags.extend([
                "--node-size=m6g.large,m6g.xlarge",
                "--control-plane-size=m6g.large,m6g.xlarge"
            ])
        if 'rhel10' in distro or 'rocky10' in distro:
            extra_flags.extend([
                "--set=cluster.spec.networking.cilium.enableBPFMasquerade=true",
            ])
        results.append(
            build_test(distro=distro_short,
                       networking='cilium',
                       k8s_version='stable',
                       kops_channel='alpha',
                       name_override=f"kops-aws-distro-{distro_short}",
                       extra_dashboards=['kops-distros'],
                       extra_flags=extra_flags,
                       runs_per_day=3,
                       )
        )
    return results

###############################
# kops-presubmits-distros.yaml #
###############################
def generate_presubmits_distros():
    results = []
    for distro, distro_kops_versions in aws_distro_options.items():
        if None not in distro_kops_versions:
            continue
        distro_short = distro_shortener(distro)
        extra_flags = []
        if 'arm64' in distro:
            extra_flags.extend([
                "--node-size=m6g.large,m6g.xlarge",
                "--control-plane-size=m6g.large,m6g.xlarge"
            ])
        cilium_extra_flags = list(extra_flags)
        if 'rhel10' in distro or 'rocky10' in distro:
            cilium_extra_flags.extend([
                "--set=cluster.spec.networking.cilium.enableBPFMasquerade=true",
            ])
        results.append(
            presubmit_test(
                distro=distro_short,
                networking='cilium',
                k8s_version='stable',
                kops_channel='alpha',
                name=f"pull-kops-aws-distro-{distro}",
                tab_name=f"e2e-aws-{distro}",
                extra_flags=cilium_extra_flags,
                always_run=False,
            )
        )
        results.append(
            presubmit_test(
                distro=distro_short,
                networking='kindnet',
                k8s_version='stable',
                kops_channel='alpha',
                name=f"pull-kops-aws-kindnet-{distro}",
                tab_name=f"pull-kops-aws-kindnet-{distro}",
                extra_flags=extra_flags,
                always_run=False,
            )
        )
    for distro, distro_kops_versions in gce_distro_options.items():
        if None not in distro_kops_versions:
            continue
        distro_short = distro_shortener(distro)
        extra_flags = ["--gce-service-account=default"] # Workaround for test-infra#24747
        if 'arm64' in distro:
            extra_flags.extend([
                "--node-size=t2a-standard-2",
                "--control-plane-size=t2a-standard-2",
                "--zones=us-central1-a",
            ])
        # If we are not using cos or ubuntu, we need to use startup-script
        # instead of cloud-init
        if not distro.startswith(("ubuntu", "cos")):
            extra_flags.extend([
                "--set=cluster.spec.cloudProvider.gce.useStartupScript=true"
            ])
        cilium_extra_flags = list(extra_flags)
        if 'rhel10' in distro or 'rocky10' in distro:
            cilium_extra_flags.extend([
                "--set=cluster.spec.networking.cilium.enableBPFMasquerade=true",
            ])
        results.append(
            presubmit_test(
                cloud="gce",
                distro=distro_short,
                networking='cilium',
                k8s_version='stable',
                kops_channel='alpha',
                name=f"pull-kops-gce-distro-{distro}",
                tab_name=f"e2e-gce-{distro}",
                extra_flags=cilium_extra_flags,
                always_run=False,
            )
        )
        results.append(
            presubmit_test(
                cloud="gce",
                distro=distro_short,
                networking='gce',
                k8s_version='stable',
                kops_channel='alpha',
                name=f"pull-kops-gce-ipalias-{distro}",
                tab_name=f"pull-kops-gce-ipalias-{distro}",
                extra_flags=extra_flags,
                always_run=False,
            )
        )
    return results

#######################################
# kops-periodics-network-plugins.yaml #
#######################################
def generate_network_plugins():
    """Render the periodic test for each supported provider and plugin."""
    plugins = network_plugins_periodics['plugins']
    supports_aws = network_plugins_periodics['supports_aws']
    supports_azure = network_plugins_periodics['supports_azure']
    supports_gce = network_plugins_periodics['supports_gce']
    results = []
    k8s_version = 'stable'
    for plugin in plugins:
        networking_arg = _NETWORKING_ALIASES.get(plugin, plugin)
        if plugin in supports_aws:
            extra_flags = [
                '--node-size=t3.large',
                *_aws_network_flags(networking_arg, disable_calico_wireguard=True),
            ]
            results.append(
                build_test(
                    cloud="aws",
                    k8s_version=k8s_version,
                    kops_channel='alpha',
                    name_override=f"kops-aws-cni-{plugin}",
                    networking=networking_arg,
                    extra_flags=extra_flags,
                    extra_dashboards=['kops-network-plugins'],
                    runs_per_day=3,
                )
            )
        if plugin in supports_azure:
            results.append(
                build_test(
                    cloud="azure",
                    k8s_version=k8s_version,
                    kops_channel='alpha',
                    feature_flags=['Azure'],
                    name_override=f"kops-azure-cni-{plugin}",
                    networking=networking_arg,
                    extra_dashboards=['kops-network-plugins'],
                    runs_per_day=2
                )
            )
        if plugin in supports_gce:
            results.append(
                build_test(
                    cloud="gce",
                    k8s_version=k8s_version,
                    kops_channel='alpha',
                    name_override=f"kops-gce-cni-{networking_arg.replace('gce', 'ipalias')}",
                    networking=networking_arg,
                    extra_flags=['--gce-service-account=default'],
                    extra_dashboards=['kops-network-plugins'],
                    runs_per_day=8,
                )
            )

    return results

################################
# kops-periodics-upgrades.yaml #
################################
def generate_upgrades():
    def shorten(version):
        version = re.sub(r'^v', '', version)
        version = re.sub(r'^(\d+\.\d+)\.\d+$', r'\g<1>', version)
        return version.replace('.', '')
    results = []
    for versions in upgrade_versions_list:
        kops_a = versions[0][0]
        k8s_a = versions[0][1]
        kops_b = versions[1][0]
        k8s_b = versions[1][1]
        job_name = f"kops-aws-upgrade-k{shorten(k8s_a)}-ko{shorten(kops_a)}-to-k{shorten(k8s_b)}-ko{shorten(kops_b)}"
        runs_per_day = 3 if kops_b == 'latest' else 1
        env = {
            'KOPS_VERSION_A': kops_a,
            'K8S_VERSION_A': k8s_a,
            'KOPS_VERSION_B': kops_b,
            'K8S_VERSION_B': k8s_b,
        }
        addonsenv = {
            'KOPS_VERSION_A': kops_a,
            'K8S_VERSION_A': k8s_a,
            'KOPS_VERSION_B': kops_b,
            'K8S_VERSION_B': k8s_b,
            'KOPS_SKIP_E2E': '1',
            'KOPS_TEMPLATE': 'tests/e2e/templates/many-addons.yaml.tmpl',
            'KOPS_CONTROL_PLANE_COUNT': '3',
        }

        results.append(
            build_test(name_override=job_name,
                       distro='u2204',
                       networking='calico',
                       k8s_version='stable',
                       kops_channel='alpha',
                       extra_dashboards=['kops-upgrades'],
                       runs_per_day=runs_per_day,
                       test_timeout_minutes=120,
                       scenario='upgrade-ab',
                       env=env,
                       )
        )
        results.append(
            build_test(name_override=job_name + "-many-addons",
                       distro='u2204',
                       networking='calico',
                       k8s_version='stable',
                       kops_channel='alpha',
                       extra_dashboards=['kops-upgrades-many-addons'],
                       test_timeout_minutes=120,
                       runs_per_day=runs_per_day,
                       scenario='upgrade-ab',
                       env=addonsenv,
                       )
        )
    return results

dns_none_upgrade_pairs = [
    ("1.35", "v1.35.5", "latest", "v1.36.1"),
]

def generate_periodics_upgrades_dns_none():
    results = []
    for cloud in ("aws", "azure", "gce"):
        for kops_a, k8s_a, kops_b, k8s_b in dns_none_upgrade_pairs:
            extra_flags = [
                "--networking=cilium",
                "--dns=none",
                "--api-loadbalancer-type=public",
            ]
            if cloud == 'gce':
                extra_flags.append("--gce-service-account=default")
            results.append(build_test(
                name_override=f"kops-{cloud}-upgrade-dns-none",
                cloud=cloud,
                distro='u2404',
                networking="cilium",
                k8s_version="stable",
                kops_channel="alpha",
                feature_flags=['Azure'] if cloud == 'azure' else (),
                extra_dashboards=["kops-upgrades"],
                runs_per_day=1 if cloud == 'azure' else 3,
                test_timeout_minutes=120,
                scenario="upgrade-ab",
                extra_flags=extra_flags,
                env={
                    'KOPS_VERSION_A': kops_a,
                    'K8S_VERSION_A': k8s_a,
                    'KOPS_VERSION_B': kops_b,
                    'K8S_VERSION_B': k8s_b,
                    'KOPS_SKIP_E2E': '1',
                    'KOPS_CONTROL_PLANE_COUNT': '3',
                },
            ))
    return results

##############################
# kops-periodics-dns-none.yaml #
##############################
def generate_periodics_dns_none():
    results = []
    for cloud in ("aws", "azure", "gce", "do"):
        extra_flags = [
            "--control-plane-count=1",
            "--node-count=4",
            "--dns=none",
            "--api-loadbalancer-type=public",
        ]
        if cloud == 'gce':
            extra_flags.append("--gce-service-account=default")
        results.append(build_test(
            name_override=f"kops-{cloud}-dns-none",
            cloud=cloud,
            distro='u2404',
            networking='cilium',
            k8s_version='stable',
            kops_channel='alpha',
            feature_flags=['Azure'] if cloud == 'azure' else (),
            runs_per_day=1 if cloud == 'azure' else 3,
            extra_dashboards=['kops-misc'],
            extra_flags=extra_flags,
        ))
    for cloud in ("aws", "azure", "gce", "do"):
        extra_flags = [
            "--control-plane-count=3",
            "--node-count=4",
            "--dns=none",
            "--api-loadbalancer-type=public",
        ]
        if cloud == 'gce':
            extra_flags.append("--gce-service-account=default")
        results.append(build_test(
            name_override=f"kops-{cloud}-dns-none-ha",
            cloud=cloud,
            distro='u2404',
            networking='cilium',
            k8s_version='stable',
            kops_channel='alpha',
            feature_flags=['Azure'] if cloud == 'azure' else (),
            runs_per_day=1 if cloud == 'azure' else 3,
            extra_dashboards=['kops-misc'],
            extra_flags=extra_flags,
        ))
    return results

###############################
# kops-presubmits-dns-none.yaml #
###############################
def generate_presubmits_dns_none():
    results = []
    for cloud in ("aws", "azure", "gce", "do"):
        extra_flags = [
            "--control-plane-count=1",
            "--node-count=4",
            "--dns=none",
            "--api-loadbalancer-type=public",
        ]
        if cloud == 'gce':
            extra_flags.append("--gce-service-account=default")
        results.append(presubmit_test(
            name=f"pull-kops-{cloud}-dns-none",
            cloud=cloud,
            distro='u2404',
            networking='cilium',
            k8s_version='stable',
            kops_channel='alpha',
            feature_flags=['Azure'] if cloud == 'azure' else (),
            optional=True,
            extra_flags=extra_flags,
        ))
    for cloud in ("aws", "azure", "gce", "do"):
        extra_flags = [
            "--control-plane-count=3",
            "--node-count=4",
            "--dns=none",
            "--api-loadbalancer-type=public",
        ]
        if cloud == 'gce':
            extra_flags.append("--gce-service-account=default")
        results.append(presubmit_test(
            name=f"pull-kops-{cloud}-dns-none-ha",
            cloud=cloud,
            distro='u2404',
            networking='cilium',
            k8s_version='stable',
            kops_channel='alpha',
            feature_flags=['Azure'] if cloud == 'azure' else (),
            optional=True,
            extra_flags=extra_flags,
        ))
    return results

def generate_presubmits_upgrades_dns_none():
    results = []
    for cloud in ("aws", "azure", "gce"):
        for kops_a, k8s_a, kops_b, k8s_b in dns_none_upgrade_pairs:
            extra_flags = [
                "--networking=cilium",
                "--dns=none",
                "--api-loadbalancer-type=public",
            ]
            if cloud == 'gce':
                extra_flags.append("--gce-service-account=default")
            results.append(presubmit_test(
                name=f"pull-kops-{cloud}-upgrade-dns-none",
                optional=True,
                cloud=cloud,
                distro='u2404',
                networking='cilium',
                k8s_version='stable',
                kops_channel='alpha',
                feature_flags=['Azure'] if cloud == 'azure' else (),
                test_timeout_minutes=120,
                scenario='upgrade-ab',
                extra_flags=extra_flags,
                env={
                    'KOPS_VERSION_A': kops_a,
                    'K8S_VERSION_A': k8s_a,
                    'KOPS_VERSION_B': kops_b,
                    'K8S_VERSION_B': k8s_b,
                    'KOPS_SKIP_E2E': '1',
                    'KOPS_CONTROL_PLANE_COUNT': '3',
                },
            ))
    return results

###############################
# kops-presubmits-scale.yaml #
###############################
def generate_presubmits_scale():
    results = [
        presubmit_test(
            name='pull-kops-ec2-master-scale-performance-5000',
            scenario='scalability',
            build_cluster='eks-prow-build-cluster',
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='amazonvpc',
            always_run=False,
            optional=True,
            test_timeout_minutes=450,
            job_queue_name="5k-aws-scale-test",
            use_preset_for_account_creds='preset-aws-credential-boskos-scale-001-kops',
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-ec2-common',
                'preset-kops-scalability-ec2-5000-node',
            ],
            tolerations=[{
                'key': 'highmem',
                'operator': 'Exists',
            }],
            resources={
                'requests': {'cpu': 7, 'memory': '40Gi'},
                'limits': {'cpu': 7, 'memory': '40Gi'},
            },
        ),
        presubmit_test(
            name='pull-kops-ec2-master-scale-performance-5000-experimental',
            scenario='scalability',
            build_cluster='eks-prow-build-cluster',
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='amazonvpc',
            always_run=False,
            optional=True,
            test_timeout_minutes=450,
            job_queue_name="5k-aws-scale-test",
            use_preset_for_account_creds='preset-aws-credential-boskos-scale-001-kops',
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-ec2-common',
                'preset-kops-scalability-ec2-5000-node',
                'preset-kops-scalability-ec2-experimental',
            ],
            tolerations=[{
                'key': 'highmem',
                'operator': 'Exists',
            }],
            resources={
                'requests': {'cpu': 7, 'memory': '40Gi'},
                'limits': {'cpu': 7, 'memory': '40Gi'},
            },
        ),
        presubmit_test(
            name='pull-kops-ec2-master-scale-performance-100',
            scenario='scalability',
            build_cluster="eks-prow-build-cluster",
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='amazonvpc',
            always_run=False,
            test_timeout_minutes=450,
            use_preset_for_account_creds='preset-aws-credential-boskos-scale-001-kops',
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-ec2-common',
                'preset-kops-scalability-ec2-100-node',
            ]
        ),
        presubmit_test(
            name='pull-kops-ec2-master-scale-correctness-100',
            scenario='scalability',
            build_cluster="eks-prow-build-cluster",
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='amazonvpc',
            always_run=False,
            optional=True,
            test_timeout_minutes=450,
            use_preset_for_account_creds='preset-aws-credential-boskos-scale-001-kops',
            env={'SCALE_SCENARIO': 'correctness'},
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-ec2-common',
                'preset-kops-scalability-ec2-100-node',
            ]
        ),
        presubmit_test(
            name='pull-kops-ec2-master-scale-correctness-2000',
            scenario='scalability',
            build_cluster="eks-prow-build-cluster",
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='amazonvpc',
            always_run=False,
            optional=True,
            test_timeout_minutes=450,
            tolerations=[{
                'key': 'highmem',
                'operator': 'Exists',
            }],
            resources={
                'requests': {'cpu': 7, 'memory': '40Gi'},
                'limits': {'cpu': 7, 'memory': '40Gi'},
            },
            use_preset_for_account_creds='preset-aws-credential-boskos-scale-001-kops',
            env={'SCALE_SCENARIO': 'correctness'},
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-ec2-common',
                'preset-kops-scalability-ec2-2000-node',
            ]
        ),
        presubmit_test(
            name='pull-kops-gce-master-scale-correctness-100',
            scenario='scalability',
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='gce',
            cloud="gce",
            always_run=False,
            optional=True,
            test_timeout_minutes=450,
            env={'SCALE_SCENARIO': 'correctness'},
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-gce-common',
                'preset-kops-scalability-gce-100-node',
            ]
        ),
        presubmit_test(
            name='pull-kops-gce-cos-master-scale-correctness-100',
            scenario='scalability',
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='gce',
            cloud="gce",
            always_run=False,
            optional=True,
            test_timeout_minutes=450,
            env={'SCALE_SCENARIO': 'correctness', 'INSTANCE_IMAGE': 'cos-cloud/cos-129-19506-505-8'},
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-gce-common',
                'preset-kops-scalability-gce-100-node',
            ]
        ),
        presubmit_test(
            name='pull-kops-gce-master-scale-performance-5000',
            scenario='scalability',
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='gce',
            cloud="gce",
            always_run=False,
            job_queue_name="5k-gce-scale-test",
            test_timeout_minutes=450,
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-gce-common',
                'preset-kops-scalability-gce-5000-node',
            ],
            tolerations=[{
                'key': 'highmem',
                'operator': 'Exists',
            }],
            resources={
                'requests': {'cpu': 7, 'memory': '40Gi'},
                'limits': {'cpu': 7, 'memory': '40Gi'},
            },
        ),
        presubmit_test(
            name='pull-kops-gce-master-scale-performance-100',
            scenario='scalability',
            # only helps with setting the right anotation test.kops.k8s.io/networking
            networking='gce',
            cloud="gce",
            always_run=False,
            run_if_changed=r'^tests\/e2e\/scenarios\/scalability\/run-test.sh',
            test_timeout_minutes=450,
            presets=[
                'preset-kops-scalability-common',
                'preset-kops-scalability-gce-common',
                'preset-kops-scalability-gce-100-node',
            ]
        ),
    ]

    for cloud in ['aws', 'azure', 'gce']:
        for cgroup_driver in ['systemd', 'cgroupfs']:
            results.append(
                presubmit_test(
                    name=f'pull-kops-{cloud}-agent-sandbox-benchmark-{cgroup_driver}',
                    scenario='agent-sandbox',
                    cloud=cloud,
                    networking='cilium',
                    feature_flags=['Azure'] if cloud == 'azure' else (),
                    always_run=False,
                    optional=True,
                    test_timeout_minutes=120,
                    env={
                        'CGROUP_DRIVER': cgroup_driver,
                    },
                    resources={
                        'requests': {'cpu': 7, 'memory': '14Gi'},
                        'limits': {'cpu': 7, 'memory': '14Gi'},
                    },
                )
            )
    return results

#################################
# kops-periodics-nftables.yaml #
#################################
def generate_nftables():
    results = []
    for distro, distro_kops_versions in aws_distro_options.items():
        if None not in distro_kops_versions:
            continue
        distro_short = distro_shortener(distro)
        extra_flags = ["--set=cluster.spec.kubeProxy.proxyMode=nftables"]
        if 'arm64' in distro:
            extra_flags.extend([
                "--node-size=m6g.large,m6g.xlarge",
                "--control-plane-size=m6g.large,m6g.xlarge"
            ])
        results.append(
            build_test(
                cloud="aws",
                distro=distro_short,
                k8s_version="stable",
                networking="kindnet",
                kops_channel="alpha",
                name_override=f"kops-aws-nftables-{distro_short}",
                extra_flags=extra_flags,
                extra_dashboards=["kops-nftables"],
                runs_per_day=3,
            )
        )
    for distro, distro_kops_versions in gce_distro_options.items():
        if None not in distro_kops_versions:
            continue
        distro_short = distro_shortener(distro)
        extra_flags = [
            "--set=cluster.spec.kubeProxy.proxyMode=nftables",
            "--gce-service-account=default",
        ]
        if 'arm64' in distro:
            extra_flags.extend([
                "--node-size=t2a-standard-2",
                "--control-plane-size=t2a-standard-2",
                "--zones=us-central1-a",
            ])
        # If we are not using cos or ubuntu, we need to use startup-script
        # instead of cloud-init
        if not distro.startswith(("ubuntu", "cos")):
            extra_flags.extend([
                "--set=cluster.spec.cloudProvider.gce.useStartupScript=true"
            ])
        results.append(
            build_test(
                cloud="gce",
                distro=distro_short,
                k8s_version="stable",
                networking="kindnet",
                kops_channel="alpha",
                name_override=f"kops-gce-nftables-{distro_short}",
                extra_flags=extra_flags,
                extra_dashboards=["kops-nftables"],
                runs_per_day=3,
            )
        )
    return results

################################
# kops-periodics-versions.yaml #
################################
def generate_versions():
    results = []
    for version in k8s_versions:
        results.extend([
            build_test(
                cloud='aws',
                k8s_version=version.replace('master', 'ci'),
                kops_channel='alpha',
                name_override=f"kops-aws-k8s-{version.replace('.', '-')}",
                networking='calico',
                extra_dashboards=['kops-versions'],
                runs_per_day=8,
            ),
            build_test(
                cloud='gce',
                distro='u2604',
                k8s_version=version.replace('master', 'ci'),
                kops_channel='alpha',
                name_override=f"kops-gce-k8s-{version.replace('.', '-')}",
                networking='gce',
                extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
                extra_dashboards=['kops-versions'],
                runs_per_day=8,
            )
        ])
    return results


# kops-presubmits-branch.yaml #
######################
def generate_presubmits_branch():
    results = []
    for version in ['1.37', '1.36', '1.35', '1.34', '1.33']:
        results.extend([
            presubmit_test(
                name=f"pull-kops-e2e-k8s-aws-calico-{version.replace('.', '-')}",
                tab_name=f"e2e-aws-cilium-{version.replace('.', '-')}",
                branch=f"release-{version}",
                cloud='aws',
                k8s_version=version,
                kops_channel='alpha',
                networking='cilium',
                always_run=True,
            ),
            presubmit_test(
                name=f"pull-kops-e2e-k8s-gce-cilium-{version.replace('.', '-')}",
                tab_name=f"e2e-gce-cilium-{version.replace('.', '-')}",
                branch=f"release-{version}",
                k8s_version=version,
                cloud='gce',
                kops_channel='alpha',
                networking='cilium',
                always_run=True,
                extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
            ),
        ])
    return results

########################################
# kops-presubmits-network-plugins.yaml #
########################################
def generate_presubmits_network_plugins():
    """Render presubmits for supported networking modes and IP families."""
    plugins: dict[str, str] = network_plugins_presubmits['plugins']
    supports_ipv6 = network_plugins_presubmits['supports_ipv6']
    supports_gce = network_plugins_presubmits['supports_gce']
    supports_aws = network_plugins_presubmits['supports_aws']
    supports_azure = network_plugins_presubmits['supports_azure']
    results = []
    for plugin, run_if_changed in plugins.items():
        k8s_version = 'stable'
        networking_arg = _NETWORKING_ALIASES.get(plugin, plugin)
        if plugin in supports_aws:
            aws_extra_flags = [
                '--control-plane-size=c6g.large',
                '--node-size=t4g.large,t4g.xlarge',
                *_aws_network_flags(networking_arg, disable_calico_wireguard=True),
            ]
            results.append(
                presubmit_test(
                    cloud='aws',
                    distro='u2404arm64',
                    k8s_version=k8s_version,
                    kops_channel='alpha',
                    name=f"pull-kops-e2e-cni-{plugin}",
                    tab_name=f"e2e-{plugin}",
                    networking=networking_arg,
                    extra_flags=aws_extra_flags,
                    run_if_changed=run_if_changed,
                    optional=plugin in ('flannel', 'kuberouter'),
                )
            )
        if plugin in supports_azure:
            results.append(
                presubmit_test(
                    cloud='azure',
                    feature_flags=['Azure'],
                    k8s_version=k8s_version,
                    kops_channel='alpha',
                    name=f"pull-kops-e2e-azure-cni-{plugin}",
                    tab_name=f"e2e-azure-cni-{plugin}",
                    networking=networking_arg,
                    run_if_changed=run_if_changed,
                )
            )
        if plugin in supports_gce:
            results.append(
                presubmit_test(
                    cloud='gce',
                    k8s_version=k8s_version,
                    kops_channel='alpha',
                    name=f"pull-kops-e2e-gce-cni-{plugin}",
                    tab_name=f"e2e-gce-cni-{plugin}",
                    networking=networking_arg,
                    extra_flags=['--gce-service-account=default'],  # Workaround for test-infra#24747.
                    run_if_changed=run_if_changed,
                    optional=True,
                )
            )
        if plugin in supports_ipv6:
            results.append(
                presubmit_test(
                    cloud='aws',
                    name=f"pull-kops-e2e-cni-{plugin}-ipv6",
                    distro='u2404arm64',
                    tab_name=f"e2e-{plugin}-ipv6",
                    networking=networking_arg,
                    extra_flags=['--ipv6',
                                 '--topology=private',
                                 '--bastion',
                                 '--dns=public',
                                 ],
                    run_if_changed=None if plugin == 'amazonvpc' else run_if_changed,
                    optional=True,
                )
            )

    return results

############################
# kops-presubmits-e2e.yaml #
############################
def generate_presubmits_e2e():
    jobs = [
        presubmit_test(
            distro='u2404arm64',
            k8s_version='ci',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-ci',
            networking='calico',
            tab_name='e2e-containerd-ci',
            always_run=False,
            focus_regex=r'\[Conformance\]|\[NodeConformance\]',
        ),
        presubmit_test(
            distro='u2404arm64',
            k8s_version='ci',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-ci-ha',
            networking='calico',
            extra_flags=[
                "--control-plane-count=3",
                "--node-count=6"],
            tab_name='e2e-containerd-ci-ha',
            always_run=False,
            focus_regex=r'\[Conformance\]|\[NodeConformance\]',
        ),
        presubmit_test(
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-aws-calico',
            networking='calico',
            tab_name='e2e-aws-calico',
            always_run=True,
        ),
        presubmit_test(
            distro='al2023',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-aws-amazonvpc',
            extra_flags=[
                "--node-size=r5d.xlarge,r5d.2xlarge",
                "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                *AMAZON_VPC_ENV_FLAGS,
                "--set=spec.kubeAPIServer.logLevel=4",
                "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
            ],
            networking='amazonvpc',
            tab_name='e2e-aws-amazonvpc',
            always_run=True,
        ),
        presubmit_test(
            distro='u2404',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-aws-amazonvpc-u2404',
            extra_flags=[
                "--node-size=r5d.xlarge,r5d.2xlarge",
                "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                *AMAZON_VPC_ENV_FLAGS,
                "--set=spec.kubeAPIServer.logLevel=4",
                "--set=spec.kubeAPIServer.auditLogMaxSize=2000000000",
                "--set=spec.kubeAPIServer.enableAggregatorRouting=true",
                "--set=spec.kubeAPIServer.auditLogPath=/var/log/kube-apiserver-audit.log",
            ],
            networking='amazonvpc',
            tab_name='e2e-aws-amazonvpc-u2404',
            optional=True,
        ),
        presubmit_test(
            distro='al2027',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-aws-amazonvpc-al2027',
            extra_flags=[
                "--node-size=r5d.xlarge,r5d.2xlarge",
                "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                *AMAZON_VPC_ENV_FLAGS,
            ],
            networking='amazonvpc',
            tab_name='e2e-aws-amazonvpc-al2027',
            optional=True,
        ),
        presubmit_test(
            distro='al2027',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-aws-cilium-eni-al2027',
            extra_flags=[
                "--node-size=r5d.xlarge,r5d.2xlarge",
                "--control-plane-size=r5d.xlarge,r5d.2xlarge",
                *CILIUM_ENI_EXTRA_CONFIG_FLAGS,
            ],
            networking='cilium-eni',
            tab_name='e2e-aws-cilium-eni-al2027',
            optional=True,
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='stable',
            distro='deb12arm64',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-distro-debian12-arm64',
            networking='kindnet',
            always_run=False,
            extra_flags=[
                "--gce-service-account=default",
                "--node-size=t2a-standard-2",
                "--control-plane-size=t2a-standard-2",
                "--zones=us-central1-a"
            ],
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='stable',
            distro='deb13',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-distro-debian13',
            networking='kindnet',
            always_run=False,
            extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-cilium',
            networking='cilium',
            tab_name='e2e-gce-cilium',
            always_run=True,
            extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='ci',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-kindnet-hyperdisk',
            networking='kindnet',
            tab_name='e2e-gce-kindnet-hyperdisk',
            always_run=False,
            extra_flags=[
                "--zones=us-east1-b",
                "--node-size=c4-standard-4",
                "--control-plane-size=c4-standard-2",
                "--set spec.cloudProvider.gce.pdCSIDriver.defaultStorageClassName=balanced-storage",
                "--set spec.etcdClusters[*].etcdMembers[*].volumeIOPS=10000",
                "--set spec.etcdClusters[*].etcdMembers[*].volumeThroughput=1000",
                "--set spec.etcdClusters[*].etcdMembers[*].volumeSize=60",
                "--set spec.etcdClusters[*].etcdMembers[*].volumeType=hyperdisk-balanced",
                "--gce-service-account=default"
            ],
            instance_groups_overrides=[
                "spec.rootVolume.type=hyperdisk-balanced",
                "spec.rootVolume.size=60",
                "spec.rootVolume.iops=10000",
                "spec.rootVolume.throughput=1000",
            ]
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-cilium-etcd',
            networking='cilium-etcd',
            tab_name='e2e-gce-cilium-etcd',
            always_run=False,
            extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-ipalias',
            networking='gce',
            tab_name='e2e-gce',
            always_run=True,
            extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='stable',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-long-cluster-name',
            networking='cilium',
            tab_name='e2e-gce-long-name',
            always_run=False,
            extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
        ),
        presubmit_test(
            cloud='gce',
            k8s_version='ci',
            kops_channel='alpha',
            name='pull-kops-e2e-k8s-gce-ci',
            networking='cilium',
            tab_name='e2e-gce-ci',
            always_run=False,
            extra_flags=["--gce-service-account=default"], # Workaround for test-infra#24747
        ),
        presubmit_test(
            name="pull-kops-e2e-aws-load-balancer-controller",
            cloud="aws",
            distro="u2204",
            networking="calico",
            scenario="aws-lb-controller",
            tab_name="pull-kops-e2e-aws-load-balancer-controller",
        ),

        presubmit_test(
            name="pull-kops-e2e-metrics-server",
            cloud="aws",
            distro="u2404",
            networking="calico",
            scenario="metrics-server",
            tab_name="pull-kops-e2e-aws-metrics-server",
            extra_refs=[
                {
                    'org': 'kubernetes-sigs',
                    'repo': 'metrics-server',
                    'base_ref': 'master',
                    'path_alias': 'sigs.k8s.io/metrics-server',
                }
            ],
        ),

        presubmit_test(
            name="pull-kops-e2e-pod-identity-webhook",
            cloud="aws",
            distro="u2404",
            networking="calico",
            scenario="podidentitywebhook",
            tab_name="pull-kops-e2e-aws-pod-identity-webhook",
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-external-dns",
            cloud="aws",
            networking="calico",
            extra_flags=[
                '--set=cluster.spec.externalDNS.provider=external-dns',
                '--dns=public',
            ],
        ),
        presubmit_test(
            name="pull-kops-e2e-aws-ipv6-external-dns",
            cloud="aws",
            networking="calico",
            extra_flags=[
                '--ipv6',
                '--bastion',
                '--set=cluster.spec.externalDNS.provider=external-dns',
                '--dns=public',
            ],
        ),
        presubmit_test(
            name="pull-kops-e2e-aws-node-local-dns",
            cloud="aws",
            distro='u2404arm64',
            extra_flags=[
                '--set=cluster.spec.kubeDNS.nodeLocalDNS.enabled=true'
            ],
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-apiserver-nodes",
            cloud="aws",
            template_path="/home/prow/go/src/k8s.io/kops/tests/e2e/templates/apiserver.yaml.tmpl",
            feature_flags=['APIServerNodes']
        ),

        presubmit_test(
            name="pull-kops-e2e-arm64",
            cloud="aws",
            distro="u2404arm64",
            networking="calico",
            extra_flags=["--node-size=m6g.large,m6g.xlarge",
                         "--control-plane-size=m6g.large,m6g.xlarge"],
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-dns-none",
            cloud="aws",
            distro="u2404arm64",
            networking="calico",
            extra_flags=["--dns=none"],
        ),
        presubmit_test(
            name="pull-kops-e2e-gce-dns-none",
            cloud="gce",
            networking="calico",
            extra_flags=["--dns=none", "--gce-service-account=default"],
            optional=True,
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-ip-based-node-names",
            cloud="aws",
            distro="u2404arm64",
            networking="cilium",
            always_run=False,
            extra_flags=["--set=cluster.spec.cloudProvider.aws.useIPBasedNodeNames=true"],
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-cgroupfs",
            cloud="aws",
            tab_name="e2e-aws-cgroupfs",
            extra_flags=["--set=cluster.spec.kubelet.cgroupDriver=cgroupfs"],
            always_run=False,
            optional=True,
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-nlb",
            cloud="aws",
            distro="u2404arm64",
            networking="calico",
            extra_flags=[
                "--api-loadbalancer-type=public",
                "--api-loadbalancer-class=network"
            ],
        ),

        presubmit_test(
            name="pull-kops-e2e-aws-terraform",
            cloud="aws",
            distro="u2404arm64",
            terraform_version="1.5.5",
            extra_flags=[
                "--dns=public",
            ],
        ),
        presubmit_test(
            name="pull-kops-e2e-aws-ipv6-terraform",
            cloud="aws",
            distro="u2404arm64",
            terraform_version="1.5.5",
            extra_flags=[
                '--ipv6',
                '--bastion',
                '--dns=public',
            ],
        ),
        presubmit_test(
            name="pull-kops-scenario-aws-karpenter",
            cloud="aws",
            networking="cilium",
            kops_channel="alpha",
            k8s_version="stable",
            scenario='karpenter',
            extra_dashboards=['kops-misc'],
        ),
        presubmit_test(
            distro='u2404arm64',
            name="pull-kops-e2e-aws-karpenter",
            # run_if_changed=r'^upup\/models\/cloudup\/resources\/addons\/karpenter\.sh\/',
            networking="cilium",
            kops_channel="alpha",
            scenario="karpenter",
        ),
        presubmit_test(
            distro='u2404arm64',
            name="pull-kops-e2e-aws-ipv6-karpenter",
            #run_if_changed=r'^upup\/models\/cloudup\/resources\/addons\/karpenter\.sh\/',
            networking="cilium",
            kops_channel="alpha",
            scenario="karpenter",
            extra_flags=["--ipv6", "--topology=private", "--bastion"],
        ),
        presubmit_test(
            name="pull-kops-kubernetes-e2e-ubuntu-gce-build",
            run_if_changed=r'^tests/e2e',
            cloud="gce",
            scenario="build",
            extra_refs=[
                {
                    'org': 'kubernetes',
                    'repo': 'kubernetes',
                    'base_ref': 'master',
                    'path_alias': 'k8s.io/kubernetes',
                }
            ],
            presets=[
                'preset-dind-enabled',
            ]
        ),
        presubmit_test(
            name="pull-kops-kubernetes-e2e-ubuntu-ec2-build",
            run_if_changed=r'^tests/e2e',
            cloud="aws",
            optional=True,
            kops_channel="alpha",
            scenario="build",
            extra_refs=[
                {
                    'org': 'kubernetes',
                    'repo': 'kubernetes',
                    'base_ref': 'master',
                    'path_alias': 'k8s.io/kubernetes',
                }
            ],
            presets=[
                'preset-dind-enabled',
            ]
        ),
        presubmit_test(
            name="pull-kops-aws-upgrade-k135-ko135-to-k137-kolatest-many-addons",
            optional=True,
            distro='u2404',
            networking='cilium',
            k8s_version='stable',
            kops_channel='alpha',
            test_timeout_minutes=150,
            run_if_changed=r'^upup\/(models\/cloudup\/resources\/addons\/|pkg\/fi\/cloudup\/bootstrapchannelbuilder\/)',
            scenario='upgrade-ab',
            env={
                'KOPS_VERSION_A': "1.35",
                'K8S_VERSION_A': "v1.35.8",
                'KOPS_VERSION_B': "latest",
                'K8S_VERSION_B': "v1.37.0",
                'KOPS_SKIP_E2E': '1',
                'KOPS_TEMPLATE': 'tests/e2e/templates/many-addons.yaml.tmpl',
                'KOPS_CONTROL_PLANE_COUNT': '3',
            }
        ),
        presubmit_test(
            name="pull-kops-aws-upgrade-k136-ko136-to-k137-kolatest-many-addons",
            optional=True,
            distro='u2404',
            networking='cilium',
            k8s_version='stable',
            kops_channel='alpha',
            test_timeout_minutes=150,
            run_if_changed=r'^upup\/(models\/cloudup\/resources\/addons\/|pkg\/fi\/cloudup\/bootstrapchannelbuilder\/)',
            scenario='upgrade-ab',
            env={
                'KOPS_VERSION_A': "1.36",
                'K8S_VERSION_A': "v1.36.4",
                'KOPS_VERSION_B': "latest",
                'K8S_VERSION_B': "v1.37.0",
                'KOPS_SKIP_E2E': '1',
                'KOPS_TEMPLATE': 'tests/e2e/templates/many-addons.yaml.tmpl',
                'KOPS_CONTROL_PLANE_COUNT': '3',
            }
        ),
        presubmit_test(
            name='presubmit-kops-aws-boskos',
            scenario='aws-boskos',
            always_run=False,
            use_boskos=True,
        ),
        presubmit_test(
            name='presubmit-kops-aws-boskos-kubetest2',
            build_cluster="eks-prow-build-cluster",
            always_run=False,
            use_boskos=True,
            distro="u2404arm64",
            focus_regex=r'\[Conformance\]|\[NodeConformance\]',
            skip_regex=r'\[Slow\]|\[Serial\]|\[Flaky\]',
            extra_flags=[
                "--control-plane-size=c8g.xlarge",
            ],
            extra_dashboards=["kops-misc"],
        ),

        presubmit_test(
            name="pull-kops-kubernetes-e2e-cos-gce-serial",
            cloud="gce",
            distro="cos129",
            networking="kindnet",
            k8s_version="ci",
            kops_channel="alpha",
            extra_flags=[
                "--node-volume-size=100",
                "--gce-service-account=default",
            ],
            focus_regex=r'\[Serial\]',
            skip_regex=r'\[Flaky\]|\[Feature:.+\]',
            test_timeout_minutes=500,
            optional=True,
            test_parallelism=1, # serial tests
        ),

        presubmit_test(
            name="pull-kops-kubernetes-e2e-cos-gce",
            cloud="gce",
            distro="cos129",
            networking="kubenet",
            k8s_version="ci",
            kops_channel="alpha",
            extra_flags=[
                "--node-volume-size=100",
                "--gce-service-account=default",
            ],
            skip_regex=r'\[Slow\]|\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]',
            test_timeout_minutes=40,
            optional=True,
        ),

        presubmit_test(
            name="pull-kops-kubernetes-e2e-cos-gce-slow",
            cloud="gce",
            distro="cos129",
            networking="kubenet",
            k8s_version="ci",
            kops_channel="alpha",
            extra_flags=[
                "--set=spec.networking.networkID=default",
                "--gce-service-account=default",
            ],
            focus_regex=r'\[Slow\]',
            skip_regex=r'\[Serial\]|\[Disruptive\]|\[Flaky\]|\[Feature:.+\]',
            test_timeout_minutes=70,
            optional=True,
        ),

        presubmit_test(
            name="pull-kops-scenario-clusterapi-gcp",
            cloud="gce",
            k8s_version="stable",
            scenario="clusterapi",
            optional=True
        ),

        presubmit_test(
            name="pull-kops-scenario-splitkcp-gcp",
            cloud="gce",
            k8s_version="stable",
            scenario="splitkcp",
            feature_flags=["APIServerNodes", "ExperimentalRoles"],
            optional=True
        ),
    ]

    return jobs

########################
# YAML File Generation #
########################
periodics_files = {
    'kops-periodics-conformance.yaml': generate_conformance,
    'kops-periodics-distros.yaml': generate_distros,
    'kops-periodics-grid.yaml': generate_grid,
    'kops-periodics-misc2.yaml': generate_misc,
    'kops-periodics-network-plugins.yaml': generate_network_plugins,
    'kops-periodics-nftables.yaml': generate_nftables,
    'kops-periodics-upgrades.yaml': generate_upgrades,
    'kops-periodics-versions.yaml': generate_versions,
    'kops-periodics-dns-none.yaml': generate_periodics_dns_none,
    'kops-periodics-upgrades-dns-none.yaml': generate_periodics_upgrades_dns_none,
}

presubmits_files = {
    'kops-presubmits-ai-conformance.yaml': generate_presubmits_ai_conformance,
    'kops-presubmits-distros.yaml':generate_presubmits_distros,
    'kops-presubmits-network-plugins.yaml': generate_presubmits_network_plugins,
    'kops-presubmits-e2e.yaml': generate_presubmits_e2e,
    'kops-presubmits-scale.yaml': generate_presubmits_scale,
    'kops-presubmits-branch.yaml': generate_presubmits_branch,
    'kops-presubmits-dns-none.yaml': generate_presubmits_dns_none,
    'kops-presubmits-upgrades-dns-none.yaml': generate_presubmits_upgrades_dns_none,
}

def output_file(filename: pathlib.Path, contents: str, verify: bool) -> str:
    """Write a generated config or return its verification error."""
    filepath = pathlib.Path(script_dir) / filename
    expected = contents.encode('utf-8')
    if verify:
        try:
            actual = filepath.read_bytes()
        except FileNotFoundError:
            return f"Can't verify content: {filepath} doesn't exist"
        if actual == expected:
            return ''
        sys.stdout.writelines(difflib.context_diff(
            actual.decode('utf-8').splitlines(keepends=True),
            contents.splitlines(keepends=True),
            fromfile=str(filepath),
            tofile=f'{filename} (generated)',
        ))
        return f'Generated content for {filename} differs from existing'

    # Stage beside the destination so replacement is atomic.
    with tempfile.NamedTemporaryFile(dir=filepath.parent, delete=False) as tmp:
        staged = pathlib.Path(tmp.name)
        try:
            tmp.write(expected)
            tmp.close()
            staged.replace(filepath)
        finally:
            staged.unlink(missing_ok=True)
    return ''


_GENERATED_HEADER = '# Test jobs generated by build_jobs.py (do not manually edit)\n'


def _periodics_yaml(jobs):
    """Render a periodic file with its job count and schedule summary."""
    parts = []
    runs_per_week = 0
    for job, runs in jobs:
        parts.append(job)
        runs_per_week += runs
    parts[:0] = (
        _GENERATED_HEADER,
        f'# {len(parts)} jobs, total of {runs_per_week} runs per week\n',
        'periodics:\n',
    )
    return ''.join(parts)


def _presubmits_yaml(jobs):
    """Render a presubmit file for the kubernetes/kops repository."""
    parts = list(jobs)
    parts[:0] = (_GENERATED_HEADER, f'# {len(parts)} jobs\n',
                 'presubmits:\n  kubernetes/kops:\n')
    return ''.join(parts)



def main(argv):
    """Generate or verify all kOps Prow job files."""
    parser = argparse.ArgumentParser(
        prog="kOps {}".format(os.path.basename(__file__)),
        description="Generate kOps job configuration files from templates",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify if generated files are the same as existing",
    )
    args = parser.parse_args(argv)

    errors = []
    for files, render in (
        (periodics_files, _periodics_yaml),
        (presubmits_files, _presubmits_yaml),
    ):
        for filename, generate in files.items():
            if not args.verify:
                print(f'Generating {filename}')
            error = output_file(pathlib.Path(filename), render(generate()), args.verify)
            if error:
                errors.append(error)

    if errors:
        print(f"Errors: {len(errors)}")
        for error in errors:
            print(error)
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
