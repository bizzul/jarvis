#!/usr/bin/env bash
# Crea un container LXC Debian 12 con Docker per Jarvis. Da eseguire sull'host Proxmox come root.
# Uso: CTID=210 STORAGE=local-lvm BRIDGE=vmbr0 ./proxmox-lxc.sh
set -euo pipefail

CTID="${CTID:-210}"
STORAGE="${STORAGE:-local-lvm}"
BRIDGE="${BRIDGE:-vmbr0}"
HOSTNAME_CT="${HOSTNAME_CT:-jarvis}"

pveam update
TEMPLATE="$(pveam available --section system | awk '/debian-12-standard/ {print $2}' | sort -V | tail -1)"
[ -n "$TEMPLATE" ] || { echo "template debian-12 non trovato"; exit 1; }
pveam list local | grep -q "$TEMPLATE" || pveam download local "$TEMPLATE"

pct create "$CTID" "local:vztmpl/$TEMPLATE" \
  --hostname "$HOSTNAME_CT" --cores 2 --memory 2048 --swap 512 \
  --rootfs "$STORAGE:12" --net0 "name=eth0,bridge=$BRIDGE,ip=dhcp" \
  --features nesting=1,keyctl=1 --unprivileged 1 --onboot 1
pct start "$CTID"
sleep 8

pct exec "$CTID" -- bash -c '
  set -e
  apt-get update && apt-get install -y curl ca-certificates avahi-daemon
  curl -fsSL https://get.docker.com | sh
  mkdir -p /opt/jarvis
'
echo "Container $CTID pronto. IP: $(pct exec "$CTID" -- hostname -I)"
echo "Ora copia il progetto in /opt/jarvis (es. scp -r o pct push), crea .env e lancia: docker compose up -d --build"
