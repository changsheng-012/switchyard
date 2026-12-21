#!/usr/bin/env python3
"""Build a self-contained Switchyard page from Python model or Mininet data."""

import argparse
import base64
from html import escape
from pathlib import Path
import re

from model import BINS, DOWNLOADS, TCP, UDP, VIDEOS, replay_window, simulate
from reports import read_report

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
REPO = "https://github.com/changsheng-012/switchyard"
PAGES = ("sim", "replay", "flows", "compare", "labview", "guide")


def icon(key):
    if key == "flows":
        key = "flow"
    return ('<svg class="icon" aria-hidden="true" viewBox="0 0 24 24">'
            f'<use href="#s-{key}"/></svg>')


def symbols():
    result = []
    for line in (WEB / "icons.txt").read_text(encoding="utf-8").splitlines():
        key, path = line.split(" ", 1)
        result.append(f'<symbol id="s-{key}" viewBox="0 0 24 24">'
                      f'<path d="{path}"/></symbol>')
    return ('<svg class="symbols" aria-hidden="true">'
            + "".join(result) + '</svg>')


def fonts():
    families = [
        ("Space Grotesk", 700, "SpaceGrotesk_700Bold"),
        ("DM Sans", 700, "DMSans_700Bold"),
        ("DM Sans", 400, "DMSans_400Regular"),
        ("DM Mono", 400, "DMMono_400Regular"),
    ]
    blocks = []
    for name, weight, filename in families:
        data = (WEB / "fonts" / (filename + ".ttf")).read_bytes()
        encoded = base64.b64encode(data).decode("ascii")
        blocks.append("@font-face{" + f"font-family:'{name}';"
                      f"font-weight:{weight};font-display:swap;"
                      f"src:url(data:font/ttf;base64,{encoded}) "
                      "format('truetype');"
                      "}")
    return "".join(blocks)


def option(group, key, initial, name, kind="radio"):
    checked = "checked" if initial else ""
    return (f'<input type="{kind}" name="{group}" value="{key}" id="{key}" '
            f'aria-label="{name}" {checked}>')


def states(keys, content, css):
    """Native radios select one precomputed state. No client runtime needed."""
    name = "view-" + "-".join(keys)
    conditions = "".join(f"#{key}:checked~" for key in keys)
    css.append(conditions + ".shell ." + name + "{display:block}")
    return f'<div class="state {name}">{content}</div>'


def controls(real, css):
    pages = zip(PAGES, ("Simulator", "Replay", "Flow table", "Benchmarks",
                        "Lab results", "Field guide"))
    nav, menu, fields = [], [], []
    for key, name in pages:
        nav.append(option("page", key, key == ("labview" if real else "sim"),
                          name))
        if key not in ("guide", "labview"):
            menu.append(f'<label for="{key}">{icon(key)}{name}</label>')
    for tag, rates, default, kind in (("v", VIDEOS, 3, "Video"),
                                      ("t", DOWNLOADS, 4, "Download")):
        for speed in rates:
            key = tag + str(speed)
            fields.append(option(kind, key, speed == default,
                                 f"{kind} {speed} Mbps"))
            css.append(f'#{key}:checked~.shell [for={key}]'
                       '{background:white;box-shadow:0 1px 3px #16233426;'
                       'color:var(--ink);font-weight:700}')
            css.append(f'#{key}:checked~.shell' + '{--pace' + tag
                       + f':{5 / (speed + .8):.2f}s' + '}')
    for group, first, second in (
        ("policy", ("fifo", "Shared FIFO"), ("qos", "Priority QoS")),
        ("trace", ("tracev", "Video flow"), ("tracet", "Download flow")),
    ):
        for key, name in (first, second):
            fields.append(option(group, key, key == first[0], name))
    for k in ("miss", "inspect", "install", "send"):
        fields.append(option("step", k, k == "install", k.title()))
        css.append(f'#{k}:checked~.shell .steps [for={k}]'
                   '{background:#e2ebfc;color:#1146a3}')
    fields.append(option("motion", "motion", False, "Pause packets",
                         "checkbox"))
    for i in range(5):
        key = f"frame{i}"
        fields.append(option("frame", key, i == 2, f"Arrival {i + 1} of 5"))
        css.append(f"#{key}:checked~.shell .strip [for={key}]"
                   "{background:var(--ink);color:white;"
                   "box-shadow:inset 0 -4px var(--hot)}")
    css.extend([
        "#compare:checked~form .labbody{display:none}",
        "#labview:checked~form .modelbody{display:none}",
    ])
    for key in re.findall(r' id="(\w+)"', "".join(fields + nav)):
        sep = "form " if key in PAGES else ""
        css.append(f'#{key}:focus-visible~{sep}.shell [for={key}]'
                   '{outline:3px solid #3476cf;outline-offset:3px}')
    return {"NAVINPUTS": "".join(nav), "NAV": "".join(menu),
            "SETTINGS": "".join(fields)}


