# Summary
Bumps the Kubernetes version used in CI across the Charmed Kubeflow repos, from whatever older
version they use to a target version. It was first used to move to 1.36
(canonical/bundle-kubeflow#1476).

`main.sh` takes the target as `K8S_TO` (e.g. `K8S_TO=1.37`). Any older `1.x` in the places below
is bumped to it, and versions that are already newer are left alone:

* Canonical K8s snap channel (`concierge.yaml`, workflows, scripts, docs): `1.xx-classic/stable`
* `kubectl` snap channel in setup scripts: `snap install kubectl ... --channel=1.xx/stable`
* MicroK8s strict channel (`microk8s-channel:`, `CONCIERGE_MICROK8S_CHANNEL:`, actions-operator
  `channel:`): `1.xx-strict/stable`
* MicroK8s classic channel (`microk8s-channel` inputs and the reusable rock workflow defaults in
  `charmed-kubeflow-workflows`): `1.xx/stable`
* Versioned Canonical K8s docs links in markdown: `canonical-kubernetes/release-1.xx`
* `K8S_VERSION` and `EKS_VERSION` in `.github/dependencies.yaml`, and the eksctl
  `.github/cluster.yaml` version (`charmed-kubeflow-solutions`)

It only matches explicit k8s settings, so it leaves alone:
* charm channels that look like k8s versions, e.g. `ISTIO_CHANNEL = "1.31/stable"`
* list-style k8s CI matrices, e.g. in `istio-operators`, which tests the lowest and highest
  supported versions

Before running it, check that the target version is available as:
* the `k8s` snap `1.xx-classic/stable` channel
* the `kubectl` snap `1.xx/stable` channel
* the `microk8s` snap `1.xx/stable` and `1.xx-strict/stable` channels
* a supported version on AKS and EKS (`K8S_VERSION` also sets the AKS version)

## Repos
`repos.txt` lists the charm and CI repos. It was built from the repo lists in
`.github/workflows/sync_*.yaml`, `scripts/create-action-policy/repositories.txt`,
`scripts/environments/repositories.txt` and previous cannon runs. Archived and renamed repos are
dropped. Rock repos aren't included: they use the MicroK8s default from
`charmed-kubeflow-workflows`, and their integration tests are being deprecated. Review the list
before each run, as repos get added and renamed.

# Execution details

Use `run.sh`, and run it with `--dry-run` first:

```bash
./run.sh --to 1.37 --ref canonical/bundle-kubeflow#1234 --dry-run
./run.sh --to 1.37 --ref canonical/bundle-kubeflow#1234 --branch kf-1234-bump-k8s-1.37
```

For each repo in `repos.txt`, it clones the repo, runs `main.sh` and, if anything changed, makes a
GPG-signed commit, pushes it and opens a PR with `gh`. Repos with no changes are skipped, and it
prints a summary at the end. `--dry-run` makes the signed commits locally and prints the diffs
without pushing anything. You need `git` set up to sign commits (`user.signingkey`) and `gh`
logged in.

`run.sh` replaces [git-xargs](https://github.com/gruntwork-io/git-xargs), which the earlier cannon
runs use, because our repos require verified commits and `git-xargs` can't sign them
([gruntwork-io/git-xargs#93](https://github.com/gruntwork-io/git-xargs/issues/93)). A script that
makes its own commit doesn't help either: `git-xargs` then sees no changes and skips the repo.

To check what `main.sh` would change in a single repo, run it from that repo's root:

```bash
K8S_TO=1.37 bash /path/to/cannon_runs/bump-k8s/main.sh && git diff
```
