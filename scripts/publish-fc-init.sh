#!/usr/bin/env bash
#
# publish-fc-init.sh: publish one fc-init build to GHCR as an OCI artifact and
# move the tag that follows it. Run by .github/workflows/fc-init.yaml after
# `make build-fc-init-release`; see docs/fc-init-builds.md for the contract.
#
# Usage: scripts/publish-fc-init.sh main
#        scripts/publish-fc-init.sh pr <number>
#        scripts/publish-fc-init.sh release <vX.Y.Z>
#
# Environment:
#   COMMIT               full 40-character SHA the artifact was built from
#   FC_INIT_RELEASE_DIR  directory holding fc-init-linux-amd64,
#                        fc-init-linux-arm64 and SHA256SUMS
#                        (default: bin/fc-init-release)
#   FC_INIT_REPOSITORY   registry repository
#                        (default: ghcr.io/artemnikitin/firework-fc-init)
#   SOURCE_URL           value of org.opencontainers.image.source
#                        (default: https://github.com/artemnikitin/firework)
#   GH_REPO              owner/name used for the PR head check (pr mode)
#   GH_TOKEN             token for that check (pr mode)
#
# Requires: oras (logged in to the registry), jq, git, and gh in pr mode.

set -euo pipefail

FC_INIT_REPOSITORY="${FC_INIT_REPOSITORY:-ghcr.io/artemnikitin/firework-fc-init}"
FC_INIT_RELEASE_DIR="${FC_INIT_RELEASE_DIR:-bin/fc-init-release}"
SOURCE_URL="${SOURCE_URL:-https://github.com/artemnikitin/firework}"

ARTIFACT_TYPE="application/vnd.firework.fc-init.v1"
REVISION_KEY="org.opencontainers.image.revision"
SOURCE_KEY="org.opencontainers.image.source"
PR_KEY="io.github.artemnikitin.firework.pr"

die() {
    echo "::error::$*" >&2
    exit 1
}

notice() {
    echo "::notice::$*"
}

usage() {
    sed -n '4,8p' "$0" >&2
    exit 2
}

# fetch_manifest <tag>: print the manifest. Returns 1 when the tag does not
# exist and 2 on any other registry failure.
fetch_manifest() {
    local tag="$1" out err status=0
    err="$(mktemp)"
    out="$(oras manifest fetch "${FC_INIT_REPOSITORY}:${tag}" 2>"$err")" || status=$?
    if [ "$status" -eq 0 ]; then
        rm -- "$err"
        printf '%s\n' "$out"
        return 0
    fi
    if grep -qi 'not found' "$err"; then
        rm -- "$err"
        return 1
    fi
    cat "$err" >&2
    rm -- "$err"
    return 2
}

# lookup <tag>: set MANIFEST and return 0 when the tag exists, 1 when it does
# not. Any other registry failure stops the script, so a transient error is
# never mistaken for "not published" and never republishes an immutable tag.
MANIFEST=""
lookup() {
    local status=0
    MANIFEST="$(fetch_manifest "$1")" || status=$?
    case "$status" in
        0) return 0 ;;
        1) return 1 ;;
        *) die "could not read ${FC_INIT_REPOSITORY}:$1" ;;
    esac
}

annotation() {
    local key="$1"
    jq -r --arg key "$key" '.annotations[$key] // ""'
}

push_build() {
    local pr="${1:-}"
    local args=(
        --artifact-type "$ARTIFACT_TYPE"
        --annotation "${REVISION_KEY}=${COMMIT}"
        --annotation "${SOURCE_KEY}=${SOURCE_URL}"
    )
    if [ -n "$pr" ]; then
        args+=(--annotation "${PR_KEY}=${pr}")
    fi

    local file
    for file in fc-init-linux-amd64 fc-init-linux-arm64 SHA256SUMS; do
        [ -f "${FC_INIT_RELEASE_DIR}/${file}" ] || die "missing ${FC_INIT_RELEASE_DIR}/${file}"
    done

    echo "Publishing ${FC_INIT_REPOSITORY}:sha-${COMMIT}"
    (
        cd "$FC_INIT_RELEASE_DIR"
        oras push "${FC_INIT_REPOSITORY}:sha-${COMMIT}" "${args[@]}" \
            fc-init-linux-amd64:application/octet-stream \
            fc-init-linux-arm64:application/octet-stream \
            SHA256SUMS:text/plain
    )
}

# ensure_build [pr]: publish sha-<COMMIT> unless it already exists. Builds are
# immutable: an existing one is reused as it is, never overwritten.
ensure_build() {
    local pr="${1:-}"
    if lookup "sha-${COMMIT}"; then
        local existing_pr
        existing_pr="$(annotation "$PR_KEY" <<<"$MANIFEST")"
        notice "sha-${COMMIT} is already published${existing_pr:+ from PR ${existing_pr}}; reusing it"
        if [ -n "$pr" ] && [ "$existing_pr" != "$pr" ]; then
            echo "::warning::sha-${COMMIT} does not record PR ${pr}, so pr-${pr}@<sha> will not resolve to it; pr-${pr} still will."
        fi
        return
    fi
    push_build "$pr"
}

move_tag() {
    local tag="$1"
    oras tag "${FC_INIT_REPOSITORY}:sha-${COMMIT}" "$tag" >/dev/null
    echo "Tagged ${FC_INIT_REPOSITORY}:${tag} -> sha-${COMMIT}"
}

publish_main() {
    ensure_build

    # A re-run of an older workflow run must not move main backwards.
    local current
    if lookup main; then
        current="$(annotation "$REVISION_KEY" <<<"$MANIFEST")"
        if [ -n "$current" ] && [ "$current" != "$COMMIT" ] &&
            ! git merge-base --is-ancestor "$current" "$COMMIT" 2>/dev/null; then
            notice "main already points at ${current}, which ${COMMIT} does not contain; leaving it"
            return
        fi
    fi
    move_tag main
}

publish_pr() {
    local pr="$1"
    [[ "$pr" =~ ^[1-9][0-9]*$ ]] || die "invalid PR number: ${pr}"
    ensure_build "$pr"

    # A re-run of an older workflow run must not move pr-<N> off the PR head.
    local head
    head="$(gh api "repos/${GH_REPO:?GH_REPO is required in pr mode}/pulls/${pr}" --jq .head.sha)"
    if [ "$head" != "$COMMIT" ]; then
        notice "PR ${pr} head is now ${head}; leaving pr-${pr} to that build"
        return
    fi
    move_tag "pr-${pr}"
}

publish_release() {
    local version="$1" current
    [[ "$version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "release tag must look like vX.Y.Z: ${version}"

    if lookup "$version"; then
        current="$(annotation "$REVISION_KEY" <<<"$MANIFEST")"
        if [ "$current" = "$COMMIT" ]; then
            notice "${version} already points at ${COMMIT}"
            return
        fi
        die "${version} is already published for ${current:-an unknown commit}; refusing to move a version tag"
    fi

    ensure_build
    move_tag "$version"
}

COMMIT="${COMMIT:-}"
[[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || die "COMMIT must be a full 40-character SHA, got '${COMMIT}'"

case "${1:-}" in
    main)
        [ "$#" -eq 1 ] || usage
        publish_main
        ;;
    pr)
        [ "$#" -eq 2 ] || usage
        publish_pr "$2"
        ;;
    release)
        [ "$#" -eq 2 ] || usage
        publish_release "$2"
        ;;
    *)
        usage
        ;;
esac
