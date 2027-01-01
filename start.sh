#!/bin/bash
set -eu

mkdir -p /app/data/cache

# Configuration: app environment variables (e.g. `cloudron env set`), otherwise /app/data/env.
# The file is read by the app itself (app/config.py); a template is created on first start.
if [[ ! -f /app/data/env ]]; then
    echo "==> First start: creating /app/data/env"
    frame_password=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
    cat > /app/data/env <<TEMPLATE
# immich-openpaper configuration, see the README. One KEY=value per line.
# Restart the app after editing this file.

# Immich server URL, API key (see the README for the permissions) and album name or id
# (or FAVORITES, exact and upper case, for only photos marked as favorite)
IMMICH_URL=https://immich.example.com
IMMICH_API_KEY=
IMMICH_ALBUM=Photo frame

# HTTP Basic Auth to enter in the frame settings (password generated at first start)
FRAME_USER=frame
FRAME_PASSWORD=${frame_password}

# Time zone (e.g. Europe/Paris)
TIMEZONE=UTC

# Optional: daily change (the behaviour up to 0.4.x). Set CHANGE_TIME to HH:MM to get a new
# photo once a day at that time, with X-OpenPaper-Sleep-Seconds; leave it unset (or invalid)
# for a new photo at every pull of the frame.
#CHANGE_TIME=02:00
TEMPLATE
fi

if [[ "$(id -u)" == "0" ]]; then
    # Backups, updates and restores can reset ownership
    chown -R cloudron:cloudron /app/data
    run_as=(/usr/local/bin/gosu cloudron:cloudron)
else
    run_as=()
fi

# Only trust X-Forwarded-* headers from the platform's reverse proxy
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-${CLOUDRON_PROXY_IP:-127.0.0.1}}"

echo "==> Starting immich-openpaper"
# A single worker: the state (buffer, lock) lives in this process
exec "${run_as[@]}" python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --no-access-log
