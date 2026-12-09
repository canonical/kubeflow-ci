#!/usr/bin/env bash
#
# Signed replacement for script.sh (git-xargs can't sign commits, see
# https://github.com/gruntwork-io/git-xargs/issues/93).
#
# For each repo in repos.txt: clone it, run main.sh, and if anything changed, create a
# GPG-signed commit on $BRANCH, push it and open a PR. Needs `git` set up to sign commits
# (user.signingkey) and `gh` authenticated.
#
# Usage:
#   ./run.sh             # open the PRs
#   ./run.sh --dry-run   # make the signed commits locally and print the diffs, push nothing
#
# Env overrides: REPOS (repo list file), SECONDS_BETWEEN_PRS (default 5).
set -euo pipefail

SCRIPTPATH="$(cd -- "$(dirname "$0")" >/dev/null 2>&1 && pwd -P)"
REPOS="${REPOS:-$SCRIPTPATH/repos.txt}"
SECONDS_BETWEEN_PRS="${SECONDS_BETWEEN_PRS:-5}"

BRANCH="kf-9285-bump-k8s-1.36"
COMMIT_MESSAGE="ci: bump k8s to 1.36

Ref canonical/bundle-kubeflow#1476"
PR_TITLE="ci: bump k8s to 1.36"
PR_BODY="Bump the Kubernetes version used in CI to 1.36:
* Canonical K8s (concierge): \`1.36-classic/stable\`
* MicroK8s: \`1.36-strict/stable\` / \`1.36/stable\`

Ref canonical/bundle-kubeflow#1476"

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
elif [[ $# -gt 0 ]]; then
  echo "Usage: $0 [--dry-run]" >&2
  exit 2
fi

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# Use HTTPS with gh's credentials, so this works regardless of SSH setup
GIT=(git -c credential.helper= -c 'credential.helper=!gh auth git-credential')

results=()
while read -r repo || [[ -n "$repo" ]]; do
  [[ -z "$repo" || "$repo" == \#* ]] && continue
  dir="$WORKDIR/${repo#*/}"
  echo "==> $repo"

  if ! "${GIT[@]}" clone -q --depth 1 "https://github.com/$repo.git" "$dir"; then
    results+=("$repo: FAILED to clone")
    continue
  fi
  if ! (cd "$dir" && git checkout -q -b "$BRANCH" && bash "$SCRIPTPATH/main.sh"); then
    results+=("$repo: FAILED to run main.sh")
    continue
  fi
  if [[ -z "$(git -C "$dir" status --porcelain)" ]]; then
    results+=("$repo: no changes, skipped")
    continue
  fi

  git -C "$dir" add -A
  if ! git -C "$dir" commit -q -S -m "$COMMIT_MESSAGE"; then
    results+=("$repo: FAILED to create signed commit")
    continue
  fi

  if $DRY_RUN; then
    git -C "$dir" --no-pager show --stat --format='%h %G? %s' HEAD
    git -C "$dir" --no-pager diff HEAD~1
    results+=("$repo: would open PR (dry run)")
    continue
  fi

  if ! "${GIT[@]}" -C "$dir" push -q origin "$BRANCH"; then
    results+=("$repo: FAILED to push $BRANCH (does it already exist?)")
    continue
  fi
  if url="$(gh pr create -R "$repo" --head "$BRANCH" --title "$PR_TITLE" --body "$PR_BODY")"; then
    results+=("$repo: $url")
  else
    results+=("$repo: FAILED to open PR")
  fi
  sleep "$SECONDS_BETWEEN_PRS"
done < "$REPOS"

echo
echo "Summary:"
printf '  %s\n' "${results[@]}"
