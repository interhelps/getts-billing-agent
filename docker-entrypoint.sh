#!/bin/sh
# A mounted disk (Render, Docker volume) may belong to root: give it to the app user, then
# run the app without root.
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p /app/data
  chown -R app:app /app/data
  exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
