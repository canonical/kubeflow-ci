# Summary
Bumps the Kubernetes version used in CI to 1.36 across the Charmed Kubeflow repos
(canonical/bundle-kubeflow#1476). `main.sh` only edits explicit k8s/MicroK8s channel settings:

* Canonical K8s (k8s snap, set in `concierge.yaml`, workflows and docs): `1.xx-classic/stable` → `1.36-classic/stable`
* MicroK8s strict (rocks, chisme, spread tests): `1.xx-strict/stable` → `1.36-strict/stable`
* MicroK8s classic (`microk8s-channel` inputs and the reusable rock workflow defaults in
  `charmed-kubeflow-workflows`): `1.xx/stable` → `1.36/stable`. Rock repos that don't set
  `microk8s-channel` pick up this default.

It deliberately leaves alone:
* charm channels that look like k8s versions, e.g. `ISTIO_CHANNEL = "1.31/stable"`
* the k8s CI matrix in `istio-operators`, which tests the lowest and highest supported versions
* `terraform/tests/ps7/setup-cluster.sh` in `charmed-kubeflow-solutions`, which was later updated
  by hand in that PR

To reuse this for another version, change the target version and the `OLD` regex in `main.sh`.

## Repos
`repos.txt` was built from the repo lists in `.github/workflows/sync_*.yaml`,
`scripts/create-action-policy/repositories.txt`, `scripts/environments/repositories.txt` and previous
cannon runs. Archived and renamed repos were dropped, and so were repos where `main.sh` changes
nothing.

# Execution details

This is a batch update to our repos completed using [git-xargs](https://github.com/gruntwork-io/git-xargs).
Execution was completed using the command in `script.sh`. Set `GITHUB_OAUTH_TOKEN` (e.g. to
`$(gh auth token)`) before running it, and run it first with `--dry-run`.

`git-xargs` executes the script you provide to modify one or more repos. It:
* pulls each repo
* executes the provided script in the root dir of each repo
* creates PRs for each change
* tries to handle rate limiting issues from GitHub

## Signing the commits
`git-xargs` creates unsigned commits, but our repos require verified commits. After the run,
re-sign each PR's commit and force-push it, for example:

```bash
git clone --depth 2 --branch kf-9285-bump-k8s-1.36 https://github.com/canonical/<repo>.git
cd <repo>
git commit --amend --no-edit -S
git push --force-with-lease origin HEAD
```
