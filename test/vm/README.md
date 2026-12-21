# paxmod VM test harness

Automated acceptance testing of paxmod against the Firefox Nightly installed
in a boxman-managed Ubuntu 24.04 VM (libvirt). `run.sh --update-nightly`
upgrades that Nightly to the current one before testing.

## One-time setup

```sh
# 1. bring up the VM (boxman project + workspace live in ~/workspaces/paxmod)
cd ~/workspaces/paxmod && ~/progs/sw/venvs/paxmod/bin/boxman up

# 2. install firefox-nightly + the headless test stack inside the VM
test/vm/run.sh --provision
```

## The loop

```sh
test/vm/run.sh --drag          # full run incl. drag-and-drop tests
test/vm/run.sh --drag --groups --overflow   # everything (what a new Nightly gets)
test/vm/run.sh                 # layout/colors/settings only (faster)
test/vm/run.sh --update-nightly --drag   # upgrade Nightly first, then test
test/vm/run.sh --keep-browser  # leave firefox running for hands-on inspection
```

`--update-nightly` installs whatever Nightly is newest. To test one specific
build instead (e.g. the one pinned on your workstation), unpack its tarball
from `https://archive.mozilla.org/pub/firefox/nightly/<yyyy>/<mm>/<build>-mozilla-central/`
over `/opt/firefox-nightly` in the VM and run without `--update-nightly`.
`result.json` records the `buildID` that was actually tested.

The harness runs whatever binary `/opt/paxtest/ff_binary` names. Older
Nightlies are kept beside the current one (`/opt/firefox-nightly-160`, ...),
so to re-check a fix against one of them, write its `firefox` path into that
file, run, and write `/opt/firefox-nightly/firefox` back.

Artifacts land in `test/vm/out/` (gitignored): `result.json` (assertions),
`diagnostics*.json` (Firefox internals probes), `*.png` (screenshots),
`firefox-phase*.log`, `paxmod-warnings.txt`.

## Watch / interact live

x11vnc runs on the VM's Xvfb display:

```sh
vncviewer 192.168.14.2:5900        # direct (host routes into the NAT)
# or tunnel: ssh -F ~/workspaces/paxmod/ssh_config -L 5900:localhost:5900 cluster1_ff01
```

Combine with `--keep-browser` to dogfood drag-and-drop by hand.

## How it works

- `run.sh` rsyncs the repo to the VM, runs `vm_test.sh` there, rsyncs `out/` back.
- `vm_test.sh` zips `src/` into an xpi, creates a throwaway profile from
  `user.js`, starts Xvfb/openbox/x11vnc + `favicon_server.py`, launches
  `firefox -marionette`, and runs `driver.py` twice:
  - phase 1: install xpi, dump diagnostics, apply `desired-settings.json`
    through the real options page, exit 75 (= restart me);
  - phase 2 (fresh firefox, same profile): verify persistence, open favicon
    test tabs in a 520px-wide window (12 tabs x 50px -> exactly 2 rows), assert
    geometry/colors, optionally run xdotool drag tests (reorder same-row,
    cross-row, pinned, and dragging a tab into a second window).
  - `--groups` adds a real tab group (layout, drag, one-row group labels).
  - `--overflow`, last, adds 20 tabs so there are more rows than
    `maxTabRows` shows: the hidden rows scroll (wheel, selecting a hidden
    tab), drops on the bottom visible row stay there, resting a dragged tab
    at the top or bottom edge scrolls row by row, two selected tabs drag
    together, a link dragged from a page opens where dropped, and disabling
    then re-enabling the add-on removes and restores every hook.
