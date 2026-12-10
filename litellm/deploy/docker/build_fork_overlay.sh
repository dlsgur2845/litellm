#!/usr/bin/env bash
# Builds ax/litellm:<branch> for linux/amd64 from Dockerfile.fork-overlay and writes it next to
# the repository as a gzip archive split into 950 MB parts.
#
#   litellm/deploy/docker/build_fork_overlay.sh
#
# Restore on the server with:  cat ax-litellm-<version>-linux-amd64.tar.gz.part-* | docker load
set -euo pipefail

repo_root=$(cd "$(dirname "$0")/../../.." && pwd)
cd "$repo_root"

upstream_tag=${UPSTREAM_TAG:-v1.112.1}
version=$(git branch --show-current)
revision=$(git rev-parse --short HEAD)
image="ax/litellm:${version}"
platform=${PLATFORM:-linux/amd64}
out_dir=${OUT_DIR:-$(dirname "$repo_root")}
archive="${out_dir}/ax-litellm-${version}-${platform//\//-}.tar.gz"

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

rm -f "${archive}".part-*
docker save "$image" | gzip | split -b 950m - "${archive}.part-"
echo "build_fork_overlay: ${image} (${platform}, revision ${revision})"
ls -l "${archive}".part-*
cat "${archive}".part-* | shasum -a 256 | sed "s|-|$(basename "$archive") (joined)|"
shasum -a 256 "${archive}".part-*
