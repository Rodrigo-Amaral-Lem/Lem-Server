#!/usr/bin/env bash
# Use the same Compose project/environment as the running isolated VM.
set -euo pipefail
if (( $# < 2 )); then
    echo "Uso: bash manage-entra.sh /caminho/instalacao.env entra plan" >&2
    exit 2
fi
env_file=$1
shift
deploy_dir=$(cd -- "$(dirname -- "$0")" && pwd)
exec docker compose --env-file "$env_file" -f "$deploy_dir/compose.entra.yml" exec -T api python -m app.admin_cli "$@"
