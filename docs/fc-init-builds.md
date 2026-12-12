# Published fc-init builds

CI publishes `cmd/fc-init` for every commit on `main`, every pull request
commit from a branch in this repository, and every `v*` tag. Image pipelines,
such as [firework-gitops-example](https://github.com/artemnikitin/firework-gitops-example),
select one of these builds instead of compiling their own guest init.

The workflow is `.github/workflows/fc-init.yaml`; publishing is
`scripts/publish-fc-init.sh`.

## Artifact

Each build is one OCI artifact in `ghcr.io/artemnikitin/firework-fc-init`,
artifact type `application/vnd.firework.fc-init.v1`, holding three files:

- `fc-init-linux-amd64`
- `fc-init-linux-arm64`
- `SHA256SUMS`, in `shasum -a 256` format, covering both binaries

The package is public, so pulling needs no login:

```bash
oras pull ghcr.io/artemnikitin/firework-fc-init:main
```

Annotations on the manifest:

| Key | Value |
| --- | --- |
| `org.opencontainers.image.revision` | full 40-character commit SHA |
| `org.opencontainers.image.source` | `https://github.com/artemnikitin/firework` |
| `io.github.artemnikitin.firework.pr` | PR number, on builds published from a pull request |

## Tags

| Tag | Points at | Moves |
| --- | --- | --- |
| `sha-<full sha>` | the build of that commit | no |
| `main` | the newest build from `main` | yes |
| `pr-<N>` | the build of PR N's current head | yes |
| `vX.Y.Z` | the build of that release's tagged commit | no |

- A build is published once per commit and never overwritten. When a commit
  already has a `sha-` artifact (for example a PR commit that reaches `main`
  by rebase), the run reuses it and only moves the moving tag.
- `main` only moves forward: a re-run of an older workflow run does not move
  it to a commit that the current `main` build already contains. `pr-<N>`
  only moves to the PR's current head.
- A pushed `v*` tag adds `vX.Y.Z` to that commit's artifact, publishing the
  artifact first when it is missing. An existing version tag is never moved:
  the run fails if `vX.Y.Z` already points at another commit.
- Builds from closed pull requests, and their `pr-<N>` tags, are kept.
- Pull requests from forks are built but not published.

A PR build records the PR it was first published from. If the same commit is
later pushed to another PR, the artifact is reused, so a consumer that checks
the PR annotation does not accept it for the second PR.

## Identifying a build

`fc-init` is built with the same version flags as the other binaries and
prints one line at boot, for example:

```text
fc-init 1a2b3c4 (commit: 1a2b3c4, built: 2026-12-12T10:00:00Z)
```

Go also embeds the source commit. Without booting, read it from a binary or
from a mounted rootfs:

```bash
go version -m /mnt/rootfs/sbin/fc-init | grep vcs
```

`vcs.revision` is the commit and `vcs.modified=false` shows that it was built
from a clean checkout. CI fails a build that does not embed its commit.

GoReleaser still attaches `fc-init-linux-amd64` and `fc-init-linux-arm64` to
GitHub releases.
