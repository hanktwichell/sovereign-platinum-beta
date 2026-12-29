#!/usr/bin/env python3
"""Sovereign Link: Pokémon Sovereign Platinum's 2P Multiplayer over the internet.

Needs Python 3 and `pip install py-desmume pillow`. The Game Modes guide (the beta site's Guides page) explains it.

The DS can't reach the internet beside the overworld, so this program runs the game (DeSmuME, through py-desmume) and
carries Multiplayer's link between the two players' computers: the game puts its link packets in a mailbox in memory
(the game's complete_net.h), and this program sends them to the partner's over TCP and puts the partner's in. One
player hosts (the world's owner), the other joins. With no arguments it opens a window that asks for all of this.

With a room code (both dial out to a relay server, sovereign_relay.py: no port to forward):
    python3 sovereign_link.py ROM.nds --save MY.sav --room --relay RELAY[:PORT]           (the host: prints the code)
    python3 sovereign_link.py ROM.nds --save MY.sav --room CODE --relay RELAY[:PORT]      (the partner)
Straight to the host's computer (which must accept a connection on the port; the host gives its address and key):
    python3 sovereign_link.py ROM.nds --save MY.sav --host [--port 47240]
    python3 sovereign_link.py ROM.nds --save MY.sav --join HOST_ADDRESS[:PORT]/KEY

Then, in the game (a 2P Multiplayer save), answer Yes to "Play with your partner today?". The terminal shows the
link as it changes: waiting, connected, or reconnecting (with the seconds left). The save is the emulator's battery: it is loaded
from --save at the start and written back there soon after each save in the game, and when the window closes. The last
five saves before it are kept beside it (MY.sav.bak1, the newest, to .bak5).
Both players need the same version of the game (the same ROM): the program checks, and says who has to update.
Keys: arrows, X = A, Z = B, S = X, A = Y, Q = L, W = R, Enter = START, Backspace = SELECT; the mouse is the stylus.

The link survives a short drop: each packet is numbered and kept until the partner confirms it, and after a reconnect
the rest is sent again, while the game goes on seeing its partner for up to --grace seconds. A partner whose program
was restarted starts a new session: the game sees its partner leave (the visit ends, each player back in their own
world) and can link again.

For tests (tools/complete/test_online.py): Mailbox and PeerLink are used by the harness with headless emulators.
"""
import argparse
import hashlib
import hmac
import json
import os
import queue
import random
import secrets
import select
import socket
import struct
import sys
import tempfile
import threading
import time

MAGIC = struct.pack('<II', 0x4C4E4353, 0x314B4E49)  # "SCNLINK1", gCompleteNetBox's first eight bytes
VERSION = 1
SLOTS = 8
PACKET_MAX = 196
SLOT_SIZE = 4 + PACKET_MAX  # CompleteNetPacket: u16 size, u8 aid, u8 kind, data
RAM_START, RAM_END = 0x02000000, 0x02400000
DEFAULT_PORT = 47240
DEFAULT_RELAY_PORT = 47241
DEFAULT_RELAY = ''  # the players' relay, HOST[:PORT] (sovereign_relay.py), once there is one
# 2: each packet carries its game's link number; 3: each side says whether its game is linking (T_STATE); 4: the key and
# the game's version are checked (T_NONCE, the longer hello)
PROTOCOL = 4
SAVE_COPIES = 5
CODE_LETTERS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'  # no I, O, 0, 1: read aloud without mistakes
CODE_LENGTH = 8

