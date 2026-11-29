# Pi Sandbox

Two sandbox approaches for running `pi-coding-agent`: a Docker sandbox with rolling persistence through `docker commit`, and a persistent Incus sandbox. Both baselines include Ruff.

## Part I — Docker sandbox with rolling persistence

This approach keeps the simplicity and filesystem isolation of a disposable Docker sandbox while preserving tools installed inside the container between runs.

Instead of keeping one long-lived container, every session starts a new container from a rolling image. When Pi exits, the stopped container is committed back to the same image and then removed.

```text
pi-agent:rolling
      |
      | docker run
      v
temporary container
      |
      | Pi installs tools / modifies rootfs
      v
docker commit
      |
      v
pi-agent:rolling (updated)
```

The current project is still mounted from the host at `/workspace`, while Pi state is stored separately in the named volume `pi-home` mounted at `/root/.pi`.

### Dockerfile

```dockerfile
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

# Install base tools
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        git \
        ripgrep \
        curl \
        nano \
        python3 \
        python3-pip \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 24 and update npm
RUN curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install --global npm@latest \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Astral uv
RUN curl -LsSf https://astral.sh/uv/install.sh \
    | env UV_INSTALL_DIR="/usr/local/bin" UV_NO_MODIFY_PATH=1 sh

# Install Ruff globally through uv
RUN UV_TOOL_DIR=/opt/uv-tools \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    uv tool install ruff@latest

# Install Pi coding agent
RUN npm install \
    --global \
    --ignore-scripts \
    @earendil-works/pi-coding-agent

WORKDIR /workspace
CMD ["pi"]
```

The Docker baseline now matches the Incus software stack: Ubuntu 24.04, Node.js 24, current npm, Astral `uv`, Ruff, Python, Git, ripgrep, and Pi coding agent. Ruff is installed globally with `uv tool install ruff@latest`.

### Initial image build

Build the initial rolling image from the Dockerfile:

```powershell
docker build -t pi-agent:rolling .
```

This is needed only for the initial setup or when you intentionally want to rebuild the baseline from the Dockerfile.

### Persistence model

Three kinds of state are handled separately:

```text
Host current directory  -> /workspace   bind mount
Pi state                -> /root/.pi    named volume: pi-home
Container filesystem    -> committed    image: pi-agent:rolling
```

Files under `/workspace` remain on the host. Pi configuration and other state under `/root/.pi` remain in the named volume. Tools installed elsewhere in the container, for example with `apt`, `npm -g`, `pip`, or similar commands, are captured by `docker commit` and become available in the next session.

Docker does not include bind mounts or volume contents in `docker commit`, which is intentional in this setup.

### PowerShell profile function

Add the following function to `profile.ps1`:

```powershell
function pi-sandbox {
    $name = "pi-sandbox-$PID"

    if ($args.Count -gt 0 -and $args[0] -eq "shell") {
        docker run --name $name -it --mount "type=bind,source=$($PWD.Path),target=/workspace" --mount "type=volume,source=pi-home,target=/root/.pi" -w /workspace pi-agent:rolling bash
    }
    else {
        docker run --name $name -it --mount "type=bind,source=$($PWD.Path),target=/workspace" --mount "type=volume,source=pi-home,target=/root/.pi" -w /workspace pi-agent:rolling pi @args
    }

    docker commit $name pi-agent:rolling | Out-Null
    docker rm $name | Out-Null
}
```

Reload the profile:

```powershell
. $PROFILE
```

Then run Pi from any project directory:

```powershell
cd C:\path\to\project
pi-sandbox
```

Arguments are forwarded directly to Pi:

```powershell
pi-sandbox --help
```

To open an interactive Bash shell instead of Pi:

```powershell
pi-sandbox shell
```

The foreground `docker run -it` blocks until Pi exits. The function then commits the container filesystem to `pi-agent:rolling` and removes the stopped container. The next invocation starts from the updated image while mounting the new current directory as `/workspace`.

A container left behind by an interrupted shell can be inspected with:

```powershell
docker ps -a --filter "name=pi-sandbox-"
```

---

## Part II — Persistent Incus sandbox

