#!/usr/bin/env bash
# Convenience deploy script for a host with terminal access.
# (If you deploy via Portainer, you don't need this — use "Pull and redeploy".)
set -e
cd "$(dirname "$0")"
git pull
docker compose build
docker compose up -d
echo "✅ Deployed"
