#!/usr/bin/env bash
# Idempotent bring-up of the Imbue Studio desktop app on Linux, run from source
# against production. Covers a plain Debian/Ubuntu machine, an Ubuntu/Debian
# WSL2 distro (auto-detected; see docs/wsl.md), and a Raspberry Pi 5 turned
# into an always-on host (--raspberry-pi; see docs/raspberry-pi.md).
#
# Two ways to run it:
#
#   From an existing checkout -- uses that checkout, clones nothing:
#     apps/minds/scripts/install-linux.sh
#
#   Curl-piped bootstrap -- clones the public repo to --install-dir:
#     curl -fsSL https://raw.githubusercontent.com/imbue-ai/mngr/main/apps/minds/scripts/install-linux.sh | bash
#
# Everything the script touches is on the public mirror; it needs no Imbue
# account, credentials, or private tooling.
#
# Flags (curl-piped: `bash -s -- <flags>`):
#   --version REF      `latest` resolves the newest public minds-v* tag; any
#                      other value is a git ref to check out. Without it an
#                      existing checkout is left exactly as it is, and a fresh
#                      clone lands on main.
#   --install-dir DIR  Where to clone when there is no checkout (default ~/mngr;
#                      a relative path is resolved against the current directory).
#   --non-interactive  Never prompt. Privileged steps that are not already done
#                      print their exact command and exit 1; the $HOME toolchain
#                      installs and a fresh clone proceed.
#   --yes              Answer yes to every prompt (privileged steps run).
#   --skip-docker      Skip the Docker CE install and daemon check (not with
#                      --raspberry-pi, whose setup registers runsc with Docker).
#   --no-launch        Set everything up but do not start the app.
#   --raspberry-pi     Raspberry Pi 5 always-on host: Docker CE, gVisor runsc, the
#                      kernel + boot changes it needs, desktop autologin, wayvnc,
#                      and menu/autostart entries.
#
# Install policy: the $HOME toolchain (uv, nvm, the pinned Node, the pinned
# pnpm) installs after one confirmation, and a fresh clone asks before it
# lands in --install-dir (neither asks under --non-interactive); the
# checkout's venv and node_modules are synced on every run. Anything needing
# sudo (apt packages, Docker CE, docker group membership, systemd lingering,
# the AppArmor profile Electron's sandbox needs on Ubuntu 24.04 and later, the
# Pi boot/kernel/desktop changes) prompts with the exact command first.
set -euo pipefail

MNGR_REPO_URL="https://github.com/imbue-ai/mngr.git"
NVM_VERSION="v0.40.3"
# The checkout's [tool.uv] required-version refuses any older uv.
UV_VERSION="0.13.4"
# Same gVisor release the mngr_vps host setup pins (PINNED_GVISOR_RELEASE);
# apps/minds/scripts/build_test.py checks the two agree.
GVISOR_RELEASE="20261102"
# Debian's docker.io is 20.10; mngr's isolated host volumes need Engine >= 25.
MIN_DOCKER_MAJOR=25
# Workspace images are what fill a disk; the checkout, its venv, node_modules
# and the bundled binaries fit in a few GB, so --skip-docker needs far less.
MIN_FREE_DISK_GB=20
MIN_FREE_DISK_GB_WITHOUT_DOCKER=5
LAUNCHER="$HOME/.local/bin/studio-desktop"
# The launcher path as one shell word, for the places that hand it to a shell
# as part of a command string rather than as an argument.
LAUNCHER_WORD="$(printf '%q' "$LAUNCHER")"
# Not $USER: login shells set it, but `docker run`, some `ssh host cmd` setups
# and systemd units do not, and `set -u` would abort on the first expansion.
CURRENT_USER="$(id -un)"

VERSION=""
INSTALL_DIR="$HOME/mngr"
IS_NON_INTERACTIVE=0
IS_YES=0
IS_SKIP_DOCKER=0
IS_LAUNCH=1
IS_RASPBERRY_PI=0

while [ $# -gt 0 ]; do
    case "$1" in
        --version) VERSION="$2"; shift 2 ;;
        --install-dir) INSTALL_DIR="$2"; shift 2 ;;
        --non-interactive) IS_NON_INTERACTIVE=1; shift ;;
        --yes) IS_YES=1; shift ;;
        --skip-docker) IS_SKIP_DOCKER=1; shift ;;
        --no-launch) IS_LAUNCH=0; shift ;;
        --raspberry-pi) IS_RASPBERRY_PI=1; shift ;;
        *) echo "error: unknown flag: $1" >&2; exit 2 ;;
    esac
