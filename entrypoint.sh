#!/bin/sh
# Own the data folder, then drop root. PUID/PGID are optional: by default, whoever owns the folder.
set -e
RUN="uvicorn app.main:app --host 0.0.0.0 --port 7979"
[ "$(id -u)" = 0 ] || exec $RUN
mkdir -p "$DATA_DIR"
[ -n "$PUID" ] || PUID="$(stat -c %u "$DATA_DIR")"
[ -n "$PGID" ] || PGID="$(stat -c %g "$DATA_DIR")"
[ "$PUID" != 0 ] || { PUID=1000; PGID=1000; }
chown -R "$PUID:$PGID" "$DATA_DIR"
exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups $RUN
