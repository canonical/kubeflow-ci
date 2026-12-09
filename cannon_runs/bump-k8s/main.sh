#!/usr/bin/env bash
# The perl programs below are single-quoted on purpose
# shellcheck disable=SC2016
#
# Bump the Kubernetes version used in CI to $K8S_TO, e.g. `K8S_TO=1.37 bash main.sh`.
# Run from the root of a repo. Any older 1.x version in the places below is bumped to $K8S_TO;
# newer versions are left alone. Only explicit k8s settings are matched, so charm channels that
# look like versions (e.g. ISTIO_CHANNEL = "1.31/stable") and list-style k8s CI matrices are
# left untouched.
#
set -euo pipefail

: "${K8S_TO:?Set K8S_TO to the target Kubernetes version, e.g. K8S_TO=1.37}"
if [[ ! "$K8S_TO" =~ ^1\.[0-9]+$ ]]; then
  echo "K8S_TO must look like 1.37, got '$K8S_TO'" >&2
  exit 2
fi
export K8S_TO_MINOR="${K8S_TO#1.}"

# Common perl prologue: bump(m) returns the target version if minor m is older, else 1.m
BUMP='BEGIN { $t = $ENV{K8S_TO_MINOR} } sub bump { $_[0] < $t ? "1.$t" : "1.$_[0]" }'

# Tracked text files containing a string
files_with() { git ls-files -z -- "${@:2}" | xargs -0 -r grep -lZI -e "$1" -- 2>/dev/null || true; }

# Canonical K8s snap channel, wherever it's set (concierge.yaml, workflows, scripts, docs)
files_with '-classic/stable' | xargs -0 -r perl -pi -e "$BUMP"'
  s/\b1\.(\d+)(?=-classic\/stable)/bump($1)/ge;'

# kubectl snap channel in setup scripts, e.g. `snap install kubectl --classic --channel=1.32/stable`
files_with 'kubectl' | xargs -0 -r perl -pi -e "$BUMP"'
  s/(snap install kubectl\b[^\n]*?--channel[= ]"?)1\.(\d+)(?=\/stable)/$1 . bump($2)/ge;'

# MicroK8s strict, e.g. `microk8s-channel:`, `CONCIERGE_MICROK8S_CHANNEL:` or actions-operator `channel:`
files_with '-strict/stable' '.github/*' 'spread.yaml' 'templates/*' | xargs -0 -r perl -pi -e "$BUMP"'
  s/(channel:\s*"?)1\.(\d+)(?=-strict\/stable)/$1 . bump($2)/gie;'

# MicroK8s classic, incl. the microk8s-channel input defaults of the reusable rock workflows
files_with 'icrok8s' '.github/*' 'templates/*' | xargs -0 -r perl -0pi -e "$BUMP"'
  s/(microk8s-channel:\s*"?)1\.(\d+)(?=\/stable)/$1 . bump($2)/ge;
  s/(microk8s-channel:\n(?:[^\n]*\n){0,4}?\s*default:\s*"?)1\.(\d+)(?=\/stable)/$1 . bump($2)/ge;
  s/(Microk8s channel e\.g\. )1\.(\d+)(?=\/stable)/$1 . bump($2)/ge;'

# Versioned Canonical K8s documentation links
files_with 'canonical-kubernetes/release-' '*.md' | xargs -0 -r perl -pi -e "$BUMP"'
  s/(canonical-kubernetes\/release-)1\.(\d+)/$1 . bump($2)/ge;'

# charmed-kubeflow-solutions: K8s version for Canonical K8s/AKS and EKS deployments
files_with '_VERSION' '.github/dependencies.yaml' | xargs -0 -r perl -pi -e "$BUMP"'
  s/^((?:K8S|EKS)_VERSION:\s*"?)1\.(\d+)/$1 . bump($2)/ge;'
files_with 'eksctl.io' '.github/cluster.yaml' | xargs -0 -r perl -pi -e "$BUMP"'
  s/^(\s+version:\s*"?)1\.(\d+)/$1 . bump($2)/ge;'
