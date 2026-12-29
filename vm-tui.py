#!/usr/bin/env -S uv run --script
# /// script
# requires-python = "==3.13.*"
# dependencies = ["textual>=3.1"]
# ///
"""vm-tui.py — interactive console for the friend VMs.

Lists every VM with its state, IP, CPUs, RAM, disk usage, network access and balloon mode,
starts and stops them, resizes a shut-off VM's CPU and RAM and switches its
free-page reporting on or off, switches its access to this host and to the LAN
on or off, moves a VM's disk to another folder, and moves
a VM to another host — so you never have to remember a virsh incantation.

    ./vm-tui.py

uv reads the metadata block above, builds an isolated environment on first
run and caches it — nothing to install by hand, nothing added to the system
Python. Keys are shown in the footer.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, Footer, Header, Input, Label, Select, Static

MEM_OPTIONS = [("512 MB", 512), ("1 GB", 1024), ("2 GB", 2048), ("4 GB", 4096),
               ("8 GB", 8192), ("16 GB", 16384), ("20 GB", 20480)] + [
                  (f"{gb} GB", gb * 1024) for gb in range(24, 33)]
DISK_OPTIONS = [("128 GB", 128), ("256 GB", 256), ("512 GB", 512), ("1 TB", 1024)]
VCPU_OPTIONS = [("1", 1), ("4", 4)] + [(str(n), n) for n in range(8, 21, 2)]
HOST_LABEL = "This host: the VM and this host can talk to each other"
LAN_LABEL = "LAN address: the VM and the local computers can talk to each other"
FILTER_FOR_HOST = {True: "isolate-guest-host", False: "isolate-guest"}
OLD_DISK_OPTIONS = [("keep it (safer) — delete it by hand later", False),
                    ("delete it once the copy is verified", True)]
RETIRE_OPTIONS = [("leave this VM defined here (safer)", False),
                  ("undefine it here — keeps the disk as a backup", True)]
# The balloon is never inflated either way — "on" only lets the guest hand
# back pages already on its own free list. See "Memory management" in
# CLAUDE.md for why the off position exists at all.
BALLOON_OPTIONS = [("on — guest returns free pages to the host", True),
                   ("off — plain fixed RAM, nothing returned", False)]

# user@host:/absolute/path — the path is required so we never guess where the
# destination repo lives.
DEST_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:/.+$")

VIRSH = ["virsh", "--connect", "qemu:///system"]
HERE = os.path.dirname(os.path.realpath(__file__))
REFRESH_SECONDS = 5.0

COLUMNS = ("NAME", "STATE", "IP", "VCPU", "RAM cur/max", "DISK", "NETWORK", "BALLOON")


def virsh(*args: str, timeout: int = 60) -> tuple[bool, str]:
    """Run virsh; return (ok, output). Never raises — errors become messages."""
    try:
        p = subprocess.run(VIRSH + list(args), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"timed out: virsh {' '.join(args)}"
    except FileNotFoundError:
        return False, "virsh not found — is libvirt installed?"
    out = (p.stdout or "").strip() or (p.stderr or "").strip()
    return p.returncode == 0, out


def human(n: int | None) -> str:
    if n is None:
        return "-"
    v = float(n)
    for unit in ("B", "K", "M", "G", "T"):
        if v < 1024:
            return f"{v:.0f}{unit}" if unit in "BK" else f"{v:.1f}{unit}"
        v /= 1024
    return f"{v:.1f}P"


def mem_label(mib: int) -> str:
    return f"{mib} MB" if mib < 1024 else f"{mib / 1024:g} GB"


def options_with(options: list[tuple[str, int]], value: int,
                 label: Callable[[int], str]) -> list[tuple[str, int]]:
    """Select refuses a value outside its own options, and a VM can legitimately
    sit on a size this menu doesn't list — resized by hand, or moved in from
    another host. Fold the current value in rather than crash on it."""
    if any(v == value for _, v in options):
        return options
    return sorted(options + [(label(value), value)], key=lambda o: o[1])


def domain_xml(name: str) -> ET.Element | None:
    """The domain's INACTIVE XML, deliberately: that is what the next boot will
    use, and it is the only thing this TUI can change."""
    ok, xml = virsh("dumpxml", "--inactive", name)
    if not ok:
        return None
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        return None


def balloon_on(root: ET.Element | None) -> bool | None:
    """Is this domain's balloon reporting free pages back to the host?"""
    if root is None:
        return None
    dev = root.find("./devices/memballoon")
    if dev is None:
        return False
    return dev.get("model") != "none" and dev.get("freePageReporting") == "on"


