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


"""Render periodic and presubmit kOps jobs from Jinja templates."""

# pylint: disable=line-too-long,too-many-branches
import hashlib
import json
import math
import os

import jinja2  # pylint: disable=import-error
import yaml

from helpers import (  # pylint: disable=import-error, no-name-in-module
    build_cron,
    create_args,
    aws_distro_images,
    azure_distro_images,
    gce_distro_images,
    aws_distros_ssh_user,
    k8s_version_info,
    should_skip_newer_k8s,
    script_dir,
)
from build_vars import image, skip_jobs  # pylint: disable=import-error


loader = jinja2.FileSystemLoader(searchpath=os.path.join(script_dir, "templates"))

# A helper function to construct the URLs to our marker files
def marker_updown_green(kops_version):
    base_url = "https://storage.googleapis.com/k8s-staging-kops/kops/releases/markers"
    marker_file = "latest-ci-updown-green.txt"
    if kops_version is None or kops_version == "master":
        return f"{base_url}/master/{marker_file}"
    return f"{base_url}/release-{kops_version}/{marker_file}"

##############
# Build Test #
##############

# Returns a string representing the periodic prow job and the number of job invocations per week
def build_test(cloud='aws',
               distro='u2404',
               networking='cilium',
               k8s_version='ci',
               kops_channel='alpha',
               kops_version=None,
               publish_version_marker=None,
               name_override=None,
               feature_flags=(),
               extra_flags=None,
               extra_dashboards=None,
               terraform_version=None,
               test_parallelism=25,
               test_timeout_minutes=60,
               test_args=None,
               skip_regex='',
               focus_regex=None,
               runs_per_day=0,
               scenario=None,
               env=None,
               instance_groups_overrides=None,
               kubernetes_feature_gates=None,
               build_cluster=None,
               cluster_name=None,
               template_path=None,
               storage_e2e_cred=False,
               alert_email=None,
               alert_num_failures=None,
               job_queue_name=None,
               presets=None,
               extra_refs=None,
               resources=None):
    # pylint: disable=too-many-statements,too-many-arguments
    if kops_version is None:
        kops_deploy_url = marker_updown_green(None)
    elif kops_version.startswith("https://"):
        kops_deploy_url = kops_version
        kops_version = None
    else:
        kops_deploy_url = marker_updown_green(kops_version)

    if should_skip_newer_k8s(k8s_version, kops_version):
        return None

    if extra_flags is None:
        extra_flags = []

    if instance_groups_overrides is None:
        instance_groups_overrides = []

    kops_image = None
    kops_ssh_user = None
    kops_ssh_key_path = None

    if cloud == 'aws':
        kops_image = aws_distro_images[distro]
        kops_ssh_user = aws_distros_ssh_user[distro]
        if build_cluster is None:
            build_cluster = 'k8s-infra-kops-prow-build'

    elif cloud == 'gce':
        kops_image = gce_distro_images[distro]
        kops_ssh_user = 'prow'
        kops_ssh_key_path = '/etc/ssh-key-secret/ssh-private'
        if build_cluster is None:
            build_cluster = 'k8s-infra-prow-build'

    elif cloud == 'azure':
        kops_image = azure_distro_images[distro]
        kops_ssh_user = 'kops'
        kops_ssh_key_path = '/etc/ssh-key-secret/ssh-private'
        # Azure runs at reduced parallelism; keep serial jobs (e.g. conformance) as-is.
        test_parallelism = min(test_parallelism, 20)
        if build_cluster is None:
            build_cluster = 'k8s-infra-prow-build'

    elif cloud == 'do':
        kops_image = None
        kops_ssh_user = None
        kops_ssh_key_path = None
        if build_cluster is None:
            build_cluster = 'k8s-infra-prow-build'

    validation_wait = None
    if distro in ('flatcar', 'flatcararm64'):
        validation_wait = '20m'

    suffix = ""
    if cloud and cloud != "aws":
        suffix += "-" + cloud
    if networking:
        suffix += "-" + networking.replace('gce', 'ipalias')
    if distro:
        suffix += "-" + distro
    if k8s_version:
        suffix += "-k" + k8s_version.replace("1.", "")
    if kops_version:
        suffix += "-ko" + kops_version.replace("1.", "")

    tab = name_override or (f"kops-grid{suffix}")
    job_name = f"e2e-{tab}"

    marker, k8s_deploy_url, test_package_url, test_package_dir = k8s_version_info(k8s_version)
    args = create_args(kops_channel, networking, extra_flags, kops_image)

    node_ig_overrides = ""
    cp_ig_overrides = ""
    # if distro == "flatcar":
    #     # https://github.com/flatcar-linux/Flatcar/issues/220
    #     node_ig_overrides += "spec.instanceMetadata.httpTokens=optional"
    #     cp_ig_overrides += "spec.instanceMetadata.httpTokens=optional"

    if tab in skip_jobs:
        return None

    cron, runs_per_week = build_cron(tab, runs_per_day)

    # Scenario-specific parameters
    if env is None:
        env = {}

    derive_ssh_user = (cloud == 'gce'
                       and kops_version not in ('1.35', '1.36')
                       and env.get('KOPS_VERSION_A') not in ('1.35', '1.36'))

    tmpl_file = "periodic.yaml.jinja"
    if scenario is not None:
        tmpl_file = "periodic-scenario.yaml.jinja"
        if build_cluster == "k8s-infra-kops-prow-build":
            env['KOPS_STATE_STORE'] = "s3://k8s-kops-ci-prow-state-store"
            if 'KOPS_DNS_DOMAIN' not in env:
                env['KOPS_DNS_DOMAIN'] = "tests-kops-aws.k8s.io"
        if scenario != "scalability":
            env['CLOUD_PROVIDER'] = cloud
        if not derive_ssh_user:
            env['KUBE_SSH_USER'] = kops_ssh_user
        if not cluster_name:
            # scenario scripts often need to reference the cluster name outside of kubetest2-kops.
            # Since kubetest2-kops defaults to generating one automatically, the easiest way to
            # reference the cluster name is to just pass it into the script
            # so it may be used by both kubetest2-kops and the rest of the script.
            name_hash = hashlib.md5(job_name.encode()).hexdigest()
            cluster_name = f"e2e-{name_hash[0:10]}-{name_hash[12:17]}"
            if 'KOPS_DNS_DOMAIN' not in env:
                env['CLUSTER_NAME'] = cluster_name + ".tests-kops-aws.k8s.io"
            else:
                env['CLUSTER_NAME'] = cluster_name + "." + env['KOPS_DNS_DOMAIN']
        if extra_flags:
            env['KOPS_EXTRA_FLAGS'] = " ".join(extra_flags)

    tmpl = jinja2.Environment(loader=loader).get_template(tmpl_file)
    job = tmpl.render(
        job_name=job_name,
        cloud=cloud,
        cron=cron,
        kops_ssh_user=kops_ssh_user,
        kops_ssh_key_path=kops_ssh_key_path,
        create_args=args,
        cp_ig_overrides=cp_ig_overrides,
        node_ig_overrides=node_ig_overrides,
        k8s_deploy_url=k8s_deploy_url,
        kops_deploy_url=kops_deploy_url,
        test_parallelism=str(test_parallelism),
        job_timeout=str(test_timeout_minutes + 30) + 'm',
        test_timeout=str(test_timeout_minutes) + 'm',
        marker=marker,
        template_path=template_path,
        skip_regex=skip_regex,
        kops_feature_flags=','.join(feature_flags),
        terraform_version=terraform_version,
        test_package_url=test_package_url,
        test_package_dir=test_package_dir,
        focus_regex=focus_regex,
        publish_version_marker=publish_version_marker,
        validation_wait=validation_wait,
        image=image,
        scenario=scenario,
        env=env,
        build_cluster=build_cluster,
        kubernetes_feature_gates=kubernetes_feature_gates,
        test_args=test_args,
        cluster_name=cluster_name,
        storage_e2e_cred=storage_e2e_cred,
        instance_groups_overrides=instance_groups_overrides,
        extra_refs=extra_refs,
        presets=presets,
        job_queue_name=job_queue_name,
        derive_ssh_user=derive_ssh_user,
        resources=resources,
    )

    spec = {
        'cloud': cloud,
        'networking': networking,
        'distro': distro,
        'k8s_version': k8s_version,
        'kops_version': f"{kops_version or 'latest'}",
        'kops_channel': kops_channel,
    }
    if feature_flags:
        spec['feature_flags'] = ','.join(feature_flags)
    if extra_flags:
        spec['extra_flags'] = ' '.join(extra_flags)
    jsonspec = json.dumps(spec, sort_keys=True)

    dashboards = [
        'sig-cluster-lifecycle-kops',
        f"kops-distro-{distro.removesuffix('arm64')}",
        f"kops-k8s-{k8s_version}",
        f"kops-{kops_version or 'latest'}",
    ]
    if networking:
        dashboards.append(f"kops-network-{networking}")
    if cloud == 'gce':
        dashboards.extend(['kops-gce'])
    if cloud == 'azure':
        dashboards.extend(['kops-azure'])

    if extra_dashboards:
        dashboards.extend(extra_dashboards)

    days_of_results = 90
    if runs_per_week * days_of_results > 2000:
        # testgrid has a limit on number of test runs to show for a job
        days_of_results = math.floor(2000 / runs_per_week)
    annotations = {
        'testgrid-dashboards': ', '.join(sorted(dashboards)),
        'testgrid-days-of-results': str(days_of_results),
        'testgrid-tab-name': tab,
    }
    if alert_email is not None:
        annotations['testgrid-alert-email'] = alert_email
    if alert_num_failures is not None:
        annotations['testgrid-num-failures-to-alert'] = str(alert_num_failures)

    for (k, v) in spec.items():
        annotations[f"test.kops.k8s.io/{k}"] = v or ""

    extra = yaml.dump({'annotations': annotations}, width=9999, default_flow_style=False)

    output = f"\n# {jsonspec}\n{job.strip()}\n"
    for line in extra.splitlines():
        output += f"  {line}\n"
    return output, runs_per_week

