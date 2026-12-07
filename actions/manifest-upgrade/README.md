# Manifest Upgrade

A self-contained skill and toolset for evidence-driven updates of Charmed Kubeflow components
against upstream releases. The skill, agents, comparison core and workflow
guardrails are component-independent; KFP Operators was only the first test
target.

Current status: deterministic evidence collection plus a planning and implementation
skill with specialist agent definitions. The deterministic tool does not edit
charms, run deployment tests, commit, push, or approve upgrades. The skill is
chat-first: collect evidence, ask for unresolved decisions with
recommendations, implement on an upgrade branch of the target
repository, run an implement/review loop, summarize and check in with the user,
then open a GitHub draft PR after one explicit authorization. It never patches
the updater or skill directory. Machine-generated evidence stays internal;
reports and exported manifests are produced only on request. The optional
`audit-api`/`upgrade-api` commands are a prototype adapter for the KFP API charm
only; the skill does not depend on them.

## Repository Boundary

This directory lives in kubeflow-ci and stays outside, not inside, target
repositories:

```text
workspace/
  kubeflow-ci/actions/manifest-upgrade/
    README.md
    tox.ini
    SKILL.md
    references/domain-rules.md
    agents/manifest-upgrade-planner.agent.md
    agents/manifest-upgrade-implementer.agent.md
    agents/manifest-upgrade-reviewer.agent.md
    src/manifest_audit.py           # evidence collection and comparison
    src/upgrade_workflow.py         # Git/PR guardrails, run state, PR body
    tests/test_manifest_audit.py
    tests/test_upgrade_workflow.py
  <charm-repo>/                   # external target, e.g. kubeflow-profiles-operator
  <upstream-checkouts>/           # external upstream sources (read-only)
```

All updater tooling, future skills, agent definitions, policy, and run artifacts
belong in this project. Do not install updater configuration into target repos.
The audit requires an explicit `--repo` and rejects output paths inside either
source checkout. Run artifacts belong under this project's ignored `runs/`.
These path checks are safeguards, not an operating-system sandbox: Kustomize
still processes external input, so use trusted sources or an isolated runner.

## Architecture

The intended pipeline is:

```text
Resolve inputs -> Collect evidence -> Classify changes -> Propose patch
                                         |                   |
                                  Human decisions   Implement on branch
                                                             |
                                       +--> Validate (unit + integration collection)
                                       |                     |
                                  Fix findings <-- Independent review
                                                             | PASS
                                              User summary and feedback
                                                             |
                                          Draft PR (integration must pass
                                                    before approval)
```

the coordinator should ultimately be deterministic code. A bounded editing agent receives
only mapped changes and allowlisted files; a separate read-only reviewer checks
coverage and correctness. Retry limits and approval rules belong in code, not
only prompts. After authorization, patch the target repository on its upgrade
branch; do not use the updater/skill directory or a separate worktree for
implementation. Always inspect the target's status and preserve pre-existing
changes. Never modify a target silently.

Implemented today: generic field-level resource comparison, an optional
prototype KFP API adapter, provenance recording, upstream change reports, a chat-first skill
with a prompt-driven implement/review loop and draft-PR publishing, read-only
planner/reviewer agents, an implementer agent, a fail-closed approval helper,
and deterministic Git/PR guardrails with a resumable run-state file.
Not yet implemented: generic component adapters, a deterministic coordinator
that drives the loop and retry limits, deterministic patch
generation/application, or trusted CI-result ingestion. Agent instructions
guide reasoning; they are not a deterministic workflow engine or a patch sandbox.

To support another component, add an explicit adapter describing pinned upstream
build inputs, local ownership mappings, intentional exclusions, image provenance,
and required validation variants. Unknown mappings remain unresolved; do not
copy KFP assumptions into a supposedly generic adapter.

## Test the Tool

Prerequisites: Python 3.10+ with venv support. Git and Kustomize are additionally
required for the real upstream audit. From this project's root:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'tox>=4,<5'
tox -e manifest-audit
```

This isolated environment includes the CLI dependencies. It tests the tool, not
the charm or upstream workload.

## Compare Upstream Releases (Any Component)

Render the component's manifests at the old and new pinned upstream commits
(Kustomize overlay, Helm chart or static YAML), then compare them:

```sh
kustomize build <old-checkout>/<build-path> > runs/<run>/old.yaml
kustomize build <new-checkout>/<build-path> > runs/<run>/new.yaml
.tox/manifest-audit/bin/python src/manifest_audit.py diff \
  runs/<run>/old.yaml runs/<run>/new.yaml > runs/<run>/diff.json
