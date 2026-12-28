#!/bin/bash
# Exercise the actual Qt timers and lease socket with fake DRM outputs.
# Run standalone with bash tests/handoff.sh on a system with Qt6 development headers.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Use a private test endpoint even when the real compositor is running.
sed -e 's/peer.uid == 0/peer.uid == getuid()/' \
    -e 's/"multiseat-kwin-" + QByteArray::number(getuid())/"ms-test-" + QByteArray::number(getpid())/' \
    native/lease.inc > "$work/sim.inc"
grep -q '"ms-test-"' "$work/sim.inc"
"$(pkg-config --variable=libexecdir Qt6Core)/moc" tests/handoff.cpp -o "$work/handoff.moc"
c++ -std=c++23 -fPIC -I"$work" tests/handoff.cpp $(pkg-config --cflags --libs Qt6Core) -o "$work/handoff"
pids=()
for scenario in normal cancel stuck dark busy; do
    timeout 10 "$work/handoff" "$scenario" &
    pids+=("$!")
done
result=0
for pid in "${pids[@]}"; do
    wait "$pid" || result=1
done
exit "$result"
