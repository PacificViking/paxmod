#!/bin/bash
# VM-side test orchestrator. Runs as the unprivileged user INSIDE the test VM.
# Invoked by test/vm/run.sh over ssh; can also be run manually on the VM:
#
#   bash ~/paxmod/test/vm/vm_test.sh [--tabs N] [--drag] [--groups] [--overflow]
#                                    [--keep-browser] [--update-nightly]
#
set -uo pipefail

# refuse to run anywhere but the provisioned test VM (this script kills
# processes and wipes directories -- never let it loose on a workstation)
if [[ ! -f /opt/paxtest/ff_binary ]]; then
    echo "[vm_test] refusing to run: /opt/paxtest/ff_binary missing (not the test VM?)" >&2
    exit 3
fi

REPO=~/paxmod
OUT=~/pxm-out
DISPLAY_NUM=:99
FF=$(cat /opt/paxtest/ff_binary)
PY=/opt/paxtest/venv/bin/python

# NOTE: not named GROUPS -- that is a bash special variable holding the
# caller's group IDs. Assignments to it are silently ignored, so ((GROUPS))
# tested the primary GID and tab groups were enabled on *every* run.
TABS=12 DRAG=0 KEEP=0 UPDATE=0 TAB_GROUPS=0 OVERFLOW=0
while [[ $# -gt 0 ]]; do case "$1" in
    --tabs) TABS=$2; shift 2;;
    --drag) DRAG=1; shift;;
    --keep-browser) KEEP=1; shift;;
    --update-nightly) UPDATE=1; shift;;
    --groups) TAB_GROUPS=1; shift;;
    --overflow) OVERFLOW=1; shift;;
    *) echo "unknown flag: $1" >&2; exit 2;;
esac; done

log() { echo "[vm_test] $*"; }

# A failed update must abort: the whole point of --update-nightly is to
# report results for the *current* Nightly, and continuing would attribute
# this run's results to a build it never ran against.
if ((UPDATE)); then
    if command -v firefox-nightly &>/dev/null; then
        log "updating firefox-nightly (apt)"
        if ! { sudo apt-get update -qq &&
               sudo apt-get install -y -qq --only-upgrade firefox-nightly; }; then
            log "ABORT: apt update of firefox-nightly failed"
            exit 3
        fi
    elif [[ -x /opt/firefox-nightly/firefox ]]; then
        log "updating firefox-nightly (tarball)"
        if ! sudo bash -c 'set -e
            wget -qO /tmp/ff-nightly.tar "https://download.mozilla.org/?product=firefox-nightly-latest-ssl&os=linux64&lang=en-US"
            rm -rf /opt/firefox-nightly && mkdir -p /opt/firefox-nightly
            tar -xaf /tmp/ff-nightly.tar -C /opt/firefox-nightly --strip-components=1
            rm -f /tmp/ff-nightly.tar'; then
            log "ABORT: tarball update of firefox-nightly failed"
            exit 3
        fi
    else
        log "ABORT: --update-nightly given but no firefox-nightly install found"
        exit 3
    fi
    log "firefox is now: $("$FF" --version 2>/dev/null | tail -1)"
fi

pkill -f 'firefox.*-marionette' 2>/dev/null
sleep 1
rm -rf "$OUT"
mkdir -p "$OUT"
PROFILE=$(mktemp -d /tmp/pxm-prof.XXXXXX)
# The profile is a few hundred MB of cache after a run; without this the
# edit/test loop fills the VM's /tmp. --keep-browser keeps it for inspection.
cleanup_profile() {
    if ((KEEP)); then
        log "keeping profile $PROFILE (--keep-browser)"
    elif [[ ${PROFILE:-} == /tmp/pxm-prof.* && -d $PROFILE ]]; then
        rm -rf "$PROFILE"
    fi
}
trap cleanup_profile EXIT
cp "$REPO/test/vm/user.js" "$PROFILE/"
if ((TAB_GROUPS)); then
    # later user_pref wins: override the committed default
    echo 'user_pref("browser.tabs.groups.enabled", true);' >> "$PROFILE/user.js"
    log "tab groups ENABLED for this run"
fi
log "profile: $PROFILE"