# The releases by their ROM's SHA-1, oldest first (tools/complete/update_beta_site.py adds each one as it is posted)
RELEASES = [
    ('V0.1.0.0', '17fbbea9783c505e887e1405f6aa16fee71d3e8c'),
    ('V0.1.0.1', '4eac6bfc51668f2e3b49e6622d48e07a994868f0'),
    ('V0.1.0.2', 'e812469a67c3808cb486215f35e4a4f8c3ad8721'),
    ('V0.1.0.3', 'b1072f2e07517ceb9bddb91295adb4c8058a3d2e'),
    ('V0.1.0.4', '08bcd8639c9047b35d427fe2e4b7d5e49af25818'),
    ('V0.1.0.5', 'ec49ee383e37f5b976ddd4f0bd90d21201451fa4'),
    ('V0.1.0.6', '1270d342d221e7800b9ec894c865950bbd6585d4'),
    ('V0.1.0.7', '01d70968f3e92f3bf90a7e66bc02ca9a29928ca7'),
    ('V0.1.0.8', '11d213f3baf8a310285ad2af6a2ae80b33db3ea1'),
    ('V0.1.0.9', 'ff0d1ba360bc1e0bd29d664ac3471b8ac54303ec'),
    ('V0.1.0.10', 'f401eb51ee369f125842f66264af20eb5e3c01aa'),
    # end of releases
]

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
T_HELLO, T_PACKET, T_ACK, T_PING, T_PONG, T_BYE, T_STATE, T_NONCE = 1, 2, 3, 4, 5, 6, 7, 8
MESSAGE_MAX = 4096  # no message of the link's is near it: a longer one is no partner's


def new_code():
    return ''.join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH))


def clean_code(text):
    """A room code or key as typed (spaces, dashes, small letters), or None when it can't be one"""
    code = ''.join(c for c in text.upper() if c not in ' -')
    return code if len(code) == CODE_LENGTH and all(c in CODE_LETTERS for c in code) else None


def show_code(code):
    return f'{code[:4]}-{code[4:]}'


def split_address(text, default_port):
    """HOST, HOST:PORT, [IPV6]:PORT or a bare IPv6 address"""
    text = text.strip()
    if text.startswith('['):
        host, _, rest = text[1:].partition(']')
        return host, int(rest[1:]) if rest.startswith(':') else default_port
    if text.count(':') == 1:
        host, _, port = text.partition(':')
        return host, int(port)
    return text, default_port


class GameVersion:
    """Which game this side runs: its ROM's SHA-1, and the release that is"""

    def __init__(self, sha1=b'\0' * 20, name=None):
        self.sha1 = sha1
        self.name = name if name is not None else dict((s, n) for n, s in RELEASES).get(sha1.hex(), '')

    @classmethod
    def of_rom(cls, path):
        h = hashlib.sha1()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                h.update(chunk)
        return cls(h.digest())

    @staticmethod
    def order(name):
        try:
            return tuple(int(n) for n in name.lstrip('V').split('.'))
        except ValueError:
            return ()


def version_problem(mine, theirs):
    """None when the two games are the same, or what to tell this side's player"""
    if mine.sha1 == theirs.sha1:
        return None
    a, b = GameVersion.order(mine.name), GameVersion.order(theirs.name)
    if a and b and a != b:
        who = 'Update your game' if a < b else 'Your partner has to update their game'
        return f'You have {mine.name} and your partner has {theirs.name}. {who}, so both are the same version.'
    if a and not b:
        return (f"You have {mine.name}; your partner's game isn't a release this program knows (a newer version, or a "
                f'ROM patched differently). Both need the same version.')
    if b and not a:
        return (f"Your partner has {theirs.name}; your game isn't a release this program knows (patched differently, or "
                f'changed since). Both need the same version.')
    return "Your games aren't the same version. Both players need the same ROM."


class Refused(Exception):
    """The relay won't take this player: trying again won't help"""


def dial_direct(address, port):
    s = socket.create_connection((address, port), timeout=5)
    s.settimeout(None)
    return s


def dial_relay(address, port, code, seat, host, tell, stop=lambda: False):
    """A seat in the room at the relay (sovereign_relay.py), then the wait for the partner's: the socket, once the relay
    has joined the two (from there it carries the link's own bytes)"""
    s = socket.create_connection((address, port), timeout=10)
    try:
        s.sendall(json.dumps({'v': 1, 'op': 'host' if host else 'join', 'code': code, 'seat': seat}).encode() + b'\n')
        line = b''
        while not stop():
            s.settimeout(60)  # the relay writes at least every 20 seconds while we wait
            c = s.recv(1)  # a byte at a time: what follows the "paired" line is the partner's
            if not c:
                raise OSError('the relay closed the connection')
            if c != b'\n':
                line += c
                if len(line) > 1024:
                    raise OSError('not a relay')
                continue
            msg, line = json.loads(line), b''
            if not isinstance(msg, dict):
                raise ValueError
            if msg.get('op') == 'refused':
                raise Refused(str(msg.get('why', 'the relay refused')))
            if msg.get('op') == 'paired':
                s.settimeout(None)
                return s
            if msg.get('op') == 'waiting':
                tell(True)
        raise OSError('stopped')
    except ValueError:
        s.close()
        raise OSError('not a relay')
    except BaseException:
        s.close()
        raise


