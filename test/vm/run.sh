#!/bin/bash
# Host-side driver for the paxmod VM test loop. The single command of the
# edit -> test -> inspect iteration:
#
#   test/vm/run.sh [--tabs N] [--drag] [--groups] [--overflow] [--keep-browser]
#                  [--update-nightly]
#   test/vm/run.sh --provision      # (re-)provision the VM software stack
#
# Prerequisites: the boxman `paxmod` project is up (boxman up), so that
# ~/workspaces/paxmod/ssh_config resolves cluster1_ff01.
#
# Outputs land in test/vm/out/: result.json, diagnostics*.json, *.png,
# firefox-phase*.log, paxmod-warnings.txt
set -uo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/../.." && pwd)
# NOTE: deliberately NOT named HOST/SSHCFG -- $HOST is preset to the local
# hostname by common shell setups, which once made this script run on the
# workstation itself instead of the VM.
SSHCFG=${PAXVM_SSHCFG:-$HOME/workspaces/paxmod/ssh_config}
VM=${PAXVM:-cluster1_ff01}

# never operate on the local machine, whatever ssh resolves to
remote_hostname=$(ssh -F "$SSHCFG" "$VM" hostname 2>/dev/null)
if [[ -z "$remote_hostname" || "$remote_hostname" == "$(hostname)" ]]; then
    echo "[run] ABORT: '$VM' via $SSHCFG resolves to '$remote_hostname'" \
         "(local host or unreachable) -- refusing to run" >&2
    exit 3
fi

if [[ "${1:-}" == "--provision" ]]; then
    ssh -F "$SSHCFG" "$VM" 'sudo bash -s' < "$here/provision-vm.sh"
    exit $?
fi

if ! ssh -F "$SSHCFG" "$VM" test -f /opt/paxtest/ff_binary; then
    echo "[run] ABORT: /opt/paxtest/ff_binary missing on $remote_hostname --" \
         "not provisioned (run: test/vm/run.sh --provision)" >&2
    exit 3
fi

echo "[run] target VM: $remote_hostname"
echo "[run] rsync repo -> VM"
# Fatal on purpose: this script does not set -e, and a swallowed upload
# failure would run the suite against whatever stale checkout the VM still
# has, reporting a PASS for code that was never tested.
if ! rsync -az --delete --exclude .git --exclude test/vm/out --exclude build \
    -e "ssh -F '$SSHCFG'" "$repo/" "$VM:paxmod/"; then
    echo "[run] ABORT: upload to $remote_hostname failed" >&2
    exit 3
fi

echo "[run] executing vm_test.sh $*"
ssh -F "$SSHCFG" "$VM" bash paxmod/test/vm/vm_test.sh "$@"
rc=$?

echo "[run] rsync artifacts <- VM"
# Wipe first: a failed sync-back would otherwise leave the previous run's
# result.json in place and the summary below would print stale PASS lines.
rm -rf "$here/out"
mkdir -p "$here/out"
if ! rsync -az -e "ssh -F '$SSHCFG'" "$VM:pxm-out/" "$here/out/"; then
    echo "[run] ABORT: could not retrieve artifacts from $remote_hostname" >&2
    exit 3
fi

if [[ -f "$here/out/result.json" ]]; then
    python3 - "$here/out/result.json" <<'EOF'
import json, sys
r = json.load(open(sys.argv[1]))
print(f"\n== paxmod vm test: phase {r.get('phase')}, "
      f"firefox {r.get('ff_version')} build {r.get('buildID')} ==")
for a in r.get('assertions', []):
    mark = 'PASS' if a['pass'] else 'FAIL'
    soft = '' if a.get('hard', True) else ' (soft)'
    line = f"  [{mark}]{soft} {a['id']}: {a['desc']}"
    if not a['pass'] and a.get('detail'):
        line += f"\n         {a['detail'][:300]}"
    print(line)
print('OVERALL:', 'PASS' if r.get('pass') else 'FAIL')
EOF
fi
exit $rc
