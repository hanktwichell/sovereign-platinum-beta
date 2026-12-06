#!/usr/bin/env python3
"""Sovereign Link: Pokémon Sovereign Platinum's 2P Multiplayer over the internet.

Needs Python 3 and `pip install py-desmume pillow`. The Game Modes guide (the beta site's Guides page) explains it.

The DS can't reach the internet beside the overworld, so this program runs the game (DeSmuME, through py-desmume) and
carries Multiplayer's link between the two players' computers: the game puts its link packets in a mailbox in memory
(the game's complete_net.h), and this program sends them to the partner's over TCP and puts the partner's in. One
player hosts (the world's owner; their computer listens), the other joins.

    python3 sovereign_link.py ROM.nds --save MY.sav --host [--port 47240]
    python3 sovereign_link.py ROM.nds --save MY.sav --join HOST_ADDRESS[:PORT]

Then, in the game (a 2P Multiplayer save), answer Yes to "Play with your partner today?". The terminal shows the
link as it changes: waiting, connected, or reconnecting (with the seconds left). The save is the emulator's battery: it is loaded
from --save at the start and written back there when the window closes (and every --autosave-minutes).
Keys: arrows, X = A, Z = B, S = X, A = Y, Q = L, W = R, Enter = START, Backspace = SELECT; the mouse is the stylus.

The link survives a short drop: each packet is numbered and kept until the partner confirms it, and after a reconnect
the rest is sent again, while the game goes on seeing its partner for up to --grace seconds. A partner whose program
was restarted starts a new session: the game sees its partner leave (the visit ends, each player back in their own
world) and can link again.

For tests (tools/complete/test_online.py): Mailbox and PeerLink are used by the harness with headless emulators.
"""
import argparse
import os
import random
import select
import socket
import struct
import sys
import time

MAGIC = struct.pack('<II', 0x4C4E4353, 0x314B4E49)  # "SCNLINK1", gCompleteNetBox's first eight bytes
VERSION = 1
SLOTS = 8
PACKET_MAX = 196
SLOT_SIZE = 4 + PACKET_MAX  # CompleteNetPacket: u16 size, u8 aid, u8 kind, data
RAM_START, RAM_END = 0x02000000, 0x02400000
DEFAULT_PORT = 47240
PROTOCOL = 3  # 2: each packet carries its game's link number; 3: each side says whether its game is linking (T_STATE)

# the box's fields (include/complete_net.h, CompleteNetBox)
OFF_VERSION, OFF_ACTIVE, OFF_BRIDGE, OFF_PEER, OFF_ROLE = 8, 9, 10, 11, 12
OFF_OUT_HEAD, OFF_OUT_TAIL, OFF_IN_HEAD, OFF_IN_TAIL, OFF_PEER_GEN, OFF_BOOT, OFF_PEER_ACTIVE = 13, 14, 15, 16, 17, 18, 19
OFF_BRIDGE_TICK, OFF_GAME_TICK, OFF_RINGS = 20, 22, 24


