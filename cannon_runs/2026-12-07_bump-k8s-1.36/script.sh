# Get the absolute path to where this script lives, so we can copy files
# from here without knowing that path ahead of runtime.
# Taken from https://stackoverflow.com/a/4774063/5394584
# Seems like there's cases where this might not work, but generally good?
SCRIPTPATH="$( cd -- "$(dirname "$0")" >/dev/null 2>&1 ; pwd -P )"

# Execute
# during testing, use:
#   --loglevel DEBUG --dry-run --draft\
# NOTE: The script path passed as the positional arg below must be absolute, not relative
git-xargs \
  --loglevel DEBUG\
  --repos $SCRIPTPATH/repos.txt \
  --branch-name kf-9285-bump-k8s-1.36 \
  --commit-message "ci: bump k8s to 1.36

Ref canonical/bundle-kubeflow#1476" \
  --pull-request-title "ci: bump k8s to 1.36" \
  --pull-request-description "Bump the Kubernetes version used in CI to 1.36:
* Canonical K8s (concierge): \`1.36-classic/stable\`
* MicroK8s: \`1.36-strict/stable\` / \`1.36/stable\`

Ref canonical/bundle-kubeflow#1476" \
  --no-skip-ci \
  bash $SCRIPTPATH/main.sh
