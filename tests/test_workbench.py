"""Deterministic offline checks for the model, HTML and report boundary."""

from html.parser import HTMLParser
from itertools import product
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from benchmark_results import format_report
from model import BINS, DOWNLOADS, VIDEOS, replay_window, simulate
from reports import read_report
from workbench import REPO, ROOT, render


class ModelTests(unittest.TestCase):
    def test_all_32_workloads_conserve_packets_and_capacity(self):
        for v, t, qos in product(VIDEOS, DOWNLOADS, (False, True)):
            with self.subTest(video=v, file=t, priority=qos):
                run = simulate(v, t, qos)
                for stream, rate in ((run.video, v), (run.download, t)):
                    self.assertEqual(stream.offered, rate * 1250)
                    self.assertEqual(stream.offered, stream.dropped
                                     + stream.pending + sum(stream.sent))
                    self.assertEqual(len(stream.sent), BINS)
                    self.assertAlmostEqual(sum(stream.series) / BINS,
                                           stream.mbps)
                for a, b in zip(run.video.sent, run.download.sent):
                    self.assertLessEqual(a + b, 125)
                self.assertLessEqual(run.video.pending + run.download.pending,
                                     50)
                if qos:
                    self.assertLessEqual(run.download.mbps, 2)
                    self.assertLessEqual(run.video.pending, 25)
                    self.assertLessEqual(run.download.pending, 25)

    def test_replay_is_deterministic(self):
        self.assertEqual(simulate(2, 6, True), simulate(2, 6, True))

    def test_priority_helps_in_default_scenario(self):
        fifo, qos = (simulate(3, 4, mode) for mode in (False, True))
        self.assertGreater(fifo.video.loss, qos.video.loss)
        self.assertLess(qos.download.mbps, fifo.download.mbps)

    def test_priority_can_cost_video_packets(self):
        # The separate 25-packet video buffer can fill even at capacity.
        self.assertLess(simulate(4, 1, False).video.loss,
                        simulate(4, 1, True).video.loss)

    def test_invalid_load_fails(self):
        with self.assertRaises(ValueError):
            simulate(0, 4, False)