def load_meter(video, download):
    total = video + download
    extent = max(5, total)
    excess = max(0, total - 5)
    text = (f'{excess} Mbps over capacity' if excess else
            f'{5 - total} Mbps spare' if total < 5 else 'At link capacity')
    marker = icon("alert" if excess else "tick")
    overflow = (f'<b style="width:{100 * excess / extent:.3f}%"></b>'
                if excess else "")
    return f'''<div class="spread">Offered load
    <span class="mono">{total} / 5 Mbps</span></div>
    <div class="meter" aria-hidden="true">
    <b class="blue" style="width:{100 * video / extent:.3f}%"></b>
    <b class="green" style="width:{100 * download / extent:.3f}%"></b>
    {overflow}</div><p class="{'over' if excess else ''}">{marker}{text}</p>'''


def metrics(run):
    v, t = run.video, run.download
    return f'''<div class="numbers">
    <div class="metric"><div class="setting-label">UDP loss</div>
    <strong class="{'loss' if v.dropped else ''}">{v.loss:.2f}%</strong>
    <p>{v.dropped:,} of {v.offered:,} dropped</p></div>
    <div class="metric"><div class="setting-label"><b class="key blue"></b>
    <span class="wide">Video delivered</span>
    <span class="narrow">Video</span></div>
    <strong>{v.mbps:.2f}</strong> <small>Mbps</small>
    <p>{sum(v.sent):,} sent · {v.pending} queued</p></div>
    <div class="metric"><div class="setting-label"><b class="key green"></b>
    <span class="wide">File delivered</span>
    <span class="narrow">File</span></div>
    <strong>{t.mbps:.2f}</strong> <small>Mbps</small>
    <p>{sum(t.sent):,} sent · {t.pending} queued</p></div></div>'''


def plot(run):
    """Draw the 50 consecutive 200 ms delivery intervals, including zeros."""
    marks = []
    for rate in range(6):
        y = 172 - rate * 30
        marks.append(f'<path d="M47 {y}H737" stroke="#e1e6eb" '
                     'stroke-dasharray="3 4"/>'
                     f'<text x="30" y="{y + 4}" text-anchor="end">'
                     f'{rate}</text>')
    for second in range(0, 11, 2):
        marks.append(f'<text x="{47 + 69 * second}" y="201" '
                     f'text-anchor="middle">{second}s</text>')
    for source, colour in ((run.download, "#058d70"), (run.video, "#2767df")):
        path = " ".join(
            f"{47 + 690 * (i + .5) / BINS:.1f},{172 - rate * 30:.1f}"
            for i, rate in enumerate(source.series)
        )
        marks.append(f'<polyline points="{path}" stroke="{colour}" '
                     'fill="none" stroke-width="2.6" stroke-linejoin="round" '
                     'stroke-linecap="round"/>')
    return ('<svg class="plot" role="img" aria-label="Model throughput in '
            'Mbps, sampled every 200 milliseconds for ten seconds" '
            'viewBox="0 0 760 216">' + "".join(marks) + "</svg>")


def insight(fifo, qos, on):
    delta = fifo.video.loss - qos.video.loss
    if abs(delta) < .001:
        return ("Neither policy drops video packets at this load. "
                "Raise the download demand to test a busier link. "
                "The priority rule still caps file traffic at 2 Mbps.")
    if delta < 0:
        return ("Video loses more packets with priority here. At this load, "
                "the 25-packet video queue can fill during bursts that a "
                "shared 50-packet queue absorbs.")
    if not on:
        return (f"The shared queue drops <b>{fifo.video.dropped:,} video "
                "packets</b> during file bursts. Choose Priority QoS to "
                "test a separate queue for the call.")
    return (f"Priority lowers video loss by <b>{delta:.2f} percentage "
            f"points</b>. File throughput changes from "
            f"{fifo.download.mbps:.2f} to {qos.download.mbps:.2f} Mbps.")


