#!/bin/sh
# CAPS worker entrypoint (CAPS_PATCH_PLAN Patch 6: Docker WAN emulation).
#
# If NETEM is set (e.g. "delay 40ms 5ms rate 50mbit"), shape traffic in BOTH
# directions: egress with a netem qdisc on $NETEM_IFACE, ingress by redirecting
# it through an ifb device that carries the same netem qdisc (matmul's heavy
# traffic flows INTO the worker). Needs cap_add: NET_ADMIN. Then drop root and
# start the worker as the unprivileged `caps` user. Without NETEM it only drops
# privileges. The worker labels itself "emulated WAN: <spec>" in /status.
#
# NETEM_DRY_RUN=1 prints the commands instead of running them (unit tests).
set -eu

IFACE="${NETEM_IFACE:-eth0}"
DRY="${NETEM_DRY_RUN:-0}"

run() {
    if [ "$DRY" = "1" ]; then echo "$*"; else "$@"; fi
}

if [ -n "${NETEM:-}" ]; then
    # NETEM is word-split into tc arguments: allow only netem syntax characters.
    case "$NETEM" in
        *[!A-Za-z0-9.%\ ]*)
            echo "invalid NETEM spec: '$NETEM'" >&2
            exit 2 ;;
    esac
    # shellcheck disable=SC2086
    run tc qdisc replace dev "$IFACE" root netem $NETEM
    run ip link add ifb0 type ifb 2>/dev/null || true
    run ip link set ifb0 up
    run tc qdisc replace dev "$IFACE" handle ffff: ingress
    run tc filter replace dev "$IFACE" parent ffff: protocol all u32 match u32 0 0 action mirred egress redirect dev ifb0
    # shellcheck disable=SC2086
    run tc qdisc replace dev ifb0 root netem $NETEM
    echo "[entrypoint] emulated WAN on $IFACE (both directions): $NETEM"
fi

if [ "$DRY" = "1" ]; then
    echo "exec $*"
    exit 0
fi
if [ "$(id -u)" = "0" ]; then
    exec runuser -u caps -- "$@"
fi
exec "$@"