class PeerLink:
    """A reliable, ordered link to the partner's program over TCP, through short drops: the host listens, the guest
    connects; with a relay both connect to it. Packets are numbered; each side confirms the last it has (T_ACK), and after a reconnect sends again what
    wasn't confirmed. A partner whose program restarted (another session number) is a new partner."""

    def __init__(self, host, address, port, grace=30.0, log=print, key=None, version=None, relay=None, seat=None):
        self.host = host
        self.key = (key or '').encode()  # both sides must have it: the code (relay), or the host's key (direct)
        self.version = version or GameVersion()
        self.relay = relay  # (address, port): both sides dial it, the key the room's code
        self.seat = seat or secrets.token_hex(16)  # this player at the relay, the same after a restart
        self.refused = None  # why this pair can't play (the wrong version, the wrong code): shown until it changes
        self.at_relay = False
        self.dialed = queue.Queue()  # the dialling thread's answers: a socket, or a Refused
        self.dialing = False
        self.closing = False
        self.old_socks = []  # (when to close, a lost connection)
        self.heard_at = self.polled_at = 0  # when the partner's last bytes came; when this was last asked
        self.nonce = self.peer_nonce = b''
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
        if host and not relay:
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
        if self.refused:
            return self.refused
        if self.relay and not self.at_relay:
            return 'looking for the relay'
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
        if not self.sock:  # (lost a moment ago, in the same step: what counts is sent again after the reconnect)
            return
        try:
            self.sock.sendall(data)
        except OSError as e:
            self._lost(f'send: {e}')

    def _send_packet(self, seq, kind, aid, data, epoch):
        self._write(self._frame(T_PACKET, struct.pack('<IBBB', seq, kind, aid, epoch) + data))

    def _lost(self, why):
        if self.sock:
            try:  # (closed a moment later: at once, what the partner sent meanwhile would throw away our last words)
                self.sock.shutdown(socket.SHUT_WR)
                self.old_socks.append((time.time() + 2, self.sock))
            except OSError:
                self.sock.close()
        self.sock = None
        self.rbuf = b''
        self.at_relay = False
        self.next_try = time.time() + 1.0
        if self.connected:
            self.log(f'link lost ({why}); reconnecting')
            self.lost_at = time.time()
        self.connected = False

    def _start(self, sock, who):
        """A new connection: each side proves it has the key by the other's random number, in its hello"""
        sock.setblocking(True)
        sock.settimeout(5)  # (a send that can't go for this long is a lost link; reads ask select first)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = sock
        self.rbuf = b''
        self.started_at = self.heard_at = time.time()
        self.peer_nonce = b''
        self.nonce = secrets.token_bytes(16)
        self.log(f'{who} connected')
        self._write(self._frame(T_NONCE, self.nonce))

    def _proof(self, nonce, from_host):
        return hmac.new(self.key, b'SovereignLink4' + (b'H' if from_host else b'G') + nonce, hashlib.sha256).digest()

    def _hello(self):
        name = self.version.name.encode()[:32]
        self._write(self._frame(T_HELLO, struct.pack('<BBII', PROTOCOL, 0 if self.host else 1, self.session, self.delivered)
                                + self._proof(self.peer_nonce, self.host) + self.version.sha1 + struct.pack('B', len(name)) + name))

    def _refuse(self, why):
        if why != self.refused:
            self.log(why)
        self.refused = why
        self._lost('mismatch')
        self.next_try = time.time() + 10  # the partner may put it right: looked at again now and then

    def _on_hello(self, payload):
        if len(payload) < 10 or payload[0] != PROTOCOL or len(payload) < 63:
            newer = len(payload) > 0 and payload[0] > PROTOCOL
            self._refuse('Your partner has a newer Sovereign Link: get the newest one.' if newer
                         else 'Your partner has an older Sovereign Link: they need the newest one.')
            return
        proto, role, session, peer_delivered = struct.unpack('<BBII', payload[:10])
        if role == (0 if self.host else 1):
            self._refuse('You both ' + ('host' if self.host else 'join') + ': one hosts, the other joins.')
            return
        if not hmac.compare_digest(payload[10:42], self._proof(self.nonce, not self.host)):
            if self.host:
                self.log('someone tried to join with the wrong key')
                self._lost('mismatch')
            else:
                self._refuse('The key is wrong: ask the host for it again.')
            return
        problem = version_problem(self.version, GameVersion(payload[42:62], payload[63:63 + payload[62]].decode('ascii', 'replace')))
        if problem:
            self._refuse(problem)
            return
        self.refused = None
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

    # each message's length, the least and the most: anything else is no partner's, and never reaches the game
    LENGTHS = {T_PACKET: (7, 7 + PACKET_MAX), T_ACK: (4, 4), T_PING: (8, 8), T_PONG: (8, 8), T_STATE: (1, 1)}

    def _handle(self, t, payload):
        least, most = self.LENGTHS.get(t, (0, MESSAGE_MAX))
        if not least <= len(payload) <= most:
            self._lost('not a partner')
            return
        if t == T_NONCE:
            if len(payload) != 16:
                self._lost('not a partner')
                return
            self.peer_nonce = payload
            self._hello()
        elif t == T_HELLO:
            if not self.peer_nonce:  # (a program from before the keys: it reads its answer from this hello)
                self._hello()
            self._on_hello(payload)
        elif not self.connected:
            pass  # nothing else counts before a good hello
        elif t == T_PACKET:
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

    def _dial(self):
        """In a thread of its own, so the game never waits on the network"""
        def tell(there):
            self.at_relay = there
        try:
            if self.relay:
                sock = dial_relay(*self.relay, self.key.decode(), self.seat, self.host, tell, lambda: self.closing)
            else:
                sock = dial_direct(self.address, self.port)
            if self.closing:
                sock.close()
            else:
                self.dialed.put(sock)
        except Refused as e:
            self.dialed.put(e)
        except OSError:
            self.dialed.put(None)
        except Exception:  # noqa: BLE001 (an address no lookup takes: without an answer it would look for ever)
            self.dialed.put(Refused("The address can't be right: check it."))

    def poll(self):
        now = time.time()
        while self.old_socks and (now > self.old_socks[0][0] or len(self.old_socks) > 8):
            self.old_socks.pop(0)[1].close()
        if self.listener and not self.connected:  # (a second caller never pushes out a partner who is playing)
            try:
                conn, addr = self.listener.accept()
                if self.sock:
                    self._lost('another connection')
                self._start(conn, addr[0])
            except (BlockingIOError, InterruptedError):
                pass
        elif not self.listener and not self.sock:
            if self.dialing:
                try:
                    got = self.dialed.get_nowait()
                except queue.Empty:
                    return
                self.dialing = False
                self.next_try = now + 1.0
                if isinstance(got, Refused):
                    self._refuse(str(got))
                elif got is not None:
                    self._start(got, 'your partner' if self.relay else self.address)
                else:
                    self.at_relay = False
            elif now >= self.next_try:
                self.dialing = True
                threading.Thread(target=self._dial, daemon=True).start()
        if self.sock and not self.connected and now - self.started_at > 15:
            self._lost('no answer')
        if self.connected and now - self.heard_at > 10 and now - self.polled_at < 1:
            self._lost('silent')  # (each side pings every second: a connection that died without a word)
        self.polled_at = now
        if not self.sock:
            return
        ended = None
        while True:
            try:
                ready = select.select([self.sock], [], [], 0)[0]
                if not ready:
                    break
                chunk = self.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as e:
                ended = f'recv: {e}'
                break
            if not chunk:
                ended = 'closed'  # (what came before the end still counts: a hello that says why)
                break
            self.heard_at = now
            self.rbuf += chunk
        while len(self.rbuf) >= 3:
            t, n = struct.unpack_from('<BH', self.rbuf)
            if n > MESSAGE_MAX:
                self._lost('not a partner')
                return
            if len(self.rbuf) < 3 + n:
                break
            payload, self.rbuf = self.rbuf[3:3 + n], self.rbuf[3 + n:]
            self._handle(t, payload)
            if not self.sock:
                return
        if ended:
            self._lost(ended)
            return
        if self.connected:
            if self.delivered != self.acked_sent:
                self.acked_sent = self.delivered
                self._write(self._frame(T_ACK, struct.pack('<I', self.delivered)))
            if now - self.ping_at > 1.0:
                self.ping_at = now
                self._write(self._frame(T_PING, struct.pack('<d', now)))

    def close(self):
        self.closing = True
        if self.sock:
            try:
                self.sock.sendall(self._frame(T_BYE))
                self.sock.close()
            except OSError:
                pass
        for _, sock in self.old_socks:
            sock.close()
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


