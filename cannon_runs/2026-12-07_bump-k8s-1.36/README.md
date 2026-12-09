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

Run it with `run.sh`. Try `./run.sh --dry-run` first: it makes the signed commits locally and prints
the diffs without pushing anything. For each repo in `repos.txt`, it clones the repo, runs `main.sh`,
and if anything changed it makes a GPG-signed commit on the branch, pushes it and opens a PR with
`gh`. Repos with no changes are skipped, and it prints a summary at the end. You need `git` set up
to sign commits (`user.signingkey`) and `gh` logged in.

`run.sh` replaces [git-xargs](https://github.com/gruntwork-io/git-xargs), which the earlier cannon
runs use, because our repos require verified commits and `git-xargs` can't sign them
([gruntwork-io/git-xargs#93](https://github.com/gruntwork-io/git-xargs/issues/93)). A script that
makes its own commit doesn't help either: `git-xargs` then sees no changes and skips the repo.

`script.sh` is the `git-xargs` command this run was actually executed with. Its commits were then
re-signed and force-pushed by hand, which made every PR's CI run twice. `run.sh` avoids that.