def network_access(root: ET.Element | None) -> str:
    """What the VM can reach besides the internet. Same rule as vm_network in
    vm-lib.sh; "other" means a card carries neither of our filters."""
    if root is None:
        return "-"
    host = lan = False
    nics = root.findall("./devices/interface")
    for nic in nics:
        ref = nic.find("filterref")
        name = ref.get("filter") if ref is not None else None
        if nic.get("type") == "direct":
            lan = True
        elif name == "isolate-guest-host":
            host = True
        elif name != "isolate-guest":
            return "other"
    if host or lan:
        return "+".join(["host"] * host + ["LAN"] * lan)
    return "isolated" if nics else "none"


def define(name: str, root: ET.Element) -> tuple[bool, str]:
    with tempfile.NamedTemporaryFile("w", suffix=".xml", prefix=f"{name}-",
                                     delete=False) as fh:
        fh.write(ET.tostring(root, encoding="unicode"))
        path = fh.name
    try:
        return virsh("define", path)
    finally:
        os.unlink(path)


def lan_iface() -> tuple[str | None, str]:
    """The interface a LAN card hangs on, or why there is none. Same rule as
    check_lan_iface in vm-lib.sh."""
    try:
        out = subprocess.run(["ip", "route", "show", "default"], text=True,
                             capture_output=True, timeout=10).stdout.split()
        dev = out[out.index("dev") + 1]
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None, "this host has no default route, so no LAN interface to use"
    path = f"/sys/class/net/{dev}"
    if os.path.exists(f"{path}/wireless") or os.path.exists(f"{path}/phy80211"):
        return None, f"this host is on Wi-Fi ({dev}), which cannot carry a VM's card"
    try:
        with open(f"{path}/type", encoding="ascii") as fh:
            ethernet = fh.read().strip() == "1"
    except OSError:
        ethernet = False
    return (dev, "") if ethernet else (None, f"{dev} is not an Ethernet interface")


def link_up(dev: str) -> bool:
    try:
        with open(f"/sys/class/net/{dev}/operstate", encoding="ascii") as fh:
            return fh.read().strip() == "up"
    except OSError:
        return False


def set_network(name: str, host: bool, lan: bool) -> tuple[bool, str]:
    """Switch the VM's access to this host and to the LAN, each on or off.

    The domain's XML is the only record of the two: it goes with the VM when
    the VM moves, so there is no second file to disagree with it. Safe only
    while the domain is off, which the caller enforces."""
    root = domain_xml(name)
    devices = root.find("./devices") if root is not None else None
    if root is None or devices is None:
        return False, f"could not read {name}'s XML"
    want = FILTER_FOR_HOST[host]
    ok, _ = virsh("nwfilter-dumpxml", want)
    if not ok:
        return False, f"this host has no filter '{want}' — run ./setup-network.sh once"
    cards = devices.findall("interface")
    for nic in cards:
        ref = nic.find("filterref")
        if nic.get("type") != "direct" and ref is not None:
            ref.set("filter", want)
    direct = [nic for nic in cards if nic.get("type") == "direct"]
    if not lan:
        for nic in direct:
            devices.remove(nic)
    elif not direct:
        dev, why = lan_iface()
        if dev is None:
            return False, f"LAN access: {why}"
        # The MAC comes from the VM's UUID: off and on again gives the same one,
        # so the router and the guest's own network file still know the card.
        h = hashlib.sha256(f"{root.findtext('uuid')} lan".encode()).hexdigest()
        nic = ET.SubElement(devices, "interface", type="direct")
        ET.SubElement(nic, "mac", address=f"52:54:00:{h[:2]}:{h[2:4]}:{h[4:6]}")
        ET.SubElement(nic, "source", dev=dev, mode="bridge")
        ET.SubElement(nic, "model", type="virtio")
    return define(name, root)


def ready_network(name: str) -> tuple[bool, str]:
    """Before a start: does this host have what the VM's cards name? A VM that
    came from another host can name that host's interface or a filter missing
    here. Fixes the interface; returns (may start, what was done or is wrong)."""
    root = domain_xml(name)
    if root is None:
        return True, ""      # let the start itself say what is wrong
    changed = []
    for nic in root.findall("./devices/interface"):
        ref = nic.find("filterref")
        want = ref.get("filter", "") if ref is not None else ""
        if want and not virsh("nwfilter-dumpxml", want)[0]:
            return False, f"this host has no filter '{want}' — run ./setup-network.sh once"
        src = nic.find("source")
        if nic.get("type") != "direct" or src is None or link_up(src.get("dev", "")):
            continue
        dev, why = lan_iface()
        if dev is None:
            return False, f"LAN access: {why}"
        if dev != src.get("dev"):
            changed.append(f"{src.get('dev')} -> {dev}")
            src.set("dev", dev)
    if not changed:
        return True, ""
    ok, out = define(name, root)
    return (True, "LAN card moved to this host's interface: " + ", ".join(changed)) if ok else (False, out)