This setup uses one persistent, unprivileged Incus container for one host user. Pi runs as root inside it, mapped to that user on the host. Each session mounts its current project under `/ws/<name>-<hash>`. Pi configuration, extensions, skills, caches, and installed tools survive between runs. Different projects can run concurrently in the same instance.

> The YAML below targets ARM64 (`aarch64`). On an `x86_64` host, use `architecture: x86_64` and `http://archive.ubuntu.com/ubuntu` as `source.url`.

### 1. Prerequisites

```bash
sudo apt update
sudo apt install -y incus debootstrap snapd zsh python3 util-linux
sudo snap install distrobuilder --classic
```

Run Incus without `sudo`:

```bash
sudo adduser "$USER" incus-admin
```

`incus-admin` grants full control over the Incus daemon. Sign out and sign
in again so it becomes a supplementary group in your normal login session.
Configure the mapping with your normal primary group: a temporary `newgrp
incus-admin` shell changes `id -g` and would bind the instance to the wrong
primary group. `flock`, supplied by `util-linux`, coordinates concurrent
launcher and setup operations.

### 2. `pi-sandbox.yaml`

```yaml
image:
  name: pi-sandbox
  distribution: ubuntu
  release: noble
  description: Pi coding agent sandbox
  architecture: aarch64

source:
  downloader: debootstrap
  url: http://ports.ubuntu.com/ubuntu-ports
  components:
    - main
    - universe

packages:
  manager: apt
  update: true
  cleanup: true

  sets:
    - packages:
        - bash
        - ca-certificates
        - git
        - ripgrep
        - curl
        - nano
        - python3
        - python3-pip
        - python3-venv
        - systemd-resolved
      action: install
      flags:
        - --no-install-recommends

files:
  - path: /etc/systemd/network/10-eth0.network
    generator: dump
    content: |-
      [Match]
      Name=eth0

      [Network]
      DHCP=ipv4
      IPv6AcceptRA=no

actions:
  - trigger: post-packages
    action: |-
      #!/bin/bash
      set -euxo pipefail

      # Configure networking
      systemctl enable systemd-networkd
      systemctl enable systemd-resolved

      rm -f /etc/resolv.conf
      ln -sf ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf

      # Install Node.js 24 and npm
      curl -fsSL https://deb.nodesource.com/setup_24.x | bash -
      apt-get install -y --no-install-recommends nodejs

      # Update npm
      npm install --global npm@latest

      # Install Astral uv
      curl -LsSf https://astral.sh/uv/install.sh \
        | env UV_INSTALL_DIR="/usr/local/bin" UV_NO_MODIFY_PATH=1 sh

      # Install Ruff globally through uv
      UV_TOOL_DIR=/opt/uv-tools \
      UV_TOOL_BIN_DIR=/usr/local/bin \
        uv tool install ruff@latest

      # Install Pi coding agent
      npm install \
        --global \
        --ignore-scripts \
        @earendil-works/pi-coding-agent

      mkdir -p /workspace

      apt-get clean
      rm -rf /var/lib/apt/lists/*

mappings:
  architecture_map: debian
```

### 3. Idempotent build

Save as `build.sh`:

```bash
#!/usr/bin/env bash
set -euo pipefail

IMAGE_ALIAS="pi-sandbox"

incus image alias delete "local:$IMAGE_ALIAS" 2>/dev/null || true

sudo distrobuilder build-incus \
    --type=unified \
    --import-into-incus="$IMAGE_ALIAS" \
    pi-sandbox.yaml
```

Then:

```bash
chmod +x build.sh
./build.sh
```

### 4. Storage

```bash
incus storage show local:pi-storage >/dev/null 2>&1 || \
    incus storage create local:pi-storage dir
```

### 5. Private NAT network

```bash
incus network show local:pi-sandbox-net >/dev/null 2>&1 || \
    incus network create local:pi-sandbox-net \
        ipv4.address=10.240.0.1/24 \
        ipv4.nat=true \
        ipv6.address=none
```

### 6. UFW

If UFW is enabled:

```bash
sudo ufw allow in on pi-sandbox-net to any port 67 proto udp
sudo ufw allow in on pi-sandbox-net to any port 53
sudo ufw route allow in on pi-sandbox-net from 10.240.0.0/24
```

