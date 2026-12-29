# shellcheck shell=bash
# vm-lib.sh — helpers shared by the VM scripts. Sourced, never run.
#
# A VM's qcow2 may live in any folder of this host (create-vm.sh's last
# argument, move-disk.sh). Its real path is recorded in ONE place, the domain
# XML — so every script asks libvirt through these functions instead of
# assuming "$PWD/<name>.qcow2". Callers define V() and err() first.

# Every disk path the domain lists, one per line, empty cdrom slots skipped.
# Extra arguments go to domblklist (--inactive: what the next boot will use).
vm_disks() {
  V domblklist "$@" | tail -n +3 \
    | sed -E 's/^ *[^ ]+ +//; s/ +$//' | awk '$0 != "" && $0 != "-"'
}

# The path of <name>.qcow2 as the domain records it; nothing if it has none.
vm_qcow2() {
  vm_disks "$@" | n="/$1.qcow2" awk '
    length($0) >= length(ENVIRON["n"]) &&
    substr($0, length($0) - length(ENVIRON["n"]) + 1) == ENVIRON["n"] {
      if (!seen++) print }'
}

# Does libvirt-qemu hold all of <perms> (e.g. rwx) on a folder? POSIX uses the
# named-user ACL entry when there is one and falls back to "other" if not.
qemu_has() {
  local have
  have=$(getfacl -cpe "$1" 2>/dev/null | awk '
    /^user:libvirt-qemu:/ { split($1, f, ":"); p = f[3]
                            if (match($0, /#effective:/)) p = substr($0, RSTART + 11, 3)
                            print p; found = 1; exit }
    /^other::/            { o = substr($0, 8, 3) }
    END                   { if (!found) print o }')
  local i c
  for ((i = 0; i < ${#2}; i++)); do
    c=${2:i:1}; [[ $have == *"$c"* ]] || return 1
  done
}

# check_disk_dir <folder> <vm-name>: refuse a folder that cannot take the
# VM's qcow2, then let libvirt-qemu in. Sets DISK_DIR to the real path (the
# XML must never record a symlink). Changes nothing but ACLs, so call it
# before creating or moving anything.
check_disk_dir() {
  local dir=$1 name=$2 p need fix=
  [[ $dir == /* ]] || err "disk folder must be an absolute path (got: $dir)"
  [ -d "$dir" ]    || err "disk folder is not an existing folder: $dir"
  DISK_DIR=$(readlink -f "$dir") || err "cannot resolve disk folder: $dir"
  if [ "$DISK_DIR" != "$PWD" ]; then
    # The path goes into XML, a virt-install option list and ssh commands;
    # a plain one needs no escaping in any of them.
    [[ $DISK_DIR =~ ^/[A-Za-z0-9._/@+-]+$ ]] \
      || err "disk folder may hold only letters, digits and . _ - @ + / (got: $DISK_DIR)"
  fi
  [ -w "$DISK_DIR" ] && [ -x "$DISK_DIR" ] || err "disk folder is not writable by you: $DISK_DIR
       To own it:  sudo chown $(id -un) $DISK_DIR"
  [ ! -e "$DISK_DIR/$name.qcow2" ] && [ ! -L "$DISK_DIR/$name.qcow2" ] \
    || err "$DISK_DIR/$name.qcow2 already exists — clean up first"

  # Same access setup-host.sh gives the repo folder: rwx on the folder itself,
  # and x (traverse) on every parent that does not already allow it.
  [ "$DISK_DIR" != "$PWD" ] || return 0
  p=$DISK_DIR; need=rwx
  while :; do
    if ! qemu_has "$p" "$need"; then
      if setfacl -m "u:libvirt-qemu:$need" "$p" 2>/dev/null && qemu_has "$p" "$need"; then
        echo "    libvirt-qemu granted $need on $p"
      else
        fix="$fix
         sudo setfacl -m u:libvirt-qemu:$need $p"
      fi
    fi
    [ "$p" != / ] || break
    p=$(dirname "$p"); need=x
  done
  [ -z "$fix" ] || err "the VM's process (user libvirt-qemu) cannot get into $DISK_DIR,
       and changing that needs root. Run this, then try again:$fix
       (\"Operation not supported\" there means the filesystem has no ACLs — use another disk.)"
}

# ---- network access ----------------------------------------------------------
# The host's own address on the libvirt network, from the network's XML.
host_gw() {
  V net-dumpxml default | sed -nE "s/.*<ip address='([0-9.]+)'.*/\1/p" | awk 'NR == 1'
}

# The interface a VM's LAN card (macvtap) hangs on: the default route's. Sets
# LAN_IFACE; refuses one that cannot carry a second MAC address.
check_lan_iface() {
  local sys
  LAN_IFACE=$(ip route show default | awk 'NR == 1 {print $5}')
  [ -n "$LAN_IFACE" ] || err "LAN access: this host has no default route, so no LAN interface to use"
  sys=/sys/class/net/$LAN_IFACE
  [ ! -e "$sys/wireless" ] && [ ! -e "$sys/phy80211" ] \
    || err "LAN access: this host is on Wi-Fi ($LAN_IFACE), which carries only the host's own
       MAC address — a VM cannot have a card there. Use a cable, or no LAN access."
  [ "$(cat "$sys/type" 2>/dev/null)" = 1 ] \
    || err "LAN access: $LAN_IFACE is not an Ethernet interface (a tunnel?)"
}

# What a VM can reach besides the internet: isolated, host, LAN, host+LAN —
# or "other" when a card carries neither of our filters. Same rule as
# network_access() in vm-tui.py.
vm_network() {
  V dumpxml --inactive "$1" | awk '
    /<interface type=/                          { direct = 0; known = 0; nic = 1 }
    /<interface type=.direct./                  { direct = 1; lan = 1 }
    /<filterref filter=.isolate-guest[^-a-z]/   { known = 1 }
    /<filterref filter=.isolate-guest-host[^-a-z]/ { known = 1; if (!direct) host = 1 }
    /<\/interface>/                             { if (!direct && !known) other = 1 }
    END { print other ? "other" : host && lan ? "host+LAN" : host ? "host" : lan ? "LAN" : nic ? "isolated" : "none" }'
}
