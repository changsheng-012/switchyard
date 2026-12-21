"""Exercise controller decisions and measurement checks without a Linux VM.

These test doubles capture the Python calls at the Ryu and Mininet boundaries.
Only a real lab can verify wire encoding, kernel shaping and receiver rates.
"""

from contextlib import redirect_stdout
from importlib import import_module
from io import StringIO
from pathlib import Path
import runpy
from types import ModuleType, SimpleNamespace as Record
import unittest
from unittest.mock import Mock, patch

import benchmark_results


def load_isolated(name, modules):
    """Import the production module under a temporary set of adapters."""
    with patch.dict("sys.modules", modules):
        return import_module(name)


def controller_module():
    def decorator(*args):
        return lambda f: f

    headers = ModuleType("ryu.lib.packet")
    for name in ("ethernet", "ipv4", "tcp", "udp"):
        setattr(headers, name, Record(**{name: name}))
    headers.ether_types = Record(ETH_TYPE_IP=2048, ETH_TYPE_ARP=2054,
                                 ETH_TYPE_LLDP=35020)
    headers.in_proto = Record(IPPROTO_TCP=6, IPPROTO_UDP=17)
    headers.packet = Record(Packet=lambda data: Record(get_protocol=data.get))
    return load_isolated("smart_switch", {
        "ryu.base": Record(app_manager=Record(RyuApp=object)),
        "ryu.controller": Record(ofp_event=Mock()),
        "ryu.controller.handler": Record(
            CONFIG_DISPATCHER=1, MAIN_DISPATCHER=2, set_ev_cls=decorator,
        ),
        "ryu.lib.packet": headers,
        "ryu.ofproto": Record(ofproto_v1_3=Record(OFP_VERSION=4)),
    })


def topology_module():
    return load_isolated("setup_and_test", {
        "mininet.cli": Record(CLI=Mock()),
        "mininet.link": Record(TCLink=Mock()),
        "mininet.log": Record(setLogLevel=Mock()),
        "mininet.net": Record(Mininet=Mock()),
        "mininet.node": Record(OVSSwitch=Mock(), RemoteController=Mock()),
        "mininet.topo": Record(Topo=object),
    })


class LauncherTests(unittest.TestCase):
    def test_compatibility_before_first_ryu_import(self):
        # Supplying JUST the manager prevents the launcher from touching
        # ryu.base.app_manager (which imports the WSGI stack) too early.
        wsgi = ModuleType("eventlet.wsgi")
        eventlet = ModuleType("eventlet")
        eventlet.wsgi = wsgi

        def start(args):
            self.assertTrue(hasattr(wsgi, "ALREADY_HANDLED"))
            self.assertIn("127.0.0.1", args)
            self.assertEqual(args[-1], "smart_switch")

        modules = {"eventlet": eventlet, "eventlet.wsgi": wsgi,
                   "ryu.cmd.manager": Record(main=start)}
        path = Path(__file__).resolve().parents[1] / "smart_switch.py"
        with patch.dict("sys.modules", modules), self.assertRaises(
            SystemExit
        ) as exit_info:
            runpy.run_path(str(path), run_name="__main__")
        self.assertEqual(exit_info.exception.code, 0)


class ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = controller_module()

    def setUp(self):
        self.app = self.module.SmartSwitch()
        self.app.logger = Mock()
        self.messages = []
        parser = Record(
            OFPMatch=dict, OFPFlowMod=Record, OFPPacketOut=Record,
            OFPActionOutput=lambda port, *args: ("output", port),
            OFPActionSetQueue=lambda queue_id: ("queue", queue_id),
            OFPInstructionActions=lambda kind, actions: actions,
        )
        ofp = Record(OFPP_CONTROLLER=65533, OFPP_FLOOD=65531,
                     OFPIT_APPLY_ACTIONS=4, OFPFC_ADD=0, OFPFC_DELETE=3,
                     OFPP_MAX=65500, OFPP_ANY=65535, OFPG_ANY=65535,
                     OFPCML_NO_BUFFER=65535, OFP_NO_BUFFER=4294967295)
        self.dp = Record(id=1, ofproto=ofp, ofproto_parser=parser,
                         send_msg=self.messages.append)

    def packet(self, sender=1, dest=2, proto="udp", fragment=0,
               buffered=False):
        data = {
            "ethernet": Record(src=f"00:00:00:00:00:0{sender}",
                               dst=f"00:00:00:00:00:0{dest}", ethertype=2048),
            "ipv4": Record(src=f"10.0.0.{sender}", dst=f"10.0.0.{dest}",
                           offset=fragment, flags=0,
                           proto=17 if proto == "udp" else 6),
            proto: Record(src_port=42000,
                          dst_port=5001 if proto == "udp" else 5201),
        }
        buffer_id = 42 if buffered else self.dp.ofproto.OFP_NO_BUFFER
        msg = Record(datapath=self.dp, match={"in_port": sender}, data=data,
                     buffer_id=buffer_id, total_len=len(data))
        self.app.packet_in_handler(Record(msg=msg))

    def test_table_miss_goes_to_controller(self):
        self.app.switch_features_handler(Record(
            msg=Record(datapath=self.dp, datapath_id=1)
        ))
        rule = self.messages[-1]
        self.assertEqual((rule.priority, rule.match), (0, {}))
        self.assertEqual(rule.instructions, [[("output", 65533)]])

    def test_unknown_destination_floods_once(self):
        self.packet()
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.messages[0].actions[-1], ("output", 65531))

    def test_queue_action_precedes_output_in_both_messages(self):
        self.packet(sender=2, dest=1)
        for proto, sender, queue in (("tcp", 3, 0), ("udp", 1, 1)):
            self.packet(sender=sender, proto=proto)
            flow, first = self.messages[-2:]
            expected = [("queue", queue), ("output", 2)]
            self.assertEqual(flow.instructions, [expected])
            self.assertEqual(first.actions, expected)
            self.assertIn(proto + "_dst", flow.match)
            self.assertEqual(flow.priority, 100)
            self.assertIsNotNone(first.data)

    def test_baseline_preserves_forwarding_without_queue(self):
        self.dp.id = self.module.BASELINE_DPID
        self.packet(sender=2, dest=1)
        self.packet(buffered=True)
        rule, first = self.messages[-2:]
        self.assertEqual(rule.instructions, [[("output", 2)]])
        self.assertEqual(first.buffer_id, 42)
        self.assertIsNone(first.data)

    def test_noninitial_fragment_never_installs_a_rule(self):
        self.packet(sender=2, dest=1)
        self.messages.clear()
        self.packet(fragment=1)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.messages[0].actions, [("output", 2)])


class NetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.net = topology_module()

    def test_bottleneck_is_on_the_receiver_port(self):
        topo = self.net.QoSTopo()
        topo.addSwitch = Mock(return_value="s1")
        topo.addHost = Mock(side_effect=lambda name, **_: name)
        topo.addLink = Mock()
        topo.build()
        links = topo.addLink.call_args_list
        self.assertEqual([link.kwargs["bw"] for link in links], [10, 5, 10])
        self.assertEqual(links[1].args, ("s1", "h2"))
        self.assertEqual(links[1].kwargs,
                         dict(port1=2, bw=5, delay="5ms", max_queue_size=50))

    @staticmethod
    def receivers():
        return (dict(end=dict(sum_received=dict(
            seconds=10, packets=1000, lost_packets=20, lost_percent=2,
            bits_per_second=940800))),
            dict(end=dict(sum_received=dict(
                seconds=10, bits_per_second=1900000))))

    def test_receiver_rates_and_legacy_datagram_count(self):
        udp, tcp = self.receivers()
        row = self.net.receiver_metrics(udp, tcp)
        self.assertEqual((row.tcp_mbps, row.udp_loss), (1.9, 2))
        legacy = {"end": {"sum": udp["end"]["sum_received"]}}
        self.assertEqual(row, self.net.receiver_metrics(legacy, tcp))

    def test_bad_receivers_fail_instead_of_showing_zero_loss(self):
        udp, tcp = self.receivers()
        for value in (None, float("nan"), 42):
            udp["end"]["sum_received"]["lost_percent"] = value
            with self.assertRaises(ValueError):
                self.net.receiver_metrics(udp, tcp)

    def test_numeric_and_named_output_actions_and_queue_counters(self):
        flows = (
            "cookie=0x53444e, n_packets=50, n_bytes=5000, "
            "udp,tp_dst=5001 actions=set_queue:1,output:2\n"
            "cookie=0x53444e, n_packets=60, n_bytes=6000, "
            "tcp,tp_dst=5201 actions=set_queue:0,2"
        )
        stats = ("class htb 1:1 parent 1:fffe\n Sent 7000 bytes\n"
                 "class htb 1:2 parent 1:fffe\n Sent 8000 bytes")
        with patch.object(self.net, "switch_flows", return_value=flows), \
                patch.object(self.net, "command", return_value=stats), \
                redirect_stdout(StringIO()):
            data = self.net.verify_forwarding(True, True)
            self.assertEqual(data[0][-2:], (5000, 8000))
            self.assertEqual(data[1][-2:], (6000, 7000))
            with self.assertRaises(RuntimeError):
                self.net.verify_forwarding(False, True)

    def test_three_pairs_change_order_and_share_egress(self):
        trial = self.net.Measurement(2, 2.8, 1.8, 2, 100)
        run = Mock(return_value=trial)
        with patch.dict("sys.modules", {
            "setup_and_test": Record(run_network=run),
        }), redirect_stdout(StringIO()):
            benchmark_results.benchmark(1)
        calls = [call.kwargs for call in run.call_args_list]
        self.assertEqual([c["qos"] for c in calls],
                         [False, True, True, False, False, True])
        self.assertTrue(all(c["shared"] and not c["cli"] for c in calls))


if __name__ == "__main__":
    unittest.main()
