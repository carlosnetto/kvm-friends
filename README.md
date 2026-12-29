# kvm — Virtual Machines for Carlos's Friends

This repo holds the standards and tooling for KVM/libvirt virtual machines
that Carlos hosts for friends. Each VM is a headless Ubuntu Server (no X, no
browser, no SPICE/VNC) that the friend accesses remotely over **Tailscale**.

The repo is host-independent: clone it anywhere on a Linux machine with KVM
and follow the bootstrap in `CLAUDE.md` to reproduce the whole setup. Every
script self-locates from its own path, so nothing here hardcodes where it
lives — set `KVM_FRIENDS` to wherever you clone it (e.g. `export
KVM_FRIENDS=$HOME/kvm-friends` in your shell rc) and every command in this
doc and in `CLAUDE.md` works unchanged. Only recipes and network configs
are versioned — VM disks, cloud-init seeds, console passwords, and the
base image are gitignored and stay local.

## Where this lives, and why

Any bare-metal machine running Ubuntu 24.04 LTS (or a flavour of it) can
host these VMs, and they move between hosts with `move-vm.sh`. The current
hosts run Lubuntu 24.04; a rented dedicated server such as ReliableSite's
works the same way. The hosts so far have been single-disk machines —
e.g. `msa2-01-ord` is one 1.8 TB NVMe with a single root partition — so
the folder (`$KVM_FRIENDS`, e.g. `$HOME/Git/kvm-friends`) and every VM
disk share one volume with the host OS, with no dedicated secondary drive.
The host's desktop, if any, is irrelevant to the VMs, which stay headless.

The trade-offs are accepted, not overlooked:

- **Shared capacity.** Disks are thin-provisioned 256 GB each; check `df -h
  /` before adding another VM or letting one grow large — usage is
  typically a few GB per VM, well under the volume's headroom, but it's
  shared with the host, not a reserved slice.
- **No RAID, no backups.** One disk. If it dies, the VMs (and the host)
  are gone. That's acceptable because a VM is reproducible: `create-vm.sh`
  rebuilds one from scratch in a couple of minutes. Friends should not
  keep the only copy of anything they care about inside their VM — tell
  them so at handoff.

On a host with a second disk, a VM's one big file — its `.qcow2` — can live
there while everything else stays here: pick the **Disk folder** when
creating the VM, or move it later with `k` in `vm-tui.py` (or
`./move-disk.sh`). Have that disk mounted at boot (`/etc/fstab`); a VM whose
disk is not mounted does not start. To move the whole folder instead, follow
"Moving the folder to another disk" in `CLAUDE.md` — never by symlinking,
which leaves the domain XML pointing at a path that does not exist.

## What's in this folder

Versioned (in git):

