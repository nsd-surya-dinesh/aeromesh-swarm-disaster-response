#!/usr/bin/env python3
"""Offline MessageHub command-ACK/readiness helper check."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sim_command_bridge as bridge


class FakeMsg:
    def __init__(self, kind, **kw):
        self.kind = kind
        self.__dict__.update(kw)

    def get_type(self):
        return self.kind


class FakeConn:
    def __init__(self, msgs):
        self.msgs = list(msgs)

    def recv_msg(self):
        return self.msgs.pop(0) if self.msgs else None


msgs = [FakeMsg('HEARTBEAT', base_mode=81, custom_mode=0),
        FakeMsg('LOCAL_POSITION_NED', time_boot_ms=1000, x=1.0, y=2.0, z=-0.2),
        FakeMsg('COMMAND_ACK', command=22, result=0)]
hub = bridge.MessageHub(FakeConn(msgs))
ack = hub.wait_for(lambda m: m.get_type() == 'COMMAND_ACK' and int(m.command) == 22, 2)
assert ack is not None and int(ack.result) == 0
pos = hub.wait_for(lambda m: m.get_type() == 'LOCAL_POSITION_NED', 1)
assert pos is not None and int(pos.time_boot_ms) == 1000
hub.close()
print('MESSAGE_HUB_OFFLINE PASS')
print('TOTAL 1 PASS 1 FAIL 0')
