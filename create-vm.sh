#!/usr/bin/env bash
# create-vm.sh — create a friend VM exactly as documented in CLAUDE.md.
#
# Usage: ./create-vm.sh [vm-name] [login] ['ssh-ed25519 AAAA... comment'] \
#                        [tskey] [mem-mib] [disk-gib] [vcpus] [disk-folder] \
#                        [--network isolated|host|lan|host+lan]
# Missing name/login/key are prompted for. The 4th (Tailscale pre-auth key)
# is optional: without it, Tailscale is only installed over SSH — bringing
# it up is a manual step for Carlos afterwards (see "Tailscale (manual
# path)" in CLAUDE.md), since `tailscale up` needs an interactive login URL
# that isn't reliable to scrape from a backgrounded, non-pty SSH command.
# Pass '' to skip it explicitly (e.g. when scripting). The 5th (RAM, in
# MiB) defaults to 16384 — fixed for the VM's life: the balloon is never
# inflated, it only reports free pages back to the host (see "Memory
# management" in CLAUDE.md). The 6th (disk, in GiB) defaults to 256. The
# 7th (vCPUs) defaults to 8 — fixed for the VM's life, same as RAM. The 8th
# (an absolute path) is the folder for the qcow2, the one big file; default:
# this folder. The seed image and console password always stay here.
#
# --network (anywhere on the line) — what the VM may talk to besides the
# internet. Default: isolated, i.e. nothing.
#   host      the VM and this host, both ways, over the NAT network.
#   lan       a second card on this host's LAN: the VM is one more machine
#             there, with an address from the LAN's own DHCP. No filter applies
#             to that card, so only for your own VMs, never a friend's.
#   host+lan  both. "lan" alone does not include the host: over a macvtap card
#             a VM and its own host cannot talk.
set -euo pipefail
# readlink -f: resolve symlinks so $PWD below is the real folder. Invoked via a
# symlink, bash keeps the logical path and virt-install would record that path
# in the domain XML — the VM would then depend on the symlink forever.
cd "$(dirname "$(readlink -f "$0")")"

V()    { virsh --connect qemu:///system "$@"; }
err()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo; echo "==> $*"; }
. ./vm-lib.sh

BASE_IMG=noble-server-cloudimg-amd64.img
MY_KEY_FILE=$HOME/.ssh/id_ed25519.pub

# ---- options ---------------------------------------------------------------
NETWORK=isolated; ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --network)   [ $# -ge 2 ] || err "--network needs a value"; NETWORK=$2; shift 2 ;;
    --network=*) NETWORK=${1#*=}; shift ;;
    *)           ARGS+=("$1"); shift ;;
  esac
done
set -- ${ARGS[@]+"${ARGS[@]}"}
FILTER=isolate-guest; HOST_ACCESS=; LAN_ACCESS=
case "$NETWORK" in
  isolated) ;;
  host)     HOST_ACCESS=1 ;;
  lan)      LAN_ACCESS=1 ;;
  host+lan) HOST_ACCESS=1; LAN_ACCESS=1 ;;
  *) err "--network must be isolated, host, lan or host+lan (got: $NETWORK)" ;;
esac
[ -z "$HOST_ACCESS" ] || FILTER=isolate-guest-host

# ---- preconditions --------------------------------------------------------
if [ ! -f "$BASE_IMG" ]; then
  info "Base image missing — running setup-host.sh to fetch it"
  ./setup-host.sh
  [ -f "$BASE_IMG" ] || err "base image still missing after setup-host.sh — check for errors above"
fi
[ -f "$MY_KEY_FILE" ] || err "$MY_KEY_FILE not found"
V nwfilter-dumpxml isolate-guest >/dev/null 2>&1 \
  || err "nwfilter 'isolate-guest' missing — run the one-time setup in CLAUDE.md"
V net-info default >/dev/null 2>&1 || err "libvirt network 'default' missing"
V nwfilter-dumpxml "$FILTER" >/dev/null 2>&1 \
  || err "nwfilter '$FILTER' missing — run ./setup-network.sh once (with VMs running it only updates the filters)"
HOST_GW=$(host_gw); [ -n "$HOST_GW" ] || err "couldn't read the host's address from the 'default' network"
[ -z "$LAN_ACCESS" ] || check_lan_iface

