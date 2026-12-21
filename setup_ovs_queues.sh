#!/usr/bin/env bash
# Install HTB queues on one Mininet switch egress after its port exists.
#   sudo bash setup_ovs_queues.sh s1 2
#   sudo ovs-vsctl list queue
#   sudo tc -s class show dev s1-eth2
#   sudo bash setup_ovs_queues.sh s1 2 --clear
#
# HTB (Hierarchical Token Bucket) divides one link's rate among child
# classes. A class can borrow unused capacity up to its ceiling. A smaller
# numeric priority gives that class first access to spare bandwidth.
set -euo pipefail
export LC_ALL=C

die() {
    printf 'Queue setup failed: %s\n' "$*" >&2
    exit 1
}

ovs() {
    ovs-vsctl --timeout=8 "$@"
}

if (( $# < 2 || $# > 3 )); then
    die "Usage: sudo bash $0 SWITCH PORT [--clear]"
fi
switch=$1
port=$2
mode=${3:---apply}
[[ $switch =~ ^[[:alnum:]][[:alnum:]_-]*$ ]] || die "Invalid switch name"
[[ $port =~ ^[1-9][0-9]{0,4}$ ]] || die "Use a positive port number"
[[ $mode == --apply || $mode == --clear ]] || die "Unknown option: $mode"
(( EUID == 0 )) || die "Run with sudo"
for program in ovs-vsctl tc; do
    command -v "$program" >/dev/null || die "Missing $program"
done

iface="$switch-eth$port"
tag="external_ids:sdn_lab=$iface"
# Match the TCLink settings. Port 2 feeds h2, the shared bottleneck.
parent_rate=10000000
limit=100
if [[ $port == 2 ]]; then
    parent_rate=5000000
    limit=50
fi

attached=$(ovs --if-exists get Port "$iface" qos)
if [[ -n $attached ]]; then
    [[ $(ovs port-to-br "$iface") == "$switch" ]] || die "Wrong bridge"
    [[ $(ovs get Interface "$iface" ofport) == "$port" ]] ||
        die "OpenFlow port mismatch for $iface"
elif [[ $mode == --apply ]]; then
    die "$iface is missing. Start the topology before configuring queues."
fi

# OVS retains unreferenced QoS and Queue rows after a bridge disappears.
# Find only rows tagged for this particular lab port. Never clear another
# application's QoS or run a system-wide destroy command.
old_qos=$(ovs --bare --columns=_uuid find QoS "$tag")
old_queues=$(ovs --bare --columns=_uuid find Queue "$tag")
remove=()
if [[ -n $attached && $attached != '[]' ]]; then
    grep -Fxq -- "$attached" <<< "$old_qos" ||
        die "$iface has a QoS policy owned by another application"
    remove+=(-- clear Port "$iface" qos)
fi
for id in $old_qos; do
    remove+=(-- --if-exists destroy QoS "$id")
done
for id in $old_queues; do
    remove+=(-- --if-exists destroy Queue "$id")
done
if (( ${#remove[@]} )); then
    ovs "${remove[@]}"
fi
if [[ $mode == --clear ]]; then
    exit 0
fi

# Linux allows just one root qdisc per interface. Release Mininet's 5:
# root on this egress only. OVS will create the new 1: HTB root. The host
# end of the TCLink keeps its original shaping in the reverse direction.
root=$(tc qdisc show dev "$iface")
if [[ $root == *"htb 5: root"* ]]; then
    tc qdisc del dev "$iface" root
elif [[ $root == *"htb 1: root"* && -n $old_qos ]]; then
    tc qdisc del dev "$iface" root
elif [[ $root != *"noqueue"* && -n $root ]]; then
    die "Unexpected root qdisc on $iface. Inspect with tc qdisc show."
fi

# Rates are bits/s. Reserve 3.5 Mbps for video, including protocol overhead,
# and 1.5 Mbps for bulk. The 8 Mbps UDP ceiling cannot override a 5 Mbps
# parent. Queue 0 doubles as the default for unmarked traffic such as ARP.
# One OVSDB transaction attaches both queues and the policy together.
ovs -- set Port "$iface" qos=@policy \
    -- --id=@policy create QoS type=linux-htb "$tag" \
        other-config:max-rate="$parent_rate" queues:0=@bulk queues:1=@video \
    -- --id=@bulk create Queue "$tag" other-config:priority=1 \
        other-config:min-rate=1500000 other-config:max-rate=2000000 \
    -- --id=@video create Queue "$tag" other-config:priority=0 \
        other-config:min-rate=3500000 other-config:max-rate=8000000 \
    >/dev/null

# An OVSDB commit alone does not prove that the kernel accepted the policy.
# Linux OVS maps queue ID n to HTB class 1:(n+1). Wait for both leaves.
ready=0
for ((attempt=0; attempt<50; attempt++)); do
    classes=$(tc class show dev "$iface")
    if [[ $classes == *"htb 1:1 parent 1:fffe"* &&
          $classes == *"htb 1:2 parent 1:fffe"* ]]; then
        ready=1
        break
    fi
    sleep 0.1
done
(( ready )) || die "HTB classes missing on $iface. Check ovs-vswitchd logs."

# OVS replaced the original netem qdisc. Restore 5 ms on every path and
# divide the original packet budget equally, avoiding extra buffering.
for leaf in 1 2; do
    tc qdisc replace dev "$iface" parent "1:$leaf" handle "10$leaf:" \
        netem delay 5ms limit "$((limit / 2))"
done
printf '%s ready | parent %d Mbps | TCP q0, UDP q1 | 5 ms, %d packets total\n' \
    "$iface" "$((parent_rate / 1000000))" "$limit"
