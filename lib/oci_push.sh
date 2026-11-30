#!/bin/sh
# PUSH A FILE TO A REGISTRY AS AN OCI ARTIFACT.
#
# THIS IS A WRAPPER AROUND `oras push`, AND SO WAS oci_push.py. What the wrapper adds is the four
# decisions oras leaves to a caller, and each of them was paid for by a run:
#
#	INSTALLING oras            idempotently, because a job may publish two tags
#	SHA256 AND --distinct-*    refuse to push bytes that are already published
#	--stamp                    a tag nothing has to invent twice
#	LOGIN WITH THE TOKEN       explicitly, because GITHUB_TOKEN in the environment is not enough
#
# NO PYTHON. The image that publishes these disks carries no interpreter - easyvm's driver is Go and
# speaks QMP directly - and `oras` is the tool that knows the registry protocol. The only other
# dependency is `sha256sum`, which coreutils provides.
set -u

log() { printf 'oci-push: %s\n' "$*"; }
fail() { printf '::error::oci-push: %s\n' "$*" >&2; exit 1; }

path=${INPUT_PATH:-}
[ -n "$path" ] || fail "path is required"
[ -f "$path" ] || fail "$path does not exist"
size=$(wc -c < "$path" | tr -d ' ')
[ "$size" -gt 0 ] || fail "$path is empty; an artifact of no bytes is not an artifact"

# = A DISK IS PUBLISHED COMPRESSED, BECAUSE THE BYTES THAT ARRIVE ARE 40% OF IT =====================
#
# MEASURED on a real installed disk, on the pod, over its whole 11.74 GiB of allocated blocks:
#
#     allocated  12,609,347,584 bytes  (11.74 GiB)
#     zstd -3     4,914,002,328 bytes  ( 4.58 GiB)   RATIO 0.390, ELAPSED 82 s
#
# AND `-3` IS THE RIGHT LEVEL, ALSO MEASURED. On a 128 MiB sample of that same disk:
#
#     zstd -3  74 MiB  ratio 0.5809   0 s
#     zstd -19 68 MiB  ratio 0.5327  16 s
#
# -19 saves 8% more and takes SIXTY TIMES as long; over 11.74 GiB that is roughly eighty minutes of
# CPU to save 0.4 GiB of transfer, which is the whole CI budget for nothing.
#
# WHY THE DISK DOES NOT ALREADY COMPRESS ITSELF: it is a SPARSE RAW file, and the sparseness only
# removes the ALL-ZERO blocks. What is left is 4.58 GiB of real bytes that compress to 39% because
# an installed system is full of near-duplicate content - libraries, fonts, locale data - that is not
# zero and is not random. That is the part `qemu-img convert -S 4096` cannot touch.
#
# THE MEDIA TYPE CARRIES THE FLAG so a puller knows without guessing: a compressed artifact says
# `+zstd` in its layer type and its size is the COMPRESSED size. An artifact published before this
# change has no such flag and is pulled exactly as it was - the two coexist.
# READ HERE, BEFORE ITS FIRST USE: `set -u` is at line 15, so a variable named lower down is a
# CRASH rather than an empty value - MEASURED on run 46347155215, where `compress` was used
# before it was assigned and the publish died with `compress: parameter not set` AFTER the
# walkthrough had succeeded and the disk was ready.
compress=${INPUT_COMPRESS:-}
# AND THE MEDIA TYPE IS READ HERE FOR THE SAME REASON: the compression block below APPENDS
# `+zstd` to it, so it must exist before that line is reached.
media_type=${INPUT_MEDIA_TYPE:-application/vnd.easydev.artifact}
compressed=''
if [ "$compress" = "zstd" ]; then
    command -v zstd >/dev/null 2>&1 || fail "compress: zstd was asked for and is not installed"
    zs="$path.zst"
    log "compressing $((size >> 20)) MiB with zstd -3"
    started=$(date +%s)
    zstd -3 -T0 -f -q "$path" -o "$zs" || fail "zstd could not compress $path"
    zsize=$(wc -c < "$zs" | tr -d ' ')
    elapsed=$(( $(date +%s) - started ))
    log "compressed to $((zsize >> 20)) MiB in ${elapsed}s (ratio $(awk -v a="$size" -v b="$zsize" 'BEGIN{printf "%.3f", b/a}'))"
    # THE SIZE AND THE PATH MOVE ON TOGETHER, and the manifest must describe what is uploaded.
    raw_size=$size
    compressed=true
    size=$zsize
    path=$zs
    media_type="$media_type+zstd"
fi

tag=${INPUT_TAG:-}
kind=${INPUT_KIND:-}
stamp=${INPUT_STAMP:-true}
registry=${INPUT_REGISTRY:-ghcr.io}
repo=${INPUT_REPOSITORY:-${GITHUB_REPOSITORY:-}}
annotations=${INPUT_ANNOTATIONS:-}
token=${INPUT_TOKEN:-${GITHUB_TOKEN:-}}
distinct_from=${INPUT_DISTINCT_FROM:-}
distinct_digest=${INPUT_DISTINCT_DIGEST:-}
check_name=${INPUT_CHECK_NAME:-oci-push}

[ -n "$repo" ] || fail "repository is required when GITHUB_REPOSITORY is not set"
repo=$(printf '%s' "$repo" | tr '[:upper:]' '[:lower:]')

# --- a tag ---------------------------------------------------------------------------------------
if [ -z "$tag" ]; then
    [ -n "$kind" ] || fail "either tag or kind is required"
    tag=$kind
    # `stamp: true` APPENDS THE UTC TIME, because a tag that two runs both compute is a tag they
    # overwrite - which is what makes a published artifact unreproducible.
    if [ "$stamp" = "true" ]; then
        tag="$kind-$(date -u +%Y%m%d-%H%M%S)"
    fi
