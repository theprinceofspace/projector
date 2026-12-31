#!/bin/bash
# Runs inside the browser container each time it starts. The image has already read the password
# from /projector/password by now. Restart if that changes, or if there was none to read, because
# without one the browser would open to anyone.
FILE="${PASSWORD_FILE:-/projector/password}"
HALT="${HALT:-/run/s6/basedir/bin/halt}"

if [ -z "$PASSWORD" ]; then
  echo "[projector] Waiting for a password from Projector"
  until [ -s "$FILE" ]; do sleep 2; done
  "$HALT"
  sleep infinity
fi

export FILE HALT
setsid nohup bash -c '
  while [ ! -s "$FILE" ] || [ "$(cat "$FILE")" = "$PASSWORD" ]; do sleep 5; done
  "$HALT"
' > /dev/null 2>&1 < /dev/null &
