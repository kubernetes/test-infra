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

import concurrent.futures
import os
import zlib

# We support rapid focus on a few tests of high concern
# This should be used for temporary tests we are evaluating,
# and ideally linked to a bug, and removed once the bug is fixed
run_hourly = [
]

run_daily = [
]

script_dir = os.path.dirname(os.path.realpath(__file__))

def simple_hash(s):
    """Return a stable unsigned hash for scheduling."""
    return zlib.crc32(s.encode())

def build_cron(key, runs_per_day):
    """Return a deterministic cron schedule and its weekly run count."""
    minute = simple_hash("minutes:" + key) % 60
    hour_hash = simple_hash("hours:" + key)
    if runs_per_day > 0:
        interval = 24 / runs_per_day
        offset = hour_hash % interval
        return f"{minute} {int(offset)}-23/{int(interval)} * * *", runs_per_day * 7

    hour = hour_hash % 24
    # Keep Focal jobs daily even if they also appear on the hourly list.
    if "u2004" in key:
        return f"{minute} {hour} * * *", 7
    if key in run_hourly:
        return f"{minute} * * * *", 24 * 7
    if key in run_daily:
        return f"{minute} {hour} * * *", 7

    day_of_week = simple_hash("day_of_week:" + key) % 7
    return f"{minute} {hour} * * {day_of_week}", 1

def replace_or_remove_line(s, pattern, new_str):
    keep = []
    for line in s.split('\n'):
        if pattern in line:
            if new_str:
                line = line.replace(pattern, new_str)
                keep.append(line)
        else:
            keep.append(line)
    return '\n'.join(keep)

def should_skip_newer_k8s(k8s_version, kops_version):
    """Return whether the requested Kubernetes release exceeds kOps."""
    if kops_version is None or k8s_version in ('ci', 'master'):
        return False
    if k8s_version is None:
        return True
    return float(k8s_version) > float(kops_version)

def k8s_version_info(k8s_version):
    """Return the version marker, deploy URL, and test package location."""
    download_root = 'https://dl.k8s.io'
    if k8s_version == 'stable':
        return 'stable.txt', f'{download_root}/release/stable.txt', '', ''
    if not k8s_version:
        raise Exception('missing required k8s_version')
    marker = 'latest.txt' if k8s_version == 'ci' else f'latest-{k8s_version}.txt'
    return marker, f'{download_root}/ci/{marker}', download_root, 'ci'

def create_args(kops_channel, networking, extra_flags, kops_image):
    """Build the kOps flags, letting an explicit --image flag win."""
    args = [f"--channel={kops_channel} --networking=" + networking]
    image_overridden = False
    if extra_flags:
        for flag in extra_flags:
            if "--image=" in flag:
                image_overridden = True
            args.append(flag)
    if kops_image and not image_overridden:
        args.insert(0, f"--image='{kops_image}'")
    return " ".join(args).strip()

def distro_shortener(distro):
    return distro.replace('ubuntuminimal', 'umini').replace('ubuntu', 'u').replace('debian', 'deb') # pylint: disable=line-too-long

def pinned_file():
    """Return the path to the checked-in cloud image cache."""
    return os.path.join(script_dir, 'pinned.list')

def get_pinned(key):
    """Return the first cached value for key, or None if absent."""
    try:
        with open(pinned_file(), encoding='utf-8') as pins:
            contents = pins.read().strip()
    except FileNotFoundError:
        return None
    for line in contents.split('\n'):
        pin_key, value = line.split('=', 1)
        if pin_key == key:
            return value
    return None

def set_pinned(key, value):
    """Append a resolved image to the pin file."""
    with open(pinned_file(), 'a', encoding='utf-8') as pins:
        pins.write(f'{key}={value}\n')

