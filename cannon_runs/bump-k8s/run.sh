#!/usr/bin/env bash
#
# Open PRs bumping the Kubernetes version used in CI across the repos in repos.txt, with signed
# commits (git-xargs can't sign them, see https://github.com/gruntwork-io/git-xargs/issues/93).
#
# For each repo: clone it, run main.sh, and if anything changed, create a GPG-signed commit on
# the branch, push it and open a PR. Needs `git` set up to sign commits (user.signingkey) and
# `gh` authenticated.
#
# Usage:
#   ./run.sh --to 1.37 --ref canonical/bundle-kubeflow#1234 [--branch NAME] [--repos FILE] [--dry-run]
#
#   --to       target Kubernetes version, e.g. 1.37
#   --ref      issue referenced in the commit message and PR description
#   --branch   branch to create in each repo (default: bump-k8s-<to>)
#   --repos    file with one owner/repo per line (default: repos.txt next to this script)
#   --dry-run  make the signed commits locally and print the diffs, push nothing
#
# Env: SECONDS_BETWEEN_PRS (default 5)
set -euo pipefail

SCRIPTPATH="$(cd -- "$(dirname "$0")" >/dev/null 2>&1 && pwd -P)"
SECONDS_BETWEEN_PRS="${SECONDS_BETWEEN_PRS:-5}"

usage() {
  sed -n 's/^# \{0,1\}//; /^Usage:/,/^Env:/p' "$0" >&2
  exit 2
}

K8S_TO=""
REF=""
BRANCH=""
REPOS="$SCRIPTPATH/repos.txt"
DRY_RUN=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --to) K8S_TO="${2:-}"; shift 2 ;;
    --ref) REF="${2:-}"; shift 2 ;;
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --repos) REPOS="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    *) usage ;;
  esac
done
if [[ ! "$K8S_TO" =~ ^1\.[0-9]+$ || -z "$REF" ]]; then
  usage
fi
BRANCH="${BRANCH:-bump-k8s-$K8S_TO}"
export K8S_TO

COMMIT_MESSAGE="ci: bump k8s to $K8S_TO

Ref $REF"
PR_TITLE="ci: bump k8s to $K8S_TO"
PR_BODY="Bump the Kubernetes version used in CI to $K8S_TO.

Ref $REF"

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
