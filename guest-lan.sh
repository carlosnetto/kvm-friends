#!/usr/bin/env bash
# guest-lan.sh — set up a LAN card inside a VM that was created without one.
#
# Usage: ./guest-lan.sh <vm-name> <login>
#
# The menu's Edit adds the card to the VM; the guest still has to be told to
# use it, because cloud-init configured only the card it was created with.
# Run once, with the VM on. Needs this host's SSH key in the VM.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
V()    { virsh --connect qemu:///system "$@"; }
err()  { echo "ERROR: $*" >&2; exit 1; }

NAME=${1:-}; LOGIN=${2:-}
[ -n "$NAME" ] && [ -n "$LOGIN" ] || err "usage: ./guest-lan.sh <vm-name> <login>"
[[ $LOGIN =~ ^[a-z][a-z0-9_-]{0,31}$ ]] || err "login: lowercase, must start with a letter"
[ "$(V domstate "$NAME" | head -1)" = running ] || err "'$NAME' is not running — start it first"
# From the RUNNING definition: a card added while the VM was on is not there yet.
MAC=$(V domiflist "$NAME" | awk '$2 == "direct" {print $5; exit}')
[[ $MAC =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]] || err "'$NAME' has no LAN card — add it in vm-tui.py (Edit)"
IP=$(V domifaddr "$NAME" | awk '/ipv4/ {sub("/.*", "", $4); print $4; exit}')
[ -n "$IP" ] || err "'$NAME' has no address yet — try again in a moment"

# Same settings create-vm.sh gives a VM born with a LAN card: internet stays on
# the first card, no resolver and no IPv6 route from the LAN, no wait at boot.
ssh -o ConnectTimeout=10 "$LOGIN@$IP" bash -s -- "$MAC" <<'EOF'
set -euo pipefail
sudo install -m 600 /dev/stdin /etc/netplan/60-lan.yaml <<YAML
network:
  version: 2
  ethernets:
    lan:
      match: {macaddress: "$1"}
      dhcp4: true
      dhcp4-overrides: {route-metric: 1000, use-dns: false}
      accept-ra: false
      optional: true
YAML
sudo netplan generate
sudo netplan apply
for _ in $(seq 1 15); do
  A=$(ip -4 -o addr show | while read -r _ dev _ addr _; do
        [ "$(cat "/sys/class/net/$dev/address")" != "$1" ] || echo "${addr%/*}"; done)
  [ -z "$A" ] || { echo "LAN address: $A"; exit 0; }
  sleep 2
done
echo "The card is set up, but the LAN gave no address yet. Look later with: ip -4 addr"
EOF