class Mailbox:
    """The game's side: gCompleteNetBox, found by its magic in main RAM"""

    def __init__(self, memory):
        self.mem = memory
        self.addr = None
        self.tick = 0
        self.marked = False  # the bridge has marked this game's box (its boot byte), so a 0 there means a reset
        self.last_epoch = None  # the link number of the partner's packet last handed to the game
        self.reset_seen = False

    def find(self):
        ram = bytes(self.mem.unsigned[RAM_START:RAM_END])
        at = ram.find(MAGIC)
        while at >= 0 and at % 4:
            at = ram.find(MAGIC, at + 1)
        self.addr = RAM_START + at if at >= 0 else None
        return self.addr

    def valid(self):
        return self.addr is not None and bytes(self.mem.unsigned[self.addr:self.addr + 8]) == MAGIC

    def byte(self, off):
        return self.mem.unsigned[self.addr + off]

    def set_byte(self, off, value):
        self.mem.write_byte(self.addr + off, value & 0xFF)

    def pump(self, role, peer, outgoing, incoming, peer_gen=0, peer_active=False):
        """One frame: the bridge's state in, the game's new packets out (to outgoing), the partner's in (from incoming,
        as many as the ring holds). Returns False while the game isn't there (booting, or reset)"""
        if not self.valid() and self.find() is None:
            return False
        self.tick = (self.tick + 1) & 0xFFFF
        self.set_byte(OFF_BRIDGE, 1)
        self.set_byte(OFF_ROLE, role)
        self.set_byte(OFF_PEER, 1 if peer else 0)
        self.set_byte(OFF_PEER_GEN, peer_gen)
        self.set_byte(OFF_PEER_ACTIVE, 1 if peer and peer_active else 0)
        self.reset_seen = False
        if not self.byte(OFF_BOOT):  # 0 from the game's start: a reset since the bridge last marked it
            self.reset_seen = self.marked
            self.marked = True
            self.set_byte(OFF_BOOT, 1)
        self.mem.write_short(self.addr + OFF_BRIDGE_TICK, self.tick)
        if not self.byte(OFF_ACTIVE):
            return True
        rings = self.mem.unsigned.read_long(self.addr + OFF_RINGS)
        if not RAM_START <= rings < RAM_END:
            return True
        out_ring, in_ring = rings, rings + SLOTS * SLOT_SIZE
        head, tail = self.byte(OFF_OUT_HEAD), self.byte(OFF_OUT_TAIL)
        while tail != head:
            slot = out_ring + (tail % SLOTS) * SLOT_SIZE
            raw = bytes(self.mem.unsigned[slot:slot + SLOT_SIZE])
            size, aid, kind = struct.unpack_from('<HBB', raw)
            if size <= PACKET_MAX:
                outgoing.append((kind, aid, raw[4:4 + size]))
            tail = (tail + 1) & 0xFF
        self.set_byte(OFF_OUT_TAIL, tail)
        head, tail = self.byte(OFF_IN_HEAD), self.byte(OFF_IN_TAIL)
        while incoming and ((head - tail) & 0xFF) < SLOTS:
            kind, aid, data, self.last_epoch = incoming.pop(0)
            slot = in_ring + (head % SLOTS) * SLOT_SIZE
            self.mem.unsigned[slot:slot + 4 + len(data):1] = struct.pack('<HBB', len(data), aid, kind) + data
            head = (head + 1) & 0xFF
            self.set_byte(OFF_IN_HEAD, head)  # the slot is whole before the game can see it
        return True

    def game_active(self):
        return self.valid() and self.byte(OFF_ACTIVE) != 0


# The link between the two programs: messages [u8 type][u16 length][payload]
T_HELLO, T_PACKET, T_ACK, T_PING, T_PONG, T_BYE, T_STATE = 1, 2, 3, 4, 5, 6, 7


