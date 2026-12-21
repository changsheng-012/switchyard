#!/usr/bin/env python3
"""Build a Mininet lab, run parallel iperf3 streams and optionally open CLI."""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

try:
    from mininet.cli import CLI
    from mininet.link import TCLink
    from mininet.log import setLogLevel
    from mininet.net import Mininet
    from mininet.node import OVSSwitch, RemoteController
    from mininet.topo import Topo
except ModuleNotFoundError as exc:
    raise SystemExit(
        f"{exc}. Install mininet with apt and run with /usr/bin/python3."
    ) from exc


QUEUE_SCRIPT = Path(__file__).resolve().with_name("setup_ovs_queues.sh")
PORTS = ("1", "2", "3")
DURATION = 10
UDP_PORT = "5001"
TCP_PORT = "5201"
UDP_SIZE = 1200
# Reserved by SmartSwitch for identical forwarding with no SetQueue action.
BASELINE_DPID = 0xBA5E
CONTROLLER_COOKIE = "0x53444e"


@dataclass(frozen=True)
class Measurement:
    """Receiver metrics from one concurrent pair of transfers."""

    udp_loss: float
    udp_mbps: float
    tcp_mbps: float
    lost: int
    packets: int
    # Protocol, observed actions, bytes on one rule and all class bytes.
    counters: tuple = ()


class QoSTopo(Topo):
    """Use explicit switch port numbers regardless of Mininet link ordering."""

    def build(self, qos=True):
        dpid = 1 if qos else BASELINE_DPID
        s1 = self.addSwitch(
            "s1", cls=OVSSwitch, protocols="OpenFlow13",
            dpid=f"{dpid:016x}", failMode="secure", inband=False,
        )
        h1 = self.addHost("h1", ip="10.0.0.1/24")
        h2 = self.addHost("h2", ip="10.0.0.2/24")
        h3 = self.addHost("h3", ip="10.0.0.3/24")
        self.addLink(h1, s1, port2=1, bw=10, delay="5ms", max_queue_size=100)
        self.addLink(s1, h2, port1=2, bw=5, delay="5ms", max_queue_size=50)
        self.addLink(s1, h3, port1=3, bw=10, delay="5ms", max_queue_size=100)


