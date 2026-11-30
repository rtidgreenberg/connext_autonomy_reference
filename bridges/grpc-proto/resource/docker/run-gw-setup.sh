#!/usr/bin/env bash
set -euo pipefail

rebuild=false
shell=false
run_output=
port=50051
port_set=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --rebuild) rebuild=true; shift ;;
        --shell) shell=true; shift ;;
        --run)
            [[ $# -ge 2 && -n "$2" ]] || { echo '--run requires an output directory.' >&2; exit 1; }
            run_output="$2"; shift 2 ;;
        --port)
            [[ $# -ge 2 ]] || { echo '--port requires a port number.' >&2; exit 1; }
            port="$2"; port_set=true; shift 2 ;;
        --help|-h)
            echo 'Usage: run-gw-setup.sh [--rebuild] [--shell | --run OUTPUT [--port PORT] | -- COMMAND [ARG...]]'
            echo 'Builds the environment if needed and starts guided standalone gRPC/DDS bridge setup.'
            echo 'Set RTI_LICENSE_HOST_PATH to your license file.'
            echo 'First builds require explicit RTI license-agreement acceptance.'
            echo 'Setup and forwarded commands use host networking for DDS discovery.'
            echo 'gRPC uses the saved listener; a wildcard listener can expose it beyond loopback.'
            echo '--run publishes gRPC on host 127.0.0.1 only (default port 50051).'
            exit 0
            ;;
        --) shift; break ;;
        -*) printf 'Unknown launcher option: %s\n' "$1" >&2; exit 1 ;;
        *) break ;;
    esac
done
if $shell && { [[ $# -gt 0 ]] || [[ -n "$run_output" ]]; }; then
    echo 'Use --shell alone, or pass a container command without --shell.' >&2
    exit 1
fi
if [[ -n "$run_output" && $# -gt 0 ]] || { $port_set && [[ -z "$run_output" ]]; }; then
    echo 'Use --run OUTPUT [--port PORT] without a separate container command.' >&2
    exit 1
fi
if [[ ! "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
    echo '--port must be an integer from 1 through 65535.' >&2
    exit 1
fi

if [[ -z "${RTI_LICENSE_HOST_PATH:-}" ]]; then
    echo 'Set RTI_LICENSE_HOST_PATH to your RTI license file, for example: export RTI_LICENSE_HOST_PATH="$HOME/rti_license.dat"' >&2
    exit 1
fi

if [[ ! -f "$RTI_LICENSE_HOST_PATH" || ! -r "$RTI_LICENSE_HOST_PATH" ]]; then
    printf 'RTI_LICENSE_HOST_PATH must point to a readable license file: %s\n' "$RTI_LICENSE_HOST_PATH" >&2
    exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
    echo 'Docker is required to run the gateway image.' >&2
    exit 1
fi

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ -n "$run_output" ]]; then
    if [[ "$run_output" != /* ]]; then
        run_output="$repo_root/$run_output"
    fi
    run_output="$(realpath -m -- "$run_output")"
    case "$run_output" in
        "$repo_root"/*) run_output="/gateway/${run_output#"$repo_root"/}" ;;
        *) echo '--run output must be inside the repository workspace.' >&2; exit 1 ;;
    esac
fi
license_path="$(realpath -- "$RTI_LICENSE_HOST_PATH")"
image=connext-grpc-bridge:7.7.0
fingerprint="$(
    cd "$repo_root"
    {
        sha256sum resource/docker/Dockerfile.grpc pyproject.toml
        find grpc_gateway -type f \
            \( -name '*.py' -o -name '*.j2' \) \
            -print0 | LC_ALL=C sort -z | xargs -0 sha256sum
    } | sha256sum | cut -d ' ' -f 1
)"
image_id="$(docker image ls --quiet "$image")"

if [[ -n "$image_id" ]] && ! $rebuild; then
    installed_fingerprint="$(docker image inspect --format \
        '{{with index .Config "Labels"}}{{index . "org.rti.gateway.setup-source"}}{{end}}' "$image")"
    if [[ "$installed_fingerprint" != "$fingerprint" ]]; then
        echo 'The gateway setup image is outdated or its source version is unknown.' >&2
        echo 'Run this launcher again with --rebuild to update it.' >&2
        exit 1
    fi
fi

if [[ -z "$image_id" ]] || $rebuild; then
    if [[ "${RTI_LICENSE_AGREEMENT_ACCEPTED:-}" != accepted ]]; then
        echo 'Building requires acceptance of the RTI license agreement: https://www.rti.com/terms' >&2
        if [[ -t 0 && -t 1 ]]; then
            if ! read -r -p "Type 'accepted' to accept, or press Enter to cancel: " acceptance; then
                echo 'Build cancelled before license-agreement acceptance.' >&2
                exit 1
            fi
            if [[ "$acceptance" != accepted ]]; then
                echo 'Build cancelled; license agreement was not accepted.' >&2
                exit 1
            fi
        else
            echo 'After reviewing the terms, export RTI_LICENSE_AGREEMENT_ACCEPTED=accepted and rerun.' >&2
            exit 1
        fi
    fi
    printf 'Building gateway setup environment: %s\n' "$image"
    docker build --network host \
        --build-arg RTI_LICENSE_AGREEMENT_ACCEPTED=accepted \
        --label "org.rti.gateway.setup-source=$fingerprint" \
        --file "$repo_root/resource/docker/Dockerfile.grpc" \
        --tag "$image" "$repo_root"
fi

docker_args=(
    --rm
    --user "$(id -u):$(id -g)"
    --mount "type=bind,source=${repo_root},target=/gateway"
    --mount "type=bind,source=${license_path},target=/shared/rti_license.dat,readonly"
    --workdir /gateway
    --env GATEWAY_WORKSPACE=/gateway
    --env "GATEWAY_HOST_ROOT=$repo_root"
)

if [[ -n "$run_output" ]]; then
    docker_args+=(--publish "127.0.0.1:$((10#$port)):50051")
    printf 'Local gRPC endpoint: 127.0.0.1:%s (external DDS networking is unchanged)\n' "$((10#$port))"
    set -- grpc-dds-gateway run --output "$run_output" --listen-address 0.0.0.0:50051
else
    docker_args+=(--network host)
    printf 'Host networking: DDS discovery shares the host network; gRPC uses the saved listener.\n'
    printf 'Use a loopback gRPC listener for local-only access; wildcard listeners may be externally reachable.\n'
fi

if [[ -t 0 && -t 1 ]]; then
    docker_args+=(-it)
fi

if [[ $# -eq 0 ]]; then
    if $shell; then
        set -- bash
    else
        set -- grpc-dds-gateway setup
    fi
fi

exec docker run "${docker_args[@]}" "$image" "$@"
