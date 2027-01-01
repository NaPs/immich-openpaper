#!/bin/bash
# Smoke test of the Docker image as the platform runs it: real start.sh, gosu, read-only root
# filesystem, 512 MB memory limit, against the fake Immich. Usage: tests/smoke.sh <image>
set -euo pipefail

IMAGE=${1:?usage: tests/smoke.sh <image>}
NAME=iop-smoke-$$
TESTS_DIR=$(cd "$(dirname "$0")" && pwd)

cleanup() {
    if [[ -n "${FAILED:-}" ]]; then
        echo "--- app logs"; docker logs "$NAME-app" 2>&1 | tail -40 || true
    fi
    docker rm -f "$NAME-immich" "$NAME-app" >/dev/null 2>&1 || true
    docker network rm "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT
fail() { FAILED=1; echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok - $*"; }

docker network create "$NAME" >/dev/null
docker run -d --name "$NAME-immich" --network "$NAME" -v "$TESTS_DIR:/app/code/tests:ro" \
    "$IMAGE" python -m tests.serve_fake_immich >/dev/null
docker run -d --name "$NAME-app" --network "$NAME" --read-only --tmpfs /tmp --tmpfs /run --tmpfs /app/data \
    --memory 512m -p 127.0.0.1::8000 \
    -e IMMICH_URL="http://$NAME-immich:2283" -e IMMICH_API_KEY=secret -e IMMICH_ALBUM=Frame \
    -e FRAME_USER=frame -e FRAME_PASSWORD=pw -e TIMEZONE=Europe/Paris \
    -e CLOUDRON_APP_ORIGIN=https://frame.example.com "$IMAGE" >/dev/null

URL="http://$(docker port "$NAME-app" 8000/tcp | head -1)"
for _ in $(seq 60); do
    if curl -fsS "$URL/healthz" >/dev/null 2>&1 && docker exec "$NAME-immich" python -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:2283/api/albums')" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done
curl -fsS "$URL/healthz" >/dev/null || fail "health check"
ok "health check"

[[ "$(docker exec "$NAME-app" awk '/^Uid:/ {print $2}' /proc/1/status)" == "1000" ]] || fail "process not run as cloudron"
ok "app runs as the cloudron user"
docker exec "$NAME-app" grep -q '^FRAME_PASSWORD=.\{20,\}' /app/data/env || fail "no generated password in /app/data/env"
ok "env template created, with a generated frame password"

code=$(curl -s -o /dev/null -w '%{http_code}' "$URL/frame.bmp")
[[ "$code" == "401" ]] || fail "no auth: expected 401, got $code"
ok "401 without credentials"

H=(-u frame:pw -H "X-OpenPaper-Display: epd13" -H "X-OpenPaper-Battery-Millivolts: 5100")
code=""
for _ in $(seq 10); do  # the fake Immich may still be starting
    code=$(curl -s "${H[@]}" -H "X-OpenPaper-Wakeup: reset" -D /tmp/$NAME.h -o /tmp/$NAME.bmp -w '%{http_code}' "$URL/frame.bmp")
    [[ "$code" == "200" ]] && break
    sleep 1
done
[[ "$code" == "200" ]] || fail "first contact: expected 200, got $code"
[[ "$(stat -c %s /tmp/$NAME.bmp)" == "960118" ]] || fail "BMP size"
[[ "$(head -c 2 /tmp/$NAME.bmp)" == "BM" ]] || fail "BMP signature"
if grep -qi '^x-openpaper-sleep-seconds:' /tmp/$NAME.h; then fail "the server must not send X-OpenPaper-Sleep-Seconds"; fi
ETAG=$(grep -i '^etag:' /tmp/$NAME.h | cut -d' ' -f2- | tr -d '\r')
ok "first contact: 200, 1200x1600 BMP, ETag $ETAG, no sleep header"

code=""
NEWTAG=""
for _ in $(seq 10); do  # the next photo may still be rendering
    code=$(curl -s "${H[@]}" -H "X-OpenPaper-Wakeup: timer" -H "If-None-Match: $ETAG" -D /tmp/$NAME.h2 -o /dev/null -w '%{http_code}' "$URL/frame.bmp")
    NEWTAG=$(grep -i '^etag:' /tmp/$NAME.h2 | cut -d' ' -f2- | tr -d '\r' || true)
    [[ "$code" == "200" && -n "$NEWTAG" && "$NEWTAG" != "$ETAG" ]] && break
    sleep 1
done
[[ "$code" == "200" && -n "$NEWTAG" && "$NEWTAG" != "$ETAG" ]] || fail "pull with ETag: expected a new photo, got $code ($NEWTAG)"
ok "pull with ETag: a new photo (every pull gets one)"

code=$(curl -s "${H[@]}" -H "X-OpenPaper-Wakeup: button" -H "If-None-Match: $NEWTAG" -D /tmp/$NAME.h3 -o /dev/null -w '%{http_code}' "$URL/frame.bmp")
[[ "$code" == "200" ]] || fail "button: expected 200, got $code"
grep -qi "^etag: $NEWTAG" /tmp/$NAME.h3 && fail "button: same photo"
ok "button: next photo"

sleep 2
STATUS=$(curl -fsS -u frame:pw "$URL/status")
python3 -c 'import json,sys; s=json.loads(sys.argv[1]); assert s["lastError"] is None, s; assert s["next"], s; assert s["frameUrl"] == "https://frame.example.com/frame.bmp", s' "$STATUS" \
    || fail "status: $STATUS"
ok "status: buffer ready, no error, frame URL from CLOUDRON_APP_ORIGIN"
[[ "$(curl -s -u frame:pw -o /dev/null -w '%{http_code}' "$URL/preview/next.png")" == "200" ]] || fail "preview"
ok "preview"

if [[ -n "${SMOKE_SKIP_STOP:-}" ]]; then  # some local Docker setups cannot deliver signals (AppArmor)
    echo "smoke test passed (shutdown not checked)"; exit 0
fi
start=$(date +%s)
docker stop -t 10 "$NAME-app" >/dev/null
elapsed=$(( $(date +%s) - start ))
exit_code=$(docker inspect "$NAME-app" --format '{{.State.ExitCode}}')
[[ "$exit_code" == "0" && "$elapsed" -lt 8 ]] || fail "shutdown: exit code $exit_code after ${elapsed}s"
ok "graceful shutdown on SIGTERM (${elapsed}s)"
echo "smoke test passed"