```

This compares objects by API version, kind, namespace, and name, rejects duplicate
identities, and ignores document/mapping order. Arbitrary list order is preserved.
Every changed object starts unresolved. Inputs must be rendered YAML, not Jinja.

The skill then compares the charm's current templates, configuration, images,
command/Pebble layer and RBAC with the new render to find pre-existing drift.

## Optional Adapter: KFP API (Prototype)

This adapter is specific to the `kfp-api` charm and is kept as an example of
adding charm-side comparisons for one component. The skill uses it only when
upgrading that exact component; other components use the generic comparison.

### Compare KFP API With Pipelines 2.16

Use an existing clean upstream checkout, or clone one outside this repository:

```sh
git clone --depth 1 --branch 2.16.0 https://github.com/kubeflow/pipelines.git ../pipelines-2.16
git -C ../pipelines-2.16 rev-parse HEAD
git -C ../kfp-operators branch --show-current
tox -e manifest-audit
.tox/manifest-audit/bin/python src/manifest_audit.py audit-api \
  --repo ../kfp-operators \
  --upstream ../pipelines-2.16 \
  --upstream-commit e4ebca310f404dac306e16bc880de12bbbf63b95 \
  --output runs/kfp-api-2.16
```

The external KFP checkout should already be on `track/2.16`; the updater does not
switch branches. Run the commands from this project's root. The tool records the
target branch, commit, worktree status, and hashes of the local files it inspects.
It rejects dirty upstream checkouts, mismatched upstream commits, and existing
output directories. Each run needs a new output directory.

Kustomize must be on PATH. The initial run used v5.3.0; its version is recorded,
not enforced. A snap-installed Kustomize may not see host `/tmp` paths, so keep
the upstream checkout under your home directory.

Outputs are `upstream.yaml` and `report.json`. The selected build path is
`manifests/kustomize/base/installs/multi-user`, not the platform overlay: it
includes API manifests without fetching the platform's external Argo resources.

The report covers:

- Environment settings, including ConfigMap-backed defaults and explicit overrides.
- Local ClusterRole permissions and aggregation selectors, matched by name.
- API, launcher, and driver image references, with exact upstream image proposals.
- Upstream command/probes as evidence requiring review against Pebble behavior.
- A complete resource identity inventory for the selected render, not a complete classification.

Dynamic Python expressions are extracted with AST parsing, never executed.
Only identical literal environment values are automatically marked represented.
RBAC comparisons ignore set-like list order, but do not validate metadata labels
or bindings. Missing Argo roles are unresolved, not silently excluded.

This command compares one upstream version with a local charm, not old/new upstream versions. Differences
are review items, not confirmed defects. It does not inspect upstream Go defaults,
verify image digests or availability, or establish runtime equivalence. In 2.16,
the Go launcher/driver defaults use `latest`; release overrides come from the
rendered environment and are the image evidence collected here.

### Rehearse A 2.15 To 2.16 KFP API Upgrade

Treat the existing `track/2.15` charm as the starting point. Do not use the
existing `track/2.16` implementation as an answer key or patch source. The
updater never switches branches in the original KFP checkout.

Prepare an independent, detached charm copy and a pinned old upstream checkout.
From this project's root, after activating its virtual environment:

```sh
git clone --no-hardlinks --no-checkout ../kfp-operators runs/inputs/kfp-operators-2.15
git -C runs/inputs/kfp-operators-2.15 checkout --detach 99334eebc5dd52624fc00d037b31bbf3654f13ba
git clone --depth 1 --branch 2.15.0 https://github.com/kubeflow/pipelines.git runs/inputs/pipelines-2.15
git -C runs/inputs/pipelines-2.15 rev-parse HEAD

.tox/manifest-audit/bin/python src/manifest_audit.py upgrade-api \
  --repo runs/inputs/kfp-operators-2.15 \
  --baseline-upstream runs/inputs/pipelines-2.15 \
  --baseline-commit 8fe8d7bdd88f027bde080f619762a0b3294796db \
  --upstream ../pipelines-2.16 \
  --upstream-commit e4ebca310f404dac306e16bc880de12bbbf63b95 \
  --output runs/kfp-api-upgrade-2.15-to-2.16
