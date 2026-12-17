# Manifest Upgrade Domain Rules

Load this file before planning, implementing or reviewing image, identity,
manifest-template or Kustomize-render changes. These rules apply to the planner,
implementer, reviewer and main session alike.

## Images

The image is a **user decision every run**. Gather evidence, then present
these options with risks and a recommendation:

- **Upstream image:** the exact reference from the target render (pin the
  digest when the render does). A source-code `latest` default is not a
  substitute for a release override.
- **Published Canonical rock for the target version:** check the registry
  (for example `docker.io/charmedkubeflow/<name>` tags) and the rock repository
  for a tag matching the target upstream version. Record its publication date
  and digest.
- **In-progress rock:** an open rock PR or a test image built from it; note it
  must be replaced before release.

Recommend based on evidence: a published rock for the exact target version
usually keeps the charm's existing user, entrypoint and Pebble contract; an
upstream image needs the identity and compatibility checks below. Never invent
a rock tag or registry path, and never keep the old image as a shortcut. The
existing image is baseline evidence, not a target. If no option is available,
leave the image unresolved.

When a temporary upstream image replaces a rock, add adjacent TODO comments in
charm metadata: at the image reference, name the final rock tag to switch to
when known; at explicit `uid`/`gid` overrides, state the exact prior rock
values to restore when switching back. Do not infer the rock's UID/GID from the
temporary image's default identity. If the final rock tag is unknown, ask; when
the user approves a generic TODO, use wording such as
`TODO: switch back to the Canonical rock when available` and report the exact
tag as unresolved. If prior `uid`/`gid` values are unknown, ask.
Inspect all relevant image references, including runtime templates as well as
charm metadata, and put the reversal TODO beside each temporary reference.

## Image-Switch Risks And Juju Identity

Image-switch risks to assess and report: entrypoints, available executables,
user/security context, filesystem permissions, ports and Pebble checks may
differ from rocks. Verify Juju's actual UID/GID metadata restrictions for the
relevant version: Juju source
[rejects explicit container UID/GID 1000-9999](https://github.com/juju/juju/blob/4f3450203b2ee145124806c42e0bc797770cad98/domain/deployment/charm/meta.go#L1064-L1078).
Distinguish explicit metadata from an image's default identity. Omitting
metadata or choosing another identity is not proof that file permissions, pod
security policies, startup or Pebble work. Verify Juju's container startup and
injected Pebble behavior before concluding that an OCI entrypoint makes an image
compatible or incompatible.

## Rendered Manifests And Source Comments

For generated manifests, report exact refs, build paths and commands, including
whether distribution patches are included. Remote Kustomize builds may fail
because of bundled Git, sandbox or network restrictions: report failures and
use a pinned local checkout rather than reporting empty output as success.
Verify exit status and parsed, nonempty output. When adding or updating
manifest source comments, use exactly `# Source <tagged-version URL>` linking
the exact upstream file, one comment per source, for example
`# Source https://github.com/kubeflow/trainer/blob/v2.4.0/manifests/base/webhook/manifests.yaml`.
Keep charm-specific adaptations in separate comments.
When copying or updating upstream-derived source, inspect the source text and
preserve applicable copyright and license notices. Parsed YAML does not retain
comments and cannot establish that these notices survived.
