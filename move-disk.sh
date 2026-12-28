#!/usr/bin/env bash
# move-disk.sh — move a VM's qcow2 to another folder (another disk) of THIS host.
#
# Usage: ./move-disk.sh <vm-name> </absolute/folder> [--delete-old]
#   --delete-old   after a verified copy to another filesystem, delete the old
#                  file. Default: keep it and print how to remove it.
#
# Only <vm-name>.qcow2 moves; the seed image and the console password stay in
# the repo folder. To bring a disk back, give the repo folder as destination.
# For another HOST, see move-vm.sh.
#
# The VM must be shut off. Same filesystem: a rename. Another one: a sparse
# copy under a temporary name, fsync, byte-for-byte comparison, rename into
# place. Only then is the domain redefined with the new path. Until that has
# been checked the old file stays as it was, and any failure or Ctrl-C puts
# the definition back on it — the VM starts either way.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

V()    { virsh --connect qemu:///system "$@"; }
err()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo; echo "==> $*"; }
human(){ numfmt --to=iec --suffix=B "$1" 2>/dev/null || echo "$1 bytes"; }
. ./vm-lib.sh

# ---- arguments -------------------------------------------------------------
USAGE="usage: ./move-disk.sh <vm-name> </absolute/folder> [--delete-old]"
NAME=${1:-}; DEST=${2:-}
[ -n "$NAME" ] && [ -n "$DEST" ] || err "$USAGE"
shift 2
DELETE=
for arg in "$@"; do
  case "$arg" in
    --delete-old) DELETE=1 ;;
    *) err "unknown option: $arg
       $USAGE" ;;
  esac
done

# ---- preconditions: the VM and its file --------------------------------------
V dominfo "$NAME" >/dev/null 2>&1 || err "no VM named '$NAME' on this host"
is_off() { [ "$(V domstate "$NAME" | head -1)" = "shut off" ]; }
is_off || err "'$NAME' must be shut off first (it is: $(V domstate "$NAME" | head -1))"
[ "$(V dominfo "$NAME" | awk -F: '/Managed save/{gsub(/ /,"",$2); print $2}')" != yes ] \
  || err "'$NAME' has a managed-save state, which records the old path. Restore and shut it down first:
       virsh start $NAME && virsh shutdown $NAME"
SNAPS=$(V snapshot-list --name "$NAME" | sed '/^ *$/d') \
  || err "cannot list the snapshots of '$NAME'"
[ -z "$SNAPS" ] || err "'$NAME' has libvirt snapshots, which record the old path — delete them first"

XML_OLD=$(vm_qcow2 "$NAME" --inactive)       # exactly as the XML spells it
[ -n "$XML_OLD" ] || err "'$NAME' has no disk named $NAME.qcow2"
OLD=$(readlink -f "$XML_OLD") && [ -f "$OLD" ] || err "disk file is missing: $XML_OLD"
[ -r "$OLD" ] || err "cannot read $OLD
       Fix it with:  sudo chown $(id -un) '$OLD'"
QINFO=$(qemu-img info "$OLD") || err "qemu-img cannot read $OLD"
grep -q '^file format: qcow2$' <<<"$QINFO" || err "$OLD is not a qcow2 image"
! grep -q '^backing file:' <<<"$QINFO" \
  || err "$OLD has a backing file — flatten it first (qemu-img convert)"
! grep -q '^Snapshot list:' <<<"$QINFO" \
  || err "$OLD holds internal snapshots — delete them first (qemu-img snapshot -d)"

# ---- preconditions: the destination ------------------------------------------
if [ -d "$DEST" ] && [ "$(readlink -f "$DEST")" = "$(dirname "$OLD")" ]; then
  err "$OLD is already in that folder"
fi
check_disk_dir "$DEST" "$NAME"
NEW=$DISK_DIR/$NAME.qcow2

# Device AND mount point: a rename across two mounts of one device fails.
SAME_FS=
[ "$(stat -c '%d %m' "$(dirname "$OLD")")" != "$(stat -c '%d %m' "$DISK_DIR")" ] || SAME_FS=1
if [ -n "$SAME_FS" ] || [ -n "$DELETE" ]; then
  [ -w "$(dirname "$OLD")" ] || err "$(dirname "$OLD") is not writable by you — the old file cannot be removed from it"
fi
NEED=$(($(stat -c '%b * %B' "$OLD")))        # really allocated, not the virtual size
if [ -z "$SAME_FS" ]; then
  FREE=$(($(df -P "$DISK_DIR" | awk 'NR==2{print $4}') * 1024))
  [ "$FREE" -gt "$NEED" ] || err "$DISK_DIR has $(human "$FREE") free, needs $(human "$NEED")"
fi