def comparison(before, after, rate_digits=2):
    """Common display units, with separate scales for loss and throughput."""
    result = ['<div class="scroll"><table><thead><tr><th>Metric</th>'
              '<th>Shared FIFO</th><th>Priority QoS</th><th>Change</th>'
              '</tr></thead><tbody>']
    for i, (name, unit, extent) in enumerate((
        ("UDP packet loss", "%", 100), ("Video throughput", " Mbps", 5),
        ("File throughput", " Mbps", 5),
    )):
        digits = rate_digits if i else 2
        result.append(f'<tr><td>{name}</td>')
        for idx, value in enumerate((before[i], after[i])):
            width = min(100, 100 * value / extent)
            result.append(f'<td><div class="pairvalue"><div class="barpair">'
                          f'<i class="{"accent" if idx else ""}" '
                          f'style="width:{width:.2f}%"></i></div>'
                          f'{value:.{digits}f}{unit}</div></td>')
        diff = after[i] - before[i]
        diff = diff if abs(diff) >= .5 * 10 ** -digits else 0
        result.append(f'<td>{diff:+.{digits}f}'
                      f'{" pp" if not i else unit}</td></tr>')
    delta = before[0] - after[0]
    message = ("Both policies have the same UDP loss at this precision."
               if abs(delta) < .005 else
               f"Priority {'lowers' if delta > 0 else 'raises'} UDP loss "
               f"by {abs(delta):.2f} percentage points.")
    result.append('</tbody></table></div><p class="conclusion">'
                  f'<strong>{message}</strong> The change column shows '
                  'priority minus FIFO. Here pp means percentage points.</p>')
    return "".join(result)


def model_values(run):
    return run.video.loss, run.video.mbps, run.download.mbps


def packet_cells(row):
    """Draw the actual queue contents before admission, 25 spaces per row."""
    lanes = (row.buffers if len(row.buffers) == 2 else
             (row.buffers[0][:25], row.buffers[0][25:]))
    strokes = []
    for kind, colour in ((UDP, "#2265dd"), (TCP, "#05876d")):
        path = "".join(
            f"M{2 + x * 20} {14 + y * 32}h16"
            for y, lane in enumerate(lanes)
            for x, byte in enumerate(lane) if byte == kind
        )
        if path:
            strokes.append(f'<path stroke="{colour}" d="{path}"/>')
    return ('<svg aria-hidden="true" class="slots" viewBox="0 0 500 60" '
            'stroke-width="24" fill="none"><path d="M2 14h497M2 46h497" '
            'stroke-dasharray="16 4" stroke="#e7ebef"/>'
            + "".join(strokes) + "</svg>")


def verdict(row):
    if row.dropped:
        return "Dropped"
    if row.wait_ms is None:
        return "Pending"
    return "Sent"


def buffer_panel(row):
    split = len(row.buffers) == 2
    title = "Priority QoS" if split else "Shared FIFO"
    size = 25 if split else 50
    fill = len(row.buffers[0])
    space = size - fill
    kind = "video" if split else "shared"
    packets = b"".join(row.buffers)
    counts = (f"{packets.count(UDP)} video · {packets.count(TCP)} file"
              f" · {50 - len(packets)} free")
    if row.dropped:
        result = f"All {size} {kind} spaces were full on arrival."
    elif row.wait_ms is None:
        result = "Still waiting at the end of the ten-second run."
    else:
        result = (f"The packet waited <b>{row.wait_ms:.2f} ms</b> "
                  "before the switch selected it.")
    layout = ("Top row · Q1 video &nbsp; / &nbsp; Bottom row · Q0 file"
              if split else "One queue · read across both rows")
    status = verdict(row)
    return (
        f'<article class="buffer"><div class="spread"><h3>{title}</h3>'
        f'<span class="verdict {status}">{status}</span></div>'
        f'<div class="free"><strong>{space}</strong> of {size} '
        f'{kind} spaces free</div>{packet_cells(row)}'
        f'<div class="arrange">{layout}</div>'
        f'<div class="countline">{counts}</div><p>{result}</p></article>'
    )


