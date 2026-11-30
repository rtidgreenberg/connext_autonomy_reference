#!/usr/bin/env bash
set -euo pipefail

bridge=$(cd -- "$(dirname -- "$0")/../.." && pwd)
root=$(cd -- "$bridge/../.." && pwd)
compose=(docker compose -f "$root/docker-compose.connext-7.7.yml")
service=connext
options=(--rm --build --user "$(id -u):$(id -g)" -w /gateway -v "$bridge:/gateway"
         -e HOME=/tmp -e GATEWAY_WORKSPACE=/gateway -e "GATEWAY_HOST_ROOT=$bridge")
case "${1:-}" in
    -h|--help)
        echo 'Usage: run-gw-setup.sh [--rebuild] [--demo | --shell | --run OUTPUT [--port PORT] | COMMAND [ARG...]]'
        echo 'Use --demo for the self-contained maritime example; omit arguments for the setup wizard.'
        exit 0 ;;
    --rebuild) shift ;; # Compose checks build inputs on every launch.
esac
case "${1:-}" in
    '') set -- grpc-dds-gateway setup ;;
    --demo)
        [[ $# == 1 ]] || { echo 'Use --demo alone.' >&2; exit 1; }
        license=${RTI_LICENSE_HOST_PATH:-${CONNEXT_SHARED_DIR:-$root/shared}/rti_license.dat}
        [[ -f $license && -r $license ]] ||
            { echo 'Set RTI_LICENSE_HOST_PATH to your readable Connext license file.' >&2; exit 1; }
        set -- bash -ec '
            out=/tmp/maritime-demo
            grpc-dds-gateway generate --config examples/grpc/maritime-demo/gateway.xml --output "$out"
            grpc-dds-gateway build --output "$out" --jobs 3
            grpc-dds-gateway test --output "$out"
            grpc-dds-gateway demo --output "$out"
        ' ;;
    --shell) [[ $# == 1 ]] || { echo 'Use --shell alone.' >&2; exit 1; }; set -- bash ;;
    --run)
        [[ $# == 2 || ( $# == 4 && $3 == --port ) ]] || { echo 'Expected --run OUTPUT [--port PORT]' >&2; exit 1; }
        port=${4:-50051}
        [[ $port =~ ^[0-9]{1,5}$ ]] && (( 10#$port >= 1 && 10#$port <= 65535 )) ||
            { echo 'Invalid port (expected 1-65535).' >&2; exit 1; }
        output=$(cd -- "$bridge" && realpath -e -- "$2")
        [[ $output == "$bridge/"* ]] || { echo 'Output must be inside the bridge directory.' >&2; exit 1; }
        service=grpc-published
        options+=(-p "127.0.0.1:$((10#$port)):50051")
        set -- grpc-dds-gateway run --output "/gateway/${output#"$bridge"/}" --listen-address 0.0.0.0:50051 ;;
    --) shift ;;
    -*) echo "Unknown launcher option: $1" >&2; exit 1 ;;
esac
if [[ -n ${RTI_LICENSE_HOST_PATH:-} ]]; then
    [[ -f $RTI_LICENSE_HOST_PATH && -r $RTI_LICENSE_HOST_PATH ]] || { echo 'Unreadable RTI_LICENSE_HOST_PATH.' >&2; exit 1; }
    options+=(-v "$(realpath -- "$RTI_LICENSE_HOST_PATH"):/shared/rti_license.dat:ro")
fi
exec "${compose[@]}" run "${options[@]}" "$service" "$@"