```

Prepare `../pipelines-2.16` using the earlier clone command. These example charm
and upstream commits are pinned observations, not moving branch heads. Verify
tags against the recorded SHAs. Existing scratch/output directories are not
overwritten; choose new paths for another run. Local `git clone --shared` copies
can save space for disposable experiments, but depend on the source object store
and are not portable archives.

The command audits the **same local charm files** against both upstream versions,
then compares the upstream evidence. It fails if the inspected local file hashes
or commit differ between audits. It emits:

- `baseline/`: old upstream render and audit of existing charm adaptations.
- `target/`: target upstream render and audit against the unchanged old charm.
- `report.json`: newly changed API fields, all changed resource objects in the selected build, provenance, and blocked validation state.
- `summary.md`: compact human review queue, without full YAML payloads.
- `upstream-changes.md`: upstream-only resource changes with JSON-pointer field paths, before/after values, and explicit scope limits.

Each resource delta in `report.json` also contains `fields`: add/remove/replace
operations using JSON pointers. These are descriptive, not an executable JSON
Patch; list indices refer to each input independently. Missing values are
distinguished from explicit null. Arbitrary lists retain order. Human-readable
field values are shortened after 600 characters; full values remain in JSON.

Unchanged differences are retained in the child reports, not described as newly
introduced work. Every resource delta remains unresolved: a matching field does
not establish that its whole Deployment, ConfigMap, or RBAC object is covered.
Generated resource names may appear as removal/addition pairs. API-only mapping
does not cover changes owned by other charms, and this base excludes external
Argo resources. A failed run may leave partial evidence directories, but no final
upgrade report; use a new output path after correcting the failure.

The first experiment found 10 changed API fields and 17 changed resources.
Examples include new `CLUSTER_DOMAIN` and pipeline security-context defaults,
API/launcher/driver image changes, and an upstream storage hostname change from
MinIO to SeaweedFS. That hostname is a review item, not an instruction to replace
relation-derived storage settings. New public ConfigMap/RBAC resources and a
removed NetworkPolicy also require explicit ownership/security review.

No patching, image verification, charm tests, or integration runs are performed
by this command. Approval remains blocked; the next stage is explicit ownership
mapping, reviewed patch proposals, and—after user authorization—implementation
in the target repository's upgrade branch.

## Image Policy

The workload image is a user decision on every run. The skill presents the
exact upstream image from the target render, any published Canonical rock for
the target version, and any in-progress rock image, with evidence and a
recommendation (see `references/domain-rules.md`). The current image is
baseline evidence only. The KFP adapter's `image_policy: upstream` and
`target_image` fields record the upstream option, not the decision.

Switching between a rock and an upstream image can change entrypoints,
executables, users, permissions and ports. Never mark a reference change as
runtime-compatible from its tag alone.

## Use The Skill And Agents

The skill is `SKILL.md`; the three custom agents are under `agents/`. Make them
discoverable either by installing this directory as a user-level skill (for
example by symlinking it to `~/.copilot/skills/manifest-upgrade`) or by adding this directory
to a multi-root workspace alongside the target repository. Do not copy
customization files into any target. VS Code must discover them before
named invocation; creating files outside the current workspace does not
register them immediately. If the only open folder is this updater, the skill
asks which target repository to use.

In Copilot Chat, open the target charm repository (or name its path) and invoke
`/manifest-upgrade` with the component and old/new upstream refs. Optionally
provide a Jira key (any project) or a GitHub issue link.
The target repository defaults to the current checkout. For example:

```text
Use /manifest-upgrade to upgrade profile-controller in this repository
(base main) from kubeflow/dashboard v2.0.0 to v2.0.1 for KF-1234.
```

For an analysis-only rehearsal against a detached snapshot:

```text
Use /manifest-upgrade to analyze <component> in <charm-repo> for upstream
<old-ref> -> <new-ref>. Report upstream changes and proposed edits. Do not patch.
```

Workflow, coordinated by the main session:

1. Resolve the mode (analysis-only stops after findings), target repository,
   base branch, PR destination, upstream refs, optional issue or Jira key and, in multi-charm
   repositories, which charms the component touches (one PR per component by
   default). Run `preflight`.
2. Collect evidence (renders, manifest diff, upstream release notes, other
   charms shipping the same CRDs/RBAC, image options), keep new upstream
   changes separate from pre-existing drift, create the run state with `init-run`,
   then ask **once** for decisions and
   authorization covering the repository, base, branch
   `<JIRA-KEY>-upgrade-<component>-<old-version>-to-<new-version>` (or
   `feat-upgrade-<component>-<old-version>-to-<new-version>` without a key), push
   remote, PR destination, commit message `feat: upgrade <component> to
   <new-version>` and the commit/push/draft-PR operations.
3. Create the branch from the base (or use it if it already exists without
   unrelated work; stop if anything is already staged), then implement with a
   bounded allowlist including related tests and documentation.
4. Run lint, **all unit tests** and **integration test collection** for every
   variant. Integration tests are never executed before the draft PR exists.
5. Independent patch review. Valid in-scope findings go back to the
   implementer, then revalidation and re-review; human decisions or disputes go
   to the user. After three non-converging rounds, or if review is unavailable,
   the loop stops and the user decides.
6. Render the PR body from state, present a summary of changes, validation,
   review outcomes and concerns, and ask whether the user wants changes before
   publishing.
7. `publish-check` (before and after staging) must be READY; commit only the
   agreed changes, push and open a **GitHub draft PR** with explicit
   `--repo`/`--head`, using the fixed template: Summary (issue, Jira, upstream
   versions, manifest diff and release-notes links), Changes, Needs reviewer
   attention and Testing (a checklist ending with "Integration tests pass in
   CI — required before approval"). Workflow details stay in the run state and
   chat. Dry runs stop after the local commit.
8. Check CI once with `gh pr checks`, report integration-job status as the
   path to approval, and offer to watch or investigate failures.

Planner, implementer and reviewer agents handle work that needs separate
context; only the main session talks to the user or runs Git/GitHub operations.
Self-review never counts as independent review; review not performed is NOT_RUN.
Agent instructions are not an enforced filesystem sandbox; host permissions
still control deployments and other external side effects.

No model-authored report files are required by default. Machine-generated
comparisons remain internal evidence. Exported manifests, diffs and written
reports are optional user-requested deliverables, not trusted approval data.
No model API key or agent framework is needed: VS Code hosts the reasoning.
Tests validate frontmatter, declared tools and the guardrail commands, not
end-to-end VS Code discovery or agent behavior.

## Workflow Guardrails And Run State

`src/upgrade_workflow.py` makes the riskiest Git/PR rules deterministic. It
never modifies the target repository:

```sh
P=.tox/manifest-audit/bin/python
R=runs/KF-1234-profile-controller
$P src/upgrade_workflow.py branch-name --jira KF-1234 --component profile-controller --old v2.0.0 --new v2.0.1
$P src/upgrade_workflow.py preflight --repo ../kubeflow-profiles-operator --base main \
  --branch KF-1234-upgrade-profile-controller-v2.0.0-to-v2.0.1 --remote origin
