#!/bin/sh
set -eu

: "${MEILI_URL:?MEILI_URL is required}"
: "${MEILI_KEY:?MEILI_KEY is required}"
: "${MEILI_INDEX:?MEILI_INDEX is required}"
: "${EMBED_DIM:?EMBED_DIM is required}"

if ! curl --fail --silent --show-error \
  -H "Authorization: Bearer ${MEILI_KEY}" \
  "${MEILI_URL}/health" >/dev/null; then
  echo "Meilisearch health check failed" >&2
  exit 1
fi

curl --fail --silent --show-error \
  -X POST "${MEILI_URL}/indexes" \
  -H "Authorization: Bearer ${MEILI_KEY}" \
  -H "Content-Type: application/json" \
  --data "{\"uid\":\"${MEILI_INDEX}\",\"primaryKey\":\"id\"}" >/dev/null 2>&1 || true

curl --fail --silent --show-error \
  -X PATCH "${MEILI_URL}/indexes/${MEILI_INDEX}/settings/embedders" \
  -H "Authorization: Bearer ${MEILI_KEY}" \
  -H "Content-Type: application/json" \
  --data "{\"local-embeddings\":{\"source\":\"userProvided\",\"dimensions\":${EMBED_DIM}}}" >/dev/null

# Prometheus reads this key; it can only read metrics, never documents.
if [ -n "${METRICS_KEY_FILE:-}" ]; then
  metrics_key_uid="6f1c2b9e-4d3a-4c8b-9a51-2f7e0d9b8c11"
  # Fails harmlessly when the key already exists.
  curl --fail --silent \
    -X POST "${MEILI_URL}/keys" \
    -H "Authorization: Bearer ${MEILI_KEY}" \
    -H "Content-Type: application/json" \
    --data "{\"uid\":\"${metrics_key_uid}\",\"name\":\"prometheus-metrics\",\"actions\":[\"metrics.get\"],\"indexes\":[\"*\"],\"expiresAt\":null}" >/dev/null || true
  metrics_key=$(curl --fail --silent --show-error \
    -H "Authorization: Bearer ${MEILI_KEY}" \
    "${MEILI_URL}/keys/${metrics_key_uid}" | sed -n 's/.*"key":"\([^"]*\)".*/\1/p')
  [ -n "${metrics_key}" ] || { echo "Could not read the Meilisearch metrics key" >&2; exit 1; }
  printf '%s' "${metrics_key}" >"${METRICS_KEY_FILE}"
  chmod 644 "${METRICS_KEY_FILE}"
fi
