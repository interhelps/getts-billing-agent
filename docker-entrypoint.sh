#!/bin/sh
# A mounted disk (Render, Docker volume) may belong to root: give it to the app user, then
# run the app without root.
set -e
if [ "$(id -u)" = "0" ]; then
  data_dir="$(dirname "${DATABASE_PATH:-/var/data/billing.sqlite3}")"
  mkdir -p "$data_dir"
  chown -R app:app "$data_dir"
  exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