def set_balloon(name: str, on: bool) -> tuple[bool, str]:
    """Rewrite the domain's <memballoon> and redefine it.

    The whole element is replaced rather than patched: switching model drops
    the old PCI <address> with it, and libvirt assigns a fresh one at define
    time. Safe only while the domain is off, which the caller enforces."""
    ok, xml = virsh("dumpxml", "--inactive", name)
    if not ok:
        return False, xml
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        return False, f"could not parse {name}'s XML: {exc}"
    devices = root.find("./devices")
    if devices is None:
        return False, f"{name}: no <devices> element in the domain XML"
    for old_dev in devices.findall("memballoon"):
        devices.remove(old_dev)
    dev = ET.SubElement(devices, "memballoon")
    if on:
        dev.set("model", "virtio")
        dev.set("freePageReporting", "on")
        ET.SubElement(dev, "stats").set("period", "10")
    else:
        dev.set("model", "none")
    return define(name, root)


def qcow2_path(name: str, root: ET.Element | None) -> str | None:
    """Where the domain says its <name>.qcow2 is — any folder of this host."""
    if root is None:
        return None
    for src in root.findall("./devices/disk/source"):
        path = src.get("file", "")
        if os.path.basename(path) == f"{name}.qcow2":
            return path
    return None


def disk_usage(path: str | None) -> int | None:
    """Actual thin-provisioned size on disk, not the 256 G virtual size."""
    try:
        return os.stat(path).st_blocks * 512 if path else None
    except OSError:
        return None


def fetch_vms() -> tuple[list[dict] | None, str | None]:
    ok, out = virsh("list", "--all", "--name")
    if not ok:
        return None, out
    vms: list[dict] = []
    for name in (line.strip() for line in out.splitlines()):
        if not name:
            continue
        root = domain_xml(name)
        path = qcow2_path(name, root)
        vm = {"name": name, "state": "?", "ip": "-", "vcpu": "-",
              "cur": None, "max": None, "path": path, "disk": disk_usage(path),
              "network": network_access(root), "balloon": balloon_on(root)}
        ok, info = virsh("dominfo", name)
        if ok:
            for line in info.splitlines():
                key, _, val = line.partition(":")
                key, val = key.strip(), val.strip()
                if key == "State":
                    vm["state"] = val
                elif key == "CPU(s)":
                    vm["vcpu"] = val
                elif key == "Used memory":
                    vm["cur"] = int(val.split()[0]) * 1024
                elif key == "Max memory":
                    vm["max"] = int(val.split()[0]) * 1024
        if vm["state"] == "running":
            ok, addr = virsh("domifaddr", name)
            if ok:
                for line in addr.splitlines():
                    if "ipv4" in line:
                        vm["ip"] = line.split()[3].split("/")[0]
                        break
        vms.append(vm)
    return vms, None


