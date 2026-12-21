"""Parse the text emitted by benchmark_results.py, never the demo figures."""

import math
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import mean

HEADER = "SDN-Based Dynamic QoS Controller | Shared egress benchmark"
WORKLOAD = "5 Mbps egress | 10 seconds per run | TCP streams "


@dataclass(frozen=True)
class Sample:
    loss: float
    tcp: float
    udp: float
    lost: int
    packets: int


@dataclass(frozen=True)
class Report:
    completed: datetime
    streams: int
    fifo: tuple
    qos: tuple
    counters: tuple = ()
    summaries: tuple = ()

    def averages(self, group):
        if self.summaries and group is self.fifo:
            return self.summaries[0]
        if self.summaries and group is self.qos:
            return self.summaries[1]
        return row_means(group)


def row_means(group):
    return tuple(mean(getattr(row, field) for row in group)
                 for field in ("loss", "udp", "tcp"))


def read_report(path):
    """Reject missing pairs, implausible rows and unrelated input files."""
    path = Path(path)
    if path.stat().st_size > 64 * 1024:
        raise ValueError("Expected a small benchmark_output.txt file.")
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if not lines or lines[0].strip() != HEADER:
        raise ValueError("Expected the Switchyard benchmark header.")
    groups = {"QoS OFF": [], "QoS ON": []}
    counters = {}
    summaries = {}
    sections = set()
    current = section = None
    completed = streams = None
    for line in lines[1:]:
        line = line.strip()
        if line.startswith("Counter "):
            match = re.fullmatch(
                r"Counter ([123]) (ON|OFF) (udp|tcp) actions=(\S+) "
                r"rule_bytes=([0-9]+) class_bytes=([0-9]+|-)", line
            )
            if not match:
                raise ValueError("Malformed OpenFlow evidence.")
            pair, mode, proto, action, flow, htbytes = match.groups()
            key = int(pair), mode, proto
            queue = 1 if proto == "udp" else 0
            prefix = f"set_queue:{queue}," if mode == "ON" else ""
            if (key in counters or int(flow) < 4096
                    or action not in (prefix + "output:2", prefix + "2")
                    or (mode == "OFF" and htbytes != "-")
                    or (mode == "ON" and htbytes == "-")
                    or (mode == "ON" and not int(htbytes))):
                raise ValueError("Inconsistent forwarding evidence.")
            counters[key] = (*key, action, int(flow),
                             None if htbytes == "-" else int(htbytes))
        elif line.startswith("Completed "):
            completed = datetime.fromisoformat(line[10:])
        elif line.startswith(WORKLOAD):
            streams = int(line.rsplit(" ", 1)[-1])
        elif line in groups:
            if line in sections:
                raise ValueError("Duplicate policy section.")
            sections.add(line)
            section = line
            current = groups[line]
        elif re.match(r"^Mean\s*\|", line):
            if not current or len(current) != 3 or section in summaries:
                raise ValueError("Invalid mean row.")
            _, loss, tcp, udp, _ = line.split("|")
            values = float(loss), float(udp), float(tcp)
            # The writer averages before printing rounded rows. Allow at
            # most one unit of the last printed place across both roundings.
            tolerances = (.010001, .001001, .001001)
            for given, observed, limit in zip(values, row_means(current),
                                              tolerances):
                if (not math.isfinite(given) or given < 0
                        or abs(given - observed) > limit):
                    raise ValueError("Mean inconsistent with trials.")
            summaries[section] = values
        elif re.match(r"^\d+\s*\|", line):
            if current is None:
                raise ValueError("Trial without a policy.")
            index, loss, tcp, udp, counts = line.split("|")
            lost, packets = map(int, counts.split("/"))
            row = Sample(float(loss), float(tcp), float(udp), lost, packets)
            if int(index) != len(current) + 1:
                raise ValueError("Trial numbering must be consecutive.")
            if not (0 <= lost <= packets and packets > 0
                    and 0 <= row.loss <= 100
                    and 0 <= row.udp <= 10 and 0 < row.tcp <= 10
                    and math.isclose(100 * lost / packets, row.loss,
                                     abs_tol=.011)):
                raise ValueError("Inconsistent receiver summary.")
            current.append(row)
    if not completed or not streams or not 1 <= streams <= 8:
        raise ValueError("Missing or invalid benchmark metadata.")
    if any(len(rows) != 3 for rows in groups.values()):
        raise ValueError("A full run contains three pairs of measurements.")
    if counters and len(counters) != 12:
        raise ValueError("Incomplete switch counters.")
    if summaries and len(summaries) != 2:
        raise ValueError("Missing policy mean.")
    values = tuple(summaries[name] for name in groups if name in summaries)
    return Report(completed, streams, tuple(groups["QoS OFF"]),
                  tuple(groups["QoS ON"]), tuple(sorted(counters.values())),
                  values)
