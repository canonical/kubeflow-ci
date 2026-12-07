#!/usr/bin/env bash
#
# Bump the Kubernetes version used in CI to 1.36:
# * Canonical K8s (k8s snap, via concierge): 1.xx-classic/stable -> 1.36-classic/stable
# * MicroK8s (rocks, chisme, spread tests):  1.xx-strict/stable  -> 1.36-strict/stable
#                                            1.xx/stable         -> 1.36/stable
# Only explicit k8s/microk8s channel keys are matched, so charm channels
# (e.g. ISTIO_CHANNEL = "1.31/stable") and the istio-operators k8s CI matrix are left untouched.
#
set -euo pipefail

OLD='1\.(?:2\d|3[0-5])'

# Canonical K8s
git ls-files -z -- '*concierge.yaml' '.github/*' 'docs/*' \
  | xargs -0 -r perl -pi -e "s/\b${OLD}-classic\/stable/1.36-classic\/stable/g"

# MicroK8s strict, e.g. `microk8s-channel:`, `CONCIERGE_MICROK8S_CHANNEL:` or actions-operator `channel:`
git ls-files -z -- '.github/*' 'spread.yaml' 'templates/*' \
  | xargs -0 -r perl -pi -e "s/(channel:\s*\"?)${OLD}-strict\/stable/\${1}1.36-strict\/stable/gi"

# MicroK8s classic, incl. the microk8s-channel input defaults of the reusable rock workflows
git ls-files -z -- '.github/*' 'templates/*' \
  | xargs -0 -r perl -0pi -e "
      s/(microk8s-channel:\s*\"?)${OLD}\/stable/\${1}1.36\/stable/g;
      s/(microk8s-channel:\n(?:[^\n]*\n){0,4}?\s*default:\s*\"?)${OLD}\/stable/\${1}1.36\/stable/g;
      s/(Microk8s channel e\.g\. )${OLD}\/stable/\${1}1.36\/stable/g;
    "
