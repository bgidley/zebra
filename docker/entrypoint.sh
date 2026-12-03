#!/bin/bash
set -e

# Load .env file if mounted (handles quoted values correctly via shell)
if [ -f /app/.env ]; then
    set -a
    . /app/.env
    set +a
fi

# Optional corporate CA (ZEBRA_EXTRA_CA_FILE, #337); a no-op when unset
. /app/docker/extra-ca.sh || exit 1

cd /app/zebra-agent-web

# ZEBRA_SKIP_SETUP=1: a separate one-shot container has already migrated (as the schema
# owner) and the image's static files are used as built. The work sandbox (#336) runs web as a
# DML-only role on a read-only root filesystem, so it can do neither.
if [ "${ZEBRA_SKIP_SETUP:-0}" != "1" ]; then
    echo "Running migrations..."
    python manage.py migrate --noinput

    # In-database embedding model + triggers for vector memory search (#169).
    # Idempotent; never blocks startup (falls back to keyword ranking on failure).
    echo "Setting up memory embeddings..."
    python manage.py load_embedding_model || echo "Embedding setup skipped"

    echo "Collecting static files..."
    python manage.py collectstatic --noinput
fi

echo "Starting Daphne on 0.0.0.0:${APP_PORT:-8000}..."
exec daphne -b 0.0.0.0 -p "${APP_PORT:-8000}" zebra_agent_web.asgi:application
