"""OpenFlow 1.3 learning switch for an isolated, untagged Mininet LAN.

Run with the controller virtual environment's Python. Its launcher
starts Ryu on loopback and imports the controller as a module.
"""

import os
import sys
import time

# Ryu imports its web stack as soon as app_manager loads. Bootstrap the
# framework first. The manager then imports this file as "smart_switch"
# and registers the class below, with Eventlet already initialised.
if __name__ == "__main__":
    # Ryu 4.34 imports this removed Eventlet sentinel even when no WSGI
    # service is used. Supply the modern fallback in this process only.
    import eventlet.wsgi

    if not hasattr(eventlet.wsgi, "ALREADY_HANDLED"):
        eventlet.wsgi.ALREADY_HANDLED = None

    from ryu.cmd.manager import main

    main(args=["--ofp-listen-host", "127.0.0.1",
               "--ofp-tcp-listen-port", "6653", *sys.argv[1:],
               "smart_switch"])
    raise SystemExit(0)


from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import (
    CONFIG_DISPATCHER,
    MAIN_DISPATCHER,
    set_ev_cls,
)
from ryu.lib.packet import (
    ether_types,
    ethernet,
    in_proto,
    ipv4,
    packet,
    tcp,
    udp,
)
from ryu.ofproto import ofproto_v1_3

# Only the comparison runner reserves this datapath ID. Both experiments
# use the same packet parser, learning algorithm, ports and rule lifetimes.
BASELINE_DPID = 0xBA5E
COOKIE = 0x53444E
BULK_QUEUE = 0
VIDEO_QUEUE = 1
MAC_AGE = 300
FLOW_IDLE = 30