def replay_content(pair, fifo, qos, css):
    """Use the same simulated arrivals for the chart and the replay."""
    window = replay_window(fifo, qos)
    strip, cards = [], []
    for i, (a, b) in enumerate(window):
        strip.append(
            f'<label for="frame{i}"><strong>#{a.number}</strong>'
            f'<span>{a.at_ms:.2f}<small> ms</small></span></label>'
        )
        if a.dropped and not b.dropped:
            why = "Video gets through because Q1 has its own space."
        elif b.dropped and not a.dropped:
            why = "The video queue is full even though shared FIFO has room."
        elif a.dropped:
            why = "Both queues reject this video packet."
        else:
            why = "Both policies admit this packet. Compare the wait times."
        panel = (
            f'<div class="focusline"><h2>Video packet #{a.number}</h2>'
            f'<span class="mono">t = {a.at_ms:.2f} ms</span></div>'
            '<div class="bufferpair">' + buffer_panel(a) + buffer_panel(b)
            + f'</div><p class="why">{icon("insight")}{why}</p>'
        )
        cards.append(states([*pair, f"frame{i}"], panel, css))
    centre = window[2]
    scope = ("First video packet handled differently"
             if centre[0].dropped != centre[1].dropped
             else "Busy moment · both policies agree")
    top = (f'<div class="spread subtitle"><h2>{scope}</h2>'
           '<span class="tag">Choose a packet</span></div>'
           '<div class="strip">' + "".join(strip) + '</div>')
    waits = ('<div class="waits"><strong>Video queue wait · p95</strong>'
             f'<span>FIFO <b>{fifo.p95_ms:.2f} ms</b></span>'
             f'<span>QoS <b>{qos.p95_ms:.2f} ms</b></span></div>')
    return (states(pair, top, css) + "".join(cards)
            + states(pair, waits, css))


def simulator(css):
    values = {"LOAD": "", "MODELPAIRS": "", "STATS": "",
              "CHARTS": "", "INSIGHT": "", "REPLAY": ""}
    for video in VIDEOS:
        for download in DOWNLOADS:
            pair = [f"v{video}", f"t{download}"]
            fifo = simulate(video, download, False)
            qos = simulate(video, download, True)
            values["REPLAY"] += replay_content(pair, fifo, qos, css)
            values["LOAD"] += states(pair, load_meter(video, download), css)
            text = ('<div class="reportdata"><div class="tag">Simulated · '
                    '10 seconds · 5 Mbps shared link</div>' +
                    comparison(model_values(fifo), model_values(qos))
                    + '<p>Both policies see identical packet arrivals. '
                    'Open Lab results to compare the Linux measurements.</p>'
                    '<label class="textlink" for="replay">'
                    + icon("replay") + 'Replay video packets</label></div>')
            values["MODELPAIRS"] += states(pair, text, css)
            for mode, run in (("fifo", fifo), ("qos", qos)):
                keys = [*pair, mode]
                values["STATS"] += states(keys, metrics(run), css)
                values["CHARTS"] += states(keys, plot(run), css)
                values["INSIGHT"] += states(
                    keys, "<p>" + insight(fifo, qos, mode == "qos") + "</p>",
                    css
                )
    return values


def flow_traces(css):
    """Show the two known-destination data flows in the shared-link lab."""
    steps = [
        ("miss", "PacketIn", "Ask the controller"),
        ("inspect", "Classify", "Read the headers"),
        ("install", "FlowMod", "Install a rule"),
        ("send", "PacketOut", "Forward this packet"),
    ]
    selectors = "".join(
        f'<label for="{key}">{name}<span>{sub}</span></label>'
        for key, name, sub in steps
    )
    rules, traces = [], []
    for mode in ("fifo", "qos"):
        rows = []
        for trace, title, colour, proto, host, port, queue in (
            ("tracev", "Video", "blue", "UDP", 1, 5001, 1),
            ("tracet", "Download", "green", "TCP", 3, 5201, 0),
        ):
            action = "output:2"
            if mode == "qos":
                action = f"set_queue:{queue}," + action
            src = f"10.0.0.{host}"
            dst = f"10.0.0.2:{port}"
            rows.append(
                f'<label class="flowgrid" for="{trace}"><strong>'
                f'<b class="key {colour}"></b>{title}</strong>'
                f'<span>{src}</span><span>{dst}</span><span>100</span>'
                f'<code>{action}</code></label>'
            )
            treatment = (
                f"Set queue {queue} before output so the switch uses the "
                f"{'video' if queue else 'file'} queue on port 2."
                if mode == "qos" else
                "The controller omits SetQueue. Both flows use the same "
                "egress queue in arrival order."
            )
            values = (
                ("A packet reaches s1",
                 f"The switch receives a new {proto} flow from h{host}. No "
                 "unicast rule matches, so the priority-zero rule sends the "
                 "packet to Ryu.",
                 f"PacketIn  switch=s1  in_port={host}\n"
                 f"{proto}  {src}:42000 → {dst}"),
                (f"Ryu identifies {proto}",
                 f"Ryu learns the address of h{host} on port {host} and "
                 f"reads the IPv4 transport header. For this lab, {proto} "
                 f"means {title.lower()} traffic. The switch already knows "
                 "that h2 is on port 2.",
                 f"Ethernet → IPv4 → {proto}\n"
                 f"ip_proto={17 if queue else 6}  dst_port={port}"),
                ("Install the forwarding rule",
                 "Ryu sends a FlowMod for subsequent packets in this flow. "
                 + treatment,
                 f"FlowMod  priority=100  in_port={host}\n"
                 f"{proto}  {src}:42000 → {dst}\nactions={action}"),
                ("Forward the first packet",
                 "The FlowMod handles later packets. PacketOut forwards "
                 "the waiting first packet with the same actions. Both "
                 "flows have to leave through the same 5 Mbps port.",
                 f"PacketOut  in_port={host}\nactions={action}"),
            )
            for (step, _, _), (heading, body, snippet) in zip(steps, values):
                part = (f"<h3>{heading}</h3><p>{body}</p>"
                        f"<pre>{escape(snippet)}</pre>"
                        f'<div class="tag">Example · {proto} · '
                        "source port 42000 is illustrative</div>")
                traces.append(states([mode, trace, step], part, css))
        rules.append(states([mode], "".join(rows), css))
    return {"STEPS": selectors, "TRACE": "".join(traces),
            "RULES": "".join(rules)}


