#!/usr/bin/env bash
# destroy-vm.sh — irreversibly destroy a VM: domain, disk, seed, password.
#
# Usage: ./destroy-vm.sh <vm-name> [--yes]
# Interactive: asks you to retype the VM name. --yes skips the prompt
# (required when running non-interactively).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
V() { virsh --connect qemu:///system "$@"; }
err() { echo "ERROR: $*" >&2; exit 1; }
. ./vm-lib.sh

NAME=${1:-}; [ -n "$NAME" ] || err "usage: ./destroy-vm.sh <vm-name> [--yes]"
YES=${2:-}

V dominfo "$NAME" >/dev/null 2>&1 || err "no VM named '$NAME'"
STATE=$(V domstate "$NAME" | head -1)

# capture the IP before killing it, to clean known_hosts afterwards
IP=
[ "$STATE" = running ] && \
  IP=$(V domifaddr "$NAME" | awk '/ipv4/ {sub(/\/.*/,"",$4); print $4; exit}')

# The disk may live in another folder. Delete only a file this domain itself
# lists AND that is called <name>.qcow2 — never one guessed from the name.
QCOW2=$(vm_qcow2 "$NAME")
if [ -n "$QCOW2" ]; then
  QCOW2=$(readlink -f "$QCOW2") || err "cannot resolve the disk path of '$NAME'"
  [ "$(basename "$QCOW2")" = "$NAME.qcow2" ] \
    || err "the disk of '$NAME' is a link to $QCOW2 — not deleting a file of another name"
  [ ! -e "$QCOW2" ] || [ -w "$(dirname "$QCOW2")" ] \
    || err "cannot delete $QCOW2: its folder is not writable by you — nothing destroyed"
fi

echo "About to DESTROY '$NAME' (state: $STATE${IP:+, ip: $IP}) — disk, seed"
echo "and console password included. This cannot be undone."
echo "  disk: ${QCOW2:-none named $NAME.qcow2 — no disk file will be deleted}"
[ -z "$QCOW2" ] || [ -e "$QCOW2" ] || echo "  (that file is not there now — is its disk mounted?)"
if [ "$YES" != "--yes" ]; then
  [ -t 0 ] || err "non-interactive run: pass --yes to confirm"
  read -rp "Type the VM name to confirm: " CONFIRM
  [ "$CONFIRM" = "$NAME" ] || err "name mismatch — nothing destroyed"
fi

[ "$STATE" = running ] && V destroy "$NAME"
V undefine "$NAME"
[ -z "$QCOW2" ] || rm -f "$QCOW2"
rm -f "$NAME-seed.img" "$NAME-console-password.txt"
[ ! -e "$NAME.qcow2" ] \
  || echo "note: $PWD/$NAME.qcow2 was not this VM's disk (an old copy?) — left in place"
[ -n "$IP" ] && ssh-keygen -R "$IP" >/dev/null 2>&1 || true

echo "Destroyed '$NAME'. If it was on a tailnet, remove it from the"
echo "Tailscale admin console too (it will show as offline)."
