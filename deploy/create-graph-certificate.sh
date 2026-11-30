#!/usr/bin/env bash
# Generate credentials on the VM. Register only graph-public.pem with Entra.
set -euo pipefail
umask 077
if (( $# != 3 )); then
  echo "Uso: bash create-graph-certificate.sh NOVO_DIRETORIO TENANT_ID GRAPH_CLIENT_ID" >&2
  exit 2
fi
output=$1
tenant=$2
client=$3
uuid='^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$'
if ! [[ $tenant =~ $uuid && $client =~ $uuid ]]; then
  echo "O tenant ID e o client ID do Graph têm de ser GUIDs." >&2
  exit 2
fi

# A new directory keeps the active credential usable until the new certificate is registered.
mkdir -m 0700 -- "$output"
cd -- "$output"
key=$(mktemp .graph-key.XXXXXXXX)
trap 'rm -f -- "$key" .graph.toml.tmp' EXIT
openssl req -x509 -newkey rsa:3072 -noenc -sha256 -days 365 \
  -subj '/CN=LEM Microsoft Graph' -addext 'basicConstraints=critical,CA:FALSE' \
  -addext 'keyUsage=critical,digitalSignature' -keyout "$key" -out graph-public.pem
{
  printf 'tenant_id = "%s"\nclient_id = "%s"\n' "$tenant" "$client"
  printf 'certificate_pem = """\n'
  cat graph-public.pem
  printf '"""\nprivate_key_pem = """\n'
  cat "$key"
  printf '"""\n'
} > .graph.toml.tmp
mv -- .graph.toml.tmp graph.toml
printf 'Certificado público para registar: %s/graph-public.pem\n' "$output"
openssl x509 -in graph-public.pem -noout -fingerprint -sha256 -dates