def counter_table(report):
    """Distinguish a single matching rule from cumulative HTB class bytes."""
    if not report.counters:
        return '<p>No forwarding counters were included in this report.</p>'
    rows = []
    for pair, mode, proto, action, flow, queue in report.counters:
        amount = f"{queue:,}" if queue is not None else "—"
        rows.append(
            f'<tr><td>{pair}</td><td>{mode}</td><td>{proto.upper()}</td>'
            f'<td><code>{escape(action)}</code></td>'
            f'<td>{flow:,}</td><td>{amount}</td></tr>'
        )
    return (
        '<details class="evidence"><summary>Switch counters · 12 checks'
        '</summary><p>Each row records one matching data rule on port 2. '
        'The Linux class includes all flows in the queue, so byte totals '
        'can differ. FIFO uses one shared buffer and has no separate '
        'class counter here.</p><div class="scroll"><table><thead>'
        '<tr><th>Pair</th><th>QoS</th><th>Flow</th><th>OVS actions</th>'
        '<th>Rule bytes</th><th>Class bytes</th></tr></thead><tbody>'
        + "".join(rows) + '</tbody></table></div></details>'
    )


def lab_results(report, run_number=None):
    if report is None:
        return (
            '<div class="reportdata"><h3>No lab report loaded</h3>'
            '<p>Run the experiment in an Ubuntu VM. The launcher creates '
            'a separate report.html with three measured pairs. Open that '
            'file to review them here. The model stays separate.</p>'
            '<button type="button" class="button dark" popovertarget="local">'
            + icon("terminal") + 'Run locally</button></div>'
        )
    rows = []
    for number, pair in enumerate(zip(report.fifo, report.qos), 1):
        for label, sample in zip(("Shared FIFO", "Priority QoS"), pair):
            rows.append(
                f'<tr><td>{number}</td><td>{label}</td>'
                f'<td>{sample.lost:,} / {sample.packets:,}</td>'
                f'<td>{sample.loss:.2f}%</td><td>{sample.udp:.3f}</td>'
                f'<td>{sample.tcp:.3f}</td></tr>'
            )
    origin = "Imported"
    proof = ""
    if run_number:
        origin = "Measured · Mininet on Ubuntu 22.04"
        proof = (
            '<p>Both sources sent to h2 across the same 5 Mbps port. '
            'This recorded experiment stays fixed when you change '
            'the simulator settings. '
            f'<a class="sourcelink" href="{REPO}/actions/runs/{run_number}">'
            'View experiment log</a></p>'
        )
    when = escape(report.completed.isoformat(sep=" ", timespec="seconds"))
    summary = comparison(report.averages(report.fifo),
                         report.averages(report.qos), rate_digits=3)
    totals = []
    for name, group in (("FIFO", report.fifo), ("QoS", report.qos)):
        lost = sum(row.lost for row in group)
        count = sum(row.packets for row in group)
        totals.append(f'<span>{name} <strong>{lost:,} / {count:,}</strong>'
                      '</span>')
    loss_line = ('<div class="totals"><b>UDP packets lost</b>'
                 + "".join(totals) + '</div>')
    return (
        f'<div class="reportdata"><div class="tag">{origin} · {when} · '
        f'TCP streams {report.streams}</div>'
        '<h3>Three trials per policy</h3>' + proof + loss_line + summary +
        '<p>The benchmark averages receiver measurements before rounding. '
        'The table below shows the individual trials.</p>'
        '<div class="scroll"><table><thead><tr><th>Pair</th>'
        '<th>Policy</th><th>UDP lost / total</th><th>UDP loss</th>'
        '<th>UDP Mbps</th><th>TCP Mbps</th></tr></thead><tbody>'
        + "".join(rows) + '</tbody></table></div>' + counter_table(report)
        + '</div>'
    )


