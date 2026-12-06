#!/usr/bin/env bash
# Whether this checkout's Electron can sandbox its processes on this Linux
# system, and the AppArmor profile that lets it where the system would not.
#
# Chromium's sandbox needs unprivileged user namespaces, or a `chrome-sandbox`
# helper that is owned by root and setuid. Ubuntu 24.04 and later deny the
# namespaces to any program that has no AppArmor profile allowing them, and
# the Electron of a source checkout has neither: it aborts at launch. The
# packaged .deb installs such a profile for its own executable; this is the
# same for the checkout's.
#
#     electron-sandbox.sh status        exit 0 when a sandbox is available (or the
#                                       system denies nothing); else say why, exit 1
#     electron-sandbox.sh profile-path  where the profile is installed
#     electron-sandbox.sh profile-text  the profile, for install-linux.sh to install
#
# install-linux.sh installs the profile (it needs sudo); start-desktop.sh asks
# `status` before every launch.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# AppArmor attaches a profile by the executable's resolved path, so the
# checkout is named by its own, not by a symlink it was reached through.
app_dir="$(cd "$script_dir/.." && pwd -P)"

# Both are the system's own; a test names stand-ins for them.
RESTRICTION_FILE="${IMBUE_STUDIO_USERNS_RESTRICTION_FILE:-/proc/sys/kernel/apparmor_restrict_unprivileged_userns}"
PROFILE_DIR="${IMBUE_STUDIO_APPARMOR_PROFILE_DIR:-/etc/apparmor.d}"
# The first policy version with the `userns` rule, which every system that has
# the restriction ships.
PROFILE_ABI="4.0"
# pnpm installs each Electron under its version, so a glob covers an upgrade.
ELECTRON_DIST_GLOB="node_modules/.pnpm/electron@*/node_modules/electron/dist"

# Whether this system denies user namespaces to a program with no profile.
is_userns_restricted() {
    [ -r "$RESTRICTION_FILE" ] && [ "$(cat "$RESTRICTION_FILE")" = "1" ]
}

# One profile per checkout, named after where the checkout is, so two
# checkouts on one machine each have their own.
profile_name() {
    local slug checksum
    slug="$(printf '%s' "$app_dir" | tr -c 'A-Za-z0-9' '-' | sed 's/--*/-/g; s/^-//; s/-$//' | cut -c1-60)"
    # The slug alone would give two paths that differ only in punctuation one name.
    checksum="$(printf '%s' "$app_dir" | cksum | cut -d' ' -f1)"
    printf 'imbue-studio-source-%s-%s' "$slug" "$checksum"
}

profile_path() {
    printf '%s/%s' "$PROFILE_DIR" "$(profile_name)"
}

# The checkout's path as an AppArmor path pattern: the characters a pattern
# gives a meaning to are escaped, so the path matches only itself.
escaped_app_dir() {
    printf '%s' "$app_dir" | sed 's/[][{}*?^\\"]/\\&/g'
}

profile_text() {
    local name
    name="$(profile_name)"
    cat <<PROFILE
# Written by apps/minds/scripts/install-linux.sh for the Imbue Studio checkout
# at $app_dir. It confines nothing: it only lets that checkout's Electron
# create the user namespaces Chromium's sandbox needs, which this system denies
# to a program that has no profile. Remove it with:
#   sudo apparmor_parser -R $(profile_path) && sudo rm $(profile_path)
abi <abi/$PROFILE_ABI>,
include <tunables/global>

profile $name "$(escaped_app_dir)/$ELECTRON_DIST_GLOB/electron" flags=(unconfined) {
  userns,

  include if exists <local/$name>
}
PROFILE
}

is_profile_installed() {
    local installed
    installed="$(profile_path)"
    [ -r "$installed" ] && [ "$(cat "$installed")" = "$(profile_text)" ]
}

# Whether an Electron this checkout has downloaded carries a helper Chromium
# will use: owned by root, setuid, and executable by everyone.
is_setuid_helper_usable() {
    local helper
    for helper in "$app_dir"/$ELECTRON_DIST_GLOB/chrome-sandbox; do
        # shellcheck disable=SC2012
        if [ -u "$helper" ] && [ -x "$helper" ] && [ "$(ls -ln "$helper" | awk '{print $3}')" = "0" ]; then
            return 0
        fi
    done
    return 1
}

status() {
    if ! is_userns_restricted || is_profile_installed || is_setuid_helper_usable; then
        return 0
    fi
    # Quoted for the shell, so the command runs as printed wherever the checkout is.
    local tool installed
    tool="$(printf '%q' "$script_dir/electron-sandbox.sh")"
    installed="$(printf '%q' "$(profile_path)")"
    cat >&2 <<MESSAGE
error: Electron cannot sandbox its processes here, so the app would abort as it starts.
       This system denies unprivileged user namespaces to a program that has no
       AppArmor profile allowing them ($RESTRICTION_FILE is 1), and this
       checkout's Electron has none at $(profile_path).
       Install it with this command, then start the app again
       ($script_dir/install-linux.sh does the same):
         $tool profile-text | sudo tee $installed >/dev/null && sudo apparmor_parser -r $installed
MESSAGE
    return 1
}

case "${1:-}" in
    status) status ;;
    profile-path) profile_path; printf '\n' ;;
    profile-text) profile_text ;;
    *)
        echo "usage: electron-sandbox.sh status|profile-path|profile-text" >&2
        exit 2
        ;;
esac
