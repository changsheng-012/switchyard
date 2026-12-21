"""Small deterministic packet model used only by the browser simulator.

The Linux experiment measures iperf3 traffic independently. Here the TCP
source is an offered load with bursts, without ACKs or congestion control.
"""

from collections import deque
from dataclasses import dataclass
from math import ceil, sin, tau
from random import Random
from typing import Optional

SECONDS = 10
PACKET_BITS = 8000
LINK_MBPS = 5
BINS = 50
SLOTS = LINK_MBPS * 1_000_000 * SECONDS // PACKET_BITS
SLOT_MS = SECONDS * 1000 / SLOTS
UDP, TCP = 0, 1
VIDEOS = (1, 2, 3, 4)
DOWNLOADS = (1, 2, 4, 6)


@dataclass(frozen=True)
class Stream:
    offered: int
    dropped: int
    pending: int
    sent: tuple

    @property
    def mbps(self):
        return sum(self.sent) * PACKET_BITS / SECONDS / 1e6

    @property
    def loss(self):
        return self.dropped * 100 / self.offered

    @property
    def series(self):
        return [n * PACKET_BITS * BINS / SECONDS / 1e6 for n in self.sent]


@dataclass
class VideoArrival:
    """A UDP arrival, its pre-admission buffers and eventual disposition.

    Each byte represents one packet in service order. Snapshot zero is
    either the common FIFO or the video queue. A second buffer holds TCP
    when priority is enabled. Waiting time ends at the scheduling decision.
    """

    number: int
    at_ms: float
    buffers: tuple
    dropped: bool
    wait_ms: Optional[float] = None


@dataclass(frozen=True)
class Run:
    video: Stream
    download: Stream
    arrivals: tuple

    @property
    def utilisation(self):
        return 100 * (self.video.mbps + self.download.mbps) / LINK_MBPS

    @property
    def p95_ms(self):
        """Nearest-rank delay of the video packets that left in the run."""
        times = sorted(row.wait_ms for row in self.arrivals
                       if row.wait_ms is not None)
        return times[ceil(.95 * len(times)) - 1] if times else None


def replay_window(fifo, qos):
    """Return paired arrivals around the first differing admission decision.

    When both policies accept the same packets, inspect a busy point in the
    common buffer. The two inputs must describe the same offered workload.
    """
    if (len(fifo.arrivals) != len(qos.arrivals)
            or fifo.download.offered != qos.download.offered):
        raise ValueError("Replay requires identical traffic.")
    pairs = tuple(zip(fifo.arrivals, qos.arrivals))
    focus = next((i for i, (a, b) in enumerate(pairs)
                  if a.dropped != b.dropped), None)
    if focus is None:
        focus = max(range(2, len(pairs) - 2),
                    key=lambda i: len(pairs[i][0].buffers[0]))
    start = max(0, min(focus - 2, len(pairs) - 5))
    return pairs[start:start + 5]


def _arrivals(rate, kind):
    """Emit the same workload in each policy, with a fixed seed for ties."""
    rng = Random(82 + kind)
    count = rate * SECONDS * 1_000_000 // PACKET_BITS
    # Change the number of file packets in each 200 ms interval, while
    # preserving the chosen ten-second mean. Video arrives at a fixed rate.
    weights = [
        1 if kind == UDP else (
            1 + .26 * sin(tau * i / 17) + .17 * sin(tau * i / 8 + .5)
            + rng.uniform(-.13, .13)
        )
        for i in range(BINS)
    ]
    total, cumulative, emitted = sum(weights), 0.0, 0
    for i, weight in enumerate(weights):
        cumulative += weight
        batch = round(count * cumulative / total) - emitted
        for position in range(batch):
            phase = (position + rng.random()) / batch
            yield (i + phase) * SLOTS / BINS, kind
        emitted += batch


def simulate(video, download, priority):
    """Run one 10 s model and count each packet exactly once.

    One fixed-size packet leaves per 1.6 ms service slot. FIFO has 50
    spaces. Separate 25-packet queues use 7:3 service opportunities when
    both are backlogged. Spare slots can be borrowed subject to the 2 Mbps
    TCP ceiling. This is a teaching model, not a Linux HTB implementation.
    """
    if video not in VIDEOS or download not in DOWNLOADS:
        raise ValueError("Unsupported traffic settings")
    events = sorted([*_arrivals(video, UDP), *_arrivals(download, TCP)])
    queues = [deque(), deque()]
    capacity = 25 if priority else 50
    offered, dropped = [0, 0], [0, 0]
    sent = [[0] * BINS, [0] * BINS]
    arrivals, waiting = [], deque()
    current = 0
    credit = 0
    for slot in range(1, SLOTS + 1):
        while current < len(events) and events[current][0] <= slot:
            instant, kind = events[current]
            current += 1
            offered[kind] += 1
            queue = queues[kind if priority else 0]
            if kind == UDP:
                lanes = queues if priority else queues[:1]
                buffers = tuple(bytes(q) for q in lanes)
                record = VideoArrival(offered[UDP], instant * SLOT_MS,
                                      buffers, len(queue) == capacity)
                arrivals.append(record)
                if not record.dropped:
                    # Video ordering is FIFO within either scheduling policy.
                    waiting.append(record)
            if len(queue) < capacity:
                queue.append(kind)
            else:
                dropped[kind] += 1
        index = 0
        if priority:
            # One TCP packet costs five credits. Each link slot earns two.
            credit = min(10, credit + 2)
            if (queues[TCP] and credit >= 5
                    and (not queues[UDP] or slot % 10 in (3, 6, 9))):
                index = TCP
                credit -= 5
        if queues[index]:
            kind = queues[index].popleft()
            if kind == UDP:
                record = waiting.popleft()
                record.wait_ms = slot * SLOT_MS - record.at_ms
            sent[kind][(slot - 1) * BINS // SLOTS] += 1

    def summary(kind):
        pending = sum(queue.count(kind) for queue in queues)
        return Stream(offered[kind], dropped[kind], pending, tuple(sent[kind]))

    return Run(summary(UDP), summary(TCP), tuple(arrivals))