These rules allow DHCP, DNS, and forwarded/NAT traffic to the Internet.

### 7. Persistent instance

Create the instance stopped, using the local Incus daemon:

```bash
incus info local:pi-sandbox >/dev/null 2>&1 || \
    incus init local:pi-sandbox local:pi-sandbox \
        --storage pi-storage \
        --network pi-sandbox-net
```

For an existing instance, follow [Migration](#migration-of-an-existing-instance)
before changing its configuration. The UID/GID mapping belongs to the instance;
changing it requires a stop/start, but no image rebuild. The image architecture
remains unchanged.

### 8. Host files

Create `/etc/pi`, then place your existing credentials, prompt, and settings in
these files before setting their permissions. Do not overwrite working credentials
with empty placeholders.

```bash
sudo install -d -m 700 /etc/pi
sudo chown root:root /etc/pi/auth.json /etc/pi/APPEND_SYSTEM.md /etc/pi/settings.json
sudo chmod 600 /etc/pi/auth.json /etc/pi/APPEND_SYSTEM.md /etc/pi/settings.json
```

### 9. Credential and configuration mounts

For a new, stopped instance, add the following devices. An existing instance can
keep these devices and their current contents.

```bash
incus config device add local:pi-sandbox pi-auth disk \
    source=/etc/pi/auth.json \
    path=/root/.pi/agent/auth.json \
    shift=true

incus config device add local:pi-sandbox pi-append-system-prompt disk \
    source=/etc/pi/APPEND_SYSTEM.md \
    path=/root/.pi/agent/APPEND_SYSTEM.md \
    shift=true

incus config device add local:pi-sandbox pi-settings.json disk \
    source=/etc/pi/settings.json \
    path=/root/.pi/agent/settings.json \
    shift=true
```

These devices keep `shift=true`: host files owned by root remain presented as
root-owned files inside the container. Pi continues to read and update its state
under `/root/.pi/agent`.

Project workspaces use a different mechanism. The launcher adds a temporary
`piw-<name>-<hash>` disk with `shift=false` for each project at `/ws/<name>-<hash>`.
There is no permanent host bind mount at `/workspace`; that directory remains
inside the container for `pi list`.

### 10. Configure the host user

From the repository root, run the setup script as the normal host user who will
run Pi:

```bash
bash pi/configure-incus-user.sh
```

The script targets `local:pi-sandbox`, requires a stopped, unprivileged instance,
and refuses remaining `piw-*` devices or the old `workspace` device. It also
refuses root or `sudo` invocation and conflicting custom mappings.

It configures container UID `0` to map to `id -u` on the host, and container GID
`0` to map to `id -g`. UID and GID are handled separately. Setup validates the
instance configuration. Before mounting a project, the launcher checks the active
mapping through `/proc/self/uid_map` and `/proc/self/gid_map` inside the container.
The mapping remains fixed during sessions for one host user. A changed host
UID or primary GID requires a deliberate stopped-instance reconfiguration.
Setup and launcher share a lifecycle lock at
`${XDG_RUNTIME_DIR:-$HOME/.cache}/pi-incus/instance.lock`; the launcher releases
it while Pi runs, allowing different projects to run concurrently.

If the host uses `/etc/subuid` and `/etc/subgid`, the root account must be allowed
to map these host IDs. When an allocation is missing, the script prints the exact
`sudo usermod --add-subuids ... root` or `--add-subgids ... root` command and exits.
Review and run the reported commands, then run the script again. Existing ranges
must be preserved. An inconsistent host allocation setup must be corrected first.
The script does not edit these host files itself.

Before its first mapping change, the script saves the instance configuration in
`${XDG_STATE_HOME:-$HOME/.local/state}/pi-incus/<timestamp>.<random>/pi-sandbox.yaml`
with private permissions and prints the path. A repeated run with the same
mapping is harmless. Configuration backups contain no copy of the instance
filesystem or bind-mounted host files.

### 11. Install the Zsh launcher

The authoritative launcher is [bash/modules/pi.sh](../bash/modules/pi.sh).
The Incus helper requires Zsh. The old `pi-sandbox` Bash function from earlier
versions of this guide must be removed from your shell startup files.

From the repository root, install the version matching this setup:

```bash
mkdir -p "$HOME/.config/aliases.d"
install -m 644 bash/modules/pi.sh "$HOME/.config/aliases.d/pi.sh"
```

In Zsh, source it for the current session:

```zsh
source "$HOME/.config/aliases.d/pi.sh"
```

The repository's core aliases load this module automatically; see the
[shell configuration guide](../bash/readme.md). Once the matching version is on
`main`, `aliases-install pi` also installs or updates it. Source the updated module
in every open Zsh terminal, or start new terminals before using Pi.

### 12. Usage and concurrent projects

```zsh
cd ~/projects/example
pi
pi --help
pi shell
pi shell -lc 'pwd'
pi list
```

Pi and `pi shell` still run as root inside the unprivileged container. `apt`,
global npm tools, the root home, and persistent extensions remain available.
Files created as root in a project bind mount belong to the mapped host user.
Existing files edited in place keep their owners; replacement files get the
creator's owner. Setgid directories can determine the new file's group.
This setup maps only your UID and primary GID; access through other host groups
or ACL entries may require a separately reviewed mapping.

Different projects can be opened in two terminals at the same time. Both use the
same fixed mapping and share the container's tools, credentials, and mounted
projects. The launcher runs in a Zsh subshell with private traps and lock file
descriptors. Its `EXIT` cleanup removes its workspace and stops the instance after
the last workspace is removed; signal handlers also exit through that cleanup.
It performs no recursive `chown`. A Pi or shell failure retains its exit status;
if the command succeeds and cleanup fails, the launcher returns a failure.

An already-mounted project is rejected. After checking that a leftover mount has
no live session, remove it with:

```zsh
pi force-remove example-a1b2c
```

Use the project ID reported by the launcher, without the `piw-` prefix. Force
removal detaches that workspace and does not repair file ownership. Files left
with unwanted owners by old sessions require a targeted, manual correction;
review mixed ownership before changing anything recursively.

### Migration of an existing instance

Finish every Pi and `pi shell` session first. Inspect the instance and its devices:

```bash
incus info local:pi-sandbox
incus config show local:pi-sandbox --expanded
```

Remove confirmed orphan devices explicitly with
`incus config device remove local:pi-sandbox piw-<project-id>`.
Stop the instance if it is still running, then keep it stopped throughout setup:

```bash
incus stop local:pi-sandbox
```

Skip the stop command if it is already stopped. Before installing the new
launcher, save the existing configuration, launcher, and external state:

```bash
migration_backup="$HOME/pi-incus-backup-$(date +%Y%m%d-%H%M%S)"
install -d -m 700 "$migration_backup"
incus config show local:pi-sandbox > "$migration_backup/pi-sandbox.yaml"
cp -pL "$HOME/.config/aliases.d/pi.sh" "$migration_backup/pi.sh"
sudo tar -C /etc -cpf "$migration_backup/etc-pi.tar" pi
sudo chmod 600 "$migration_backup/etc-pi.tar"
incus snapshot create local:pi-sandbox before-host-user-mapping
printf 'Migration backup: %s\n' "$migration_backup"
```

If the old launcher was installed elsewhere, back up that file instead. The
snapshot preserves the instance filesystem, including tools under `/root` and
`/usr/local`. Host workspaces and `/etc/pi` are separate; the archive above covers
`/etc/pi`. Keep the usual backups for project files. With the `dir` storage driver,
a snapshot can require a full copy of the instance data.

An older installation may still have a permanent device named `workspace` at
`/workspace`. Check its source and path in the expanded configuration above.
If it is the old project or `/tmp` bind mount from this guide, remove it:

```bash
incus config device remove local:pi-sandbox workspace
```

If that device is inherited from a profile, review the profile's users before
changing it; setup refuses the inherited mount too. Keep the `pi-auth`,
`pi-append-system-prompt`, and `pi-settings.json` devices with `shift=true`.

Run `bash pi/configure-incus-user.sh` from the repository root, resolve any
reported host allocation issue, and install/source the matching Zsh module as
shown above. The next launch starts the container with the new mapping. This
migration preserves the existing root home and installed tools.

### Verify ownership before cleanup

Use a temporary host directory. In the first Zsh terminal:

```zsh
test_dir="$(mktemp -d "$HOME/pi-ownership-test.XXXXXX")"
printf 'Host test directory: %s\n' "$test_dir"
cd "$test_dir"
pi shell
```

Inside the container shell:

```bash
id
printf 'first\n' > owner-check.txt
printf 'second\n' >> owner-check.txt
stat -c '%u:%g %n' owner-check.txt
```

Leave that shell open. In a second host terminal, substitute the printed path:

```bash
id -u
id -g
stat -c '%u:%g %n' /path/to/pi-ownership-test/owner-check.txt
```

The container reports `0:0` for a normal test directory. The host must report your
UID and primary GID while the shell is still open. This check verifies that file
ownership is correct at creation time.

Open `pi shell` in another temporary project and repeat the check. Closing one
session should keep the other usable; closing the final session should stop the
instance. Also run Pi itself, ask it to create and edit a disposable file, and
inspect the file on the host while Pi is still running. Check `pi list`, normal
authentication, a settings update, and availability of `uv` and `ruff`. Verify
credential updates when authentication refreshes; avoid printing credential
contents. An interrupted session may leave a device to inspect, but its new files
already have the mapped host owner.

### Rollback

Finish all sessions, remove confirmed leftover project devices, and stop the
instance. Set `migration_backup` to the directory saved above, then restore the
original instance configuration and the matching launcher:

```bash
incus config edit local:pi-sandbox < "$migration_backup/pi-sandbox.yaml"
install -m 644 "$migration_backup/pi.sh" "$HOME/.config/aliases.d/pi.sh"
```

Open a fresh Zsh terminal before launching Pi. Restoring the saved configuration
restores the previous `raw.idmap` value, including an empty value, and the previous
instance devices. The next start applies that mapping. The setup script's own
configuration backup can also be used with `incus config edit` if necessary.

If the instance filesystem itself needs recovery, restore the saved snapshot
while stopped with `incus snapshot restore local:pi-sandbox before-host-user-mapping`.
This discards instance filesystem changes made since the snapshot. Restore
`/etc/pi` from its separate archive only if those files also need recovery; a
snapshot does not restore bind-mounted host files. Keep any new subordinate-ID
allocations unless you have verified that no instance needs them.

### Network verification

```bash
incus start local:pi-sandbox
incus exec local:pi-sandbox -- ip -4 addr show eth0
incus exec local:pi-sandbox -- curl -I https://github.com
```

The container should receive an IPv4 address in `10.240.0.0/24`. Run this check
with the instance initially stopped and stop it afterward if no session is using
it.

### Persistence and security

`/root/.pi/agent`, `/root/.local`, `/usr/local`, and `/opt` remain persistent.
Container root maps to your ordinary host UID/GID. The container must remain
unprivileged; leave `security.privileged` disabled and keep Docker/Incus sockets
outside it. Project paths resolve on the local host because the setup and launcher
explicitly target `local:pi-sandbox`.

Root inside the container retains administrative permissions there. Mapping it
to a real host account gives it that account's identity wherever namespace and
mount boundaries permit access. Concurrent sessions share the instance and can
access each other's mounted projects. Use this setup for one trusted host user.

### Rebuild

Rebuilding the image is separate from changing the user mapping. Recreating the
instance discards its installed tools and internal state unless restored from a
backup. After an intentional recreation, reapply the credential devices, run
`configure-incus-user.sh`, and use the current launcher. Workspace devices are
created per session.

### Implementation references

- [Incus custom ID maps](https://linuxcontainers.org/incus/docs/main/userns-idmap/#custom-idmaps)
- [Incus disk devices and shifting](https://linuxcontainers.org/incus/docs/main/reference/devices_disk/)
- [Incus instance backups](https://linuxcontainers.org/incus/docs/main/howto/instances_backup/)
- [Ruff installation](https://docs.astral.sh/ruff/installation/)
- [uv tool installation](https://docs.astral.sh/uv/guides/tools/)