class SaveFile:
    """The battery on disk: written whole or not at all (a temporary file put in its place), and the saves before it kept.
    Checked every few seconds: a save in the game reaches the disk once the battery has stopped changing"""

    CHECK_SECONDS = 10

    def __init__(self, emu, path, log=print):
        self.emu = emu
        self.path = path
        self.log = log
        self.on_disk = self._read(path)
        self.last_seen = None
        self.next_check = time.time() + self.CHECK_SECONDS
        self.failed = False  # the last try to write it (said once)

    @staticmethod
    def _read(path):
        try:
            with open(path, 'rb') as f:
                return f.read()
        except OSError:
            return None

    def _battery(self):
        fd, tmp = tempfile.mkstemp(suffix='.sav')  # (.sav: the emulator picks the format by it)
        os.close(fd)
        try:
            self.emu.backup.export_file(tmp)
            return self._read(tmp)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass  # (a virus scanner has it open: the system clears it away later)

    def copy_name(self, n):
        return f'{self.path}.bak{n}'

    def write(self, data):
        if not data or data == self.on_disk:
            return False
        tmp = self.path + '.new'
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if self.on_disk is not None:  # the last one becomes the newest copy; the save itself is there at every moment
            for n in range(SAVE_COPIES - 1, 0, -1):
                if os.path.exists(self.copy_name(n)):
                    os.replace(self.copy_name(n), self.copy_name(n + 1))
            with open(self.copy_name(0), 'wb') as f:
                f.write(self.on_disk)
                f.flush()
                os.fsync(f.fileno())
            os.replace(self.copy_name(0), self.copy_name(1))
        os.replace(tmp, self.path)
        self.on_disk = data
        return True

    def step(self):
        if time.time() < self.next_check:
            return
        self.next_check = time.time() + self.CHECK_SECONDS
        try:
            data = self._battery()
            if data == self.last_seen and self.write(data):  # the same twice: the game isn't in the middle of a save
                self.log(f'Saved the battery to {self.path}')
            self.last_seen = data
            self.failed = False
        except OSError as e:  # the disk is full, or another program has the file open: the game goes on, tried again
            if not self.failed:
                self.log(f"Can't write {self.path} ({e.strerror or e}): trying again. Your last save in the game isn't on the disk yet.")
            self.failed = True

    def finish(self):
        data = None
        for _ in range(10):
            try:
                data = data or self._battery()
                if self.write(data):
                    self.log(f'Saved the battery to {self.path}')
                return
            except OSError as e:
                why = e
                time.sleep(0.5)
        # not for the last save of an evening to be lost: anywhere it can go
        for folder in (os.path.dirname(os.path.abspath(self.path)), os.path.expanduser('~'), tempfile.gettempdir()):
            rescue = os.path.join(folder, f'{os.path.basename(self.path)}.rescued-{int(time.time())}.sav')
            try:
                if data:
                    with open(rescue, 'wb') as f:
                        f.write(data)
                    self.log(f"Couldn't write {self.path} ({why}). Your save is in {rescue}: put it in its place before you play again.")
                    return
            except OSError:
                pass
        self.log(f"Couldn't write {self.path} ({why}).")