| File | Purpose |
|---|---|
| `setup-host.sh` | One-time host setup: installs the KVM/libvirt stack (apt) plus uv/Python 3.13 (brew), assuming a virgin machine. Idempotent. |
| `create-vm.sh` | Creates a VM end to end: prompts for name/login/key (optional Tailscale pre-auth key, RAM, disk size, vCPUs, disk folder, network access), builds and boots it, runs the isolation check, sets up Tailscale. |
| `vm-tui.py` | **Interactive console — start this if you don't want to remember commands.** Lists every VM; creates (`n`), starts/stops, edits a shut-off VM's CPU, RAM, balloon and network access (`e`), moves its disk to another folder (`k`), moves it to another host (`m`) and destroys (`d`) them with single keys. Run `./vm-tui.py`; uv builds its environment on first run. |
| `guest-lan.sh` | Run once, `./guest-lan.sh <vm> <login>`: sets up the LAN card inside a VM that got it after it was created. |
| `list-vm.sh` | One-line overview per VM: state, IP, vCPUs, RAM current/max, disk used, network access. Same data as `vm-tui.py`, for scripts and pipes. |
| `destroy-vm.sh` | Destroys a VM and all its files (asks you to retype the name; `--yes` to skip). |
| `move-disk.sh` | Moves a shut-off VM's `.qcow2` to another folder of this host, e.g. a second disk: verified copy (or a rename on the same filesystem), then the domain is redefined. Keeps the old file unless given `--delete-old`; on any failure the VM stays on it. |
| `vm-lib.sh` | Helpers the VM scripts share (where a VM's disk really is, access for libvirt to a disk folder). Not run directly. |
| `move-vm.sh` | Moves a VM to another host: pre-flight on the destination, clean shutdown, stream, sha256 verify, redefine there. Never deletes anything on the source. |
| `harden-host.sh` | Optional host hardening: key-only SSH, ufw default-deny inbound with SSH on Tailscale (when the host runs it) plus everything from the host's own LAN when that LAN is private (a colo box on a public subnet stays Tailscale-only, with the provider's out-of-band console as the fallback). Guests are isolated by `isolate-guest`, not by this. Refuses to run unless the current session is over Tailscale or the private LAN. Idempotent. |
| `setup-network.sh` | Network isolation setup: defines the nwfilter and replaces the default network. Computes this host's own subnet fresh each run. `--derp <ip>` lets guests reach one private Tailscale DERP relay (tcp/443, udp/3478) and nothing else on the LAN; remembered per host, `--no-derp` removes it. With VMs running it updates only the filter, live. |
| `setup-derper.sh` | Optional: a private Tailscale DERP relay on this host, so isolated guests on different hosts relay over the LAN instead of a public relay. systemd service with a tailnet TLS cert (renewed monthly), `--verify-clients`, and ufw opened to `--allow` networks only (default: this host's LAN and its guests). Guests reach it via `setup-network.sh --derp <ip>`. Only useful once the relay is reachable by EVERY peer (router forward + public address in the derpMap): a LAN-only relay strands its guests for peers off the LAN — see CLAUDE.md, "Private DERP relay". |
| `isolate-guest.xml` | libvirt nwfilter applied to every VM's NIC on the NAT network: internet-only egress, no access to the host's local network segment, the host itself, or other VMs. |
| `isolate-guest-host.xml` | The same filter plus one exception, the host itself, for VMs created with host access. |
| `default-net.xml` | The libvirt NAT network with host DNS disabled — VMs get public DNS (1.1.1.1 / 9.9.9.9) via DHCP. |
| `CLAUDE.md` | The operational recipe: host bootstrap, VM creation, memory/CPU policy, handoff, teardown, moves. |
| `HELMCHARTS.md` | Guest-side companion for k3s VMs running Java: memory limits, heap sizing and JVM flags in Helm values. |
| `reliablesite/` | Notes on the API of ReliableSite (a dedicated-server provider; not in use right now, but a valid host) plus a read-only status script (`rs_status.py`). |

Local only (gitignored):

| File | Purpose |
|---|---|
| `noble-server-cloudimg-amd64.img` | Base image: Ubuntu Server 24.04 LTS cloud image (downloaded at bootstrap, checksum-verified). **Never boot or modify this file** — always copy it. |
| `<vm-name>.qcow2` | A VM's disk, here unless another folder was chosen for it (256 GB virtual by default, thin-provisioned — grows with use). VMs get fixed RAM (16 GB by default) and fixed vCPUs (1, 4, or any even count from 8 to 20; 8 by default), both chosen at creation time. The guest always sees all of its RAM. Free-page reporting (the virtio balloon) is off by default; `e` in `vm-tui.py` switches it per VM. |
| `<vm-name>-seed.img` | The VM's cloud-init seed (user, SSH keys, hostname, console password). Only used on first boot. |
| `<vm-name>-console-password.txt` | Password for local serial-console login (not usable over SSH). |

## How a VM is created (summary)

1. Copy the base cloud image to a new `.qcow2` and resize it to 256 GB
   (thin — it starts at ~600 MB on disk).
2. Build a cloud-init seed that creates the friend's user with **both** SSH
   public keys: the friend's and Carlos's (Carlos's is temporary, for setup).
3. `virt-install` with `--import`, `--graphics none`, serial console only,
   NAT network. The VM boots ready in under a minute — no installer runs.
4. The VM's network is **internet-only** (unless you chose otherwise, see
   "Network access" below): a packet filter on its virtual NIC
   blocks all access to the host machine, its local network segment and
   the other VMs. You reach the VM over
   Tailscale; the VM reaches only the outside world.

## Network access

Two switches in the menu, when a VM is created (`n`) or later with the VM shut off (`e`):
**This host** and **LAN address**, each on or off (or, at creation,
`create-vm.sh ... --network <value>`):

| Choice | `--network` | The VM can talk to |
|---|---|---|
| isolated (default) | `isolated` | The internet only. |
| host only | `host` | Also this host, both ways, at the host's address on the VM network (`192.168.122.1`). |
| LAN only | `lan` | Also the host's local network, as one more machine on it: a second network card with an address from the LAN's own DHCP. Not this host. |
| host and LAN | `host+lan` | Both. |

**LAN access gives whoever has the VM the same reach as a machine plugged
into that network. It is for your own VMs, not for a friend's.** No packet
filter applies to that card, so the VM sees the whole LAN, other VM hosts
on it included, and the LAN sees the VM.

- LAN access needs a **wired** host; on Wi-Fi it is refused. Some data
  centres block a second MAC address on a port: the VM then boots normally
  and just gets no LAN address.
- A VM and its own host cannot talk over the LAN card (a limit of macvtap,
  the driver behind it). Choose "host and LAN" if you need both.
- On a host running ufw (`harden-host.sh`), host access also needs one
  firewall rule; `create-vm.sh` prints it.
- The IP shown for a VM is its address on the VM network. The LAN address is
  printed at creation; later, ask the VM: `ip -4 addr`.
- A LAN card added later (`e`) must be set up inside the VM once: start it, then
  `./guest-lan.sh <vm> <login>`. Switched off and on again, the card keeps its address.
- Host access needs `./setup-network.sh` run once on the host; the menu says so.
- The two switches are in the VM's own definition and go with it when it moves. When a VM
  starts from the menu, a LAN card that names another host's interface is put on this host's.

A host set up before this existed needs `./setup-network.sh` once more for
host access; with VMs running it only updates the filters.

## What I need from you (the friend) in advance

1. **Login name** you want inside the VM (lowercase, no spaces).
2. **Your SSH public key** (e.g. the content of `~/.ssh/id_ed25519.pub`).
   Never send the private key.
3. Optionally, a **Tailscale pre-auth key** from your Tailscale admin console
   (Settings → Keys → Generate auth key). With this, the VM joins your
   tailnet automatically on first boot and no manual step is needed.

### Finding (or creating) your SSH public key

On Linux/macOS — and on Windows 10/11 in PowerShell — run:

```bash
cat ~/.ssh/id_ed25519.pub      # or id_rsa.pub on older setups
```

The output is one line starting with `ssh-ed25519 AAAA...` — that whole
line is the public key, safe to send over any channel. If the file doesn't
exist, create a key pair first:

```bash
ssh-keygen -t ed25519          # Enter accepts defaults; passphrase optional
```

The file **without** `.pub` is your private key — never send that one.

## Tailscale setup (the chicken-and-egg solution)

The friend can't reach the VM until it's on their tailnet, but joining the
tailnet needs their approval. Two ways:

- **With pre-auth key (preferred):** cloud-init installs Tailscale and runs
  `tailscale up --auth-key=tskey-...` at first boot. The VM appears in the
  friend's tailnet immediately.
- **Manual:** Tailscale is already installed by the setup script; Carlos
  SSHes in (his temporary key), runs `sudo tailscale up`, and sends the
  friend the login URL it prints. The
  friend approves it in the browser against **their own** Tailscale account.

## Handoff — making the machine truly the friend's

Once Tailscale works and the friend can SSH in:

1. Friend runs `~/REMOVE_TK_SSH_PUB_KEY.sh` — it revokes Carlos's temporary
   key and deletes itself. (Manual way: remove Carlos's line from
   `~/.ssh/authorized_keys`.)
2. Friend runs `passwd` to set their own console password.
3. Optional hardening: `sudo rm /etc/sudoers.d/90-cloud-init-users` so sudo
   requires a password.

SSH password authentication is disabled in all VMs — access is by key only.
Note for friends: the VM runs on Carlos's physical machine, so as hypervisor
admin he can always access the disk/console. That's inherent to hosting.

## Managing VMs (run on the host)

The easy way — an interactive list where you pick a VM and press a key:

```bash
cd "$KVM_FRIENDS"
./vm-tui.py
```

| Key | Does |
|---|---|
| `n` | Create a new VM (form: name, login, SSH key, optional Tailscale key, RAM, vCPUs, disk size, disk folder, network access). |
| `s` | Start the selected VM (this is how you wake a dormant one). |
| `h` | Graceful shutdown — asks the guest to power off cleanly. |
| `f` | Force off. Like pulling the plug; asks for confirmation first. |
| `c` | Attach to the serial console (`Ctrl+]` to detach). |
| `e` | Edit vCPUs, RAM, free-page reporting and network access — shut-off VMs only. |
| `k` | Move the VM's disk (`.qcow2`) to another folder of this host — shut-off VMs only (runs `move-disk.sh`). |
| `m` | Move the VM to another host (runs `move-vm.sh`). |
| `d` | Destroy the VM and its files; asks you to retype the name. |
| `r` | Refresh now (it also refreshes itself every 5 s). |
| `q` | Quit. |

The table refreshes on its own, so after `s` you can watch the state flip to
`running` and an IP appear a few seconds later. Note that `h` only works once
the guest has actually booted — ACPI shutdown sent to a VM that is still
starting is silently discarded, so wait for its IP to show up first (the tool
warns you if you press `h` too early).

Moving a disk by hand, and back:

```bash
./move-disk.sh <vm-name> /mnt/disk2/vms                # keeps the old file
./move-disk.sh <vm-name> /mnt/disk2/vms --delete-old   # deletes it once the copy is verified
./move-disk.sh <vm-name> "$KVM_FRIENDS"                # back to this folder
```

`vm-tui.py` needs [uv](https://docs.astral.sh/uv/), which reads the dependency
block at the top of the script and builds a cached, isolated environment on
first run. Nothing is installed into the system Python. On a new host:
`brew install uv python@3.13` (or the distro equivalent).

The underlying commands, if you prefer typing them:

```bash
virsh --connect qemu:///system list --all           # list VMs
virsh --connect qemu:///system start <vm-name>      # wake a dormant VM
virsh --connect qemu:///system shutdown <vm-name>   # graceful stop
virsh --connect qemu:///system console <vm-name>    # serial console (exit: Ctrl+])
virsh --connect qemu:///system autostart <vm-name>  # start on host boot (see note)

# Destroy a VM completely (irreversible); domblklist says where its disk is:
virsh --connect qemu:///system domblklist <vm-name>
virsh --connect qemu:///system destroy <vm-name>        # force power-off (if running)
virsh --connect qemu:///system undefine <vm-name>       # remove definition
rm <folder of the disk>/<vm-name>.qcow2 \
   "$KVM_FRIENDS"/<vm-name>-seed.img \
   "$KVM_FRIENDS"/<vm-name>-console-password.txt    # delete disk, seed, password
ssh-keygen -R <vm-ip>   # forget its host key, or the next VM reusing the IP
                        # triggers a "HOST IDENTIFICATION CHANGED" warning
```

Autostart is currently **off** for every VM — nothing starts on its own
after a host reboot, by design, so a crash or maintenance reboot doesn't
silently bring VMs back up unattended. Enable it per VM with `virsh
autostart <vm-name>` if you want the opposite.

---

*Process validated on 2026-07-08 with a test VM (created, SSH-verified, and
destroyed).*

## DERP relay: findings (2026-11-04)

**Question.** Guests on different Chicago hosts (a registry VM, a build VM, a test VM) talk only over
Tailscale. Can they get LAN speed between them without breaking guest isolation?

**What Tailscale does today.** Each guest sits behind two NATs (its host's libvirt NAT and the site
router), and `isolate-guest` blocks the LAN, so no direct path forms (`tailscale ping` → `direct
connection not established`). Traffic goes through Tailscale's **public** Chicago relay, `DERP(ord)`.

| Measured | Value |
|---|---|
| Guest → public relay `ord` (`tailscale netcheck`) | ~2.9 ms |
| Guest → private relay on the LAN | 0.4–1.5 ms |
| Guest ↔ guest via `ord` (`tailscale ping`) | ~7 ms |
| Full image build on the Chicago build VM, pushed to the Chicago registry VM via `ord` | 9–10.5 min |
| The same build from a Mac in Brazil | ~22 min |

**Tried: a private DERP relay on the LAN** (`setup-derper.sh`, `setup-network.sh --derp`). The relay
works and guests reach it in under 1.5 ms. Putting its **LAN address** in the tailnet `derpMap` broke
things: traffic to a node goes through that node's **home** relay, a guest homes on the fastest relay
it can reach — the LAN one — and from then on peers off the LAN (the Mac in Brazil; for the registry
VM, every remote box pulling from it) cannot reach that guest. Two guests were unreachable from the
Mac for about ten minutes until the `derpMap` entry was removed. A tailnet subnet route to the LAN
does not help: `tailscaled` dials relays over the plain network, never through the tailnet. Details
in CLAUDE.md, "Private DERP relay".

**Options for later** (each needs the site owner's call against the isolation goal):

1. **Relay reachable from everywhere:** router forward of tcp/443 + udp/3478 to the relay host, the
   site's public address in the `derpMap`. Simplest that works; serves only this tailnet
   (`--verify-clients`).
2. **Direct guest-to-guest over the LAN**, no relay: a STUN-only `derpMap` entry on the LAN (never a
   home, so nothing is stranded) so guests learn a LAN-usable address, plus UDP allowed between the
   hosts' LAN addresses — needs an experiment; or bridged guests with UDP allowed between them only.

**Decision (2026-11-04): stay on the public Chicago relay.** It is ~3 ms from the guests, already a
large gain over Brazil ↔ Chicago, and no isolation exception is needed for it. The private relay is
dropped for now; the scripts stay in this repo for when option 1 or 2 is taken up.