def render(report=None, download=False):
    """Produce a single offline file with embedded SVG, styles and fonts."""
    css = []
    parts = controls(report is not None, css)
    parts.update(simulator(css))
    parts.update(flow_traces(css))
    if report is None:
        # A pinned run is rendered only on the lab tab. An explicitly
        # imported user report always takes precedence over the example.
        base = ROOT / "evidence"
        run_id = (base / "run.txt").read_text(encoding="ascii").strip()
        if not run_id.isdecimal():
            raise ValueError("Expected the GitHub Actions run number.")
        pinned = read_report(base / "receiver-results.txt")
        if len(pinned.counters) != 12:
            raise ValueError("The published example needs all 12 counters.")
        parts["RESULTS"] = lab_results(pinned, run_id)
    else:
        parts["RESULTS"] = lab_results(report)
    for name, prefix, rates in (
        ("VIDEO", "v", VIDEOS), ("TCP", "t", DOWNLOADS),
    ):
        parts[name] = "".join(f'<label for="{prefix}{n}">{n}</label>'
                              for n in rates)
    parts["SYMBOLS"] = symbols()
    parts["DIAGRAM"] = (WEB / "topology.svg").read_text(encoding="utf-8")
    archive = ("Switchyard.zip" if download
               else REPO + "/archive/refs/heads/main.zip")
    parts["DOWNLOAD"] = (
        f'<a href="{archive}" download class="button dark">'
        + icon("download") + 'Download project</a>'
    )
    parts["SOURCE"] = (
        f'<a href="{REPO}" class="sourcelink">View source on GitHub</a>'
    )
    parts["STYLES"] = "\n".join([
        fonts(), (WEB / "style.css").read_text(encoding="utf-8"),
        *dict.fromkeys(css),
    ])
    page = (WEB / "screen.html").read_text(encoding="utf-8")
    page = re.sub(r"@@i:(\w+)@@", lambda m: icon(m[1]), page)
    page = re.sub(r"@@([A-Z]+)@@", lambda m: parts[m[1]], page)
    if "@@" in page:
        raise ValueError("Unresolved HTML token.")
    missing = set(re.findall(r'<use href="#(s-\w+)"', page)).difference(
        re.findall(r'<symbol id="(s-\w+)"', page)
    )
    if missing:
        raise ValueError(f"Unknown SVG icons {sorted(missing)}")
    licenses = "\n\n".join(
        escape(path.read_text(encoding="utf-8"))
        for path in sorted((WEB / "fonts").glob("*-LICENSE.txt"))
    )
    return page.replace("</body>", '<template id="font-licenses"><pre>'
                        + licenses + "</pre></template>\n</body>")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="benchmark_output.txt")
    parser.add_argument("--output", type=Path, help="destination HTML file")
    parser.add_argument("--download", action="store_true",
                        help="include a link to a sibling Switchyard.zip")
    args = parser.parse_args()
    default = (args.report.with_name("report.html") if args.report
               else ROOT / "docs" / "index.html")
    target = args.output or default
    if target.suffix.lower() != ".html":
        parser.error("Choose an .html output file.")
    if args.report and target.resolve() == args.report.resolve():
        parser.error("Choose a different file for output.")
    if args.report and (ROOT / "docs").resolve() in target.resolve().parents:
        parser.error("Keep local measurements out of the public demo.")
    try:
        report = read_report(args.report) if args.report else None
        page = render(report, args.download)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Open {target.resolve()}")


if __name__ == "__main__":
    main()