# ---- the new definition, prepared before anything moves ----------------------
WORK=$(mktemp -d); TMP=; PLACED=; DEFINED=; DONE=
# --security-info: without it a dump drops passwords, and define would too.
V dumpxml --inactive --security-info "$NAME" > "$WORK/old.xml"
from="<source file='$XML_OLD'" to="<source file='$NEW'" awk '
  { i = index($0, ENVIRON["from"])
    if (i) { n++
      $0 = substr($0, 1, i - 1) ENVIRON["to"] substr($0, i + length(ENVIRON["from"])) }
    print }
  END { exit n != 1 }' "$WORK/old.xml" > "$WORK/new.xml" \
  || { rm -rf "$WORK"; err "could not find $XML_OLD exactly once in the XML of '$NAME'"; }

# ---- whatever goes wrong from here, the VM keeps a disk it can start from ----
put_back() {
  local rc=$? cur
  trap '' INT TERM HUP PIPE
  set +e
  [ -z "$TMP" ] || rm -f "$TMP"
  if [ -z "$DONE" ]; then
    # libvirt not answering reads as the last definition it accepted.
    cur=$(vm_qcow2 "$NAME" --inactive 2>/dev/null); cur=${cur:-${DEFINED:+$NEW}}
    if [ "$cur" = "$NEW" ] && V define "$WORK/old.xml" >/dev/null; then
      DEFINED=
      cur=$(vm_qcow2 "$NAME" --inactive 2>/dev/null)
    fi
    if [ "$cur" = "$NEW" ]; then
      # Could not redefine: leave the file where the definition points.
      echo "NOT finished: '$NAME' is defined on $NEW, which is complete. Check: virsh domblklist $NAME" >&2
    else
      if [ -n "$PLACED" ] && [ -n "$SAME_FS" ]; then mv -n "$NEW" "$OLD"
      elif [ -n "$PLACED" ] && [ "$cur" = "$XML_OLD" ]; then rm -f "$NEW"
      fi
      if [ "$cur" = "$XML_OLD" ] && [ -f "$OLD" ]; then
        echo "Nothing changed: '$NAME' is still defined on $XML_OLD, and that file is as it was." >&2
      else
        echo "CHECK BY HAND: libvirt did not confirm where '$NAME' is defined (virsh domblklist $NAME).
       It should be $XML_OLD" >&2
      fi
    fi
  fi
  rm -rf "$WORK"
  exit "$rc"
}
trap put_back EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM

# ---- copy (another filesystem) -----------------------------------------------
# Nanosecond mtime and ctime: a VM started and stopped during a long copy
# changes them, and then the copy is stale even if it compared equal.
stamp() { stat -c '%s %y %z' "$OLD"; }
BEFORE=$(stamp)
if [ -z "$SAME_FS" ]; then
  info "Copying $(human "$NEED") to $DISK_DIR (this is the long part)"
  TMP=$(mktemp "$NEW.partial.XXXXXX")
  cp --sparse=always "$OLD" "$TMP" || err "copy failed"
  chmod --reference="$OLD" "$TMP"
  sync "$TMP" || err "could not flush the copy to disk"
  info "Comparing the copy with the original, byte for byte"
  cmp "$OLD" "$TMP" || err "the copy differs from the original"
fi

# ---- switch over ---------------------------------------------------------------
# A second or so in which Ctrl-C is ignored, so it cannot land between the
# rename and the definition.
info "Defining '$NAME' on $NEW"
trap '' INT TERM HUP PIPE
is_off || err "'$NAME' was started meanwhile — shut it down and run this again"
[ "$(stamp)" = "$BEFORE" ] || err "$OLD changed meanwhile (was the VM started?) — run this again"
if [ -n "$SAME_FS" ]; then
  mv -n "$OLD" "$NEW" && [ ! -e "$OLD" ] || err "could not rename $OLD to $NEW"
else
  mv -n "$TMP" "$NEW" && [ ! -e "$TMP" ] || err "could not rename $TMP to $NEW"
  TMP=
fi
PLACED=1
sync "$DISK_DIR" || err "could not flush $DISK_DIR to disk"
V define "$WORK/new.xml" >/dev/null || err "libvirt refused the new definition"
DEFINED=1
# The second check is the live path: it differs if the VM was started on the
# old file at the last moment.
[ "$(vm_qcow2 "$NAME" --inactive)" = "$NEW" ] && [ "$(vm_qcow2 "$NAME")" = "$NEW" ] \
  || err "libvirt does not list $NEW as the disk of '$NAME'"
DONE=1
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; trap - PIPE

# ---- the old file ----------------------------------------------------------------
V domblklist "$NAME" | sed 's/^/    /'
if [ -n "$SAME_FS" ]; then
  info "Done: '$NAME' now uses $NEW (same filesystem: renamed, no old copy)"
elif [ -n "$DELETE" ]; then
  rm -f "$OLD" || err "'$NAME' now uses $NEW, but the old file could not be deleted: $OLD"
  info "Done: '$NAME' now uses $NEW; the old file was deleted"
else
  info "Done: '$NAME' now uses $NEW; the old file was KEPT"
  echo "    Start the VM, and once you trust it:  rm '$OLD'"
fi
