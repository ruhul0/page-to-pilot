#!/bin/sh
set -eu
[ "${RENEWED_LINEAGE:-}" = /etc/letsencrypt/live/studio.example.com ] || exit 0
DEST=/etc/dokploy/traefik/dynamic/certificates/studio.example.com
mkdir -p "$DEST"
install -m 644 "$RENEWED_LINEAGE/fullchain.pem" "$DEST/fullchain.pem"
install -m 600 "$RENEWED_LINEAGE/privkey.pem" "$DEST/privkey.pem"
# File-provider event makes Traefik reload the renewed certificate.
touch /etc/dokploy/traefik/dynamic/btp-studio-cert.yml