def command(*args, host=None, timeout=12):
    """Check a short command in the root or a specified host namespace."""
    launch = host.popen if host is not None else subprocess.Popen
    with launch(list(args), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        if process.returncode:
            where = host.name if host is not None else "root namespace"
            detail = stderr.strip() or stdout.strip()
            raise RuntimeError(f"{where} | {' '.join(args)} failed. {detail}")
        return stdout.strip()


def switch_flows():
    return command(
        "ovs-ofctl", "-O", "OpenFlow13", "--no-names", "dump-flows", "s1"
    )


def preflight():
    """Avoid clobbering another Mininet run or a real bridge named s1."""
    if os.geteuid() != 0:
        raise PermissionError("Mininet requires sudo /usr/bin/python3.")
    tools = ("bash", "mnexec", "ovs-vsctl", "ovs-ofctl", "tc", "ss",
             "ethtool", "ping", "iperf3")
    missing = [name for name in tools if not shutil.which(name)]
    if missing:
        raise RuntimeError("Missing commands: " + ", ".join(missing))
    bridges = command("ovs-vsctl", "--timeout=5", "list-br").splitlines()
    if "s1" in bridges:
        raise RuntimeError("s1 already exists. Close the other lab first.")
    for port in PORTS:
        for name in (f"s1-eth{port}", f"h{port}-eth0"):
            if Path("/sys/class/net", name).exists():
                raise RuntimeError(f"Interface {name} is already in use.")


def configure_queues(manual):
    """All switch outputs need both queues, including TCP ACK paths."""
    for port in PORTS:
        if manual and port == "2":
            continue
        print(command("bash", str(QUEUE_SCRIPT), "s1", port, timeout=30))
    if manual:
        print("In another terminal in this directory, run:")
        print("sudo bash setup_ovs_queues.sh s1 2")
        input("Press Enter after s1-eth2 is ready. ")


def verify_shaping(qos):
    """Catch missing or overwritten tc settings before collecting results."""
    for port in PORTS:
        device = f"s1-eth{port}"
        rate = 5 if port == "2" else 10
        limit = 50 if port == "2" else 100
        classes = command("tc", "class", "show", "dev", device)
        qdiscs = command("tc", "qdisc", "show", "dev", device)
        # Match the actual parent ceiling, including common tc unit formats.
        parent = "1:fffe" if qos else "5:1"
        ceiling = rf"(?:{rate}(?:\.0+)?M|{rate * 1000}K|{rate * 1000000})bit"
        if not re.search(rf"htb {parent} .*?ceil {ceiling}\b", classes, re.I):
            raise RuntimeError(f"Expected {rate} Mbps on {device}. {classes}")
        leaves = ("1:1", "1:2") if qos else ("5:1",)
        for leaf in leaves:
            expected = limit // len(leaves)
            line = next((row for row in qdiscs.splitlines()
                         if f"parent {leaf} " in row and "netem" in row), "")
            if not (re.search(rf"limit {expected}\b", line)
                    and re.search(r"delay (5(\.0+)?ms|5000us)\b", line)):
                raise RuntimeError(f"Check netem on {device}. {qdiscs}")


def connect_controller(net):
    """Attach the remote controller only after the switch ports are ready."""
    controller = net.addController(
        "c0", controller=RemoteController, ip="127.0.0.1", port=6653
    )
    # Starting the switch again would recreate the bridge and reset tc.
    target = f"tcp:{controller.IP()}:{controller.port}"
    command("ovs-vsctl", "--timeout=5", "set-controller", "s1", target)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        for line in switch_flows().splitlines():
            if (f"cookie={CONTROLLER_COOKIE}," in line
                    and "priority=0 " in line and "CONTROLLER" in line):
                print(f"OpenFlow 1.3 ready on {target}")
                return
        time.sleep(0.2)
    raise RuntimeError("SmartSwitch table miss missing. Check Ryu on 6653.")


def ping(source, target):
    """A deadline plus packet count makes partial delivery a ping failure."""
    print(command("ping", "-n", "-c", "3", "-i", "0.2", "-w", "6",
                  target.IP(), host=source, timeout=8))


def read_iperf(process, label, deadline):
    """Collect one JSON document within the shared time limit."""
    output, stderr = process.communicate(
        timeout=max(0.1, deadline - time.monotonic())
    )
    try:
        report = json.loads(output)
    except json.JSONDecodeError as exc:
        detail = stderr.strip() or output[:240]
        raise RuntimeError(f"{label} invalid JSON. {detail}") from exc
    if not isinstance(report, dict):
        raise RuntimeError(f"{label} returned an invalid iperf3 document.")
    if process.returncode or report.get("error") or not report.get("end"):
        detail = report.get("error") or stderr.strip() or "missing summary"
        raise RuntimeError(f"{label} failed. {detail}")
    return report


def receiver_metrics(udp_report, tcp_report):
    """Read the receiving servers, including older iperf3 UDP summaries."""
    # New releases provide sum_received. Ubuntu's older iperf3 may only
    # emit sum for UDP. Never replace a missing loss value with zero.
    try:
        udp_end = udp_report["end"]
        udp = udp_end.get("sum_received") or {}
        legacy = not udp.get("packets") or "lost_percent" not in udp
        if legacy:
            udp = udp_end["sum"]
        tcp = tcp_report["end"]["sum_received"]
        loss = float(udp["lost_percent"])
        lost, packets = int(udp["lost_packets"]), int(udp["packets"])
        if legacy:
            # Some old iperf3 versions put sender bytes in end.sum. Use
            # receiver interval bytes instead, or the known datagram size.
            rows = [item["sum"] for item in udp_report.get("intervals", [])
                    if not item["sum"].get("omitted")]
            if rows:
                received = sum(row["bytes"] for row in rows)
                seconds = sum(row["seconds"] for row in rows)
            else:
                received = (packets - lost) * UDP_SIZE
                seconds = udp["seconds"]
            udp_rate = 8 * received / seconds / 1e6
        else:
            udp_rate = float(udp["bits_per_second"]) / 1e6
            seconds = udp["seconds"]
        tcp_rate = float(tcp["bits_per_second"]) / 1e6
        durations = (float(seconds), float(tcp["seconds"]))
    except (AttributeError, ArithmeticError, KeyError, TypeError,
            ValueError) as exc:
        raise ValueError(f"Incomplete iperf3 receiver data. {exc}") from exc
    if any(not math.isfinite(t) or t < DURATION * 0.9 for t in durations):
        raise ValueError("A receiver reported an incomplete transfer.")
    if not (0 <= loss <= 100 and 0 <= lost <= packets and packets > 0
            and math.isclose(100 * lost / packets, loss, abs_tol=.011)
            and math.isfinite(udp_rate) and udp_rate >= 0
            and math.isfinite(tcp_rate) and tcp_rate > 0):
        raise ValueError("Invalid packet counts, loss or receiver rates.")
    return Measurement(loss, udp_rate, tcp_rate, lost, packets)


def wait_for_server(host, port, process):
    """Inspect listening sockets without consuming the one allowed session."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            out, err = process.communicate()
            raise RuntimeError(f"{host.name}:{port} exited. {err or out}")
        if command("ss", "-H", "-ltn", "sport", "=", f":{port}", host=host):
            return
        time.sleep(0.05)
    raise RuntimeError(f"iperf3 server on {host.name}:{port} did not start.")


def run_traffic(h1, h2, h3, shared, tcp_streams=1):
    """Start both clients before waiting for either one to complete."""
    # Split path reproduces the brief. Shared path uses independent senders
    # so contention occurs specifically on s1-eth2, not on h1's access link.
    tcp_src, tcp_dst = (h3, h2) if shared else (h1, h3)
    print(f"UDP h1 -> h2:{UDP_PORT} at 3 Mbps | "
          f"TCP {tcp_src.name} -> {tcp_dst.name}:{TCP_PORT} | {DURATION} s",
          flush=True)
    jobs = {}

    def start(label, host, *args):
        jobs[label] = host.popen(
            ["iperf3", "-4", "-J", "-i", "1", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        return jobs[label]

    try:
        udp_server = start("UDP server", h2, "-s", "-1", "-p", UDP_PORT)
        tcp_server = start("TCP server", tcp_dst, "-s", "-1", "-p", TCP_PORT)
        wait_for_server(h2, UDP_PORT, udp_server)
        wait_for_server(tcp_dst, TCP_PORT, tcp_server)

        deadline = time.monotonic() + DURATION + 15
        start("TCP client", tcp_src, "-c", tcp_dst.IP(), "-p", TCP_PORT,
              "-t", str(DURATION), "-P", str(tcp_streams))
        # A 1200-byte payload avoids fragmentation at the normal 1500 MTU.
        start("UDP client", h1, "-c", h2.IP(), "-p", UDP_PORT, "-u",
              "-b", "3M", "-l", str(UDP_SIZE), "-t", str(DURATION))
        # Drain all four pipes concurrently. A long multi-stream JSON
        # report must not block a server while its client is waiting.
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            readers = {
                name: pool.submit(read_iperf, proc, name, deadline)
                for name, proc in jobs.items()
            }
            reports = {name: job.result() for name, job in readers.items()}
        return receiver_metrics(reports["UDP server"], reports["TCP server"])
    finally:
        # Never use killall. Other experiments can have their own iperf3.
        for job in jobs.values():
            if job.poll() is None:
                job.terminate()
            try:
                job.wait(timeout=2)
            except subprocess.TimeoutExpired:
                job.kill()
                job.wait()
            job.stdout.close()
            job.stderr.close()


def verify_forwarding(qos, shared):
    """Check data flows and Linux transmit counters, not just queue objects."""
    flows = switch_flows().splitlines()
    counters = []
    for proto, service, port, queue in (
        ("udp", UDP_PORT, "2", 1),
        ("tcp", TCP_PORT, "2" if shared else "3", 0),
    ):
        for flow in flows:
            match, _, actions = flow.partition("actions=")
            # iperf3 also opens a small TCP control connection on the
            # service port. Require a data-bearing rule for this workload.
            byte_count = re.search(r"n_bytes=(\d+),", match)
            if not byte_count or int(byte_count.group(1)) < 4096:
                continue
            if (f"cookie={CONTROLLER_COOKIE}," not in match
                    or not re.search(r"n_packets=[1-9]\d*,", match)
                    or not re.search(rf"\b{proto}\b", match)
                    or not re.search(rf"(tp|{proto})_dst={service}\b", match)):
                continue
            prefix = f"set_queue:{queue}," if qos else ""
            if actions.strip() in (prefix + "output:" + port, prefix + port):
                break
        else:
            raise RuntimeError(
                f"Expected active {proto} flow to port {port} missing. "
                "Check the Ryu log and ovs-ofctl dump-flows."
            )

        class_bytes = 0
        if qos:
            device = f"s1-eth{port}"
            stats = command("tc", "-s", "class", "show", "dev", device)
            sent = re.search(
                rf"class htb 1:{queue + 1} [^\n]*\n\s*Sent (\d+) bytes",
                stats,
            )
            if not sent or int(sent.group(1)) == 0:
                raise RuntimeError(f"No bytes on {device} queue {queue}.")
            class_bytes = int(sent.group(1))
            print(f"{device} queue {queue} sent {class_bytes} bytes")
        counters.append((proto, actions.strip(), int(byte_count.group(1)),
                         class_bytes))
    print("Verified both OpenFlow data paths.")
    return tuple(counters)


def clear_queues():
    """Try every managed port even if a different port no longer exists."""
    for port in PORTS:
        try:
            command("bash", str(QUEUE_SCRIPT), "s1", port, "--clear",
                    timeout=30)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"Cleanup warning: {exc}", file=sys.stderr)


def run_network(*, qos=True, shared=False, cli=True, manual_queues=False,
                tcp_streams=1):
    """Run one clean trial, return measured data and always stop Mininet."""
    if manual_queues and not qos:
        raise ValueError("Manual queues require QoS.")
    if not 1 <= tcp_streams <= 8:
        raise ValueError("Expected 1 to 8 TCP streams.")
    preflight()
    setLogLevel("info" if cli else "warning")
    # Bring up the ports in secure mode with no controller first. This
    # prevents PacketIns (including unsolicited traffic) during queue setup.
    net = Mininet(
        topo=QoSTopo(qos=qos), controller=None, switch=OVSSwitch,
        link=TCLink, autoSetMacs=True, build=False,
    )
    started = False
    try:
        net.build()
        net.start()
        started = True
        h1, h2, h3 = net.get("h1", "h2", "h3")
        # A large offloaded TCP segment would count as only one packet in
        # netem. Disable segmentation on all senders in both experiments.
        for host in (h1, h2, h3):
            command("ethtool", "-K", str(host.defaultIntf()),
                    "tso", "off", "gso", "off", "gro", "off", host=host)
        if qos:
            configure_queues(manual_queues)
        verify_shaping(qos)
        connect_controller(net)
        ping(h1, h2)
        if shared:
            ping(h3, h2)
        else:
            ping(h1, h3)
        result = run_traffic(h1, h2, h3, shared, tcp_streams)
        verify_shaping(qos)
        counters = verify_forwarding(qos, shared)
        result = replace(result, counters=counters)
        print(f"UDP received {result.udp_mbps:.3f} Mbps | "
              f"lost {result.lost}/{result.packets} ({result.udp_loss:.2f}%)")
        print(f"TCP received {result.tcp_mbps:.3f} Mbps", flush=True)
        if cli:
            CLI(net)
        return result
    finally:
        try:
            if qos and started:
                clear_queues()
        finally:
            net.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared", action="store_true",
                        help="send TCP h3 -> h2 to share the UDP bottleneck")
    parser.add_argument("--no-cli", action="store_true",
                        help="stop immediately after the measurements")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--baseline", action="store_true",
                       help="use Mininet's default FIFO without SetQueue")
    group.add_argument("--manual-queues", action="store_true",
                       help="pause for manual configuration of s1 port 2")
    args = parser.parse_args()
    run_network(qos=not args.baseline, shared=args.shared, cli=not args.no_cli,
                manual_queues=args.manual_queues)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError,
            EOFError) as error:
        raise SystemExit(f"Test failed. {error}") from error