def latest_aws_image(owner, name, arch='x86_64'):
    """Return the pinned AMI or resolve and pin a regional match."""
    pin = f'aws://images/{owner}/{name}:{arch}'
    image = get_pinned(pin)
    if image:
        return image

    import boto3 # pylint: disable=import-error, import-outside-toplevel

    # Some AMIs are present in some regions but not others (e.g. not yet
    # replicated everywhere), so prefer images that exist in every region
    # jobs may run in. These are the regions used by the AWS zone picker in
    # kops/tests/e2e/kubetest2-kops/aws/zones.go — keep the two in sync.
    regions = [
        'ap-northeast-1',
        'ap-northeast-2',
        'ap-south-1',
        'ap-southeast-1',
        'ap-southeast-2',
        'ca-central-1',
        'eu-central-1',
        'eu-west-1',
        'eu-west-2',
        'eu-west-3',
        'sa-east-1',
        'us-east-1',
        'us-east-2',
        'us-west-2',
    ]
    def region_images(region):
        # boto3 sessions are not thread-safe, so each worker gets its own
        client = boto3.session.Session().client('ec2', region_name=region)
        response = client.describe_images(
            Owners=[owner],
            Filters=[
                {
                    'Name': 'name',
                    'Values': [
                        name,
                    ],
                },
                {
                    'Name': 'architecture',
                    'Values': [
                        arch
                    ],
                },
            ],
        )
        return {
            image['ImageLocation'].replace('amazon', owner)
            for image in response['Images']
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(regions)) as executor:
        images_by_region = dict(zip(regions, executor.map(region_images, regions)))

    all_images = set.union(*images_by_region.values())
    if not all_images:
        raise Exception(f"no image matching {name} ({arch}) found in any region: {regions}")
    common_images = set.intersection(*images_by_region.values())
    if common_images:
        image = max(common_images)
    else:
        # Fall back to the latest image from the regions that have one
        empty_regions = [
            region for region, region_images in images_by_region.items()
            if not region_images
        ]
        print(f"WARNING: no image matching {name} ({arch}) is present in all regions, "
              f"missing from: {empty_regions}")
        image = max(all_images)

    for newer in sorted((i for i in all_images if i > image), reverse=True):
        missing_regions = [
            region for region, region_images in images_by_region.items()
            if newer not in region_images
        ]
        print(f"WARNING: newer image {newer} not present in regions: {missing_regions}")
    missing_regions = [
        region for region, region_images in images_by_region.items()
        if image not in region_images
    ]
    if missing_regions:
        print(f"WARNING: image {image} not found in regions: {missing_regions}")
    set_pinned(pin, image)
    return image

def latest_gce_image(project, family, arch="X86_64"):
    """Return the pinned GCE image or resolve the current family image."""
    pin = f"gce://images/{project}/{family}:{arch}"
    image = get_pinned(pin)
    if image:
        return image

    from google.cloud import compute_v1  # pylint: disable=import-error, import-outside-toplevel
    from google.api_core.exceptions import NotFound  # pylint: disable=import-error, import-outside-toplevel

    client = compute_v1.ImagesClient()
    try:
        image = client.get_from_family(project=project, family=family)
    except NotFound:
        print(f"Image family {family}, has been deprecated by Google, please remove this OS from testing") # pylint: disable=line-too-long
        return ""

    if arch not in image.architecture:
        raise RuntimeError(
            f"Image family {family} has architecture {image.architecture} "
            f"which doesn't match requested {arch}"
        )

    image_name = f"{project}/{image.name}"
    set_pinned(pin, image_name)
    return image_name