class PeerLink:
    """A reliable, ordered link to the partner's program over TCP, through short drops: the host listens, the guest
    connects. Packets are numbered; each side confirms the last it has (T_ACK), and after a reconnect sends again what
    wasn't confirmed. A partner whose program restarted (another session number) is a new partner."""

    def __init__(self, host, address, port, grace=30.0, log=print):
        self.host = host
        self.address = address
        self.port = port
        self.grace = grace
        self.log = log
        self.session = random.getrandbits(32)
        self.peer_session = None
        self.sock = None
        self.listener = None
        self.rbuf = b''
        self.next_seq = 1  # the next packet's number
        self.unacked = []  # (seq, kind, aid, data) sent, not yet confirmed
        self.delivered = 0  # the last of the partner's packets handed to the game
        self.acked_sent = 0
        self.inbox = []  # the partner's packets for the game, in order: (kind, aid, data, the partner's link number)
        # Each game's links are numbered (this side counts its own as they start): a packet carries its sender's. A
        # link that ends makes every packet of the partner's link then current stale (dead_epoch), so neither its
        # leftovers nor anything still on its way reaches the next link, while the partner's next link's first
        # packets, which can come before this side's game starts its own, wait for it
        self.epoch = 0
        self.partner_epoch = 0  # the newest link number the partner's packets carried
        self.dead_epoch = 0
        self.connected = False
        self.lost_at = None  # when the connection went (for the grace period)
        self.next_try = 0
        self.rtt = None
        self.ping_at = 0
        self.new_partner = False  # set when a different partner session appears (the game's link must start again)
        # whether each game has its link open (T_STATE): a partner's program alone, its game not linking (it said No,
        # or hasn't been asked yet), is no partner to the game
        self.active = False
        self.peer_active = False
        if host:
            self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listener.bind((address or '0.0.0.0', port))
            self.listener.listen(1)
            self.listener.setblocking(False)

    def peer_up(self):
        """What the game is told: connected, or dropped less than grace seconds ago (a session already started)"""
        if self.connected:
            return True
        return self.peer_session is not None and self.lost_at is not None and time.time() - self.lost_at < self.grace

    def status(self):
        if self.connected:
            return f'connected ({self.rtt * 1000:.0f} ms)' if self.rtt is not None else 'connected'
        if self.peer_up():
            return f'reconnecting ({self.grace - (time.time() - self.lost_at):.0f} s)'
        return 'waiting for your partner' if self.host else 'looking for your partner'

    def send(self, kind, aid, data):
        seq = self.next_seq
        self.next_seq += 1
        self.unacked.append((seq, kind, aid, data, self.epoch))
        if self.connected:
            self._send_packet(seq, kind, aid, data, self.epoch)

    def set_active(self, active):
        """This side's game's link opened or closed: the partner is told"""
        if active != self.active:
            self.active = active
            if self.connected:
                self._write(self._frame(T_STATE, bytes([1 if active else 0])))

    def link_started(self):
        """This side's game started a link: its packets carry a new number"""
        self.epoch = (self.epoch + 1) & 0xFF or 1

    def link_ended(self, last_epoch):
        """This side's game's link ended: the partner's packets of the link it was in are stale, sent or still to come
        (those of a newer link of the partner's, already here, are kept for this side's next link)"""
        if last_epoch is not None:
            self.dead_epoch = last_epoch
        self.inbox = [p for p in self.inbox if self._fresh(p[3])]

    def _fresh(self, epoch):
        return ((epoch - self.dead_epoch) & 0xFF) not in (0, ) and ((epoch - self.dead_epoch) & 0xFF) < 128

    def reset_session(self, last_epoch=None):
        """The game's link ended: the partner's packets of it are stale. (This side's still unconfirmed ones go on being
        sent: the numbering has no gap, and the partner drops them by their link number)"""
        self.link_ended(last_epoch)

    def new_session(self):
        """The game was reset (or started again): the partner is told this is another partner now (a new session), so
        its game's link with this one ends too"""
        self.unacked.clear()
        self.inbox.clear()
        self.epoch = self.partner_epoch = self.dead_epoch = 0
        self.delivered = 0
        self.acked_sent = 0
        self.next_seq = 1
        self.session = random.getrandbits(32)
        if self.connected:
            self._hello()

    # --- the connection
    def _frame(self, t, payload=b''):
        return struct.pack('<BH', t, len(payload)) + payload

    def _write(self, data):
        try:
            self.sock.sendall(data)
        except OSError as e:
            self._lost(f'send: {e}')

    def _send_packet(self, seq, kind, aid, data, epoch):
        self._write(self._frame(T_PACKET, struct.pack('<IBBB', seq, kind, aid, epoch) + data))

    def _lost(self, why):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.rbuf = b''
        if self.connected:
            self.log(f'link lost ({why}); reconnecting')
            self.lost_at = time.time()
        self.connected = False

    def _hello(self):
        self._write(self._frame(T_HELLO, struct.pack('<BBII', PROTOCOL, 0 if self.host else 1, self.session, self.delivered)))

    def _on_hello(self, payload):
        proto, role, session, peer_delivered = struct.unpack('<BBII', payload[:10])
        if proto != PROTOCOL or role == (0 if self.host else 1):
            self.log('the other program is the wrong version, or plays the same role (one hosts, one joins)')
            self._lost('mismatch')
            return
        if self.peer_session is not None and session != self.peer_session:
            self.log('your partner started again: a new link')
            self.new_partner = True
            self.unacked.clear()
            self.inbox.clear()
            self.partner_epoch = self.dead_epoch = 0  # its links count from the start again
            self.delivered = 0
            self.acked_sent = 0
            peer_delivered = 0
            self.next_seq = 1
            self.peer_active = False
        self.peer_session = session
        self.connected = True
        self.lost_at = None
        # what the partner hasn't got: everything after its last
        self.unacked = [p for p in self.unacked if p[0] > peer_delivered]
        for p in self.unacked:
            self._send_packet(*p)
        self._write(self._frame(T_STATE, bytes([1 if self.active else 0])))
        self.log('connected to your partner')

    def _handle(self, t, payload):
        if t == T_HELLO:
            self._on_hello(payload)
        elif t == T_PACKET and self.connected:
            seq, kind, aid, epoch = struct.unpack_from('<IBBB', payload)
            if seq == self.delivered + 1:
                self.delivered = seq
                self.partner_epoch = epoch
                if self._fresh(epoch):
                    self.inbox.append((kind, aid, payload[7:], epoch))
            # a number already had (sent again after a reconnect) is dropped; a gap can't happen on one TCP stream
        elif t == T_ACK:
            (upto,) = struct.unpack('<I', payload[:4])
            self.unacked = [p for p in self.unacked if p[0] > upto]
        elif t == T_PING:
            self._write(self._frame(T_PONG, payload))
        elif t == T_PONG:
            (sent,) = struct.unpack('<d', payload[:8])
            self.rtt = time.time() - sent
        elif t == T_STATE:
            self.peer_active = bool(payload[0])
        elif t == T_BYE:
            self._lost('the partner closed')

    def poll(self):
        now = time.time()
        if not self.sock:
            if self.host:
                try:
                    conn, addr = self.listener.accept()
                    conn.setblocking(False)
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.sock = conn
                    self.log(f'{addr[0]} connected')
                    self._hello()
                except BlockingIOError:
                    pass
            elif now >= self.next_try:
                self.next_try = now + 1.0
                try:
                    s = socket.create_connection((self.address, self.port), timeout=2)
                    s.setblocking(False)
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.sock = s
                    self._hello()
                except OSError:
                    pass
        if not self.sock:
            return
        while True:
            try:
                ready = select.select([self.sock], [], [], 0)[0]
                if not ready:
                    break
                chunk = self.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as e:
                self._lost(f'recv: {e}')
                return
            if not chunk:
                self._lost('closed')
                return
            self.rbuf += chunk
        while len(self.rbuf) >= 3:
            t, n = struct.unpack_from('<BH', self.rbuf)
            if len(self.rbuf) < 3 + n:
                break
            payload, self.rbuf = self.rbuf[3:3 + n], self.rbuf[3 + n:]
            self._handle(t, payload)
            if not self.sock:
                return
        if self.connected:
            if self.delivered != self.acked_sent:
                self.acked_sent = self.delivered
                self._write(self._frame(T_ACK, struct.pack('<I', self.delivered)))
            if now - self.ping_at > 1.0:
                self.ping_at = now
                self._write(self._frame(T_PING, struct.pack('<d', now)))

    def close(self):
        if self.sock:
            try:
                self.sock.sendall(self._frame(T_BYE))
                self.sock.close()
            except OSError:
                pass
        if self.listener:
            self.listener.close()