$P src/upgrade_workflow.py init-run --run-dir $R --repo ../kubeflow-profiles-operator \
  --jira KF-1234 --component profile-controller --old v2.0.0 --new v2.0.1 --base main
$P src/upgrade_workflow.py manifest-diff --state $R/state.json --old $R/old.yaml --new $R/new.yaml
$P src/upgrade_workflow.py authorize --state $R/state.json \
  --operations create-branch edit commit push open-draft-pr create-gist
$P src/upgrade_workflow.py fingerprint --state $R/state.json
$P src/upgrade_workflow.py publish-check --state $R/state.json --phase pre-stage   # then staged, committed, pre-push
$P src/upgrade_workflow.py pr-body --state $R/state.json --output $R/pr-body.md
```

- `branch-name` and `init-run` accept `--jira PROJECT-123` or
  `--issue https://github.com/owner/repo/issues/123`. The issue lookup uses
  `gh` to inspect its body and comments for Jira links. With no linked ticket,
  or no identifier, the branch starts with `feat-`. Lookup failures and
  multiple linked tickets are errors, not fallback cases. Existing run states
  retain their recorded Jira key and branch.
- `preflight` is BLOCKED by staged changes, an unresolvable base, or a missing
  or non-GitHub push remote; uncommitted changes and an existing branch with
  commits not in the base need a user decision. It does not fetch.