class SmartSwitch(app_manager.RyuApp):
    """Learn MACs per switch and classify IPv4 flows on their first packet."""

    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mac_to_port = {}
        self.last_seen = {}

    @staticmethod
    def _delete_rules(datapath, **fields):
        """Remove only our rules, optionally limited to a moved station."""
        parser = datapath.ofproto_parser
        ofp = datapath.ofproto
        datapath.send_msg(parser.OFPFlowMod(
            datapath=datapath,
            cookie=COOKIE,
            cookie_mask=0xFFFFFFFFFFFFFFFF,
            table_id=0,
            command=ofp.OFPFC_DELETE,
            out_port=ofp.OFPP_ANY,
            out_group=ofp.OFPG_ANY,
            match=parser.OFPMatch(**fields),
        ))

    @staticmethod
    def _ordered_actions(datapath, actions, queue_id):
        """SetQueue affects the *next* output. Queue zero is a valid ID."""
        ordered = list(actions)
        if queue_id is not None:
            parser = datapath.ofproto_parser
            ordered.insert(0, parser.OFPActionSetQueue(queue_id=queue_id))
        return ordered

    def add_flow_with_queue(
        self, datapath, priority, match, actions, queue_id
    ):
        """Send a FlowMod and return the identical actions for PacketOut."""
        parser = datapath.ofproto_parser
        ofp = datapath.ofproto
        ordered = self._ordered_actions(datapath, actions, queue_id)
        # APPLY_ACTIONS keeps SetQueue before Output. OpenFlow selects an
        # existing egress queue. The OVSDB script creates the HTB classes.
        instruction = parser.OFPInstructionActions(
            ofp.OFPIT_APPLY_ACTIONS, ordered
        )
        datapath.send_msg(parser.OFPFlowMod(
            datapath=datapath,
            cookie=COOKIE,
            table_id=0,
            command=ofp.OFPFC_ADD,
            priority=priority,
            match=match,
            instructions=[instruction],
            idle_timeout=FLOW_IDLE if priority else 0,
            hard_timeout=MAC_AGE if priority else 0,
        ))
        return ordered

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        """Reset stale state and request complete missed frames."""
        datapath = ev.msg.datapath
        dpid = ev.msg.datapath_id
        parser = datapath.ofproto_parser
        ofp = datapath.ofproto
        self.mac_to_port[dpid] = {}
        self.last_seen[dpid] = {}
        self._delete_rules(datapath)
        # The wildcard at priority zero loses to every learned unicast rule.
        # NO_BUFFER requests the complete original bytes in each PacketIn.
        actions = [
            parser.OFPActionOutput(ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)
        ]
        self.add_flow_with_queue(datapath, 0, parser.OFPMatch(), actions, None)
        mode = "baseline" if dpid == BASELINE_DPID else "QoS"
        self.logger.info("Switch %016x | %s | table miss sent", dpid, mode)

    def _learn(self, datapath, src, dst, in_port):
        """Age the small lab forwarding table and invalidate moved MACs."""
        dpid = datapath.id
        ports = self.mac_to_port.setdefault(dpid, {})
        seen = self.last_seen.setdefault(dpid, {})
        now = time.monotonic()
        for mac, timestamp in list(seen.items()):
            if now - timestamp >= MAC_AGE:
                del ports[mac], seen[mac]
                self._delete_rules(datapath, eth_dst=mac)

        if src in ports and ports[src] != in_port:
            self.logger.info("MAC %s moved to port %d", src, in_port)
            self._delete_rules(datapath, eth_dst=src)
            self._delete_rules(datapath, eth_src=src)
        ports[src] = in_port
        seen[src] = now
        return ports.get(dst, datapath.ofproto.OFPP_FLOOD)

    def _classify(self, pkt, fields, enabled):
        """Extend the match and return (queue ID, safe to cache)."""
        if fields["eth_type"] != ether_types.ETH_TYPE_IP:
            # ARP rules only match ARP. Tagged and other traffic can be
            # forwarded without installing a catch-all IP rule.
            return None, fields["eth_type"] == ether_types.ETH_TYPE_ARP

        ip = pkt.get_protocol(ipv4.ipv4)
        if ip is None:
            return None, False
        fields.update(ipv4_src=ip.src, ipv4_dst=ip.dst, ip_proto=ip.proto)
        if ip.proto not in (in_proto.IPPROTO_TCP, in_proto.IPPROTO_UDP):
            # A ping rule must never capture a subsequent TCP or UDP flow.
            return None, True
        if ip.offset or ip.flags & 1:
            # Later fragments have no transport header to match reliably.
            return None, False

        if ip.proto == in_proto.IPPROTO_TCP:
            segment = pkt.get_protocol(tcp.tcp)
            label, colour, queue_id = "[TCP BULK]", 32, BULK_QUEUE
            prefix = "tcp"
        else:
            segment = pkt.get_protocol(udp.udp)
            label, colour, queue_id = "[UDP VIDEO]", 34, VIDEO_QUEUE
            prefix = "udp"
        if segment is None:
            return None, False
        fields[prefix + "_src"] = segment.src_port
        fields[prefix + "_dst"] = segment.dst_port
        if "NO_COLOR" not in os.environ:
            label = f"\033[{colour}m{label}\033[0m"
        self.logger.info(
            "%s %s:%d -> %s:%d | queue=%s",
            label, ip.src, segment.src_port, ip.dst, segment.dst_port,
            queue_id if enabled else "off",
        )
        return queue_id if enabled else None, True

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        """Learn the source, classify and deliver the packet that missed."""
        msg = ev.msg
        datapath = msg.datapath
        parser = datapath.ofproto_parser
        ofp = datapath.ofproto
        in_port = msg.match.get("in_port")
        if in_port is None or in_port >= ofp.OFPP_MAX or not msg.data:
            return
        unbuffered = msg.buffer_id == ofp.OFP_NO_BUFFER
        if unbuffered and len(msg.data) < msg.total_len:
            self.logger.warning("Discarded incomplete unbuffered PacketIn")
            return

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth is None or eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return
        if int(eth.src[:2], 16) & 1:
            return  # A multicast address cannot identify a sending station.
        out_port = self._learn(datapath, eth.src, eth.dst, in_port)
        if out_port == in_port:
            return

        fields = dict(in_port=in_port, eth_src=eth.src, eth_dst=eth.dst,
                      eth_type=eth.ethertype)
        queue_id, cacheable = self._classify(
            pkt, fields, datapath.id != BASELINE_DPID
        )
        output = [parser.OFPActionOutput(out_port)]
        if out_port != ofp.OFPP_FLOOD and cacheable:
            actions = self.add_flow_with_queue(
                datapath, 100, parser.OFPMatch(**fields), output, queue_id
            )
        else:
            # Never cache a flood. The destination may be learned next.
            actions = self._ordered_actions(datapath, output, queue_id)

        # A FlowMod governs subsequent packets. This first packet must also
        # leave the switch, once, either by its buffer ID or by its bytes.
        data = msg.data if unbuffered else None
        datapath.send_msg(parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions,
            data=data,
        ))

    @set_ev_cls(ofp_event.EventOFPErrorMsg,
                [CONFIG_DISPATCHER, MAIN_DISPATCHER])
    def error_handler(self, ev):
        """Expose errors such as a switch rejecting a match or action."""
        msg = ev.msg
        self.logger.error(
            "OpenFlow error dpid=%s xid=%s type=%s code=%s",
            msg.datapath.id, msg.xid, msg.type, msg.code,
        )