class Bridge:
    """The two together, one frame at a time (the frontend's and the test harness's loop calls step after each frame)"""

    def __init__(self, memory, link, log=print):
        self.box = Mailbox(memory)
        self.link = link
        self.log = log
        self.role = 0 if link.host else 1
        self.was_active = False

    def step(self):
        self.link.poll()
        if self.link.new_partner:
            # a restarted partner: the game must see its partner leave before linking again
            self.link.new_partner = False
            self.hold_down = 120
            self.peer_gen = (getattr(self, 'peer_gen', 0) + 1) & 0xFF  # the game's link with the old one is over
        hold = getattr(self, 'hold_down', 0)
        if hold:
            self.hold_down = hold - 1
        outgoing = []
        present = self.box.pump(self.role, self.link.peer_up() and not hold, outgoing, self.link.inbox,
                                getattr(self, 'peer_gen', 0), self.link.peer_active)
        active = present and self.box.game_active()
        self.link.set_active(active)
        if active and not self.was_active:
            self.link.link_started()  # this link's packets carry a new number
        if self.box.reset_seen:
            self.link.new_session()  # the game started again: to the partner, another partner
        elif self.was_active and not active:
            self.link.reset_session(self.box.last_epoch)  # the game's link ended: its packets mean nothing to the next
            self.box.last_epoch = None
        self.was_active = active
        for kind, aid, data in outgoing:
            self.link.send(kind, aid, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('rom')
    parser.add_argument('--save', help='the battery save (.sav, 512 KB), loaded at the start and written back')
    role = parser.add_mutually_exclusive_group(required=True)
    role.add_argument('--host', action='store_true', help='host: your world; your partner joins you')
    role.add_argument('--join', metavar='ADDRESS[:PORT]', help="join your partner's world")
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--grace', type=float, default=30.0, help='seconds a dropped link is waited for')
    parser.add_argument('--autosave-minutes', type=float, default=5.0)
    args = parser.parse_args()

    from desmume.emulator import DeSmuME, SCREEN_WIDTH, SCREEN_HEIGHT  # noqa: F401

    if args.join:
        address, _, port = args.join.partition(':')
        link = PeerLink(False, address, int(port) if port else args.port, args.grace)
    else:
        link = PeerLink(True, None, args.port, args.grace)
        print(f'Hosting on port {args.port}: your partner joins with your address (and the port, if not {DEFAULT_PORT}).')

    emu = DeSmuME()
    emu.open(args.rom)
    if args.save and os.path.exists(args.save):
        emu.backup.import_file(args.save)
        emu.reset()
    window = emu.create_sdl_window()
    bridge = Bridge(emu.memory, link)
    frame_time = 1 / 60
    next_frame = time.perf_counter()
    last_save = time.time()
    last_title = ''
    try:
        while not window.has_quit():
            window.process_input()
            emu.cycle()
            window.draw()
            bridge.step()
            status = link.status()
            state = status.split(' (')[0]  # the state, not the round trip or the seconds left
            if state != last_title:
                last_title = state
                print(f'Link: {status}')
            if args.save and time.time() - last_save > args.autosave_minutes * 60:
                emu.backup.export_file(args.save)
                last_save = time.time()
            next_frame += frame_time
            delay = next_frame - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_frame = time.perf_counter()
    finally:
        if args.save:
            emu.backup.export_file(args.save)
            print(f'Saved the battery to {args.save}')
        link.close()
        emu.destroy()


if __name__ == '__main__':
    sys.exit(main())