def latest_azure_image(publisher, offer, sku, arch="X86_64"):
    """Return the pinned Azure image or pin the configured image version."""
    pin = f"azure://images/{publisher}/{offer}/{sku}:{arch}"
    image = get_pinned(pin)
    if image:
        return image

    image_name = ""
    # for now, we just return the image from this hardcoded list
    # az vm image show --urn Canonical:ubuntu-24_04-lts:server:latest | jq .name
    if publisher == 'Canonical' and offer == 'ubuntu-24_04-lts':
        if arch == 'arm64':
            image_name = "Canonical:ubuntu-24_04-lts:server-arm64:24.04.202611170"
        else:
            image_name = "Canonical:ubuntu-24_04-lts:server:24.04.202611170"

    # az vm image show --urn Debian:debian-13:13-gen2:latest | jq .name
    elif publisher == 'Debian' and offer == 'debian-13':
        if arch == 'arm64':
            image_name = "Debian:debian-13:13-arm64:0.20261116.2664"
        else:
            image_name = "Debian:debian-13:13-gen2:0.20261116.2664"
    set_pinned(pin, image_name)
    return image_name

# Get latest images from some public images families
azure_distro_images = {
    'u2404': latest_azure_image('Canonical', 'ubuntu-24_04-lts', 'server'),
    'u2404arm64': latest_azure_image('Canonical', 'ubuntu-24_04-lts', 'server-arm64', 'arm64'),
    'deb13': latest_azure_image('Debian', 'debian-13', '13-gen2'),
}

gce_distro_images = {
    "deb12": latest_gce_image("debian-cloud", "debian-12"),
    "deb12arm64": latest_gce_image("debian-cloud", "debian-12-arm64", "ARM64"),
    "deb13": latest_gce_image("debian-cloud", "debian-13"),
    "deb13arm64": latest_gce_image("debian-cloud", "debian-13-arm64", "ARM64"),
    "u2204": latest_gce_image("ubuntu-os-cloud", "ubuntu-2204-lts"),
    "u2204arm64": latest_gce_image("ubuntu-os-cloud", "ubuntu-2204-lts-arm64", "ARM64"),
    "u2404": latest_gce_image("ubuntu-os-cloud", "ubuntu-2404-lts-amd64"),
    "u2404arm64": latest_gce_image("ubuntu-os-cloud", "ubuntu-2404-lts-arm64", "ARM64"),
    "u2604": latest_gce_image("ubuntu-os-cloud", "ubuntu-2604-lts-amd64"),
    "u2604arm64": latest_gce_image("ubuntu-os-cloud", "ubuntu-2604-lts-arm64", "ARM64"),
    "u2610": latest_gce_image("ubuntu-os-cloud", "ubuntu-2610-amd64"),
    "u2610arm64": latest_gce_image("ubuntu-os-cloud", "ubuntu-2610-arm64", "ARM64"),
    "umini2404": latest_gce_image("ubuntu-os-cloud", "ubuntu-minimal-2404-lts-amd64"),
    "umini2404arm64": latest_gce_image("ubuntu-os-cloud", "ubuntu-minimal-2404-lts-arm64", "ARM64"),
    "cos125": latest_gce_image("cos-cloud", "cos-125-lts"),
    "cos125arm64": latest_gce_image("cos-cloud", "cos-arm64-125-lts", "ARM64"),
    "cos129": latest_gce_image("cos-cloud", "cos-129-lts"),
    "cos129arm64": latest_gce_image("cos-cloud", "cos-arm64-129-lts", "ARM64"),
    "cos133": latest_gce_image("cos-cloud", "cos-133-lts"),
    "cos133arm64": latest_gce_image("cos-cloud", "cos-arm64-133-lts", "ARM64"),
    "cosdev": latest_gce_image("cos-cloud", "cos-dev"),
    "cosdevarm64": latest_gce_image("cos-cloud", "cos-arm64-dev", "ARM64"),
    "rocky10": latest_gce_image("rocky-linux-cloud", "rocky-linux-10-optimized-gcp"),
    "rocky10arm64": latest_gce_image("rocky-linux-cloud", "rocky-linux-10-optimized-gcp-arm64", "ARM64"), # pylint: disable=line-too-long
    "rhel10": latest_gce_image("rhel-cloud", "rhel-10"),
    "rhel10arm64": latest_gce_image("rhel-cloud", "rhel-10-arm64", "ARM64"),
    "fedora43": latest_gce_image("fedora-cloud", "fedora-cloud-43-x86-64"),
}

