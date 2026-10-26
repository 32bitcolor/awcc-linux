#!/usr/bin/env bash
#
# AWCC-Linux one-line installer. Downloads the latest GitHub release and runs
# its packaging/install.sh (which asks for your password once via pkexec/sudo).
#
#   curl -fsSL https://raw.githubusercontent.com/32bitcolor/awcc-linux/main/packaging/get.sh | bash
#
# Re-running it updates to the latest release. Pin a version with:
#   curl -fsSL .../get.sh | AWCC_VERSION=0.2.1 bash
#
# Everything is wrapped in main() so a truncated download can't run half a
# script.

set -euo pipefail

REPO="32bitcolor/awcc-linux"
MIN_VERSION="0.2.1"

# version_lt A B: true if version A sorts strictly before B.
version_lt() {
    [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" == "$1" ]]
}

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

main() {
    for cmd in curl tar python3 systemctl; do
        command -v "$cmd" >/dev/null 2>&1 || die "'$cmd' is required but not installed."
    done
    [[ $EUID -ne 0 ]] || warn "running as root; the GUI is meant to be used by a normal (wheel) user."

    # Hardware/GUI prerequisites: warn, don't block (monitoring still works).
    if ! grep -qs alienware_wmi /sys/class/hwmon/*/name; then
        warn "no alienware-wmi hwmon device found — fan control will be inert on this machine."
    fi
    if ! python3 -c "import gi; gi.require_version('Gtk','4.0'); gi.require_version('Adw','1')" 2>/dev/null; then
        warn "GTK4/libadwaita Python bindings not found — the GUI won't start until you install them"
        warn "  (Fedora: python3-gobject gtk4 libadwaita · Debian/Ubuntu: python3-gi gir1.2-adw-1)."
    fi

    local version tag
    if [[ -n "${AWCC_VERSION:-}" ]]; then
        version="${AWCC_VERSION#v}"
    else
        # The API is authoritative. The /releases/latest web redirect is only a
        # fallback (API rate limit): right after a release it can serve a cached,
        # older tag for a while.
        version=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
                  | sed -n 's/^ *"tag_name": *"v\{0,1\}\([^"]*\)".*/\1/p' | head -n1) || true
        if [[ -z "$version" ]]; then
            local url
            url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' \
                  "https://github.com/$REPO/releases/latest") || die "couldn't reach GitHub."
            version="${url##*/tag/v}"
        fi
    fi
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "'$version' isn't a valid release version."
    # Older installers left /opt/awcc owned by the downloading user.
    version_lt "$version" "$MIN_VERSION" \
        && die "$version is too old for this installer (minimum $MIN_VERSION)."
    tag="v$version"

    if [[ -f /opt/awcc/awccd/__init__.py ]]; then
        local installed
        installed=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' /opt/awcc/awccd/__init__.py)
        if [[ -z "${AWCC_VERSION:-}" ]] && version_lt "$version" "$installed"; then
            say "AWCC-Linux $installed is already newer than the latest release ($version); nothing to do."
            say "To downgrade on purpose, pin it: AWCC_VERSION=$version"
            return 0
        fi
        say "AWCC-Linux $installed is installed; installing $version."
    else
        say "Installing AWCC-Linux $version."
    fi

    # Global (not local): the EXIT trap runs after main() has returned.
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL "https://github.com/$REPO/archive/refs/tags/$tag.tar.gz" \
        | tar -xz -C "$tmp" --strip-components=1 \
        || die "download of $tag failed."

    grep -qx "__version__ = \"$version\"" "$tmp/awccd/__init__.py" 2>/dev/null \
        || die "release $tag doesn't contain AWCC-Linux $version; aborting."

    # install.sh re-execs itself as root (pkexec on a desktop, else sudo, which
    # prompts on the terminal even though our stdin is the curl pipe).
    if { : </dev/tty; } 2>/dev/null; then
        bash "$tmp/packaging/install.sh" </dev/tty
    else
        bash "$tmp/packaging/install.sh"
    fi
}

main "$@"
