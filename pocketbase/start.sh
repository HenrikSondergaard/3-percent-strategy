#!/bin/sh
# Create/update the admin account from pocketbase.env, then serve the API and the page.
set -eu
: "${PB_ADMIN_EMAIL:?run pb_admin.py setup first (it creates pocketbase.env)}"
DIRS="--dir /pb/pb_data --migrationsDir /pb/pb_migrations --hooksDir /pb/pb_hooks"
pocketbase migrate up $DIRS
pocketbase superuser upsert "$PB_ADMIN_EMAIL" "$PB_ADMIN_PASSWORD" $DIRS
exec pocketbase serve --http 0.0.0.0:8090 $DIRS \
  --publicDir /site --indexFallback=false --automigrate=false --hooksWatch=false