- `state.json` records inputs, authorization, allowlist, decisions, validation,
  review rounds, user confirmation, PR and CI status, so runs can resume.
  `init-run` refuses run directories inside the target and existing state.
- `authorize` records the single user authorization (must include commit,
  push and open-draft-pr) with a snapshot of the branch, base, push URLs, PR
  destination, commit message and captured pre-existing changes. Any later
  change to those invalidates it.
- `fingerprint` hashes the base commit plus type-tagged records (file mode and
  content, symlink target, gitlink commit, deletion) of allowlisted paths
  changed since the base. Git is run without optional locks, so inspection
  never rewrites the index.
- `publish-check` fails closed unless authorization, branch, base ancestry,
  allowlist (committed and staged changes are never exempt), validated and
  reviewed fingerprint, unit and integration-collection results, review status
  and user confirmation all match. Phases: `pre-stage` (empty index), `staged`
  (exactly the allowlisted changes, fully staged) and `committed` (everything
  committed with the authorized message; catches commit hooks) and `pre-push`
  (also requires the gist link when a gist was authorized). Dry runs return
  `DRY_RUN` at the last two phases. Release-note summaries (or an explicit
  "unavailable" entry) are required. Pre-existing unit failures need acknowledgement; publishing with open
  review findings needs an explicit user choice and surfaces them in the PR.
- `manifest-diff` writes two readable diffs of the upstream renders next to
  the state: `<component>-<old>-to-<new>-crds.diff` for
  CustomResourceDefinitions and `...-resources.diff` for everything else.
  Resources are sorted by identity, so document order does not matter, and an
  unchanged group produces no file. Both files go into one gist.
- `pr-body` renders the fixed four-section template (Summary, Changes, Needs
  reviewer attention, Testing). It links the upstream manifest diff (a secret
  gist under the user's account, when authorized) and release notes, and ends
  Testing with the unchecked "Integration tests pass in CI" item. Internal
  details (fingerprint, commands, review rounds) never appear in the PR.

State values are recorded by the agent session, not trusted CI evidence. The
commands check them against the real repository where possible.

For every component, distinguish the deployed charm/image baseline from any
upstream component and distribution release baselines. Consult pinned release
notes and manifest image references, and identify any uncertain image build
source. Compare the charm's existing adaptations with the target separately
from the old-to-new upstream diff; pre-existing RBAC or configuration drift
can matter even when the upstream object is unchanged. Record the exact
component or distribution build paths, including any overlay patches.

Check Juju-version-specific container UID/GID validation independently of
Kubernetes and image defaults. For example, [Juju's parser rejects explicitly
configured UID/GID 1000-9999](https://github.com/juju/juju/blob/4f3450203b2ee145124806c42e0bc797770cad98/domain/deployment/charm/meta.go#L1064-L1078).
An omitted override or a different UID is not evidence that the image, its
filesystem permissions, cluster admission, or Juju-injected Pebble will work.
Test the actual charm and image combination rather than inferring compatibility
from the image's OCI entrypoint alone.

If implementation is separately authorized, use exact pinned
upstream file links for manifest provenance and preserve prior values plus
re-enable conditions for temporary changes. Test meaningful behavior rather than
freezing entire resource definitions. Check collection and metadata-dependent
helpers; any skipped security or integration check remains an explicit gap,
not a passing result.

## Approval Boundary

Reports always start with lint, unit, and integration checks as `NOT_RUN`, and
approval as `BLOCKED`. Tool tests do not populate charm test results. Missing,
failed, blocked, or skipped integration results must not permit approval.

Integration tests must pass before a proposed change can be approved. A blocked,
missing, or skipped integration run is not an exception to that requirement.
The skill may open a **draft** PR without running integration tests; the PR
must state that all applicable integration tests must pass before approval.

The helper's `ELIGIBLE_FOR_HUMAN_REVIEW` result is not approval: it requires all
three test categories to be `PASS` and all records to have dispositions and
evidence. The prototype does not ingest trusted CI results or implement that
review transition. A future coordinator must require all applicable integration
variants, bind their results to the exact patched charm and image inputs, and
invalidate results after edits. The implement/review loop is prompt-driven;
`publish-check` enforces Git and recorded-state preconditions before publishing.