def _sdl(lib):
    """The SDL the emulator draws with, or None"""
    import ctypes
    import glob

    import desmume
    here = os.path.dirname(os.path.abspath(desmume.__file__))
    for find in [lambda: lib] + [lambda path=path: ctypes.CDLL(path) for path in sorted(
            glob.glob(os.path.join(here, '*SDL2*')) + glob.glob(os.path.join(here, '..', '*SDL2*')) + glob.glob(os.path.join(here, '..', 'py_desmume.libs', '*SDL2*')))]:
        try:
            sdl = find()
            sdl.SDL_GetWindowFromID.restype = ctypes.c_void_p
            return sdl
        except (AttributeError, OSError):
            continue
    return None


class Screen:
    """The game's window at scale times the DS's screens, with its name: the emulator's own is 256 by 384, and reads the
    mouse in the window's pixels, so the stylus is put where it belongs here. As it was if its SDL can't be reached"""

    def __init__(self, emu, title, scale):
        import ctypes
        self.emu = emu
        self.c = ctypes
        self.sdl = _sdl(emu.lib)
        window = self.sdl and next((w for w in map(self.sdl.SDL_GetWindowFromID, range(1, 9)) if w), None)
        self.window = ctypes.c_void_p(window) if window else None
        self.touching = False
        if self.window:
            self.sdl.SDL_SetWindowTitle(self.window, title.encode())
            self.sdl.SDL_SetWindowMaximumSize(self.window, 256 * 8, 384 * 8)
            self.sdl.SDL_SetWindowSize(self.window, 256 * scale, 384 * scale)
            self.sdl.SDL_SetWindowPosition(self.window, 0x2FFF0000, 0x2FFF0000)  # SDL_WINDOWPOS_CENTERED

    def stylus(self):
        """After the emulator has read its input: the stylus where the mouse is, in the DS's pixels"""
        if not self.window:
            return
        x, y, w, h = (self.c.c_int() for _ in range(4))
        held = self.sdl.SDL_GetMouseState(self.c.byref(x), self.c.byref(y)) & 1
        self.sdl.SDL_GetWindowSize(self.window, self.c.byref(w), self.c.byref(h))
        tx, ty = x.value * 256 // max(w.value, 1), y.value * 384 // max(h.value, 1) - 192
        if held and (self.touching or 0 <= ty):  # (a drag that leaves the touch screen stays on its edge)
            self.touching = True
            self.emu.input.touch_set_pos(min(max(tx, 0), 255), min(max(ty, 0), 191))
        else:
            self.touching = False
            self.emu.input.touch_release()