class ReplayTests(unittest.TestCase):
    def test_arrival_decisions_reconcile_to_aggregate_results(self):
        for v, t, qos in product(VIDEOS, DOWNLOADS, (False, True)):
            run = simulate(v, t, qos)
            trace = run.arrivals
            self.assertEqual(len(trace), run.video.offered)
            self.assertEqual(sum(a.dropped for a in trace), run.video.dropped)
            waits = [a.wait_ms for a in trace if a.wait_ms is not None]
            self.assertEqual(len(waits), sum(run.video.sent))
            self.assertGreaterEqual(min(waits), 0)
            self.assertEqual(run.p95_ms, sorted(waits)[(95 * len(waits)
                                                       - 1) // 100])
            cap = 25 if qos else 50
            self.assertTrue(all(a.dropped == (len(a.buffers[0]) == cap)
                                for a in trace))

    def test_every_pair_replays_identical_traffic(self):
        for v, t in product(VIDEOS, DOWNLOADS):
            a, b = (simulate(v, t, mode) for mode in (False, True))
            window = replay_window(a, b)
            self.assertEqual(len(window), 5)
            first = window[0][0].number
            for i, (fifo, qos) in enumerate(window):
                self.assertEqual(fifo.number, first + i)
                self.assertEqual(fifo.number, qos.number)
                self.assertEqual(fifo.at_ms, qos.at_ms)
                self.assertEqual(len(fifo.buffers), 1)
                self.assertEqual(len(qos.buffers), 2)
            differing = [x.number for x, y in zip(a.arrivals, b.arrivals)
                         if x.dropped != y.dropped]
            if differing:
                self.assertEqual(differing[0], window[2][0].number)

    def test_published_example_is_reproducible(self):
        a, b = replay_window(simulate(3, 4, False), simulate(3, 4, True))[2]
        self.assertEqual(a.number, 70)
        self.assertEqual(round(a.at_ms, 2), 184.98)
        self.assertTrue(a.dropped)
        self.assertIsNone(a.wait_ms)
        self.assertEqual(round(b.wait_ms, 2), 2.22)

    def test_rejects_different_workloads(self):
        with self.assertRaises(ValueError):
            replay_window(simulate(3, 2, False), simulate(3, 4, True))


def fixture(counters=True):
    """Build visibly synthetic small samples using the real report writer."""
    samples = {False: [], True: []}
    for on, count in product((False, True), range(1, 4)):
        actions = []
        for proto, queue in (("udp", 1), ("tcp", 0)):
            act = f"set_queue:{queue},output:2" if on else "output:2"
            actions.append((proto, act, 5500, 6000 if on else 0))
        lost = count * (1 if on else 3)
        samples[on].append(SimpleNamespace(
            udp_loss=lost, lost=lost, packets=100, udp_mbps=2.8,
            tcp_mbps=1.6, counters=tuple(actions) if counters else (),
        ))
    return format_report(samples, 1)


class ReportTests(unittest.TestCase):
    def read(self, text):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "benchmark_output.txt"
            path.write_text(text, encoding="utf-8")
            return read_report(path)

    def test_six_trials_and_twelve_counters(self):
        report = self.read(fixture())
        self.assertEqual(report.averages(report.fifo), (6.0, 2.8, 1.6))
        self.assertEqual(report.averages(report.qos), (2.0, 2.8, 1.6))
        self.assertEqual(len(report.counters), 12)
        page = render(report)
        self.assertIn('id="labview" aria-label="Lab results" checked', page)
        self.assertNotIn('id="compare" aria-label="Benchmarks" checked', page)
        self.assertIn("Switch counters · 12 checks", page)
        self.assertNotIn("No lab report loaded", page)

    def test_legacy_report_without_counters(self):
        self.assertFalse(self.read(fixture(False)).counters)

    def test_keep_verified_means_before_rounding(self):
        report = read_report(ROOT / "evidence/receiver-results.txt")
        self.assertEqual(report.averages(report.qos), (0.0, 2.949, 1.8))
        data = fixture().splitlines()
        i = next(i for i, line in enumerate(data) if "Mean |" in line)
        data[i] = data[i].replace("6.00", "9.99")
        with self.assertRaisesRegex(ValueError, "Mean inconsistent"):
            self.read("\n".join(data))

    def test_reject_bad_counts_or_missing_trial(self):
        data = fixture()
        cases = [
            "", data.replace("3/100", "9/100", 1),
            data.replace("1.600", "nan", 1),
            data.split("QoS ON\n")[0], data + "\nQoS OFF\n",
            data.replace("TCP streams 1", "TCP streams 9"),
        ]
        for number, bad in enumerate(cases):
            with self.subTest(case=number), self.assertRaises(ValueError):
                self.read(bad)

    def test_reject_incomplete_or_wrong_queue_evidence(self):
        data = fixture()
        for bad in (data.rsplit("Counter ", 1)[0],
                    data.replace("set_queue:0", "set_queue:1", 1),
                    data.replace("class_bytes=6000", "class_bytes=0", 1),
                    data.replace("output:2", "output:3", 1)):
            with self.assertRaises(ValueError):
                self.read(bad)

    def test_unrelated_report_text_never_enters_html(self):
        report = self.read(fixture() + "<script>alert(1)</script>\n")
        self.assertNotIn("<script>", render(report))


class Structure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.targets = set()
        self.controls = []
        self.resources = set()

    def handle_starttag(self, name, attrs):
        values = dict(attrs)
        if "id" in values:
            self.ids.append(values["id"])
        if name == "input":
            self.controls.append(values["id"])
        for attr in ("for", "popovertarget"):
            if attr in values:
                self.targets.add(values[attr])
        for attr in ("href", "src"):
            if attr in values:
                ref = values[attr]
                if ref.startswith("#"):
                    self.targets.add(ref[1:])
                elif not ref.startswith("data:image/svg+xml,"):
                    self.resources.add(ref)


class SiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = render()
        cls.structure = Structure()
        cls.structure.feed(cls.page)
        cls.structure.close()

    def test_unique_ids_and_links(self):
        doc = self.structure
        self.assertEqual(len(doc.ids), len(set(doc.ids)))
        self.assertFalse(doc.targets.difference(doc.ids))
        run_id = (ROOT / "evidence/run.txt").read_text().strip()
        self.assertEqual(doc.resources, {
            REPO, REPO + "/archive/refs/heads/main.zip",
            REPO + "/actions/runs/" + run_id,
        })
        self.assertNotIn("@@", self.page)

    def test_interactive_states_are_reachable_in_document_order(self):
        doc = self.structure
        self.assertEqual(self.page.count('<div class="numbers">'), 32)
        for v, t, policy in product(VIDEOS, DOWNLOADS, ("fifo", "qos")):
            keys = [f"v{v}", f"t{t}", policy]
            self.assertEqual(keys, sorted(keys, key=doc.controls.index))
            selector = "".join(f"#{key}:checked~" for key in keys)
            self.assertIn(selector + ".shell .view-" + "-".join(keys),
                          self.page)

    def test_demo_separates_measured_results_and_simulator(self):
        self.assertIn('id="sim" aria-label="Simulator" checked', self.page)
        self.assertIn("Measured · Mininet on Ubuntu", self.page)
        self.assertIn("Switch counters · 12 checks", self.page)
        self.assertIn("38 / 9,375", self.page)
        self.assertIn("0 / 9,375", self.page)
        self.assertIn("29.52%", self.page)
        self.assertNotIn("<script", self.page)
        self.assertEqual(self.page.count("data:font/ttf;base64,"), 4)

    def test_new_report_replaces_published_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.txt"
            path.write_text(fixture(), encoding="utf-8")
            page = render(read_report(path))
        self.assertIn("Imported ·", page)
        self.assertNotIn("View experiment log", page)
        self.assertNotIn("38 / 9,375", page)

    def test_replay_has_five_frames_for_every_load(self):
        self.assertEqual(self.page.count('class="bufferpair"'), 80)
        self.assertEqual(self.page.count('class="slots"'), 160)
        for i in range(5):
            self.assertEqual(self.page.count(f'for="frame{i}"'), 16)
            self.assertIn(f'#v3:checked~#t4:checked~#frame{i}:checked~',
                          self.page)

    def test_checked_in_page_matches_generator(self):
        expected = (ROOT / "docs/index.html").read_text(encoding="utf-8")
        self.assertTrue(expected == self.page, "Run python3 workbench.py")


if __name__ == "__main__":
    unittest.main()
