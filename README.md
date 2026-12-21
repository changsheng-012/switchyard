# Switchyard

**SDN-Based Dynamic QoS Controller** · Patel Raj Dharmeshkumar · Nirma University

[![Python checks](https://github.com/changsheng-012/switchyard/actions/workflows/checks.yml/badge.svg)](https://github.com/changsheng-012/switchyard/actions/workflows/checks.yml)
[![Mininet experiment](https://github.com/changsheng-012/switchyard/actions/workflows/mininet.yml/badge.svg)](https://github.com/changsheng-012/switchyard/actions/workflows/mininet.yml)

[**Open the interactive lab**](https://changsheng-012.github.io/switchyard/) · [**Download the project ZIP**](https://github.com/changsheng-012/switchyard/archive/refs/heads/main.zip)

At 184.98 ms, video packet **#70** arrives at a busy switch. In the default
simulation, one policy drops it. The other sends it 2.22 ms later. Open
**Replay** and step through packets #68 to #72 to see why.

[![Model replay of packet 70 with shared FIFO and priority queues](web/replay.svg)](https://changsheng-012.github.io/switchyard/)

Switchyard combines a browser simulator with a separate Ryu and Mininet
experiment. The simulator exposes the contents of each buffer at arrival.
The Linux experiment measures receiver loss and throughput, then checks
the installed OpenFlow actions and Linux queue counters.

**What happened on Linux?** In [three paired Mininet trials](https://github.com/changsheng-012/switchyard/actions/runs/50808046842),
shared FIFO lost 38 of 9,375 UDP packets. Priority QoS lost 0 of 9,375.
Mean TCP throughput fell from 1.856 to 1.800 Mbps. Select **View measured
results** in the simulator to inspect the raw counts and queue actions.

[Start here](#start-here) · [Architecture](#architecture) · [Installation](#installation) · [Manual lab](#how-to-run) · [Results](#results) · [Development](#development)

## Start here

### Try it on Windows, macOS or Linux

Download the project ZIP above, extract it and open `docs/index.html` in a recent browser. The
self-contained page works offline. There is no package installation for the
simulator. The online version runs the same model.

1. Leave video at **3 Mbps** and download at **4 Mbps**. Together they
   offer 7 Mbps to a link that can forward just 5 Mbps.
2. Select **Priority QoS**. Look for Q1 and Q0 on the diagram. Compare the
   video loss with the file throughput. Select **Compare policies** to
   place the two outcomes side by side.
3. Select **Replay**. The two queues show the same video arrival. A blue
   block is a video packet, green is file data and grey is free space.
4. Open **Flow table**, choose the download row and select **FlowMod**.
   The controller selects queue 0 before sending the packet out of port 2.
   Switch to **Shared FIFO** to see how the actions change.
5. Try 4 Mbps of video and a 1 Mbps download. The smaller video buffer
   can lose packets during a burst, even when the average load fits.
   **Reset** returns to the first experiment.

**The simulator uses a Python packet model.** Its animated markers show
direction. The flow inspector uses representative rules. **Benchmarks →
Lab results** displays a recorded Ubuntu experiment. Importing your own log
replaces the example in the generated local report.

### Run the actual networking lab

Use an isolated Ubuntu 22.04 VM with Python 3.10, a working internet
connection for installation and sudo access. Open a terminal in the
extracted project directory. Run this once as an ordinary user.

```bash
bash run_lab.sh --install
```

The launcher installs packages, starts Ryu on loopback, prepares Open
vSwitch, runs the split-path demonstration and then runs six shared-link
trials. It connects the switch to Ryu after its queues are ready. Each
successful run prints the path to `runs/<run-id>/report.html`. Open that
page to compare the three pairs and expand **Switch counters**. The same
folder contains `benchmark_output.txt`, `controller.log`, `demonstration.log`
and `benchmark.log`. Run `bash run_lab.sh` to repeat without reinstalling.

The manual instructions below are an alternative to the launcher. Use
one method at a time because both need port 6653 and bridge `s1`.

## Overview

Imagine a student on a video call while a lab computer downloads a large
dataset. When the two streams leave through the same busy port, a single
FIFO queue can fill. Late or dropped video packets interrupt the call.
A TCP transfer can usually recover through retransmission.

Traditional switches can implement QoS. The challenge in this lab is deciding
which new flows should use which queue and applying that decision consistently.
Ryu learns where the hosts are, inspects the first packet of each flow and
programmes Open vSwitch (OVS) over OpenFlow 1.3. OVS forwards subsequent
packets in the data plane. Linux schedules the packets at the output port.

The policy treats IPv4 UDP as video and IPv4 TCP as bulk traffic.
These are experimental labels. DNS also uses UDP, video can use TCP, and QUIC
can carry downloads over UDP. Queue selection happens dynamically per flow.
The bandwidth allocations stay fixed throughout a trial.

## Architecture

![Video and file traffic share port 2 under Ryu control](web/topology.svg)

The diagram shows the shared-link benchmark with QoS enabled. Both flows
leave through `s1-eth2`. The dashed lines carry control messages.

```mermaid
flowchart TD
    R["Ryu on 127.0.0.1:6653"]
    U["h1 · UDP sender"] -->|"10 Mbps · port 1"| S["s1 · Open vSwitch"]
    T["h3 · TCP sender"] -->|"10 Mbps · port 3"| S
    S -.->|"PacketIn"| R
    R -.->|"FlowMod and PacketOut"| S
    S -->|"SetQueue 1"| V["UDP · higher priority"]
    S -->|"SetQueue 0"| B["TCP · lower priority"]
    V --> E["s1-eth2 · HTB parent"]
    B --> E
    E -->|"5 Mbps total"| D["h2 · both receivers"]
```

| Host | IPv4 address | Switch port | Link rate | One-way link delay | Packet limit |
| --- | --- | --- | ---: | ---: | ---: |
| h1 | `10.0.0.1/24` | `s1-eth1` | 10 Mbps | 5 ms | 100 |
| h2 | `10.0.0.2/24` | `s1-eth2` | **5 Mbps** | 5 ms | 50 |
| h3 | `10.0.0.3/24` | `s1-eth3` | 10 Mbps | 5 ms | 100 |

### What happens to the first packet

1. Ryu installs a priority-zero table miss. OVS sends an unmatched frame to
   the controller in a `PacketIn`.
2. Ryu records the source MAC and ingress port, separately for each switch.
   It floods an unknown destination without caching that flood.
3. For a known destination, Ryu matches the Ethernet addresses, ingress port,
   IPv4 addresses, IP protocol and transport ports for TCP or UDP. ARP and
   ICMP rules stay separate so a ping cannot bypass later classification.
4. The `FlowMod` contains `OFPActionSetQueue` **before** `OFPActionOutput`.
   The same ordered actions in `PacketOut` forward the first packet exactly
   once. The switch handles matching packets until the rule expires.
5. The controller removes its stale rules on reconnect and invalidates rules
   when a MAC changes ports. Learned flows expire after 30 seconds idle or
   300 seconds in total.

### Queue policy

The Bash script creates the queues through OVSDB. Linux Hierarchical Token
Bucket (HTB) allocates minimum rates, then lets classes borrow spare capacity
up to their ceilings. A smaller priority number gets first access to spare
capacity. OpenFlow rule priority and HTB scheduling priority are separate.

| Queue | Lab traffic | Minimum | Configured ceiling | HTB priority |
| ---: | --- | ---: | ---: | ---: |
| 0 | TCP bulk and default traffic | 1.5 Mbps | 2 Mbps | 1 |
| 1 | UDP video | 3.5 Mbps | 8 Mbps | 0 |

**The 5 Mbps parent is the hard limit on port 2.** An 8 Mbps queue setting
cannot create 8 Mbps of capacity there. The 3.5 Mbps allocation leaves room
for headers on the 3 Mbps UDP stream. TCP payload throughput can be below
2 Mbps because of overhead, retransmissions and contention.

Mininet's `TCLink` and OVS both use the Linux root queueing discipline.
The setup script replaces the Mininet root on each switch egress, restores
the link rate, and adds a 5 ms `netem` leaf under each OVS class. Each
leaf gets half the original packet budget. On port 2, two 25-packet leaves
replace one 50-packet FIFO. The host ends keep the original `TCLink` limits.
This comparison measures the combined effect of queue separation, scheduling
and rate limits.

## Features

| File | Responsibility |
| --- | --- |
| `smart_switch.py` | OpenFlow 1.3 learning switch, per-flow queue selection and green TCP / blue UDP logs |
| `setup_and_test.py` | Topology, checks, concurrent traffic, optional Mininet CLI and teardown |
| `setup_ovs_queues.sh` | Per-port HTB setup, delay restoration and cleanup of project-owned rows |
| `benchmark_results.py` | Three paired trials, receiver metrics, arithmetic means and text chart |
| `requirements.txt` | Ryu 4.34 for the controller environment |
| `run_lab.sh` | One-terminal installation, lab orchestration and HTML reports |
| `model.py` | Deterministic packet arrivals, service and finite-buffer accounting |
| `workbench.py` and `web/` | Python site generator, custom vector topology, styles and local fonts |
| `reports.py` | Strict import of the six trials, with optional forwarding counters |
| `tests/` | Offline checks with standard-library test doubles |

## Prerequisites

Use **Ubuntu 22.04 LTS with Python 3.10**, on a dedicated Linux machine or VM.
On Windows, an Ubuntu VM is the simplest option. WSL2 requires a kernel with
Open vSwitch, network namespaces, veth pairs, HTB and netem support. If the
kernel lacks these features, use an Ubuntu VM for the lab.

Use a system with `sudo` access and no other bridge named `s1`. Run one
topology at a time. Keep the extracted directory intact. Open each terminal
in that directory. Run Ryu as your ordinary user and use the system Python
with `sudo` for Mininet.

## Installation

For a manual setup, install the Linux networking tools and check kernel support.

```bash
sudo apt update
sudo apt install -y mininet openvswitch-switch iperf3 iproute2 iputils-ping \
  ethtool kmod telnet python3-venv python3-dev build-essential
sudo modprobe openvswitch
sudo modprobe sch_htb
sudo modprobe sch_netem
sudo service openvswitch-switch start
sudo ovs-vsctl show
/usr/bin/python3 -c 'from mininet.net import Mininet'
chmod +x setup_ovs_queues.sh
```

If apt cannot locate Mininet, enable Ubuntu's `universe` repository. If
iperf3 asks whether to run as a daemon, choose **No**. Each trial starts
its own one-off servers inside the emulated hosts.

Create a separate environment for Ryu. The pinned build tools keep its
legacy installer compatible. Install Mininet through apt only.

```bash
/usr/bin/python3 -m venv .venv
.venv/bin/python -m pip install "pip==24.3.1" "setuptools==67.6.1" \
  "wheel==0.45.1" "pbr==6.1.1"
.venv/bin/python -m pip install --no-build-isolation \
  "eventlet==0.40.3" -r requirements.txt
.venv/bin/python -m pip check
```

## How to run

### 1. Start Ryu in terminal A

```bash
.venv/bin/python smart_switch.py
```

Leave this running. The entry point invokes Ryu's manager on
`127.0.0.1:6653`. It supplies the compatibility fallback for the removed
Eventlet `ALREADY_HANDLED` symbol inside the controller process. No installed
package files are edited. Set `NO_COLOR=1` for plain logs.

### 2. Run the three-host demonstration in terminal B

```bash
sudo /usr/bin/python3 setup_and_test.py
```

The script builds the disconnected switch, configures all three egress ports,
checks the rate and delay settings, attaches Ryu, and waits for the table
miss. It then pings h2 from h1, warms up the TCP path and starts both
10-second clients. The UDP client sends 3 Mbps to h2 on port 5001. The TCP
client sends to h3 on port 5201. The default run opens the Mininet CLI when
the tests finish.

At the `mininet>` prompt, inspect the network and then release it.

```text
nodes
net
h1 ping -c 3 h2
sh ovs-ofctl -O OpenFlow13 dump-flows s1
sh tc -s class show dev s1-eth2
exit
```

### Optional manual queue setup

To configure port 2 yourself, use this command in terminal B for a fresh run.
It pauses after the ports exist and before the controller is connected.

```bash
sudo /usr/bin/python3 setup_and_test.py --manual-queues
```

When prompted, use terminal C to configure the bottleneck and inspect it.

```bash
sudo bash setup_ovs_queues.sh s1 2
sudo ovs-vsctl list queue
sudo tc -s class show dev s1-eth2
sudo tc qdisc show dev s1-eth2
```

Return to terminal B, press Enter, and type `exit` once the CLI opens.
Do not start a second topology while the first is running.

### 3. Measure the effect of QoS in terminal B

Keep Ryu running. The benchmark creates a clean network for each of six runs
and handles all queue configuration automatically.

```bash
sudo /usr/bin/python3 benchmark_results.py
cat benchmark_output.txt
python3 workbench.py --report benchmark_output.txt
```

Open the new `report.html` in the working directory. The six trials take
60 seconds of traffic, plus topology setup, pings and teardown. At the end, press Ctrl+C in terminal A to stop Ryu.

## Testing strategy

### Why there are two traffic patterns

| Test | UDP path | TCP path | What the test establishes |
| --- | --- | --- | --- |
| Original demonstration | h1 → h2 | h1 → h3 | Learning, classification and queue selection on different outputs |
| Paired comparison | h1 → h2 | h3 → h2 | Both streams compete for the same 5 Mbps egress |

In the original pattern, the streams share h1's 10 Mbps access link, but the
TCP packets leave through port 3. They never enter h2's bottleneck queue.
The comparison uses h3 as an independent TCP sender and runs two servers on
h2, one per port. This isolates congestion at the intended output.

For a single shared-link trial in either mode, run one of these commands.

```bash
sudo /usr/bin/python3 setup_and_test.py --shared --baseline --no-cli
sudo /usr/bin/python3 setup_and_test.py --shared --no-cli
```

- **Baseline.** Datapath ID `0xba5e` tells the same controller to omit
  `SetQueue`. Mininet supplies the single FIFO and the same link limits.
- **QoS.** Datapath ID `1` enables queue selection. Every switch output has
  queues 0 and 1, including the return paths for acknowledgements.
- **Traffic.** Both clients start before the tester waits for results.
  The UDP payload is 1,200 bytes. One TCP stream runs by default. Both
  protocols use iperf3 and both receivers produce JSON.
- **Evidence.** The tester checks the negotiated OpenFlow table miss, ping,
  active data rules and their output actions. In QoS mode it also checks
  transmitted bytes in the Linux classes. In a live CLI, inspect the flows
  before the 30-second idle timeout.
- **Reporting.** Each pair uses the same workload. The order alternates
  off/on, on/off, off/on. Failed or incomplete runs stop the comparison.
  A previous report is replaced only after all three pairs complete.

### Reading the numbers

UDP loss is the server's reported lost datagrams as a percentage of the
total. TCP throughput uses received bits per second divided by 1,000,000.
The chart compares received Mbps on the same scale. Older iperf3 releases
can supply UDP interval bytes in place of a separate receiver rate.

Subtract the mean loss with QoS from the baseline mean. A positive value
indicates a reduction in **percentage points**. Check each pair as well as
the mean. Loss below 5% is a target. A baseline of 30–50% is a hypothesis.
Neither is guaranteed. Buffering and TCP congestion control can keep loss
low in both modes. Low loss alone cannot establish video quality or latency.

If a single connection causes little congestion, keep that report and run a
separate four-stream stress test. Label the two workloads separately.

```bash
cp benchmark_output.txt benchmark_single_stream.txt
sudo /usr/bin/python3 benchmark_results.py --tcp-streams 4
cat benchmark_output.txt
```

## Results

### Measured on a Linux VM

The [recorded run](https://github.com/changsheng-012/switchyard/actions/runs/50808046842)
used [revision 0d4757a](https://github.com/changsheng-012/switchyard/commit/0d4757a82556a1c25193e65c7ae7d3266a932049)
on an Ubuntu 22.04 GitHub-hosted VM with Mininet 2.3.0, Open vSwitch 2.17.12,
Ryu 4.34 and iperf3 3.9. Each ten-second trial sent 3 Mbps of UDP traffic and
one TCP stream to h2. The sender hosts were different. Both data flows
left the switch through port 2.

| Measured at the receivers | Shared FIFO | Priority QoS |
| --- | ---: | ---: |
| UDP packets lost in each trial | 10, 14, 14 | 0, 0, 0 |
| UDP datagrams lost / sent | 38 / 9,375 | 0 / 9,375 |
| Mean UDP loss | 0.41% | 0.00% |
| Mean UDP throughput | 2.944 Mbps | 2.949 Mbps |
| Mean TCP throughput | 1.856 Mbps | 1.800 Mbps |

UDP loss fell by **0.405 percentage points**. TCP gave up about **0.056 Mbps**.
All three pairs favoured the priority policy for UDP loss. The baseline loss
was much lower than the proposed 30–50%. Real TCP adjusts its sending rate,
while the browser's file source continues offering a fixed average load.
The two workloads differ. These short runs establish neither a guaranteed
loss rate nor an improvement in call quality or end-to-end delay.

[Inspect the receiver output and 12 switch checks](evidence/receiver-results.txt).
The checked-in report is the final text block from the job log, with the
logging timestamps removed. Its [run number](evidence/run.txt) links the
browser view to the experiment. The public reference stays fixed across
runs. The **Mininet experiment** workflow also provides a manual run option
under **Actions** and retains a fresh report, software versions and receiver
output as a short-lived artifact.

### Replay the scheduling decision

For each offered load, both policies process identical arrivals. The simulator
saves the queue contents just before each UDP packet arrives. Replay selects
the first packet whose admission differs. If both policies agree throughout,
it shows a busy point in the shared queue. The five consecutive arrivals
give local context. They are illustrative and never used to compute the
full-run averages.

**Video queue wait** measures the time between a generated arrival and the
slot when the switch selects that packet. The p95 value is the nearest-rank
95th percentile over all **sent** UDP packets in the 10-second simulation.
Dropped and still-queued packets have no completed wait. Compare p95 with
loss to avoid overlooking those packets. Propagation and receiver processing
are outside this metric.

### Reproducible browser example

These figures come from `simulate(3, 4, priority)`. They illustrate
the model's default workload. The Linux measurements appear separately above.

| Model outcome over 10 seconds | Shared FIFO | Priority QoS |
| --- | ---: | ---: |
| UDP packets dropped out of 3,750 | 1,107 | 0 |
| UDP loss | 29.52% | 0.00% |
| Video delivered | 2.10 Mbps | 3.00 Mbps |
| File delivered | 2.90 Mbps | 2.00 Mbps |
| Video queue wait, p95 | 79.93 ms | 2.89 ms |

The model has 6,250 transmission slots. One 1,000-byte packet takes
1.6 ms on the 5 Mbps link. A fixed seed gives both policies identical
arrivals. A shared FIFO holds 50 packets. With separate queues each class
holds 25 packets, with seven of ten busy slots favouring video. File traffic
can borrow spare slots up to its 2 Mbps cap. Packets left waiting at the
deadline are counted separately from drops. Chart points cover 200 ms.

The Python model omits Linux HTB internals, TCP congestion control, ACKs,
retransmissions, packet headers and link propagation. The real lab uses
iperf3, actual TCP feedback and 1,200-byte UDP payloads. Treat the two
experiments separately.

### Inspecting a local run

The local HTML report contains the receiver rates, loss, raw packet counts
and six individual rows. Its **Change** column is priority minus FIFO.
A negative loss change means less loss. The text report expresses the
same result as a positive reduction and uses the original rates before
rounding. The HTML view checks the reported means against the trial rows
and preserves the original means to avoid a second rounding step.

Each of the 12 switch checks records the action and byte count of one active
data rule. With multiple TCP connections it shows one matching rule. The
Linux class count covers all flows using that queue. A dash indicates
there was no dedicated OVS queue in the baseline. Reports from the earlier
six-file lab can still be imported without these counters.

To regenerate the view from an existing measurement, run the following
command, substituting the path to your own report.

```bash
python3 workbench.py --report benchmark_output.txt
```

The generated `report.html` is placed beside the input. The parser rejects
missing pairs, inconsistent lost/total values and incomplete counter sets.
It cannot authenticate the file's origin. Keep the run logs with the report.

## Development

The controller and experiment use Python and Bash. The frontend is
generated by Python with native HTML controls, CSS and inline SVG.
No JavaScript, Node, external font service or browser network access is
required. Change `web/screen.html`, `web/style.css`, `web/topology.svg` or
the Python model, then regenerate the page and run the offline suite.

```bash
python3 -B workbench.py
bash run_lab.sh --check
```

On Windows, `py -3 workbench.py` and `py -3 -m unittest discover -s tests -v`
run the Python parts. The offline checks cover conservation, queue actions,
report validation, example OpenFlow calls and page generation. Ryu and
Mininet are replaced with test doubles for those checks. A separate
**Mininet experiment** job runs the Linux network on an isolated runner.

### GitHub Pages

The [live demo](https://changsheng-012.github.io/switchyard/) is served
from this repository. Use the download link at the top for a copy of the
whole project. Unzip it and open the directory containing `run_lab.sh`.
Use `bash run_lab.sh --check` to run the offline checks.

### Publishing a standalone copy

Keep `docs/index.html` in source control. The checks workflow runs the
offline tests on pushes and pull requests. After pushing the repository,
open **Settings → Pages**, choose **Deploy from a branch**, select `main`
and `/docs`, then save. See the [GitHub Pages publishing guide](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site).

Only the standalone demo belongs under `docs/`. Logs, reports, virtual
environments and measurement directories are ignored by Git. Review
`git status` before pushing. The static demo cannot start a Linux network.

The bundled DM Sans, DM Mono and Space Grotesk fonts include their SIL
Open Font License notices in [web/fonts](web/fonts). The generated HTML
includes these notices as well.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `No module named mininet` | Use `sudo /usr/bin/python3` for the topology and benchmark. |
| `get_script_args` or `ALREADY_HANDLED` error | Repeat the pinned virtual environment installation and start the controller with `.venv/bin/python smart_switch.py`. |
| Missing `s1-eth2` | Wait for the manual prompt or let the tester configure the queues automatically. |
| No table miss on port 6653 | Check terminal A and `ss -ltn 'sport = :6653'`. Only this project's controller installs the expected cookie. |
| Missing HTB classes or delay | Inspect `sudo tc class show dev s1-eth2` and `sudo tc qdisc show dev s1-eth2` while the network exists. Check the kernel modules and OVS service. |
| `s1 already exists` | Exit the other Mininet CLI. After a crash, inspect `sudo ovs-vsctl show`. Use `sudo mn -c` only on a dedicated lab with no other active experiments. |

The tester stops its own iperf3 children and removes its tagged OVS records
on exit. To clear a leftover project policy after an interrupted run, use
`sudo bash setup_ovs_queues.sh s1 2 --clear` for the affected port.

## Future enhancements

- Evaluate an ML classifier against labelled traffic, including QUIC and DNS.
- Expose per-flow counters, loss and queue utilisation through a read-only REST API.
- Extend the topology to several switches and test changing bottlenecks.
- Measure delay and jitter under load and repeat longer trials across workloads.

## Technical references

- [Ryu OpenFlow 1.3 message and action reference](https://ryu.readthedocs.io/en/latest/ofproto_v1_3_ref.html)
- [Open vSwitch QoS and queue configuration](https://docs.openvswitch.org/en/latest/faq/qos/)
- [OVSDB schema and Linux HTB parameters](https://www.openvswitch.org/support/dist-docs/ovs-vswitchd.conf.db.5.html)
- [Mininet TCIntf and netem options](https://mininet.org/api/classmininet_1_1link_1_1TCIntf.html)
- [ESnet iperf3 options and JSON output](https://software.es.net/iperf/invoking.html)
- [Ryu build compatibility issue](https://github.com/faucetsdn/ryu/issues/201) and [Eventlet import issue](https://github.com/faucetsdn/ryu/issues/169)