# --- build the xpi (an xpi is just a zip of src/) ------------------------------
# Fatal: this script does not set -e, and every later phase asserts against
# whatever xpi is present -- a failed build would otherwise be reported as a
# driver failure several minutes later, or silently test a stale xpi.
if ! (cd "$REPO/src" && zip -qr "$OUT/paxmod.xpi" . -x '*.template'); then
    log "ABORT: building the xpi failed"
    exit 3
fi
log "xpi built: $(du -h "$OUT/paxmod.xpi" | cut -f1)"

# --- display stack: Xvfb + openbox (WM needed for resize/drag) + x11vnc --------
export DISPLAY=$DISPLAY_NUM
if ! pgrep -x Xvfb >/dev/null; then
    setsid Xvfb $DISPLAY_NUM -screen 0 1600x900x24 &>/dev/null &
    sleep 1
fi
pgrep -x openbox >/dev/null || { setsid openbox &>/dev/null & sleep 0.5; }
pgrep -x x11vnc >/dev/null || x11vnc -display $DISPLAY_NUM -forever -shared -nopw -quiet -bg &>/dev/null

# --- favicon test server -------------------------------------------------------
pkill -f favicon_server.py 2>/dev/null
setsid python3 "$REPO/test/vm/favicon_server.py" 8017 &>"$OUT/favicon_server.log" &
sleep 0.5

FFPID=""
launch_ff() {
    local phase=$1
    # Nightly 160 dropped --remote-allow-system-access as a way to unlock
    # chrome-context Marionette and only honours the env var; older builds
    # take the flag. Pass both so either generation can be tested.
    setsid env MOZ_ENABLE_WAYLAND=0 MOZ_REMOTE_ALLOW_SYSTEM_ACCESS=1 DISPLAY=$DISPLAY_NUM "$FF" \
        --no-remote --new-instance --profile "$PROFILE" \
        -marionette --remote-allow-system-access \
        --width 1600 --height 900 \
        &> "$OUT/firefox-phase${phase}.log" &
    FFPID=$!
    log "firefox launched (phase $phase, pid $FFPID)"
}

kill_ff() {
    [[ -n "$FFPID" ]] && kill "$FFPID" 2>/dev/null
    pkill -f 'firefox.*-marionette' 2>/dev/null
    sleep 2
}

finish() {
    local rc=$1
    import -window root "$OUT/root-x11.png" 2>/dev/null || true
    grep -ah 'Paxmod' "$OUT"/firefox-*.log > "$OUT/paxmod-warnings.txt" 2>/dev/null || true
    # Any Paxmod console warning is a defect: fail the run so it cannot be
    # normalised into "expected noise".
    if [[ -s "$OUT/paxmod-warnings.txt" ]]; then
        log "FAIL: paxmod emitted $(wc -l < "$OUT/paxmod-warnings.txt") warning(s):"
        sed 's/^/[vm_test]   /' "$OUT/paxmod-warnings.txt"
        [[ "$rc" -eq 0 ]] && rc=1
    fi
    if ((KEEP)); then
        log "keeping browser up for interactive inspection (VNC :5900)"
    else
        kill_ff
    fi
    log "done rc=$rc"
    exit "$rc"
}

# --- phase 1: install + configure ---------------------------------------------
launch_ff 1
"$PY" "$REPO/test/vm/driver.py" --phase 1 --xpi "$OUT/paxmod.xpi" --out "$OUT" \
    --settings "$REPO/test/vm/desired-settings.json" --tabs "$TABS"
rc=$?
if [[ $rc -ne 75 ]]; then
    log "phase 1 failed (rc=$rc)"
    finish "$rc"
fi
kill_ff

# --- phase 2: restart + assert -------------------------------------------------
EXTRA=()
((DRAG)) && EXTRA+=(--drag)
((TAB_GROUPS)) && EXTRA+=(--groups)
((OVERFLOW)) && EXTRA+=(--overflow)
launch_ff 2
"$PY" "$REPO/test/vm/driver.py" --phase 2 --xpi "$OUT/paxmod.xpi" --out "$OUT" \
    --settings "$REPO/test/vm/desired-settings.json" --tabs "$TABS" "${EXTRA[@]}"
rc=$?
finish "$rc"