def play(rom, save, link, log=print, on_status=None, scale=2):
    """The game's window, until it is closed"""
    from desmume.emulator import DeSmuME

    emu = DeSmuME()
    emu.open(rom)
    if save and os.path.exists(save):
        emu.backup.import_file(save)
        emu.reset()
    window = emu.create_sdl_window()
    screen = Screen(emu, 'Sovereign Platinum', scale)
    bridge = Bridge(emu.memory, link)
    battery = SaveFile(emu, save, log) if save else None
    frame_time = 1 / 60
    next_frame = time.perf_counter()
    last_state = ''
    try:
        while not window.has_quit():
            window.process_input()
            screen.stylus()
            emu.cycle()
            window.draw()
            bridge.step()
            status = link.status()
            state = status.split(' (')[0]  # the state, not the round trip or the seconds left
            if state != last_state:
                last_state = state
                log(f'Link: {status}')
            if on_status:
                on_status(status)
            if battery:
                battery.step()
            next_frame += frame_time
            delay = next_frame - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_frame = time.perf_counter()
    finally:
        try:
            if battery:
                battery.finish()
        finally:
            link.close()
            emu.destroy()


SETTINGS = os.path.join(os.path.expanduser('~'), '.sovereign_link.json')


def load_settings():
    try:
        with open(SETTINGS) as f:
            settings = json.load(f)
        settings = settings if isinstance(settings, dict) else {}
    except (OSError, ValueError):
        settings = {}
    if not isinstance(settings.get('seat'), str) or len(settings['seat']) != 32:
        settings['seat'] = secrets.token_hex(16)
    if not clean_code(str(settings.get('code', ''))):
        settings['code'] = new_code()  # the code this player hosts with: the same each time, so a pair keeps theirs
    return settings


