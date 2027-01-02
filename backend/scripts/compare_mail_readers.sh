#!/usr/bin/env bash
# Run compare_mail_readers.py from this checkout against the running Docker
# install, before upgrading it: the running image supplies the dependencies, this
# checkout the code. The key and credentials are mounted read-only.
#
#   bash backend/scripts/compare_mail_readers.sh --slot primary
set -euo pipefail
backend=$(cd "$(dirname "$0")/.." && pwd)
running=marty-backend
of() { docker inspect "$running" --format "$1"; }
image=$(of '{{.Config.Image}}')
network=$(of '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}' | head -1)
data=$(of '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Name}}{{end}}{{end}}')
secrets=$(of '{{range .Mounts}}{{if eq .Destination "/run/marty-secrets"}}{{.Source}}{{end}}{{end}}')

exec docker run --rm -it --network "$network" \
  --env-file <(docker exec "$running" env | grep -E '^(DB_|GOOGLE_|MARTY_SECRET_KEY=|DATA_DIR=)') \
  -v "$data:/app/data:ro" ${secrets:+-v "$secrets:/run/marty-secrets:ro"} \
  -v "$backend/src:/app/src:ro" -v "$backend/scripts:/app/scripts:ro" \
  --entrypoint python "$image" scripts/compare_mail_readers.py "$@"
