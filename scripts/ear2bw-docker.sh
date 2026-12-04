#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Run ear2bw in Docker. Use it exactly like ear2bw.py: paths may be absolute or
# relative to the current directory, anywhere on the host.
#
#   scripts/ear2bw-docker.sh path/to/MyApp.ear -o path/to/out
#
# The wrapper mounts what the container needs:
#   the EAR's folder           -> /ear      (read-write, for the default <ear>-src output)
#   the output folder (-o)     -> /out      (created on the host first, so you own it)
#   --classpath/--decompiler   -> /mnt/roN  (read-only; only if the path exists on the host,
#                                            otherwise passed through, e.g. /tibco/...)
#
# Environment:
#   EAR2BW_IMAGE    image to run (default: ear2bw:latest); built from this repo if missing
#   EAR2BW_REBUILD  set to 1 to rebuild the image before running
#   TIBCO_HOME      optional TIBCO install folder, mounted read-only at /tibco
set -euo pipefail

IMAGE="${EAR2BW_IMAGE:-ear2bw:latest}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

die() { echo "error: $*" >&2; exit 2; }

command -v docker >/dev/null 2>&1 || die "docker is not installed or not on PATH"

WINDOWS=0
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) WINDOWS=1; export MSYS_NO_PATHCONV=1 ;;
esac

# Absolute, normalised host path of an existing directory, in a form Docker accepts.
abs_dir() {
    local d="${1//\\//}"
    ( cd "$d" 2>/dev/null || exit 1
      if (( WINDOWS )); then pwd -W; else pwd; fi )
}

MOUNTS=()
ARGS=()
RO_COUNT=0
HOST_OUT=""
EAR_SEEN=0
EAR_HOST_DIR=""
EAR_NAME=""

map_ear() {
    local p="${1//\\//}"
    [[ -f "$p" ]] || die "EAR not found: $1"
    EAR_HOST_DIR="$(abs_dir "$(dirname "$p")")" || die "cannot resolve folder of $1"
    EAR_NAME="$(basename "$p")"
    MOUNTS+=(--mount "type=bind,source=$EAR_HOST_DIR,target=/ear")
    MAPPED="/ear/$EAR_NAME"
}

map_out() {
    local p="${1//\\//}"
    mkdir -p "$p" || die "cannot create output folder $1"
    HOST_OUT="$(abs_dir "$p")" || die "cannot resolve output folder $1"
    MOUNTS+=(--mount "type=bind,source=$HOST_OUT,target=/out")
    MAPPED="/out"
}

map_ro() {
    local p="${1//\\//}"
    if [[ -f "$p" ]]; then
        local dir; dir="$(abs_dir "$(dirname "$p")")" || die "cannot resolve $1"
        RO_COUNT=$((RO_COUNT + 1))
        MOUNTS+=(--mount "type=bind,source=$dir,target=/mnt/ro$RO_COUNT,readonly")
        MAPPED="/mnt/ro$RO_COUNT/$(basename "$p")"
    elif [[ -d "$p" ]]; then
        local dir; dir="$(abs_dir "$p")" || die "cannot resolve $1"
        RO_COUNT=$((RO_COUNT + 1))
        MOUNTS+=(--mount "type=bind,source=$dir,target=/mnt/ro$RO_COUNT,readonly")
        MAPPED="/mnt/ro$RO_COUNT"
    else
        MAPPED="$1"   # not a host path: assume it is already a container path (e.g. /tibco/...)
    fi
}

need_value() { [[ $1 -gt 0 ]] || die "option $2 needs a value"; }

while (( $# )); do
    a="$1"; shift
    case "$a" in
        -o|--output)             need_value $# "$a"; map_out "$1"; shift; ARGS+=("$a" "$MAPPED") ;;
        --output=*)              map_out "${a#*=}"; ARGS+=("--output=$MAPPED") ;;
        --classpath|--decompiler) need_value $# "$a"; map_ro "$1"; shift; ARGS+=("$a" "$MAPPED") ;;
        --classpath=*|--decompiler=*) map_ro "${a#*=}"; ARGS+=("${a%%=*}=$MAPPED") ;;
        --java|--javac)          need_value $# "$a"; ARGS+=("$a" "$1"); shift ;;
        -*)                      ARGS+=("$a") ;;
        *)
            if (( EAR_SEEN == 0 )); then
                map_ear "$a"; ARGS+=("$MAPPED"); EAR_SEEN=1
            else
                ARGS+=("$a")
            fi ;;
    esac
done

if [[ -n "${TIBCO_HOME:-}" ]]; then
    tibco="$(abs_dir "$TIBCO_HOME")" || die "TIBCO_HOME folder not found: $TIBCO_HOME"
    MOUNTS+=(--mount "type=bind,source=$tibco,target=/tibco,readonly")
fi

USER_ARGS=()
if (( ! WINDOWS )); then
    USER_ARGS=(--user "$(id -u):$(id -g)")   # write output files as the calling user
fi

# Let ear2bw report host paths instead of /ear and /out (display only).
ENV_ARGS=()
if (( EAR_SEEN )); then
    ENV_ARGS+=(-e "EAR2BW_DISPLAY_EAR=$EAR_HOST_DIR/$EAR_NAME")
    ENV_ARGS+=(-e "EAR2BW_DISPLAY_OUTPUT=${HOST_OUT:-$EAR_HOST_DIR/${EAR_NAME%.*}-src}")
fi

if [[ "${EAR2BW_REBUILD:-0}" == "1" ]] || ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "Building $IMAGE from $REPO_DIR ..." >&2
    docker build -t "$IMAGE" "$REPO_DIR" >&2
fi

# ${a[@]+"${a[@]}"} expands empty arrays safely under `set -u` on bash 3.2 (macOS).
exec docker run --rm ${USER_ARGS[@]+"${USER_ARGS[@]}"} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} \
    ${MOUNTS[@]+"${MOUNTS[@]}"} "$IMAGE" ${ARGS[@]+"${ARGS[@]}"}