# Returns a string representing a presubmit prow job YAML
def presubmit_test(branch='master',
                   cloud='aws',
                   distro='u2404',
                   networking='cilium',
                   k8s_version='stable',
                   kops_channel='alpha',
                   name='',
                   tab_name=None,
                   feature_flags=(),
                   extra_flags=None,
                   extra_dashboards=None,
                   terraform_version=None,
                   test_parallelism=25,
                   test_timeout_minutes=60,
                   test_args=None,
                   skip_regex='',
                   focus_regex=None,
                   run_if_changed=None,
                   optional=False,
                   skip_report=False,
                   always_run=False,
                   scenario=None,
                   artifacts=None,
                   env=None,
                   template_path=None,
                   use_boskos=False,
                   build_cluster=None,
                   cluster_name=None,
                   use_preset_for_account_creds=None,
                   alert_email=None,
                   alert_num_failures=None,
                   instance_groups_overrides=None,
                   job_queue_name=None,
                   presets=None,
                   extra_refs=None,
                   tolerations=None,
                   resources=None):
    # pylint: disable=too-many-statements,too-many-arguments
    kops_image = None
    kops_ssh_user = None
    kops_ssh_key_path = None

    if cloud == 'aws':
        if distro == "channels":
            kops_image = None
            kops_ssh_user = 'ubuntu'
        else:
            kops_image = aws_distro_images[distro]
            kops_ssh_user = aws_distros_ssh_user[distro]
        if build_cluster is None:
            build_cluster = 'k8s-infra-kops-prow-build'

    elif cloud == 'azure':
        kops_image = None
        kops_ssh_user = 'kops'
        kops_ssh_key_path = '/etc/ssh-key-secret/ssh-private'
        test_parallelism = 20
        if build_cluster is None:
            build_cluster = 'k8s-infra-prow-build'

    elif cloud == 'gce':
        kops_image = gce_distro_images[distro]
        kops_ssh_user = 'prow'
        kops_ssh_key_path = '/etc/ssh-key-secret/ssh-private'
        if build_cluster is None:
            build_cluster = 'k8s-infra-prow-build'

    elif cloud == 'do':
        kops_image = None
        kops_ssh_user = None
        kops_ssh_key_path = None
        if build_cluster is None:
            build_cluster = 'k8s-infra-prow-build'

    boskos_resource_type = None
    if use_boskos:
        if cloud == 'aws':
            boskos_resource_type = 'aws-account'
        else:
            raise Exception(f"use_boskos not supported on cloud {cloud}")

    if extra_flags is None:
        extra_flags = []

    if instance_groups_overrides is None:
        instance_groups_overrides = []

    marker, k8s_deploy_url, test_package_url, test_package_dir = k8s_version_info(k8s_version)
    args = create_args(kops_channel, networking, extra_flags, kops_image)

    # Scenario-specific parameters
    if env is None:
        env = {}

    derive_ssh_user = (cloud == 'gce'
                       and branch not in ('release-1.33', 'release-1.34', 'release-1.35', 'release-1.36')
                       and env.get('KOPS_VERSION_A') not in ('1.34', '1.35', '1.36'))

    tmpl_file = "presubmit.yaml.jinja"
    if scenario is not None:
        tmpl_file = "presubmit-scenario.yaml.jinja"
        if scenario != "scalability":
            env['CLOUD_PROVIDER'] = cloud
        if extra_flags:
            env['KOPS_EXTRA_FLAGS'] = " ".join(extra_flags)

    tmpl = jinja2.Environment(loader=loader).get_template(tmpl_file)
    job = tmpl.render(
        job_name=name,
        branch=branch,
        cloud=cloud,
        kops_ssh_key_path=kops_ssh_key_path,
        kops_ssh_user=kops_ssh_user,
        create_args=args,
        k8s_deploy_url=k8s_deploy_url,
        test_parallelism=str(test_parallelism),
        job_timeout=str(test_timeout_minutes + 30) + 'm',
        test_timeout=str(test_timeout_minutes) + 'm',
        marker=marker,
        skip_regex=skip_regex,
        kops_feature_flags=','.join(feature_flags),
        terraform_version=terraform_version,
        test_package_url=test_package_url,
        test_package_dir=test_package_dir,
        focus_regex=focus_regex,
        run_if_changed=run_if_changed,
        optional='true' if optional else 'false',
        skip_report='true' if skip_report else 'false',
        always_run='true' if always_run else 'false',
        image=image,
        scenario=scenario,
        artifacts=artifacts,
        env=env,
        template_path=template_path,
        boskos_resource_type=boskos_resource_type,
        use_preset_for_account_creds=use_preset_for_account_creds,
        presets=presets,
        build_cluster=build_cluster,
        test_args=test_args,
        cluster_name=cluster_name,
        instance_groups_overrides=instance_groups_overrides,
        extra_refs=extra_refs,
        job_queue_name=job_queue_name,
        derive_ssh_user=derive_ssh_user,
        tolerations=tolerations,
        resources=resources,
    )

    spec = {
        'cloud': cloud,
        'networking': networking,
        'distro': distro,
        'k8s_version': k8s_version,
        'kops_channel': kops_channel,
    }
    if feature_flags:
        spec['feature_flags'] = ','.join(feature_flags)
    if extra_flags:
        spec['extra_flags'] = ' '.join(extra_flags)
    jsonspec = json.dumps(spec, sort_keys=True)

    dashboards = [
        'presubmits-kops',
        'kops-presubmits',
        'sig-cluster-lifecycle-kops',
    ]
    if extra_dashboards:
        dashboards.extend(extra_dashboards)

    annotations = {
        'testgrid-dashboards': ', '.join(sorted(dashboards)),
        'testgrid-days-of-results': '90',
        'testgrid-tab-name': tab_name or name,
    }
    if alert_email is not None:
        annotations['testgrid-alert-email'] = alert_email
    if alert_num_failures is not None:
        annotations['testgrid-num-failures-to-alert'] = str(alert_num_failures)

    for (k, v) in spec.items():
        annotations[f"test.kops.k8s.io/{k}"] = v or ""

    extra = yaml.dump({'annotations': annotations}, width=9999, default_flow_style=False)

    output = f"\n  # {jsonspec}{job}\n"
    for line in extra.splitlines():
        output += f"    {line}\n"
    return output
