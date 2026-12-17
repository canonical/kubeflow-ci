# Manifest Upgrade

A self-contained skill and toolset for evidence-driven updates of Charmed Kubeflow components
against upstream releases. The skill, agents, comparison tool and workflow
guardrails are component-independent.

Current status: deterministic evidence collection plus a planning and implementation
skill with specialist agent definitions. The deterministic tool does not edit
charms, run deployment tests, commit, push, or approve upgrades. The skill is
chat-first: collect evidence, ask for unresolved decisions with
recommendations, implement on an upgrade branch of the target
repository, run an implement/review loop, summarize and check in with the user,
then open a GitHub draft PR after one explicit authorization. It never patches
the updater or skill directory. Machine-generated evidence stays internal;
reports and exported manifests are produced only on request.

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
    src/manifest_audit.py           # generic rendered-manifest comparison
    src/upgrade_workflow.py         # Git/PR guardrails, run state, PR body
    tests/test_manifest_audit.py
    tests/test_upgrade_workflow.py
  <charm-repo>/                   # external target, e.g. kubeflow-profiles-operator
  <upstream-checkouts>/           # external upstream sources (read-only)
```

All updater tooling, future skills, agent definitions, policy, and run artifacts
belong in this project. Do not install updater configuration into target repos.
Run artifacts belong under this project's ignored `runs/`, and `init-run`
rejects run directories inside the target. These checks are safeguards, not an
operating-system sandbox: Kustomize still processes external input, so use
trusted sources or an isolated runner.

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

Implemented today: generic field-level resource comparison, split CRD and
other-resource diffs, a chat-first skill
with a prompt-driven implement/review loop and draft-PR publishing, read-only
planner/reviewer agents, an implementer agent, a fail-closed approval helper,
and deterministic Git/PR guardrails with a resumable run-state file.
Not yet implemented: a deterministic coordinator
that drives the loop and retry limits, deterministic patch
generation/application, or trusted CI-result ingestion. Agent instructions
guide reasoning; they are not a deterministic workflow engine or a patch sandbox.

## Test the Tool

Prerequisites: Python 3.10+ with venv support. Git, Kustomize (or Helm) and
the `gh` CLI are additionally required for real upgrade runs. From this project's root:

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

## Reconcile Mapped Resources

When old and final charm renders are available, provide four YAML inputs and a
mapping file. Mappings are explicit evidence supplied by the investigator, not
automatic matches. Each identity is `[apiVersion, kind, namespace, name]`;
use an empty namespace for cluster-scoped resources. For example:

```yaml
mappings:
  - id: trainer-view
    evidence:
      - upstream platform render and charm RBAC template
    implementation:
      - src/charm.py applies the template
    old_upstream: [[rbac.authorization.k8s.io/v1, ClusterRole, "", trainer-view]]
    new_upstream: [[rbac.authorization.k8s.io/v1, ClusterRole, "", trainer-view]]
    old_charm: [[rbac.authorization.k8s.io/v1, ClusterRole, "", trainer-view]]
    final_charm: [[rbac.authorization.k8s.io/v1, ClusterRole, "", trainer-view]]
```

```sh
.tox/manifest-audit/bin/python src/manifest_audit.py reconcile \
  --old-upstream runs/<run>/old-upstream.yaml \
  --new-upstream runs/<run>/new-upstream.yaml \
  --old-charm runs/<run>/old-charm.yaml \
  --final-charm runs/<run>/final-charm.yaml \
  --mappings runs/<run>/mappings.yaml > runs/<run>/reconciliation.json
```

All four side lists are required. Use multiple identities for a split mapping
or an empty list for behavior that is absent or not renderable; record the
reason and source paths in `evidence` and `implementation`. If an entire
render is unavailable, an empty file can stand in for it, but the report marks
the empty inventory as a coverage gap, not an empty deployment.

The report includes the three unmodified identity-based raw diffs, field
comparisons for unambiguous one-to-one mappings, input hashes, and coverage
gaps for unmapped, missing, ambiguous, empty or non-one-to-one cases.
One-to-many mappings and Python/relation behavior require manual
reconciliation; they are not silently equated. Each mapped comparison starts
unresolved. For Role and ClusterRole pairs, a supplemental rule view ignores
rule order and order within RBAC string-list fields while preserving their
constraints and all other rule fields. It does not evaluate bindings, combine
rules, or prove wildcard or effective-access equivalence; the raw diff remains
available. Manually classify upstream changes against the final implementation,
and report pre-existing drift separately. The report does not modify inputs or
change the existing review and approval gates.

## Image Policy

The workload image is a user decision on every run. The skill presents the
exact upstream image from the target render, any published Canonical rock for
the target version, and any in-progress rock image, with evidence and a
recommendation (see `references/domain-rules.md`). The current image is
baseline evidence only.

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