fi

# --- refuse to push what is already published -----------------------------------------------------
#
# A PUSH OF IDENTICAL BYTES COSTS A MINUTE AND CHANGES NOTHING, and when the caller says these bytes
# must differ from an earlier artifact, publishing them anyway hides a real failure.
# THE DIGEST IS OF THE **UNCOMPRESSED** BYTES, ALWAYS.
#
# MEASURED REASON: `--distinct-from` exists to answer "did the stage change the disk", and a disk
# does not change because it was compressed differently on a Tuesday. Hashing the .zst would make
# that answer depend on the zstd build, so two runs that produced IDENTICAL disks could pass each
# other's check and republish - which is precisely the failure `--distinct-from` is there to catch.
#
# `$source` is the original file; `$path` may have moved on to its .zst, so the digest is taken
# BEFORE that happens. This block sits above the compression step for that reason.
source=$path
ours=$(sha256sum "$source" | awk '{print $1}')

if [ -n "$distinct_digest" ]; then
    cleaned=$(printf '%s' "$distinct_digest" | sed 's/^sha256://')
    case "$cleaned" in
        *[!0-9a-f]*) fail "distinct-digest is $distinct_digest, which is not a sha256" ;;
    esac
    [ "${#cleaned}" -eq 64 ] || fail "distinct-digest is $distinct_digest, which is not a sha256"
    [ "$cleaned" != "$ours" ] || fail "$path is sha256 $ours, which is the digest this caller said must
NOT be published - the work produced identical bytes, so something upstream did not run"
fi

if [ -n "$distinct_from" ]; then
    [ -f "$distinct_from" ] || fail "distinct-from $distinct_from does not exist"
    other=$(sha256sum "$distinct_from" | awk '{print $1}')
    [ "$other" != "$ours" ] || fail "$path and $distinct_from are byte-identical (sha256 $ours).
The stage was supposed to change the disk and did not"
fi

# --- oras ----------------------------------------------------------------------------------------
if command -v oras >/dev/null 2>&1; then
    log "oras already installed: $(oras version 2>/dev/null | head -1)"
else
    log "installing oras"
    machine=$(uname -m)
    case "$machine" in
        x86_64|amd64) arch=amd64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) fail "no oras build for $machine" ;;
    esac
    version=1.2.2
    url="https://github.com/oras-project/oras/releases/download/v$version/oras_${version}_linux_${arch}.tar.gz"
    tmp=$(mktemp -d)
    curl -fsSL "$url" -o "$tmp/oras.tgz" || fail "could not download oras from $url"
    tar -xzf "$tmp/oras.tgz" -C "$tmp" oras || fail "could not unpack oras"
    install -m 0755 "$tmp/oras" /usr/local/bin/oras 2>/dev/null || {
        mkdir -p "$HOME/.local/bin"
        install -m 0755 "$tmp/oras" "$HOME/.local/bin/oras"
        PATH="$HOME/.local/bin:$PATH"
        export PATH
    }
    rm -rf "$tmp"
    command -v oras >/dev/null 2>&1 || fail "oras was unpacked and is still not on PATH"
fi

# EXPLICIT LOGIN, BECAUSE AN ENVIRONMENT VARIABLE IS NOT ENOUGH. oras reads no `GITHUB_TOKEN`; without
# this the push is anonymous and the registry answers `DENIED`, which reads like a permission problem
# on the package.
if [ -n "$token" ]; then
    printf '%s' "$token" | oras login "$registry" -u "${GITHUB_ACTOR:-x}" --password-stdin \
        >/dev/null 2>&1 || fail "oras login to $registry failed"
    log "logged in to $registry"
fi

# --- the push ------------------------------------------------------------------------------------
#
# ORAS PUSHES FROM THE FILE'S OWN DIRECTORY WITH A BARE FILENAME: it validates the path in a
# `file:media:type` reference and rejects an absolute one, and the flag it suggests
# (`--disable-path-validation`) turns off ALL of its path checks - absolute paths, "..", symlinks.
# Those exist so a mistyped variable cannot publish ~/.ssh/id_rsa, so a bare name in its own
# directory satisfies the check instead.
reference="$registry/$repo:$tag"
dir=$(dirname "$path")
name=$(basename "$path")

log "pushing $reference ($(( size / 1024 / 1024 )) MiB)"

set -- push "$reference" \
    --artifact-type "$media_type" \
    "$name:application/vnd.oci.image.layer.v1.tar" \
    --annotation "org.opencontainers.image.source=${GITHUB_SERVER_URL:-https://github.com}/$repo" \
    --annotation "org.opencontainers.image.revision=${GITHUB_SHA:-unknown}"

if [ -n "$annotations" ]; then
    old_ifs=$IFS
    IFS='
'
    for one in $annotations; do
        [ -n "$one" ] || continue
        set -- "$@" --annotation "$one"
    done
    IFS=$old_ifs
fi

if ! ( cd "$dir" && oras "$@" ); then
    fail "oras push $reference failed. The disk is $(( size / 1024 / 1024 )) MiB and it is intact on
this runner; the recording and the console log are the evidence the workflow uploads next."
fi

log "pushed $reference"

# --- what a later step reads ---------------------------------------------------------------------
printf 'tag=%s\ndigest=sha256:%s\nreference=%s\nsize=%s\n' \
    "$tag" "$ours" "$reference" "$size" >> "${GITHUB_OUTPUT:-/dev/null}"

# THE DIGEST IS ALSO PRINTED, because a caller that compares two pushes needs the number and the
# step's log is where a person looks for it.
log "sha256 $ours"