class ConfirmForceOff(ModalScreen[bool]):
    """Force off is unclean — make it a deliberate choice, not a keystroke."""

    CSS = """
    ConfirmForceOff { align: center middle; }
    #box {
        grid-size: 2; grid-gutter: 1 2; grid-rows: 1fr 3;
        padding: 1 2; width: 62; height: 11; border: thick $error;
        background: $surface;
    }
    #question { column-span: 2; height: 1fr; width: 1fr; content-align: center middle; }
    """

    def __init__(self, name: str) -> None:
        super().__init__()
        self.vm_name = name

    def compose(self) -> ComposeResult:
        with Grid(id="box"):
            yield Label(
                f"Force off {self.vm_name}?\n\n"
                "This is like pulling the power cord — the guest gets no\n"
                "chance to flush its disks. Prefer 'h' for a clean shutdown.",
                id="question")
            yield Button("Force off", variant="error", id="yes")
            yield Button("Cancel", variant="primary", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class CreateVM(ModalScreen[dict | None]):
    """Collects the inputs create-vm.sh needs, then hands them back as a dict."""

    CSS = """
    CreateVM { align: center middle; }
    #box {
        padding: 1 2; width: 74; height: auto; max-height: 100%;
        border: thick $accent; background: $surface;
    }
    #box > Label { margin-top: 1; }
    #nethelp { color: $text-muted; }
    #sizes { margin-top: 1; height: auto; }
    #sizes > Vertical { width: 1fr; height: auto; }
    #buttons { margin-top: 1; height: 3; align: right middle; }
    """

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="box"):
            yield Label("[b]Create new VM[/]")
            yield Label("VM name / hostname (e.g. vm-joao)")
            yield Input(placeholder="vm-joao", id="name")
            yield Label("Friend's login (lowercase)")
            yield Input(placeholder="joao", id="login")
            yield Label("Friend's SSH public key")
            yield Input(placeholder="ssh-ed25519 AAAA... friend", id="key")
            yield Label("Tailscale pre-auth key (optional — leave blank to skip)")
            yield Input(placeholder="tskey-...", id="tskey")
            with Horizontal(id="sizes"):
                with Vertical():
                    yield Label("RAM (fixed)")
                    yield Select(MEM_OPTIONS, value=16384, id="mem", allow_blank=False)
                with Vertical():
                    yield Label("vCPUs (fixed)")
                    yield Select(VCPU_OPTIONS, value=8, id="vcpus", allow_blank=False)
                with Vertical():
                    yield Label("Disk size")
                    yield Select(DISK_OPTIONS, value=256, id="disk", allow_blank=False)
            yield Label("Disk folder (for the .qcow2 — the small files stay here)")
            yield Input(value=HERE, id="folder")
            yield Label("Network access")
            yield Checkbox(HOST_LABEL, value=False, id="host")
            yield Checkbox(LAN_LABEL, value=False, id="lan")
            yield Static("LAN: the VM gets the reach of a machine plugged into this "
                         "host's network. For your own VMs, not a friend's. Needs a "
                         "wired host. Both off: the internet only.", id="nethelp")
            with Horizontal(id="buttons"):
                yield Button("Create", variant="success", id="create")
                yield Button("Cancel", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        name = self.query_one("#name", Input).value.strip()
        login = self.query_one("#login", Input).value.strip()
        key = self.query_one("#key", Input).value.strip()
        tskey = self.query_one("#tskey", Input).value.strip()
        mem = self.query_one("#mem", Select).value
        vcpus = self.query_one("#vcpus", Select).value
        disk = self.query_one("#disk", Select).value
        if not name or not login or not key:
            self.app.notify("VM name, login, and SSH key are required",
                             severity="error", timeout=6)
            return
        folder = self.query_one("#folder", Input).value.strip() or HERE
        if not folder.startswith("/"):
            self.app.notify("disk folder must be an absolute path",
                             severity="error", timeout=6)
            return
        self.dismiss({"name": name, "login": login, "key": key,
                      "tskey": tskey, "mem": mem, "vcpus": vcpus, "disk": disk,
                      "folder": folder,
                      "network": {(False, False): "isolated", (True, False): "host",
                                  (False, True): "lan", (True, True): "host+lan"}[
                          self.query_one("#host", Checkbox).value,
                          self.query_one("#lan", Checkbox).value]})


class EditVM(ModalScreen[dict | None]):
    """Resize a shut-off VM's CPU and RAM and switch free-page reporting, access
    to this host and access to the LAN on or off. Disk is deliberately not editable: growing it needs qemu-img plus a
    resize inside the guest, which is not a one-keystroke operation."""

    CSS = """
    EditVM { align: center middle; }
    #box {
        padding: 1 2; width: 78; height: auto; max-height: 100%; border: thick $accent;
        background: $surface;
    }
    #box > Label { margin-top: 1; }
    #buttons { margin-top: 1; height: 3; align: right middle; }
    """

    def __init__(self, name: str, vcpus: int, mem_mib: int, disk: str,
                 balloon: bool, network: str) -> None:
        super().__init__()
        self.vm_name = name
        self.vcpus = vcpus
        self.mem_mib = mem_mib
        self.disk = disk
        self.balloon = balloon
        self.host = "host" in network
        self.lan = "LAN" in network
        # A card without our filters ("other"), or no card: not ours to change.
        self.net_known = network not in ("other", "none", "-")

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="box"):
            yield Label(f"[b]Edit {self.vm_name}[/]  (currently shut off)")
            yield Label("RAM (fixed, balloon never inflated)")
            yield Select(options_with(MEM_OPTIONS, self.mem_mib, mem_label),
                         value=self.mem_mib, id="mem", allow_blank=False)
            yield Label("vCPUs (fixed)")
            yield Select(options_with(VCPU_OPTIONS, self.vcpus, str),
                         value=self.vcpus, id="vcpus", allow_blank=False)
            yield Label("Free-page reporting (balloon)")
            yield Select(BALLOON_OPTIONS, value=self.balloon, id="balloon",
                         allow_blank=False)
            yield Label("Network access" + ("" if self.net_known else
                        " — set up by hand on this VM, not editable here"))
            yield Checkbox(HOST_LABEL, value=self.host, id="host",
                           disabled=not self.net_known)
            yield Checkbox(LAN_LABEL, value=self.lan, id="lan",
                           disabled=not self.net_known)
            yield Label(f"Disk: {self.disk} used — not editable here")
            with Horizontal(id="buttons"):
                yield Button("Apply", variant="success", id="apply")
                yield Button("Cancel", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "apply":
            self.dismiss(None)
            return
        mem = self.query_one("#mem", Select).value
        vcpus = self.query_one("#vcpus", Select).value
        balloon = self.query_one("#balloon", Select).value
        host = self.query_one("#host", Checkbox).value
        lan = self.query_one("#lan", Checkbox).value
        net = (host, lan) if (host, lan) != (self.host, self.lan) else None
        if (mem == self.mem_mib and vcpus == self.vcpus
                and balloon == self.balloon and net is None):
            self.app.notify("nothing changed")
            self.dismiss(None)
            return
        self.dismiss({"name": self.vm_name, "mem": mem, "vcpus": vcpus,
                      "balloon": balloon, "net": net,
                      "lan_added": lan and not self.lan})


class MoveVM(ModalScreen[dict | None]):
    """Collects a destination for move-vm.sh: another host's kvm-friends dir.

    The VM keeps its Tailscale identity on the far side — the node key lives
    in the guest filesystem, so it travels inside the qcow2 — and its name,
    UUID and MAC, because move-vm.sh redefines the dumped XML rather than
    rebuilding the domain. The corollary is that the two copies must never
    both run: see the warning move-vm.sh prints when it finishes."""

    CSS = """
    MoveVM { align: center middle; }
    #box {
        padding: 1 2; width: 78; height: auto; border: thick $accent;
        background: $surface;
    }
    #box > Label { margin-top: 1; }
    #warn { color: $warning; }
    #buttons { margin-top: 1; height: 3; align: right middle; }
    """

    def __init__(self, name: str, state: str, disk: str) -> None:
        super().__init__()
        self.vm_name = name
        self.vm_state = state
        self.disk = disk

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Label(f"[b]Move {self.vm_name} to another host[/]")
            yield Label("Destination kvm-friends folder (user@host:/absolute/path)")
            yield Input(placeholder="cnetto@reliablesite:/home/cnetto/kvm-friends",
                        id="dest")
            yield Label("Afterwards, on this host")
            yield Select(RETIRE_OPTIONS, value=False, id="retire", allow_blank=False)
            if self.vm_state == "running":
                yield Label(f"{self.vm_name} is running — it will be shut down "
                            "cleanly first.", id="warn")
            yield Label(f"About {self.disk} to copy. Nothing is deleted here.")
            with Horizontal(id="buttons"):
                yield Button("Move", variant="success", id="move")
                yield Button("Cancel", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "move":
            self.dismiss(None)
            return
        dest = self.query_one("#dest", Input).value.strip()
        if not DEST_RE.match(dest):
            self.app.notify("destination must be user@host:/absolute/path",
                             severity="error", timeout=8)
            return
        self.dismiss({"name": self.vm_name, "dest": dest,
                      "retire": self.query_one("#retire", Select).value})


class MoveDisk(ModalScreen[dict | None]):
    """Collects a folder of THIS host for move-disk.sh. Only the qcow2 moves."""

    CSS = """
    MoveDisk { align: center middle; }
    #box {
        padding: 1 2; width: 78; height: auto; border: thick $accent;
        background: $surface;
    }
    #box > Label { margin-top: 1; }
    #buttons { margin-top: 1; height: 3; align: right middle; }
    """

    def __init__(self, name: str, path: str, disk: str) -> None:
        super().__init__()
        self.vm_name = name
        self.path = path
        self.disk = disk

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Label(f"[b]Move {self.vm_name}'s disk to another folder[/]")
            yield Label(f"Now: {self.path} ({self.disk} used)", markup=False)
            yield Label("New folder on this host (absolute path)")
            yield Input(placeholder="/mnt/disk2/vms", id="folder")
            yield Label("The old file, if the new folder is on another filesystem")
            yield Select(OLD_DISK_OPTIONS, value=False, id="old", allow_blank=False)
            with Horizontal(id="buttons"):
                yield Button("Move disk", variant="success", id="move")
                yield Button("Cancel", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "move":
            self.dismiss(None)
            return
        folder = self.query_one("#folder", Input).value.strip()
        if not folder.startswith("/"):
            self.app.notify("the new folder must be an absolute path",
                             severity="error", timeout=6)
            return
        self.dismiss({"name": self.vm_name, "folder": folder,
                      "delete_old": self.query_one("#old", Select).value})


class ConfirmDestroy(ModalScreen[bool]):
    """Irreversible: deletes the domain, disk, seed and console password."""

    CSS = """
    ConfirmDestroy { align: center middle; }
    #box {
        padding: 1 2; width: 62; height: auto; border: thick $error;
        background: $surface;
    }
    #box > Label { margin-bottom: 1; }
    #buttons { margin-top: 1; height: 3; align: right middle; }
    """

    def __init__(self, name: str, path: str | None) -> None:
        super().__init__()
        self.vm_name = name
        self.path = path

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Label(
                f"Destroy {self.vm_name}?\n\n"
                "This deletes the domain, disk, seed and console password.\n"
                "This cannot be undone. Type the name to confirm:")
            yield Label(f"Disk: {self.path or 'none that will be deleted'}",
                        id="path", markup=False)
            yield Input(placeholder=self.vm_name, id="confirm")
            with Horizontal(id="buttons"):
                yield Button("Destroy", variant="error", id="yes")
                yield Button("Cancel", variant="primary", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "yes":
            self.dismiss(False)
            return
        if self.query_one("#confirm", Input).value != self.vm_name:
            self.app.notify("name doesn't match — nothing destroyed",
                             severity="error", timeout=6)
            return
        self.dismiss(True)


class VMApp(App):
    TITLE = "friend VMs"
    CSS = """
    DataTable { height: 1fr; }
    DataTable > .datatable--cursor { background: $accent; color: $text; }
    """

    BINDINGS = [
        ("s", "start", "Start"),
        ("h", "shutdown", "Shutdown"),
        ("f", "force_off", "Force off"),
        ("c", "console", "Console"),
        ("n", "create_vm", "New"),
        ("e", "edit_vm", "Edit"),
        ("m", "move_vm", "Move"),
        ("k", "move_disk", "Move disk"),
        ("d", "destroy_vm", "Destroy"),
        ("r", "refresh", "Refresh"),
        ("q", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.vms: list[dict] = []
        self.moving_disk: set[str] = set()

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = HERE
        table = self.query_one(DataTable)
        table.add_columns(*COLUMNS)
        self.refresh_vms()
        self.set_interval(REFRESH_SECONDS, self.refresh_vms)

    # ---- data --------------------------------------------------------------
    @work(thread=True, exclusive=True, group="refresh")
    def refresh_vms(self) -> None:
        vms, err = fetch_vms()
        if err:
            self.call_from_thread(self.notify, err, severity="error", timeout=8)
            return
        self.call_from_thread(self.populate, vms or [])

    def populate(self, vms: list[dict]) -> None:
        table = self.query_one(DataTable)
        keep = table.cursor_row
        self.vms = vms
        table.clear()
        for vm in vms:
            ram = "-"
            if vm["cur"] is not None and vm["max"] is not None:
                ram = f"{human(vm['cur'])}/{human(vm['max'])}"
            colour = {"running": "green", "paused": "yellow"}.get(vm["state"], "yellow")
            balloon = {True: "report", False: "off", None: "-"}[vm["balloon"]]
            # libvirt knows only the address on its own network. With a LAN
            # card there is a second one, which only the guest can tell.
            ip = vm["ip"]
            if ip != "-" and "LAN" in vm["network"]:
                ip += " (NAT)"
            table.add_row(vm["name"], f"[{colour}]{vm['state']}[/]", ip,
                          vm["vcpu"], ram, human(vm["disk"]), vm["network"],
                          balloon)
        if vms:
            table.move_cursor(row=min(keep, len(vms) - 1))

    @property
    def selected(self) -> dict | None:
        table = self.query_one(DataTable)
        if not self.vms or table.cursor_row is None:
            return None
        if 0 <= table.cursor_row < len(self.vms):
            return self.vms[table.cursor_row]
        return None

    # ---- actions -----------------------------------------------------------
    @work(thread=True, group="action")
    def run_virsh(self, action: str, name: str) -> None:
        ok, out = virsh(action, name)
        msg = out.splitlines()[0] if out else f"{action} {name}: ok"
        self.call_from_thread(
            self.notify, msg, severity="information" if ok else "error",
            timeout=6 if ok else 10)
        self.refresh_vms()

    @work(thread=True, group="action")
    def run_start(self, name: str) -> None:
        ok, note = ready_network(name)
        if note:
            self.call_from_thread(
                self.notify, f"{name}: {note}", markup=False,
                severity="information" if ok else "error", timeout=15)
        if ok:
            ok, out = virsh("start", name)
            self.call_from_thread(
                self.notify, out.splitlines()[0] if out else f"start {name}: ok",
                severity="information" if ok else "error", markup=False,
                timeout=6 if ok else 10)
        self.refresh_vms()

    def action_start(self) -> None:
        vm = self.selected
        if not vm:
            return
        if vm["state"] == "running":
            self.notify(f"{vm['name']} is already running")
        elif vm["name"] in self.moving_disk:
            self.notify(f"{vm['name']}'s disk is being moved — wait for it",
                        severity="warning", timeout=8)
        else:
            self.run_start(vm["name"])

    def action_shutdown(self) -> None:
        vm = self.selected
        if not vm:
            return
        if vm["state"] != "running":
            self.notify(f"{vm['name']} is not running")
            return
        # Shutdown is an ACPI request. A guest that has not finished booting
        # has nothing listening for it yet, so the request is silently lost —
        # say so rather than leaving the VM looking stuck.
        if vm["ip"] == "-":
            self.notify(
                f"{vm['name']} is still booting (no IP yet). ACPI shutdown may "
                "be ignored — press 'h' again once it has an address.",
                severity="warning", timeout=10)
        self.run_virsh("shutdown", vm["name"])

    def action_force_off(self) -> None:
        vm = self.selected
        if not vm:
            return
        if vm["state"] != "running":
            self.notify(f"{vm['name']} is not running")
            return

        def done(confirmed: bool | None) -> None:
            if confirmed:
                self.run_virsh("destroy", vm["name"])

        self.push_screen(ConfirmForceOff(vm["name"]), done)

    def action_create_vm(self) -> None:
        def done(result: dict | None) -> None:
            if result:
                self.run_create(**result)

        self.push_screen(CreateVM(), done)

    @work(thread=True, group="create")
    def run_create(self, name: str, login: str, key: str, tskey: str,
                   mem: int, vcpus: int, disk: int, folder: str,
                   network: str) -> None:
        script = os.path.join(HERE, "create-vm.sh")
        self.call_from_thread(
            self.notify, f"Creating {name} — this takes a few minutes "
            "(boot, SSH, isolation check, Tailscale)...", timeout=8)
        rc, tail = self.stream(
            [script, name, login, key, tskey, str(mem), str(disk), str(vcpus),
             folder, "--network", network], timeout=6)
        if rc is None:
            return
        if rc == 0:
            self.call_from_thread(self.notify, f"{name} created",
                                   severity="information", timeout=10)
        else:
            self.call_from_thread(
                self.notify, f"create-vm.sh failed for {name}:\n{tail}",
                severity="error", timeout=20, markup=False)
        self.refresh_vms()

    def action_edit_vm(self) -> None:
        vm = self.selected
        if not vm:
            return
        # CPU and RAM are fixed at boot here — no hotplug, and the balloon is
        # never inflated (free-page reporting only) — so
        # these are --config edits that only land on the next start. Requiring
        # the domain to be off is what keeps the table honest about that.
        if vm["state"] != "shut off":
            self.notify(f"{vm['name']} must be shut off to edit "
                        "— press 'h' for a clean shutdown first",
                        severity="warning", timeout=8)
            return
        try:
            cur_vcpus = int(vm["vcpu"])
        except (TypeError, ValueError):
            cur_vcpus = None
        cur_mem = vm["max"] // (1024 * 1024) if vm["max"] else None
        cur_balloon = vm["balloon"]
        if cur_vcpus is None or cur_mem is None or cur_balloon is None:
            self.notify(f"can't read {vm['name']}'s current CPU/RAM/balloon",
                        severity="error", timeout=8)
            return

        def done(result: dict | None) -> None:
            if result:
                self.run_edit(cur_vcpus=cur_vcpus, cur_mem=cur_mem,
                              cur_balloon=cur_balloon, **result)

        self.push_screen(
            EditVM(vm["name"], cur_vcpus, cur_mem, human(vm["disk"]),
                   cur_balloon, vm["network"]), done)

    @work(thread=True, group="action")
    def run_edit(self, name: str, vcpus: int, mem: int, balloon: bool,
                 net: tuple[bool, bool] | None, lan_added: bool,
                 cur_vcpus: int, cur_mem: int, cur_balloon: bool) -> None:
        # Each pair is (ceiling, value) and the ceiling bounds the value, so
        # raise the ceiling before the value and lower the value before the
        # ceiling — the other order asks libvirt for a state it rejects.
        steps: list[tuple[str, ...]] = []
        if mem != cur_mem:
            pair = [("setmaxmem", name, f"{mem}M", "--config"),
                    ("setmem", name, f"{mem}M", "--config")]
            steps += pair if mem > cur_mem else pair[::-1]
        if vcpus != cur_vcpus:
            pair = [("setvcpus", name, str(vcpus), "--maximum", "--config"),
                    ("setvcpus", name, str(vcpus), "--config")]
            steps += pair if vcpus > cur_vcpus else pair[::-1]
        for step in steps:
            ok, out = virsh(*step)
            if not ok:
                self.call_from_thread(
                    self.notify, f"virsh {' '.join(step)} failed:\n{out}",
                    severity="error", timeout=15)
                self.refresh_vms()
                return
        # Balloon last: the setmem/setvcpus steps above rewrite the stored XML,
        # so set_balloon has to dump it *after* them or it would define a copy
        # taken before the resize and silently undo it.
        if balloon != cur_balloon:
            ok, out = set_balloon(name, balloon)
            if not ok:
                self.call_from_thread(
                    self.notify, f"balloon change failed:\n{out}",
                    severity="error", timeout=15)
                self.refresh_vms()
                return
        if net is not None:
            ok, out = set_network(name, *net)
            if not ok:
                self.call_from_thread(
                    self.notify, f"network change failed:\n{out}",
                    severity="error", timeout=15, markup=False)
                self.refresh_vms()
                return
        if lan_added:
            self.call_from_thread(
                self.notify,
                f"{name} has a LAN card now. Start it, then set the card up inside "
                f"it, once:\n./guest-lan.sh {name} <login>",
                severity="warning", timeout=40, markup=False)
        report = "reporting on" if balloon else "reporting off"
        self.call_from_thread(
            self.notify,
            f"{name}: now {vcpus} vCPU, {mem_label(mem)}, {report}"
            " — applies on next start",
            severity="information", timeout=8)
        self.refresh_vms()

    def stream(self, args: list[str], timeout: int) -> tuple[int | None, str]:
        """Run one of the scripts, showing its ==> lines as they come. Returns
        (exit code, last lines); the code is None if the script is not there."""
        try:
            proc = subprocess.Popen(args, cwd=HERE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)
        except FileNotFoundError:
            self.call_from_thread(
                self.notify, f"{os.path.basename(args[0])} not found",
                severity="error", timeout=10)
            return None, ""
        tail: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            tail.append(line)
            if line.startswith("==>"):
                self.call_from_thread(self.notify, line[4:], timeout=timeout,
                                      markup=False)
        return proc.wait(), "\n".join(tail[-6:])

    def action_move_vm(self) -> None:
        vm = self.selected
        if not vm:
            return

        def done(result: dict | None) -> None:
            if result:
                self.run_move(**result)

        self.push_screen(
            MoveVM(vm["name"], vm["state"], human(vm["disk"])), done)

    @work(thread=True, group="move")
    def run_move(self, name: str, dest: str, retire: bool) -> None:
        script = os.path.join(HERE, "move-vm.sh")
        args = [script, name, dest, "--yes"] + (["--retire-source"] if retire else [])
        self.call_from_thread(
            self.notify, f"Moving {name} to {dest} — shutdown, copy and "
            "define. This can take a long while for a big disk.", timeout=10)
        rc, tail = self.stream(args, timeout=8)
        if rc is None:
            return
        if rc == 0:
            self.call_from_thread(
                self.notify,
                f"{name} moved to {dest.split(':')[0]}. It is shut off there — "
                "start it from the TUI on that host." +
                ("" if retire else f"  Still defined HERE too: never run both."),
                severity="information", timeout=20)
        else:
            self.call_from_thread(
                self.notify, f"move failed for {name}:\n{tail}",
                severity="error", timeout=25, markup=False)
        self.refresh_vms()

    def action_move_disk(self) -> None:
        vm = self.selected
        if not vm:
            return
        if vm["state"] != "shut off":
            self.notify(f"{vm['name']} must be shut off to move its disk "
                        "— press 'h' for a clean shutdown first",
                        severity="warning", timeout=8)
            return
        if not vm["path"]:
            self.notify(f"{vm['name']} has no disk named {vm['name']}.qcow2",
                        severity="error", timeout=8)
            return

        def done(result: dict | None) -> None:
            if result:
                self.run_move_disk(**result)

        self.push_screen(
            MoveDisk(vm["name"], vm["path"], human(vm["disk"])), done)

    @work(thread=True, group="move")
    def run_move_disk(self, name: str, folder: str, delete_old: bool) -> None:
        script = os.path.join(HERE, "move-disk.sh")
        args = [script, name, folder] + (["--delete-old"] if delete_old else [])
        self.moving_disk.add(name)
        try:
            rc, tail = self.stream(args, timeout=8)
        finally:
            self.moving_disk.discard(name)
        if rc is None:
            return
        # The script's last lines say where the old file is, or that nothing
        # changed — show them as they are.
        self.call_from_thread(
            self.notify,
            tail.strip() if rc == 0 else f"disk move failed for {name}:\n{tail}",
            severity="information" if rc == 0 else "error",
            timeout=25, markup=False)
        self.refresh_vms()

    def action_destroy_vm(self) -> None:
        vm = self.selected
        if not vm:
            return

        def done(confirmed: bool | None) -> None:
            if confirmed:
                self.run_destroy(vm["name"])

        self.push_screen(ConfirmDestroy(vm["name"], vm["path"]), done)

    @work(thread=True, group="action")
    def run_destroy(self, name: str) -> None:
        script = os.path.join(HERE, "destroy-vm.sh")
        try:
            p = subprocess.run([script, name, "--yes"], cwd=HERE,
                               capture_output=True, text=True, timeout=60)
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            self.call_from_thread(self.notify, f"destroy failed: {e}",
                                   severity="error", timeout=10)
            return
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        msg = out.splitlines()[-1] if out else f"{name}: ok"
        self.call_from_thread(
            self.notify, msg,
            severity="information" if p.returncode == 0 else "error",
            timeout=8 if p.returncode == 0 else 12)
        self.refresh_vms()

    def action_console(self) -> None:
        vm = self.selected
        if not vm:
            return
        if vm["state"] != "running":
            self.notify(f"{vm['name']} is not running — start it first")
            return
        with self.suspend():
            print(f"\nAttaching to {vm['name']}. Press Ctrl+] to detach.\n")
            subprocess.call(VIRSH + ["console", vm["name"]])
            input("\n[detached — press Enter to return to the list] ")

    def action_refresh(self) -> None:
        self.refresh_vms()


if __name__ == "__main__":
    VMApp().run()
