#!/usr/bin/env python3
"""Compare three paired, shared-egress trials with and without dynamic QoS."""

import argparse
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile

TRIALS = 3
OUTPUT = Path("benchmark_output.txt")


def bar(mbps):
    """Use one common scale, keeping percentages separate from throughput."""
    width = 30
    filled = min(width, round(width * mbps / 5))
    return f"[{'#' * filled:<{width}}] {mbps:5.2f} Mbps"


def format_report(samples, streams):
    """Format unrounded trial metrics and compare equally weighted means."""
    completed = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = [
        "SDN-Based Dynamic QoS Controller | Shared egress benchmark",
        f"Completed {completed}",
        "UDP h1 -> h2:5001 at 3 Mbps | TCP h3 -> h2:5201",
        f"5 Mbps egress | 10 seconds per run | TCP streams {streams}",
        "Three pairs, alternating order (off/on, on/off, off/on).",
        "Both OpenFlow data paths checked in every run.",
    ]
    averages = {}
    for enabled in (False, True):
        group = samples[enabled]
        if len(group) != TRIALS:
            raise ValueError("A complete report requires three paired trials.")
        loss = mean(row.udp_loss for row in group)
        udp = mean(row.udp_mbps for row in group)
        tcp = mean(row.tcp_mbps for row in group)
        averages[enabled] = (loss, udp, tcp)
        lines.extend([
            "",
            "QoS ON" if enabled else "QoS OFF",
            "Test # | UDP Packet Loss % | TCP Throughput (Mbps) | "
            "UDP Mbps | Lost/Total",
            "-" * 75,
        ])
        for i, row in enumerate(group, start=1):
            lines.append(
                f"{i:>6} | {row.udp_loss:17.2f} | {row.tcp_mbps:21.3f} | "
                f"{row.udp_mbps:8.3f} | {row.lost}/{row.packets}"
            )
        lines.append(
            f"  Mean | {loss:17.2f} | {tcp:21.3f} | {udp:8.3f} |"
        )

    lines.extend(["", "Mean receiver throughput (full bar = 5 Mbps)"])
    for enabled, (_, udp, tcp) in averages.items():
        label = "ON " if enabled else "OFF"
        lines.append(f"{label} UDP {bar(udp)}")
        lines.append(f"{label} TCP {bar(tcp)}")

    baseline, protected = averages[False][0], averages[True][0]
    change = baseline - protected
    lines.extend([
        "",
        f"UDP loss reduction (off minus on) = {change:+.3f} percentage points",
        f"Mean QoS loss below 5% = {'yes' if protected < 5 else 'no'}",
    ])
    if change > 0:
        improved = sum(
            before.udp_loss > after.udp_loss
            for before, after in zip(samples[False], samples[True])
        )
        lines.append(f"Lower UDP loss with QoS in {improved}/{TRIALS} pairs.")
    else:
        lines.append("These runs show no reduction in mean UDP loss.")
    lines.append("Three pairs are descriptive. No significance test was run.")
    # Retain forwarding evidence after teardown. A dash means no dedicated
    # OVS class in the shared FIFO baseline.
    for enabled in (False, True):
        for pair, trial in enumerate(samples[enabled], 1):
            for proto, actions, flow_bytes, queue_bytes in trial.counters:
                mode = "ON" if enabled else "OFF"
                lines.append(
                    f"Counter {pair} {mode} {proto} actions={actions} "
                    f"rule_bytes={flow_bytes} class_bytes={queue_bytes or '-'}"
                )
    return "\n".join(lines) + "\n"


def save_report(report):
    """Replace the old report only after the whole new report is written."""
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=OUTPUT.parent,
                            delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(report)
            handle.flush()
            temp.chmod(0o644)
            temp.replace(OUTPUT)
        finally:
            temp.unlink(missing_ok=True)


def benchmark(streams):
    # Defer the dependency so report formatting and --help also work without
    # running as root or having Mininet installed in the controller venv.
    from setup_and_test import run_network

    samples = {False: [], True: []}
    for number in range(1, TRIALS + 1):
        order = (False, True) if number % 2 else (True, False)
        for enabled in order:
            mode = "ON" if enabled else "OFF"
            print(f"\nPair {number}/{TRIALS} | QoS {mode}", flush=True)
            result = run_network(
                qos=enabled, shared=True, cli=False, tcp_streams=streams
            )
            samples[enabled].append(result)
    return format_report(samples, streams)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tcp-streams", type=int, default=1, metavar="N",
                        help="parallel TCP streams, 1 to 8 (default 1)")
    args = parser.parse_args()
    if not 1 <= args.tcp_streams <= 8:
        parser.error("--tcp-streams must be between 1 and 8")
    report = benchmark(args.tcp_streams)
    print("\n" + report, end="")
    save_report(report)
    print(f"Saved {OUTPUT.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Interrupted. No new complete report.")
    except (OSError, RuntimeError, ValueError,
            subprocess.SubprocessError) as exc:
        raise SystemExit(f"Benchmark failed. No new report. {exc}") from exc
