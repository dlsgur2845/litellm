#!/usr/bin/env bash
# Builds ax/litellm:<branch> for linux/amd64 from Dockerfile.fork-overlay and writes two forms of
# it next to the repository:
#
#   ax-litellm-<version>-linux-amd64        gzip-compressed `docker save` (no extension)
#   ax-litellm-<version>.zx01 ... .zipx     the same file as a stored zip split into 900 MB volumes
#
#   litellm/deploy/docker/build_fork_overlay.sh
#
# On the server, extract the volumes with any zip tool that reads split archives, then
#   docker load -i ax-litellm-<version>-linux-amd64
set -euo pipefail

repo_root=$(cd "$(dirname "$0")/../../.." && pwd)
cd "$repo_root"

upstream_tag=${UPSTREAM_TAG:-v1.112.1}
version=$(git branch --show-current)
revision=$(git rev-parse --short HEAD)
image="ax/litellm:${version}"
platform=${PLATFORM:-linux/amd64}
out_dir=${OUT_DIR:-$(dirname "$repo_root")}
image_file="ax-litellm-${version}-${platform//\//-}"
volumes="ax-litellm-${version}"
# 900 MB (decimal) in KiB, the volume size the transfer path accepts.
volume_size=878906k

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "build_fork_overlay: commit or stash your changes first, the image is stamped with ${revision}" >&2
    exit 1
fi

context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
mkdir -p "$context/overlay" "$context/ui"

# Everything the fork changed inside the installed package. The dashboard, the deploy files and
# the tests are not part of it.
git diff --name-only --diff-filter=AM "$upstream_tag" HEAD -- litellm \
    ':!litellm/ui' ':!litellm/deploy' ':!litellm/rust' ':!litellm/scripts' |
    while IFS= read -r changed; do
        mkdir -p "$context/overlay/$(dirname "$changed")"
        cp "$changed" "$context/overlay/$changed"
    done
if git diff --name-only --diff-filter=DR "$upstream_tag" HEAD -- litellm ':!litellm/ui' ':!litellm/deploy' | grep -q .; then
    echo "build_fork_overlay: the fork deletes or renames package files, which an overlay cannot express" >&2
    exit 1
fi
if git diff --name-only "$upstream_tag" HEAD -- litellm/rust uv.lock pyproject.toml | grep -q .; then
    echo "build_fork_overlay: the fork changes Rust code or dependencies, build Dockerfile instead" >&2
    exit 1
fi

(
    cd litellm/ui/litellm-dashboard
    npm ci --no-audit --no-fund
    rm -rf .next out
    NEXT_TELEMETRY_DISABLED=1 NODE_OPTIONS="${NODE_OPTIONS:---max-old-space-size=6144}" npm run build
)
cp -r litellm/ui/litellm-dashboard/out/. "$context/ui/"

docker buildx build --platform "$platform" --load \
    -f litellm/deploy/docker/Dockerfile.fork-overlay \
    --build-arg FORK_VERSION="$version" --build-arg FORK_REVISION="$revision" \
    -t "$image" "$context"

cd "$out_dir"
docker save "$image" | gzip > "$image_file"
find . -maxdepth 1 \( -name "${volumes}.zip" -o -name "${volumes}.zipx" \
    -o -name "${volumes}.z[0-9][0-9]" -o -name "${volumes}.zx[0-9][0-9]" \) -delete
# zip only splits an archive named .zip; the volumes are renamed to the zipx names afterwards.
zip -0 -s "$volume_size" "${volumes}.zip" "$image_file"
for volume in "${volumes}".z[0-9][0-9]; do
    [ -e "$volume" ] || continue
    mv "$volume" "${volumes}.zx${volume##*.z}"
done
mv "${volumes}.zip" "${volumes}.zipx"
echo "build_fork_overlay: ${image} (${platform}, revision ${revision})"
ls -l "$image_file" "${volumes}".zx[0-9][0-9] "${volumes}.zipx" 2>/dev/null || ls -l "$image_file" "${volumes}.zipx"
shasum -a 256 "$image_file" "${volumes}".z*
