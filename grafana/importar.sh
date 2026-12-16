#!/bin/sh
# Crea o actualiza en Grafana las alertas de correo (alertas.json). Se puede repetir.
#
#   GRAFANA_URL=https://grafana.ejemplo GRAFANA_TOKEN=glsa_xxx ./importar.sh
#
# Opcionales: LOKI_UID (solo si hay más de un Loki) y LOKI_SELECTOR (por defecto service=~".+").
set -eu
: "${GRAFANA_URL:?Falta GRAFANA_URL}" "${GRAFANA_TOKEN:?Falta GRAFANA_TOKEN}"
DIR=$(dirname "$0")

api() {
    method=$1 path=$2
    shift 2
    curl -sS --fail-with-body -X "$method" "${GRAFANA_URL%/}$path" \
        -H "Authorization: Bearer $GRAFANA_TOKEN" -H 'Content-Type: application/json' "$@"
}

if [ -z "${LOKI_UID:-}" ]; then
    LOKI_UID=$(api GET /api/datasources | tr '{' '\n' | grep '"type":"loki"' | sed 's/.*"uid":"\([^"]*\)".*/\1/')
    if [ "$(printf '%s\n' "$LOKI_UID" | grep -c .)" != 1 ]; then
        echo "Hay que indicar LOKI_UID. Encontrados: ${LOKI_UID:-ninguno}" >&2
        exit 1
    fi
fi
# Las comillas del selector van escapadas porque quedan dentro de un JSON.
SELECTOR=$(printf '%s' "${LOKI_SELECTOR:-service=~\".+\"}" | sed 's/"/\\\\"/g; s/[|&]/\\&/g')

api GET /api/folders/correos >/dev/null 2>&1 ||
    api POST /api/folders -d '{"uid": "correos", "title": "Correos"}' >/dev/null
# X-Disable-Provenance: deja las alertas editables desde la web de Grafana.
sed "s|__LOKI_UID__|$LOKI_UID|g; s|__SELECTOR__|$SELECTOR|g" "$DIR/alertas.json" |
    api PUT /api/v1/provisioning/folder/correos/rule-groups/correos -H 'X-Disable-Provenance: true' -d @- >/dev/null
echo "Listo: ${GRAFANA_URL%/}/alerting/list?search=correos"