def save_settings(settings):
    try:
        with open(SETTINGS + '.new', 'w') as f:
            json.dump(settings, f, indent=1)
        os.replace(SETTINGS + '.new', SETTINGS)
    except OSError:
        pass  # (they are only a convenience)


def main():
    if len(sys.argv) == 1:
        import sovereign_link_window
        return sovereign_link_window.main()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('rom')
    parser.add_argument('--save', help='the battery save (.sav, 512 KB), loaded at the start and written back')
    role = parser.add_mutually_exclusive_group(required=True)
    role.add_argument('--host', action='store_true', help='host on this computer: your world; your partner joins you')
    role.add_argument('--join', metavar='ADDRESS[:PORT]/KEY', help="join the world of a partner who hosts on theirs")
    role.add_argument('--room', nargs='?', const='', metavar='CODE',
                      help="through the relay: alone, host (the code is printed); with your partner's code, join them")
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--relay', default=DEFAULT_RELAY, metavar='ADDRESS[:PORT]', help='the relay server for --room')
    parser.add_argument('--new-code', action='store_true', help='host with a new code or key (the old one stops working)')
    parser.add_argument('--grace', type=float, default=30.0, help='seconds a dropped link is waited for')
    parser.add_argument('--scale', type=int, default=2, choices=range(1, 9), help="the window's size, in DS screens (2)")
    parser.add_argument('--status', metavar='FILE', help="keep what the link is doing in this file (the window's)")
    args = parser.parse_args()
    note = StatusFile(args.status)
    try:
        run(parser, args, note)
    except KeyboardInterrupt:  # (Ctrl+C closes the game as its window does)
        pass
    except Exception as e:  # noqa: BLE001 (the window has no terminal to show it in)
        note(f'The game stopped: {e}')
        raise


class StatusFile:
    """What the link is doing, for the window (sovereign_link_window.py) to read"""

    def __init__(self, path):
        self.path = path
        self.last = None

    def __call__(self, text):
        if not self.path or text == self.last:
            return
        self.last = text
        try:
            with open(self.path + '.new', 'w', encoding='utf-8') as f:
                f.write(text)
            os.replace(self.path + '.new', self.path)
        except OSError:
            self.last = None  # (the window has it open: the next one)


def run(parser, args, note):
    settings = load_settings()
    if args.new_code:
        settings['code'] = new_code()
    save_settings(settings)
    mine = settings['code']
    options = dict(grace=args.grace, version=GameVersion.of_rom(args.rom), seat=settings['seat'])

    if args.room is not None:
        if not args.relay:
            parser.error('--room needs --relay ADDRESS (a relay server: sovereign_relay.py)')
        code = clean_code(args.room) if args.room else mine
        if not code:
            parser.error(f'{args.room} is no room code: it has {CODE_LENGTH} letters and digits')
        link = PeerLink(not args.room, None, 0, key=code, relay=split_address(args.relay, DEFAULT_RELAY_PORT), **options)
        if not args.room:
            print(f'Your room code: {show_code(code)}   (your partner joins with --room {show_code(code)})')
    elif args.join:
        address, _, key = args.join.partition('/')
        key = clean_code(key)
        if not key:
            parser.error("the host's address needs their key: --join ADDRESS/KEY (the host's program shows it)")
        link = PeerLink(False, *split_address(address, args.port), key=key, **options)
    else:
        link = PeerLink(True, None, args.port, key=mine, **options)
        port = '' if args.port == DEFAULT_PORT else f':{args.port}'
        print(f'Hosting on port {args.port}. Your partner joins with --join YOUR_ADDRESS{port}/{mine}')

    play(args.rom, args.save, link, on_status=lambda status: note(f'Link: {status}'), scale=args.scale)


if __name__ == '__main__':
    sys.exit(main())