# ---- inputs ----------------------------------------------------------------
NAME=${1:-};       [ -n "$NAME" ]       || read -rp "VM name / hostname (e.g. vm-joao): " NAME
FRIEND=${2:-};     [ -n "$FRIEND" ]     || read -rp "Friend's login (lowercase): " FRIEND
FRIEND_KEY=${3:-}; [ -n "$FRIEND_KEY" ] || read -rp "Friend's SSH PUBLIC key (one line): " FRIEND_KEY
TSKEY=${4:-}
if [ $# -lt 4 ] && [ -t 0 ]; then
  read -rp "Tailscale pre-auth key (optional, Enter to skip): " TSKEY
fi
MEM=${5:-16384}
DISK=${6:-256}
VCPUS=${7:-8}
DISK_DIR=${8:-$PWD}

[[ $NAME   =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || err "VM name: lowercase letters/digits/hyphens only"
[[ $MEM    =~ ^[0-9]+$ ]] && [ "$MEM" -ge 512 ] || err "RAM (MiB): must be a positive integer >= 512"
[[ $DISK   =~ ^[0-9]+$ ]] && [ "$DISK" -ge 8 ]  || err "Disk (GiB): must be a positive integer >= 8"
[[ $VCPUS  =~ ^[0-9]+$ ]] && [ "$VCPUS" -ge 1 ] || err "vCPUs: must be a positive integer >= 1"
[[ $FRIEND =~ ^[a-z][a-z0-9_-]{0,31}$   ]] || err "login: lowercase, must start with a letter"
[[ $FRIEND_KEY == *PRIVATE* ]] && err "that looks like a PRIVATE key — never accept those"
[[ $FRIEND_KEY =~ ^(ssh-ed25519|ssh-rsa|ecdsa-|sk-ssh|sk-ecdsa) ]] \
  || err "that doesn't look like an SSH public key"
V dominfo "$NAME" >/dev/null 2>&1 && err "a VM named '$NAME' already exists"
for f in "$NAME-seed.img" "$NAME-console-password.txt"; do
  [ -e "$f" ] && err "$f already exists — clean up first (see 'Destroying a VM')"
done
check_disk_dir "$DISK_DIR" "$NAME"    # sets DISK_DIR to the real path
QCOW2=$DISK_DIR/$NAME.qcow2

# ---- disk + cloud-init seed ------------------------------------------------
info "Creating disk (${DISK} GB, thin) in $DISK_DIR"
cp "$BASE_IMG" "$QCOW2"
qemu-img resize "$QCOW2" "${DISK}G" >/dev/null

PASS=$(openssl rand -base64 9)
(umask 077; echo "$PASS" > "$NAME-console-password.txt")

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
cat > "$TMP/user-data" <<EOF
#cloud-config
hostname: $NAME
users:
  - name: $FRIEND
    groups: sudo
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: false
    ssh_authorized_keys:
      - $FRIEND_KEY
      - $(cat "$MY_KEY_FILE")
chpasswd:
  expire: false
  users:
    - name: $FRIEND
      password: $PASS
      type: text
ssh_pwauth: false
write_files:
  # Handoff helper: friend runs it to revoke Carlos's temporary key.
  - path: /home/$FRIEND/REMOVE_TK_SSH_PUB_KEY.sh
    permissions: '0755'
    owner: $FRIEND:$FRIEND
    defer: true
    content: |
      #!/bin/bash
      # Removes Carlos's temporary setup key from this machine, making SSH
      # access exclusively yours. Run once, any time after Tailscale works.
      KEY='$(awk '{print $2}' "$MY_KEY_FILE")'
      grep -vF "\$KEY" ~/.ssh/authorized_keys > ~/.ssh/authorized_keys.new || true
      mv ~/.ssh/authorized_keys.new ~/.ssh/authorized_keys
      chmod 600 ~/.ssh/authorized_keys
      echo "Carlos's key removed. Keys still authorized:"
      awk '{print "  " \$1, \$NF}' ~/.ssh/authorized_keys
      echo "Suggestion: also run 'passwd' to set your own console password."
      rm -- "\$0"
EOF
if [ -n "$TSKEY" ]; then
  cat >> "$TMP/user-data" <<EOF
runcmd:
  - ['sh', '-c', 'curl -fsSL https://tailscale.com/install.sh | sh']
  - ['tailscale', 'up', '--auth-key=$TSKEY']
EOF
fi
printf 'instance-id: %s-001\nlocal-hostname: %s\n' "$NAME" "$NAME" > "$TMP/meta-data"

# One card: cloud-init configures it by itself, and virt-install picks the MAC.
# Two cards: say which is which, by MAC. Internet stays on the NAT card (lower
# metric); the LAN card brings no resolver and no IPv6 route — the NAT card is
# IPv4-only, so an IPv6 route from the LAN would carry the VM's internet
# traffic. "optional": a LAN that gives no address must not delay the boot.
SEED_NET=(); NICS=(--network "network=default,model=virtio,filterref=$FILTER")
if [ -n "$LAN_ACCESS" ]; then
  new_mac() { openssl rand -hex 3 | sed -E 's/(..)(..)(..)/52:54:00:\1:\2:\3/'; }
  NAT_MAC=$(new_mac); LAN_MAC=$(new_mac)
  cat > "$TMP/network-config" <<EOF
version: 2
ethernets:
  nat:
    match: {macaddress: "$NAT_MAC"}
    dhcp4: true
    dhcp4-overrides: {route-metric: 100}
  lan:
    match: {macaddress: "$LAN_MAC"}
    dhcp4: true
    dhcp4-overrides: {route-metric: 1000, use-dns: false}
    accept-ra: false
    optional: true
EOF
  SEED_NET=(-N "$TMP/network-config")
  NICS=(--network "network=default,model=virtio,mac=$NAT_MAC,filterref=$FILTER"
        --network "type=direct,source=$LAN_IFACE,source.mode=bridge,model=virtio,mac=$LAN_MAC")
fi
cloud-localds ${SEED_NET[@]+"${SEED_NET[@]}"} "$NAME-seed.img" "$TMP/user-data" "$TMP/meta-data"

# ---- create ----------------------------------------------------------------
info "Creating VM '$NAME' (${VCPUS} vCPU, ${MEM} MiB fixed RAM + free-page reporting, ${DISK} GB disk, network: $NETWORK)"
# --memory alone sets <memory> and <currentMemory> to the same value, so the
# balloon starts EMPTY: the guest boots with all of $MEM and nothing ever
# takes it away. freePageReporting is one-way — the guest hands back pages it
# has on its free list, the host never asks for any. Do not add a setmem call
# or boot with currentMemory < memory: that inflates the balloon and squeezes
# the guest, which is what made the 2026-07-10 policy unstable.
virt-install --connect qemu:///system \
  --name "$NAME" \
  --memory "$MEM" \
  --memballoon model=virtio,freePageReporting=on,stats.period=10 \
  --vcpus "$VCPUS" \
  --disk "path=$QCOW2,format=qcow2,bus=virtio" \
  --disk "path=$PWD/$NAME-seed.img,format=raw,bus=virtio" \
  --import \
  --os-variant ubuntu24.04 \
  "${NICS[@]}" \
  --graphics none \
  --console pty,target_type=serial \
  --noautoconsole >/dev/null

# ---- wait for IP + SSH -----------------------------------------------------
info "Waiting for IP"
IP=
for _ in $(seq 1 60); do
  IP=$(V domifaddr "$NAME" | awk '/ipv4/ {sub(/\/.*/,"",$4); print $4; exit}')
  [ -n "$IP" ] && break
  sleep 5
done
[ -n "$IP" ] || err "no IP after 5 min — check: virsh console $NAME"
echo "    IP: $IP"

ssh-keygen -R "$IP" >/dev/null 2>&1 || true
SSH=(ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=5 "$FRIEND@$IP")
info "Waiting for SSH"
ok=
for _ in $(seq 1 36); do
  if "${SSH[@]}" true 2>/dev/null; then ok=1; break; fi
  sleep 5
done
[ -n "$ok" ] || err "SSH not answering after 3 min — check: virsh console $NAME"

# ---- isolation smoke test ---------------------------------------------------
info "Network check (asked for: $NETWORK)"
GW=$(ip route show default | awk '{print $3; exit}')
LAN_IP=
if [ -n "$LAN_ACCESS" ]; then
  # Only the guest knows this address: it came from the LAN's DHCP server.
  for _ in $(seq 1 6); do
    LAN_IP=$("${SSH[@]}" "for i in /sys/class/net/*; do [ \"\$(cat \$i/address)\" != $LAN_MAC ] || ip -4 -o addr show dev \${i##*/}; done" \
      | awk '/inet / {sub(/\/.*/,"",$4); print $4; exit}') || LAN_IP=
    [ -n "$LAN_IP" ] && break
    sleep 5
  done
  if [ -z "$LAN_IP" ]; then
    LAN_NOTE="NO LAN ADDRESS — nothing answered DHCP. Some networks accept only the host's own MAC"
  elif "${SSH[@]}" "ping -c1 -W2 $GW >/dev/null 2>&1"; then
    LAN_NOTE="LAN OK ($LAN_IP)"
  else
    LAN_NOTE="LAN address $LAN_IP, but its gateway $GW does not answer ping"
  fi
else
  "${SSH[@]}" "ping -c1 -W2 $GW >/dev/null 2>&1" \
    && err "VM can reach the LAN gateway ($GW) — filter NOT working, stop here"
  LAN_NOTE="LAN blocked"
fi
if [ -n "$HOST_ACCESS" ]; then
  if "${SSH[@]}" "ping -c1 -W2 $HOST_GW >/dev/null 2>&1"; then
    HOST_NOTE="host OK ($HOST_GW)"
  else
    HOST_NOTE="HOST NOT ANSWERING at $HOST_GW"
  fi
else
  "${SSH[@]}" "ping -c1 -W2 $HOST_GW >/dev/null 2>&1" \
    && err "VM can reach the host — filter NOT working, stop here"
  HOST_NOTE="host blocked"
fi
# Retried: SSH answers before the guest's network/DNS is fully up, so a
# single early attempt can fail on a VM that is actually fine.
ok=
for _ in $(seq 1 12); do
  if "${SSH[@]}" "curl -sI --max-time 10 https://ubuntu.com >/dev/null"; then ok=1; break; fi
  sleep 5
done
[ -n "$ok" ] || err "VM has no internet access (tried for ~2 min)"
echo "    $LAN_NOTE, $HOST_NOTE, internet OK"
# ping passes ufw even where connections do not, so say this whatever it found.
if [ -n "$HOST_ACCESS" ] && grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf; then
  BRIDGE=$(V net-dumpxml default | sed -nE "s/.*<bridge name='([^']+)'.*/\1/p")
  echo "    This host runs ufw, which still refuses connections the VM opens to it."
  echo "    To allow them (isolated VMs stay blocked, by their own filter):"
  echo "      sudo ufw allow in on $BRIDGE to $HOST_GW"
fi

# ---- tailscale ---------------------------------------------------------------
if [ -n "$TSKEY" ]; then
  info "Tailscale (pre-auth key): waiting for join"
  TSIP=
  for _ in $(seq 1 36); do
    TSIP=$("${SSH[@]}" "tailscale ip -4 2>/dev/null" || true)
    [ -n "$TSIP" ] && break
    sleep 5
  done
  echo "    Tailscale IP: ${TSIP:-not joined yet — check 'sudo tailscale status' in the VM}"
else
  info "Installing Tailscale (not bringing it up — that's a manual step)"
  "${SSH[@]}" "curl -fsSL https://tailscale.com/install.sh | sh" >/dev/null 2>&1
  "${SSH[@]}" "sudo systemctl enable --now tailscaled" >/dev/null 2>&1
  echo "    Installed. Bring it up when ready:"
  echo "      ssh $FRIEND@$IP 'sudo tailscale up'"
  echo "    then send the friend the printed login URL to approve on THEIR account."
fi

# ---- summary -----------------------------------------------------------------
info "Done: $NAME"
cat <<EOF
    login:            ssh $FRIEND@$IP   (your key works until handoff)
    network:          $NETWORK${LAN_IP:+ — on the LAN as $LAN_IP}${HOST_ACCESS:+ — reaches this host as $HOST_GW}
    disk:             $QCOW2
    console password: $NAME-console-password.txt
    console:          virsh --connect qemu:///system console $NAME
    autostart:        virsh --connect qemu:///system autostart $NAME   # if wanted

  Handoff checklist (after the friend confirms SSH over Tailscale works):
    1. friend runs: ~/REMOVE_TK_SSH_PUB_KEY.sh   (revokes your key, self-deletes)
    2. friend runs: passwd
    3. optional: sudo rm /etc/sudoers.d/90-cloud-init-users
EOF