aws_distro_images = {
    'al2023': latest_aws_image('137112412989', 'al2023-ami-2*-kernel-6.12-x86_64'),
    'al2023arm64': latest_aws_image('137112412989', 'al2023-ami-2*-kernel-6.12-arm64', 'arm64'),
    'al2027': latest_aws_image('137112412989', 'al2027-preview-ami-2*-kernel-7.2-x86_64'),
    'al2027arm64': latest_aws_image('137112412989', 'al2027-preview-ami-2*-kernel-7.2-arm64', 'arm64'), # pylint: disable=line-too-long
    'deb12': latest_aws_image('136693071363', 'debian-12-amd64-*'),
    'deb13': latest_aws_image('136693071363', 'debian-13-amd64-*'),
    'deb13arm64': latest_aws_image('136693071363', 'debian-13-arm64-*', 'arm64'),
    'flatcar': latest_aws_image('075585003325', 'Flatcar-alpha-*-hvm'),
    'flatcararm64': latest_aws_image('075585003325', 'Flatcar-alpha-*-hvm', 'arm64'),
    'rhel9': latest_aws_image('309956199498', 'RHEL-9.*_HVM-*-x86_64-*'),
    'rhel10arm64': latest_aws_image('309956199498', 'RHEL-10.*_HVM-*-arm64-*', 'arm64'),
    'rocky9': latest_aws_image('792107900819', 'Rocky-9-EC2-Base-9.*.x86_64'),
    'rocky10arm64': latest_aws_image('792107900819', 'Rocky-10-EC2-Base-10.*.aarch64', 'arm64'),
    'u2204': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd/ubuntu-jammy-22.04-amd64-server-*'), # pylint: disable=line-too-long
    'u2204arm64': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd/ubuntu-jammy-22.04-arm64-server-*', 'arm64'), # pylint: disable=line-too-long
    'u2404': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*'), # pylint: disable=line-too-long
    'u2404arm64': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-arm64-server-*', 'arm64'), # pylint: disable=line-too-long
    'u2510': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-questing-25.10-amd64-server-*'), # pylint: disable=line-too-long
    'u2510arm64': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-questing-25.10-arm64-server-*', 'arm64'), # pylint: disable=line-too-long
    'u2604': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-amd64-server-*'), # pylint: disable=line-too-long
    'u2604arm64': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-*', 'arm64'), # pylint: disable=line-too-long
    'u2610': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-stonking-26.10-amd64-server-*'), # pylint: disable=line-too-long
    'u2610arm64': latest_aws_image('099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-stonking-26.10-arm64-server-*', 'arm64'), # pylint: disable=line-too-long
}

aws_distros_ssh_user = {
    'al2023': 'ec2-user',
    'al2023arm64': 'ec2-user',
    'al2027': 'ec2-user',
    'al2027arm64': 'ec2-user',
    'deb12': 'admin',
    'deb13': 'admin',
    'deb13arm64': 'admin',
    'flatcar': 'core',
    'flatcararm64': 'core',
    'rhel9': 'ec2-user',
    'rhel10arm64': 'ec2-user',
    'rocky9': 'rocky',
    'rocky10arm64': 'rocky',
    'u2004': 'ubuntu',
    'u2004arm64': 'ubuntu',
    'u2204': 'ubuntu',
    'u2204arm64': 'ubuntu',
    'u2404': 'ubuntu',
    'u2404arm64': 'ubuntu',
    'u2510': 'ubuntu',
    'u2510arm64': 'ubuntu',
    'u2604': 'ubuntu',
    'u2604arm64': 'ubuntu',
    'u2610': 'ubuntu',
    'u2610arm64': 'ubuntu',
}
