#!/bin/bash
# Provision the paxmod test VM (Ubuntu 24.04). Idempotent. Run as root:
#
#   ssh -F ~/workspaces/paxmod/ssh_config cluster1_ff01 'sudo bash -s' < test/vm/provision-vm.sh
#
set -euo pipefail

log() { echo "[provision] $*"; }

export DEBIAN_FRONTEND=noninteractive

# --- base packages -----------------------------------------------------------
PKGS=(xvfb x11vnc xdotool openbox imagemagick zip unzip rsync python3-venv
      dbus-x11 fonts-liberation fonts-dejavu-core wget)
missing=()
for p in "${PKGS[@]}"; do dpkg -s "$p" &>/dev/null || missing+=("$p"); done
if ((${#missing[@]})); then
    log "installing: ${missing[*]}"
    apt-get update -qq
    apt-get install -y -qq "${missing[@]}"
else
    log "base packages already installed"
fi

# --- firefox nightly ---------------------------------------------------------
FF_BIN=""
if command -v firefox-nightly &>/dev/null; then
    FF_BIN=$(command -v firefox-nightly)
elif [ -x /opt/firefox-nightly/firefox ]; then
    FF_BIN=/opt/firefox-nightly/firefox
else
    log "setting up Mozilla APT repo"
    install -d -m 0755 /etc/apt/keyrings
    wget -qO /etc/apt/keyrings/packages.mozilla.org.asc \
        https://packages.mozilla.org/apt/repo-signing-key.gpg
    echo 'deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main' \
        > /etc/apt/sources.list.d/mozilla.list
    printf 'Package: *\nPin: origin packages.mozilla.org\nPin-Priority: 1000\n' \
        > /etc/apt/preferences.d/mozilla
    apt-get update -qq
    if apt-cache policy firefox-nightly | grep -qE 'Candidate: [0-9]'; then
        log "installing firefox-nightly from Mozilla APT"
        apt-get install -y -qq firefox-nightly
        FF_BIN=$(command -v firefox-nightly)
    else
        log "firefox-nightly not in APT; falling back to official tarball"
        apt-get install -y -qq libgtk-3-0t64 libasound2t64 libx11-xcb1 \
            libdbus-glib-1-2 libxtst6 libpci3 libegl1 || true
        wget -qO /tmp/ff-nightly.tar \
            'https://download.mozilla.org/?product=firefox-nightly-latest-ssl&os=linux64&lang=en-US'
        rm -rf /opt/firefox-nightly
        mkdir -p /opt/firefox-nightly
        tar -xaf /tmp/ff-nightly.tar -C /opt/firefox-nightly --strip-components=1
        rm -f /tmp/ff-nightly.tar
        FF_BIN=/opt/firefox-nightly/firefox
    fi
fi
mkdir -p /opt/paxtest
echo "$FF_BIN" > /opt/paxtest/ff_binary
log "firefox binary: $FF_BIN ($("$FF_BIN" --version 2>/dev/null || echo '?'))"

# --- python venv with marionette_driver (+ selenium fallback) -----------------
if [ ! -x /opt/paxtest/venv/bin/python ]; then
    log "creating /opt/paxtest/venv"
    python3 -m venv /opt/paxtest/venv
fi
/opt/paxtest/venv/bin/pip install -q --upgrade marionette_driver selenium

# --- geckodriver (fallback automation path), soft-fail -------------------------
if ! command -v geckodriver &>/dev/null; then
    GD_TAG=$(wget -qO- https://api.github.com/repos/mozilla/geckodriver/releases/latest \
        | grep -oP '"tag_name":\s*"\K[^"]+' || true)
    if [ -n "${GD_TAG:-}" ]; then
        wget -qO /tmp/gd.tar.gz \
            "https://github.com/mozilla/geckodriver/releases/download/${GD_TAG}/geckodriver-${GD_TAG}-linux64.tar.gz" \
            && tar -xzf /tmp/gd.tar.gz -C /usr/local/bin && rm -f /tmp/gd.tar.gz \
            && log "geckodriver ${GD_TAG} installed" \
            || log "geckodriver install failed (non-fatal)"
    else
        log "could not resolve geckodriver release tag (non-fatal)"
    fi
fi

log "provisioning complete"
