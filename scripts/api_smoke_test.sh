#!/usr/bin/env bash
# Start the real API server and check it end to end (used by CI; also fine to run locally).
#
#   bash scripts/api_smoke_test.sh
#
# Needs the package installed with the API extra: pip install -e ".[api]"
set -euo pipefail

PORT="${PORT:-8765}"
WORK="$(mktemp -d)"
export BASEMAP_ALLOW_MOCK=1 HOST=127.0.0.1 PORT
BODY='{"bbox":{"min_lon":-73.070,"min_lat":40.945,"max_lon":-73.060,"max_lat":40.953},"mock":true}'
URL="http://127.0.0.1:$PORT"

basemap-api >"$WORK/server.log" 2>&1 &
SERVER=$!
trap 'kill $SERVER 2>/dev/null || true; rm -rf "$WORK"' EXIT

for _ in $(seq 1 60); do
  curl --noproxy '*' -sf "$URL/v1/health" >/dev/null 2>&1 && break
  sleep 0.5
done
curl --noproxy '*' -sf "$URL/v1/health" >/dev/null || { echo "server did not start"; cat "$WORK/server.log"; exit 1; }

status() { curl --noproxy '*' -s -o "$WORK/out.json" -w '%{http_code}' -H 'content-type: application/json' -d "$1" "$URL/v1/geometry"; }
expect() { [ "$1" = "$2" ] || { echo "FAIL: $3 returned $1, expected $2"; cat "$WORK/out.json"; exit 1; }; }

code=$(status "$BODY");                                                  expect "$code" 200 "valid request"
cp "$WORK/out.json" "$WORK/geometry.json"
validate-geometry "$WORK/geometry.json"
code=$(status '{"bbox":{"min_lon":1,"min_lat":1,"max_lon":0,"max_lat":2}}'); expect "$code" 422 "inverted bbox"
code=$(status '{"bbox":{"min_lon":-80,"min_lat":30,"max_lon":-70,"max_lat":40},"mock":true}'); expect "$code" 422 "oversized bbox"
code=$(status '{"bbox":{"min_lon":-73.07,"min_lat":40.945,"max_lon":-73.06,"max_lat":40.953}}'); expect "$code" 501 "real pipeline"

echo "PASS: API serves a valid document and rejects bad requests."