done
if [ "$IS_NON_INTERACTIVE" = 1 ] && [ "$IS_YES" = 1 ]; then
    echo "error: --non-interactive and --yes are mutually exclusive (--yes already never prompts)" >&2
    exit 2
fi
if [ "$IS_RASPBERRY_PI" = 1 ] && [ "$IS_SKIP_DOCKER" = 1 ]; then
    echo "error: --raspberry-pi and --skip-docker are mutually exclusive (the Pi setup registers runsc with Docker)" >&2
    exit 2
fi
# The launcher and the desktop entry embed this path and run from other
# directories, so a relative --install-dir has to be pinned down here.
INSTALL_DIR="$(realpath -m "$INSTALL_DIR")"

CURRENT_STEP=""
step() { CURRENT_STEP="$*"; printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
skip() { printf '\033[2m    (already done: %s)\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31merror: %s\033[0m\n' "$*" >&2; exit 1; }

# A command that is not one of the script's own checks failed, and set -e is
# about to stop the script with only that tool's output on screen: say which
# step it was and that re-running is safe. errtrace carries the trap into
# functions (run_privileged's sudo). It reaches command substitutions and
# subshells too, where it does nothing: they report to the shell that started
# them, which says it once, and they carry on exactly as they would without it.
on_step_failure() {
    local status=$?
    if [ "$BASH_SUBSHELL" -gt 0 ]; then return; fi
    trap - ERR
    printf '\n\033[1;31merror: %s failed (its output is above). Fix what it reports, then re-run this script -- steps that are already done are skipped.\033[0m\n' "${CURRENT_STEP:-The install}" >&2
    exit "$status"
}
trap on_step_failure ERR
set -o errtrace

# Ask a yes/no question on the terminal. Under --yes the answer is yes; under
# --non-interactive the answer is no. Reads from /dev/tty so it works when the
# script itself arrives on stdin (curl | bash).
confirm() {
    local question="$1"
    if [ "$IS_YES" = 1 ]; then return 0; fi
    if [ "$IS_NON_INTERACTIVE" = 1 ]; then return 1; fi
    # `test -r /dev/tty` only checks the device node's permission bits, which
    # pass even with no controlling terminal; opening it is the real check.
    if ! { : < /dev/tty; } 2>/dev/null; then
        die "no terminal to prompt on; re-run with --yes (run every step) or --non-interactive"
    fi
    local answer
    printf '%s [Y/n] ' "$question" > /dev/tty
    read -r answer < /dev/tty
    case "$answer" in
        ""|y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

# Run a privileged command after showing it. Under --non-interactive an
# undone step is an error that names the command, so the user can run it by
# hand and re-run the script.
run_privileged() {
    local description="$1"
    shift
    printf '    %s needs sudo:\n      sudo' "$description"
    printf ' %q' "$@"
    printf '\n'
    if [ "$IS_NON_INTERACTIVE" = 1 ]; then
        die "$description is not done and --non-interactive forbids prompting. Run the command above, then re-run."
    fi
    if ! confirm "    Run it now?"; then
        die "$description was declined. Run the command above, then re-run."
    fi
    sudo "$@"
}

# Same as run_privileged, for a command that needs a root shell (pipes,
# redirections). The command is passed as one string.
run_privileged_shell() {
    local description="$1"
    local command_text="$2"
    printf '    %s needs sudo:\n      sudo sh -c %q\n' "$description" "$command_text"
    if [ "$IS_NON_INTERACTIVE" = 1 ]; then
        die "$description is not done and --non-interactive forbids prompting. Run the command above, then re-run."
    fi
    if ! confirm "    Run it now?"; then
        die "$description was declined. Run the command above, then re-run."
    fi
    sudo sh -c "$command_text"
}

# preflight
step "Preflight checks"

if [ "$(id -u)" = "0" ]; then
    die "run this as your normal user, not root -- the script uses sudo where needed"
fi
if [ "$(uname -s)" != "Linux" ]; then
    die "this script sets up Imbue Studio on Linux; see apps/minds/docs/dev-setup.md for macOS"
fi
if ! command -v apt-get >/dev/null 2>&1; then
    die "this script supports Debian/Ubuntu (apt-get not found)"
fi

IS_WSL=0
if grep -qi microsoft /proc/version 2>/dev/null; then
    IS_WSL=1
    if ! uname -r | grep -qi 'WSL2\|microsoft-standard'; then
        die "this looks like WSL1. Imbue Studio needs WSL2 (Docker and systemd require the real kernel).
Fix from Windows:  wsl --set-version ${WSL_DISTRO_NAME:-<distro>} 2"
    fi
    if [ "$(ps -p 1 -o comm=)" != "systemd" ]; then
        if [ ! -e /etc/wsl.conf ]; then
            run_privileged_shell "Enabling systemd in /etc/wsl.conf (required for Docker)" \
                "printf '[boot]\nsystemd=true\n' > /etc/wsl.conf"
            die "systemd enabled, but the distro must restart for it to take effect.
From Windows run:  wsl --shutdown
Then re-run this script."
        fi
        die "PID 1 is not systemd and /etc/wsl.conf already exists.
Add the following to /etc/wsl.conf, then run 'wsl --shutdown' from Windows and re-run:
[boot]
systemd=true"
    fi
    case "$INSTALL_DIR" in
        /mnt/*) die "--install-dir must be inside the Linux filesystem (e.g. ~/mngr), not under /mnt/ -- the Windows filesystem breaks git line endings and is drastically slower" ;;
        *) : ;;
    esac
    if [ "$IS_SKIP_DOCKER" != 1 ] && command -v docker >/dev/null 2>&1; then
        case "$(readlink -f "$(command -v docker)")" in
            *docker-desktop*) die "this distro's docker comes from Docker Desktop's WSL integration, which Imbue Studio has not been verified against (and which cannot register alternative runtimes).
Either disable Docker Desktop's integration for this distro (Docker Desktop -> Settings -> Resources -> WSL integration) so this script can install Docker CE, or use a separate distro." ;;
            *) : ;;
        esac
    fi
fi

if [ "$IS_RASPBERRY_PI" = 1 ]; then
    if [ ! -f /boot/firmware/kernel8.img ]; then
        die "/boot/firmware/kernel8.img is missing; gVisor needs the 4K-page kernel (is this 64-bit Raspberry Pi OS?)"
    fi
    if ! command -v raspi-config >/dev/null 2>&1; then
        die "raspi-config not found; --raspberry-pi expects Raspberry Pi OS"
    fi
fi

# apt packages
step "System packages (base tools + Electron runtime libraries)"

# Installs the first available candidate for each |-separated group, so Ubuntu
# 24.04's t64-suffixed library names and Debian's plain ones both resolve.
apt_groups=(
    git tmux jq curl rsync ca-certificates build-essential openssh-client
    "libgtk-3-0t64|libgtk-3-0"
    libnss3
    "libasound2t64|libasound2"
    "libatk-bridge2.0-0t64|libatk-bridge2.0-0"
    libgbm1
)
if [ "$IS_RASPBERRY_PI" = 1 ]; then
    # grim takes Wayland screenshots for the Pi's remote-desktop workflow.
    apt_groups+=(grim)
fi
if [ "$IS_WSL" = 1 ]; then
    # xdg-open is how the app opens links (see register_windows_browser_handler).
    apt_groups+=(xdg-utils)
fi
missing_packages=()
for group in "${apt_groups[@]}"; do
    IFS='|' read -ra candidates <<< "$group"
    is_group_installed=0
    for candidate in "${candidates[@]}"; do
        if [ "$(dpkg-query -W -f='${Status}' "$candidate" 2>/dev/null || true)" = "install ok installed" ]; then
            is_group_installed=1
            break
        fi
    done
    if [ "$is_group_installed" = 0 ]; then
        missing_packages+=("$group")
    fi
done
if [ "${#missing_packages[@]}" = 0 ]; then
    skip "all packages installed"
else
    # Resolve each missing group to whichever candidate this distro carries.
    # Needs the package lists, so it runs as part of the privileged command.
    # shellcheck disable=SC2016  # a script for the root shell, expanded there
    resolve_script='
        set -e
        apt-get update -qq
        chosen=""
        for group in "$@"; do
            found=""
            for candidate in $(printf "%s" "$group" | tr "|" " "); do
                if apt-cache show "$candidate" >/dev/null 2>&1; then found="$candidate"; break; fi
            done
            if [ -z "$found" ]; then echo "error: none of the package candidates $group exist in this apt archive" >&2; exit 1; fi
            chosen="$chosen $found"
        done
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $chosen
    '
    run_privileged "Installing ${missing_packages[*]}" sh -c "$resolve_script" sh "${missing_packages[@]}"
fi

# checkout
# Run from inside a checkout, use it (BASH_SOURCE is empty when piped in).
CHECKOUT=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    if [ -f "$script_dir/../.nvmrc" ] && [ -f "$script_dir/../../../pyproject.toml" ]; then
        CHECKOUT="$(cd "$script_dir/../../.." && pwd)"
    fi
fi
if [ -z "$CHECKOUT" ] && [ -f "$INSTALL_DIR/apps/minds/.nvmrc" ]; then
    CHECKOUT="$INSTALL_DIR"
fi

step "Free disk space"
# The clone, the venv and node_modules all land under the checkout; measure
# its filesystem. A fresh --install-dir may not exist yet (git creates the
# leading directories), so walk up to its nearest existing ancestor.
disk_check_dir="${CHECKOUT:-$INSTALL_DIR}"
while [ ! -d "$disk_check_dir" ]; do
    disk_check_dir="$(dirname "$disk_check_dir")"
done
available_kb=$(df -Pk "$disk_check_dir" | awk 'NR==2 {print $4}')
min_free_gb="$MIN_FREE_DISK_GB"
if [ "$IS_SKIP_DOCKER" = 1 ]; then
    min_free_gb="$MIN_FREE_DISK_GB_WITHOUT_DOCKER"
fi
if [ "$available_kb" -lt $((min_free_gb * 1024 * 1024)) ]; then
    die "less than ${min_free_gb}GB free on the filesystem holding $disk_check_dir ($((available_kb / 1024 / 1024))GB available). Free up disk space first."
fi

if [ "$VERSION" = "latest" ]; then
    step "Resolving the latest Imbue Studio release tag"
    # grep -v exits 1 when there are no tags at all.
    VERSION=$(git ls-remote --tags "$MNGR_REPO_URL" 'minds-v*' | awk -F/ '{print $NF}' | grep -v '\^{}' | sort -V | tail -1 || true)
    [ -n "$VERSION" ] || die "could not resolve the latest minds-v* tag from $MNGR_REPO_URL"
    echo "    latest release: $VERSION"
fi

if [ -z "$CHECKOUT" ]; then
    step "Cloning mngr (${VERSION:-main}) to $INSTALL_DIR"
    if [ "$IS_NON_INTERACTIVE" != 1 ] && ! confirm "    Clone into $INSTALL_DIR?"; then
        die "clone declined; pass --install-dir to choose another location"
    fi
    git clone -q "$MNGR_REPO_URL" "$INSTALL_DIR"
    if [ -n "$VERSION" ]; then
        git -C "$INSTALL_DIR" checkout -q "$VERSION"
    fi
    CHECKOUT="$INSTALL_DIR"
elif [ -n "$VERSION" ]; then
    step "Checking out $VERSION in $CHECKOUT"
    if [ -n "$(git -C "$CHECKOUT" status --porcelain)" ]; then
        die "the checkout at $CHECKOUT has uncommitted changes; commit or stash them before --version"
    fi
    git -C "$CHECKOUT" fetch -q --tags origin
    git -C "$CHECKOUT" checkout -q "$VERSION"
    if git -C "$CHECKOUT" symbolic-ref -q HEAD >/dev/null; then
        git -C "$CHECKOUT" pull -q --ff-only origin "$VERSION"
    fi
else
    step "Using the checkout at $CHECKOUT"
fi

NODE_VERSION="$(tr -d '[:space:]' < "$CHECKOUT/apps/minds/.nvmrc")"

# docker
if [ "$IS_SKIP_DOCKER" = 1 ]; then
    step "Skipping Docker (--skip-docker)"
else
    step "Docker Engine"
    if command -v docker >/dev/null 2>&1; then
        docker_major="$(docker --version 2>/dev/null | sed -n 's/^Docker version \([0-9]*\).*/\1/p' || true)"
        if [ -z "$docker_major" ] || [ "$docker_major" -lt "$MIN_DOCKER_MAJOR" ]; then
            die "docker $(docker --version 2>/dev/null || echo '(unknown version)') is older than ${MIN_DOCKER_MAJOR}.x; mngr's isolated host volumes need Engine >= ${MIN_DOCKER_MAJOR}.
Remove the distro package and install Docker CE:  curl -fsSL https://get.docker.com | sudo sh"
        fi
        skip "docker is installed ($(docker --version))"
    else
        run_privileged_shell "Installing Docker CE (via get.docker.com)" "curl -fsSL https://get.docker.com | sh"
    fi
    if command -v systemctl >/dev/null 2>&1 && ! systemctl is-enabled --quiet docker 2>/dev/null; then
        run_privileged "Enabling the docker service" systemctl enable --now docker
    fi
    if id -nG "$CURRENT_USER" | grep -qw docker; then
        skip "$CURRENT_USER is in the docker group"
    else
        run_privileged "Adding $CURRENT_USER to the docker group" usermod -aG docker "$CURRENT_USER"
        echo "    (group membership applies to new logins; this run uses 'sg docker' to launch)"
    fi
    if ! sg docker -c 'docker info >/dev/null 2>&1'; then
        die "the docker daemon is not reachable as $CURRENT_USER. Check 'sudo systemctl status docker', then log out and back in (or run 'newgrp docker') so the docker group applies, and re-run."
    fi
fi

# raspberry pi
IS_REBOOT_NEEDED=0
if [ "$IS_RASPBERRY_PI" = 1 ]; then
    step "Raspberry Pi: gVisor runsc, registered the way the mngr_vps host setup registers it"
    installed_runsc="$(command -v runsc || true)"
    if [ -n "$installed_runsc" ] && [ "$installed_runsc" != /usr/local/bin/runsc ]; then
        skip "runsc is installed at $installed_runsc"
    elif /usr/local/bin/runsc --version 2>/dev/null | grep -q "^runsc version release-${GVISOR_RELEASE}\."; then
        skip "runsc ${GVISOR_RELEASE} is installed"
    else
        # The release tarball carries runsc, its containerd shim and the
        # gvisor-bin/ sidecars runsc runs, which must sit next to it.
        gvisor_script="
            set -e
            command -v zstd >/dev/null 2>&1 || { apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y zstd; }
            url=https://storage.googleapis.com/gvisor/releases/release/${GVISOR_RELEASE}/\$(uname -m)
            tmp=\$(mktemp -d /usr/local/.gvisor.XXXXXX)
            set +e
            (
                set -e
                cd \"\$tmp\"
                curl -fsSL --retry 8 --retry-delay 15 --retry-connrefused -o gvisor.tar.zstd \"\$url/gvisor.tar.zstd\"
                curl -fsSL --retry 8 --retry-delay 15 --retry-connrefused -o gvisor.tar.zstd.sha512 \"\$url/gvisor.tar.zstd.sha512\"
                sha512sum -c gvisor.tar.zstd.sha512
                zstd -dq -o gvisor.tar gvisor.tar.zstd
                mkdir release
                tar -xf gvisor.tar -C release
                chmod -R a+rX release
                if [ -d /usr/local/bin/gvisor-bin ]; then mv /usr/local/bin/gvisor-bin previous-gvisor-bin; fi
                mv release/gvisor-bin /usr/local/bin/gvisor-bin
                mv -f release/containerd-shim-runsc-v1 release/runsc /usr/local/bin/
            )
            status=\$?
            rm -rf \"\$tmp\"
            exit \"\$status\"
        "
        run_privileged_shell "Installing gVisor runsc ${GVISOR_RELEASE}" "$gvisor_script"
    fi
    if grep -q -- '--overlay2=none' /etc/docker/daemon.json 2>/dev/null; then
        skip "runsc is registered with Docker"
    else
        # Register whichever runsc the skip check found (gVisor's apt package
        # puts it in /usr/bin); the fallback is where the install above lands it.
        runsc_path="$(command -v runsc || echo /usr/local/bin/runsc)"
        run_privileged_shell "Registering runsc with Docker (--overlay2=none)" \
            "$runsc_path install -- --overlay2=none && systemctl restart docker"
    fi

    step "Raspberry Pi: kernel settings gVisor needs (memory cgroup, 4K pages)"
    cmdline=/boot/firmware/cmdline.txt
    if grep -q 'cgroup_enable=memory' "$cmdline"; then
        skip "memory cgroup enabled in $cmdline"
    else
        run_privileged "Enabling the memory cgroup controller in $cmdline" \
            sed -i '1 s/$/ cgroup_enable=cpuset cgroup_enable=memory cgroup_memory=1/' "$cmdline"
        IS_REBOOT_NEEDED=1
    fi
    config=/boot/firmware/config.txt
    if grep -q '^kernel=kernel8.img' "$config"; then
        skip "4K-page kernel selected in $config"
    else
        # [all] ends whatever model filter section precedes it, so the override
        # applies regardless of how config.txt currently ends.
        run_privileged_shell "Selecting the 4K-page kernel8.img in $config" \
            "printf '\n[all]\n# 4K-page kernel: gVisor (runsc) needs 4K pages; the default kernel_2712.img uses 16K pages.\nkernel=kernel8.img\n' >> $config"
        IS_REBOOT_NEEDED=1
    fi

    step "Raspberry Pi: boot to the desktop with autologin and serve it over wayvnc"
    # A stock desktop image already boots to lightdm, so the target and the
    # display manager alone do not tell whether this step has run: the
    # autologin user (what raspi-config B4 writes) and wayvnc are checked too.
    is_pi_desktop_configured() {
        [ "$(systemctl get-default)" = "graphical.target" ] \
            && systemctl is-enabled --quiet lightdm.service \
            && grep -q "^autologin-user=$CURRENT_USER\$" /etc/lightdm/lightdm.conf 2>/dev/null \
            && systemctl is-enabled --quiet wayvnc.service
    }
    if is_pi_desktop_configured; then
        skip "desktop autologin and wayvnc configured"
    else
        # raspi-config only switches the default target; a headless install may
        # have the display manager itself disabled. RealVNC's X11 service cannot
        # capture a Wayland session, so wayvnc replaces it.
        run_privileged_shell "Configuring desktop autologin + wayvnc" \
            "raspi-config nonint do_boot_behaviour B4 && systemctl enable lightdm.service && (systemctl disable --now vncserver-x11-serviced.service 2>/dev/null || true) && systemctl enable wayvnc.service"
        IS_REBOOT_NEEDED=1
    fi
fi

# lingering (WSL)
if [ "$IS_WSL" = 1 ]; then
    step "Systemd lingering for $CURRENT_USER (WSL)"
    # WSL tears the distro down shortly after the last session exits; a
    # lingering user session keeps the app's background daemons alive.
    if [ "$(loginctl show-user "$CURRENT_USER" -p Linger --value 2>/dev/null)" = "yes" ]; then
        skip "lingering enabled for $CURRENT_USER"
    else
        run_privileged "Enabling systemd lingering for $CURRENT_USER" loginctl enable-linger "$CURRENT_USER"
    fi
fi

# $HOME toolchain
step "Toolchain under \$HOME: uv, nvm, Node ${NODE_VERSION}, pnpm"
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$HOME/.local/bin"
export NVM_DIR="$HOME/.nvm"

# Asked once, the first time a toolchain install is actually needed; the
# answer covers the rest of the run.
IS_TOOLCHAIN_CONFIRMED=0
confirm_toolchain_install() {
    if [ "$IS_TOOLCHAIN_CONFIRMED" = 1 ]; then return 0; fi
    if [ "$IS_NON_INTERACTIVE" != 1 ] && ! confirm "    Install what is missing under $HOME (uv, nvm, Node ${NODE_VERSION}, pnpm)?"; then
        die "toolchain install declined. Install uv (https://docs.astral.sh/uv/) and nvm (https://github.com/nvm-sh/nvm), then re-run."
    fi
    IS_TOOLCHAIN_CONFIRMED=1
}

is_uv_current() {
    command -v uv >/dev/null 2>&1 || return 1
    printf '%s\n%s\n' "$UV_VERSION" "$(uv --version | awk '{print $2}')" | sort -C -V
}
if is_uv_current; then
    skip "uv is installed ($(uv --version))"
else
    confirm_toolchain_install
    echo "    Installing uv ${UV_VERSION} into ~/.local/bin"
    curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" | sh
    hash -r
    is_uv_current || die "the uv on PATH ($(command -v uv)) is still older than ${UV_VERSION} after installing it into ~/.local/bin"
fi

if [ -s "$NVM_DIR/nvm.sh" ]; then
    skip "nvm is installed"
else
    confirm_toolchain_install
    echo "    Installing nvm ${NVM_VERSION}"
    curl -fsSL "https://raw.githubusercontent.com/nvm-sh/nvm/${NVM_VERSION}/install.sh" | PROFILE=/dev/null bash
fi
# nvm.sh references unbound variables.
set +u
# shellcheck disable=SC1091
. "$NVM_DIR/nvm.sh"
if nvm ls "$NODE_VERSION" >/dev/null 2>&1; then
    skip "node ${NODE_VERSION} is installed"
else
    confirm_toolchain_install
    echo "    Installing node ${NODE_VERSION} (pinned by apps/minds/.nvmrc)"
    nvm install "$NODE_VERSION"
fi
nvm use "$NODE_VERSION" >/dev/null
set -u

PNPM_VERSION="$(node -p "require('$CHECKOUT/apps/minds/package.json').engines.pnpm")"
if [ -z "$PNPM_VERSION" ] || [ "$PNPM_VERSION" = "undefined" ]; then
    die "no engines.pnpm pin in $CHECKOUT/apps/minds/package.json"
fi
# Checked from apps/minds: pnpm self-switches to the nearest package.json's
# pin, so a check from elsewhere can report an unrelated version.
if [ "$(cd "$CHECKOUT/apps/minds" && pnpm --version 2>/dev/null || true)" = "$PNPM_VERSION" ]; then
    skip "pnpm ${PNPM_VERSION} is installed"
else
    confirm_toolchain_install
    echo "    Installing pnpm ${PNPM_VERSION} (pinned by apps/minds/package.json)"
    npm install -g "pnpm@${PNPM_VERSION}" >/dev/null
fi

# build the checkout
step "Python workspace (uv sync --all-packages)"
(cd "$CHECKOUT" && uv sync -q --all-packages)

step "Electron app dependencies (pnpm install)"
# Playwright's browsers are only for the e2e suite.
(cd "$CHECKOUT/apps/minds" && PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 pnpm install --frozen-lockfile --reporter=silent)

step "Bundled binaries and the UI bundle (as 'pnpm start' does before every launch)"
# 'pnpm start' also builds the doorway (scripts/ensure-doorway.js), which is
# left to the launch: a checkout of an earlier ref has no such script.
(cd "$CHECKOUT/apps/minds" && node scripts/ensure-binaries.js && pnpm run build:ui)

# sandbox
step "Chromium's sandbox for the checkout's Electron"
# Ubuntu 24.04 and later deny user namespaces to a program with no AppArmor
# profile, and Electron aborts at launch when it can make none. The profile is
# matched by the binary's path, so it is installed before the first launch
# downloads the binary.
ELECTRON_SANDBOX_TOOL="$CHECKOUT/apps/minds/scripts/electron-sandbox.sh"
if [ ! -x "$ELECTRON_SANDBOX_TOOL" ]; then
    skip "this checkout is from before the sandbox setup"
elif "$ELECTRON_SANDBOX_TOOL" status 2>/dev/null; then
    skip "Electron can sandbox its processes here"
else
    command -v apparmor_parser >/dev/null 2>&1 \
        || die "this system denies user namespaces to unprofiled programs, and apparmor_parser is not installed to load a profile (sudo apt-get install apparmor)"
    sandbox_profile_path="$("$ELECTRON_SANDBOX_TOOL" profile-path)"
    sandbox_profile_staged="$(mktemp)"
    "$ELECTRON_SANDBOX_TOOL" profile-text > "$sandbox_profile_staged"
    run_privileged_shell "Installing the AppArmor profile that lets this checkout's Electron sandbox itself" \
        "install -m 0644 $(printf '%q' "$sandbox_profile_staged") $(printf '%q' "$sandbox_profile_path") && apparmor_parser -r $(printf '%q' "$sandbox_profile_path")"
    rm -f "$sandbox_profile_staged"
fi

# launcher
step "Launcher: $LAUNCHER"
build_timeout_export=""
if [ "$IS_RASPBERRY_PI" = 1 ]; then
    # The first workspace image build on a Pi runs well past mngr's default
    # 600s docker build timeout.
    build_timeout_export='export MNGR__PROVIDERS__DOCKER__BUILD_TIMEOUT_SECONDS=3600
'
fi
cat > "$LAUNCHER" <<LAUNCHER_SCRIPT
#!/usr/bin/env bash
# Generated by apps/minds/scripts/install-linux.sh -- launches the Imbue
# Studio desktop app from the source checkout, against production. Re-run the
# installer to update the checkout or change flags.
set -euo pipefail
export PATH="\$HOME/.local/bin:\$PATH"
${build_timeout_export}exec "${CHECKOUT}/apps/minds/scripts/start-desktop.sh"
LAUNCHER_SCRIPT
chmod +x "$LAUNCHER"

if [ "$IS_RASPBERRY_PI" = 1 ]; then
    step "Raspberry Pi: menu entry and autostart on login"
    mkdir -p "$HOME/.local/share/applications" "$HOME/.config/autostart"
    cat > "$HOME/.local/share/applications/minds.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Imbue Studio
Comment=Imbue Studio desktop client (from source)
Exec="$LAUNCHER"
Icon=$CHECKOUT/apps/minds/electron/assets/icon-linux.png
Terminal=false
Categories=Development;
DESKTOP
    cp "$HOME/.local/share/applications/minds.desktop" "$HOME/.config/autostart/minds.desktop"
fi

# The app opens links with xdg-open, and a stock WSL distro has no browser for
# it to find, so this hands http(s) links to the Windows default browser.
# rundll32 takes the URL as one argument, unlike `cmd.exe /c start` (which
# splits on &) or explorer.exe (which mishandles query strings).
register_windows_browser_handler() {
    step "Opening links in the Windows default browser"
    local rundll32_path
    rundll32_path="$(command -v rundll32.exe || true)"
    if [ -z "$rundll32_path" ]; then
        echo "    (rundll32.exe is not on PATH -- is appendWindowsPath off in /etc/wsl.conf? Links and sign-ins will not open a browser)"
        return 0
    fi
    local entry="imbue-studio-windows-browser.desktop"
    # xdg-mime reports any entry claiming a scheme as its handler, explicit
    # choice or not. A browser installed in the distro keeps both schemes, and
    # the entry is not written alongside it to compete for them.
    local other_handler="" is_claimed=1 scheme current_handler
    for scheme in http https; do
        current_handler="$(xdg-mime query default "x-scheme-handler/$scheme" || true)"
        if [ "$current_handler" != "$entry" ]; then
            is_claimed=0
            if [ -n "$current_handler" ]; then
                other_handler="$current_handler"
            fi
        fi
    done
    if [ -n "$other_handler" ]; then
        echo "    (keeping $other_handler, the browser already installed in this distro)"
        return 0
    fi
    if [ "$is_claimed" = 1 ]; then
        skip "links open in the Windows default browser"
        return 0
    fi
    local applications_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    mkdir -p "$applications_dir"
    # xdg-open runs Exec's first word through `which` without honoring quotes,
    # so Exec names rundll32 directly: its path has no spaces, unlike $HOME's may.
    cat > "$applications_dir/$entry" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Windows default browser
Comment=Opens links in the Windows default browser (written by Imbue Studio's installer)
Exec=$rundll32_path url.dll,FileProtocolHandler %u
NoDisplay=true
MimeType=x-scheme-handler/http;x-scheme-handler/https;
DESKTOP
    xdg-mime default "$entry" x-scheme-handler/http x-scheme-handler/https
    echo "    links now open in the Windows default browser"
}

if [ "$IS_WSL" = 1 ]; then
    register_windows_browser_handler

    if command -v powershell.exe >/dev/null 2>&1 && [ -n "${WSL_DISTRO_NAME:-}" ]; then
        step "Creating the 'Imbue Studio (WSL)' shortcut on the Windows desktop"
        powershell.exe -NoProfile -NonInteractive -Command "
            \$desktop = [Environment]::GetFolderPath('Desktop')
            \$ws = New-Object -ComObject WScript.Shell
            \$sc = \$ws.CreateShortcut(\"\$desktop\\Imbue Studio (WSL).lnk\")
            \$sc.TargetPath = 'C:\\Windows\\System32\\wsl.exe'
            \$sc.Arguments = '-d $WSL_DISTRO_NAME -- bash -lc \"$LAUNCHER_WORD\"'
            \$sc.Description = 'Start the Imbue Studio desktop app inside WSL'
            \$sc.Save()
        " >/dev/null || echo "    (shortcut creation failed; launch with: wsl -d $WSL_DISTRO_NAME -- bash -lc \"$LAUNCHER_WORD\")"
    else
        echo "    (couldn't create the Windows desktop shortcut; start Imbue Studio from a WSL terminal with the command below)"
    fi
fi

# done
printf '\n\033[1;32mImbue Studio is installed.\033[0m (checkout: %s)\n' "$CHECKOUT"
echo "Start it any time with: $LAUNCHER"
if [ "$IS_REBOOT_NEEDED" = 1 ]; then
    echo "REBOOT REQUIRED: kernel command line / kernel image / boot target changed (sudo reboot)"
    exit 0
fi

if [ "$IS_LAUNCH" = 1 ]; then
    step "Starting Imbue Studio"
    if [ "$IS_SKIP_DOCKER" = 1 ] || id -nG | grep -qw docker; then
        exec "$LAUNCHER"
    else
        # The docker group was added during this run; pick it up without re-login.
        exec sg docker -c "$LAUNCHER_WORD"
    fi
fi
