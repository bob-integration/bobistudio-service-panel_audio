# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Transport : envoyer / recevoir des messages MIDI BRUTS avec une surface.

Seule l'INTERFACE est livrée, plus un transport FACTICE pour les tests.

★ TRANSPORT RÉSEAU MESURÉ SUR L'APPAREIL (2026-10-19, surface 8 faders motorisés en mode réseau natif) :
  - UDP, port 10111 des DEUX côtés ; la surface est réglée sur l'adresse du contrôleur et lui envoie
    toutes les 2 s un appel `F0 00 20 32 58 54 00 F7` ;
  - le contrôleur répond par l'interrogation de la convention `F0 00 00 66 14 00 F7` (appareil 0x14 ;
    avec 0x58, l'identifiant que la surface annonce, elle cesse de répondre) ; elle renvoie à chaque
    fois `F0 00 00 66 58 01 <série 7> <défi 4> F7` — aucune réponse de connexion n'est exigée ;
  - ensuite, du MCU standard dans les deux sens (faders en pitch-bend 14 bits, toucher 0x68+, boutons,
    encodeurs CC 0x10+) : mcu.decode s'applique tel quel.
  Plusieurs surfaces partagent le port 10111 : UN socket par processus, aiguillé par adresse source.
"""
import collections
import logging
import os
import select
import socket
import threading
import time

log = logging.getLogger(__name__)


class TransportError(Exception):
    pass


class Transport:
    """Contrat d'un transport. Les messages sont des `bytes` MIDI COMPLETS (un message par élément) :
    le découpage d'un flux d'octets est l'affaire du transport (cf. mcu.MidiParser)."""

    name = "abstract"

    def open(self):
        """Ouvre la liaison. Lève TransportError si l'appareil est injoignable."""
        raise NotImplementedError

    def close(self):
        raise NotImplementedError

    def is_open(self):
        raise NotImplementedError

    def send(self, messages):
        """Envoie une liste de messages (dans l'ordre). Lève TransportError si la liaison est rompue."""
        raise NotImplementedError

    def receive(self, timeout):
        """Messages reçus depuis le dernier appel ; attend au plus `timeout` s s'il n'y en a aucun.
        Lève TransportError si la liaison est rompue."""
        raise NotImplementedError


class FakeTransport(Transport):
    """Transport en mémoire pour les tests : ce que le service envoie est gardé dans `sent`, ce que la
    « surface » envoie se pousse par `inject()`. `fail()` simule une rupture."""

    name = "fake"

    def __init__(self, host=None, port=None):
        self.host, self.port = host, port
        self.sent = []
        self._inbox = collections.deque()
        self._cv = threading.Condition()
        self._open = False
        self._broken = False
        self.opens = 0

    def open(self):
        if self._broken:
            raise TransportError("fake transport: device unreachable")
        self._open = True
        self.opens += 1

    def close(self):
        self._open = False

    def is_open(self):
        return self._open

    def send(self, messages):
        if not self._open or self._broken:
            raise TransportError("fake transport: link down")
        self.sent.extend(bytes(m) for m in messages)

    def receive(self, timeout):
        with self._cv:
            if not self._inbox and timeout:
                self._cv.wait(timeout)
            if self._broken:
                raise TransportError("fake transport: link down")
            out = list(self._inbox)
            self._inbox.clear()
        return out

    # ── côté test ──
    def inject(self, *messages):
        with self._cv:
            self._inbox.extend(bytes(m) for m in messages)
            self._cv.notify_all()

    def fail(self, broken=True):
        with self._cv:
            self._broken = broken
            self._cv.notify_all()

    def take_sent(self):
        out, self.sent = self.sent, []
        return out


NET_PORT = 10111                         # mesuré : la surface émet de 10111 vers 10111
HEARTBEAT_S = 2.0                        # rythme de l'appel de la surface, repris tel quel
SILENT_S = 7.0                           # plus de trois appels manqués : liaison rompue
OPEN_WAIT_S = 2.5                        # le premier appel arrive en 2 s au plus
HOST_QUERY = bytes([0xF0, 0x00, 0x00, 0x66, 0x14, 0x00, 0xF7])
DEVICE_PROBE = bytes([0xF0, 0x00, 0x20, 0x32, 0x58, 0x54, 0x00, 0xF7])


def _link_level(msg):
    """Messages de tenue de liaison (appel, réponse à l'interrogation) : comptés, jamais décodés."""
    return msg == DEVICE_PROBE or (len(msg) > 6 and msg[:4] == HOST_QUERY[:4] and msg[5] == 0x01)


class _UdpHub:
    """Le socket UDP partagé (port 10111) et l'aiguillage des datagrammes par adresse source."""

    def __init__(self, port):
        self.port = port
        self.lock = threading.Lock()
        self.peers = {}                  # ip → NetworkTransport
        self.sock = None
        self.error = None

    def attach(self, t):
        with self.lock:
            if self.sock is None:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(("0.0.0.0", self.port))
                except OSError as e:
                    s.close()
                    raise TransportError("cannot listen on UDP %d: %s" % (self.port, e))
                self.sock = s
                threading.Thread(target=self._rx, daemon=True, name="control-surface-udp").start()
            if self.peers.get(t.ip) not in (None, t):
                raise TransportError("another surface is already declared at %s" % t.ip)
            self.peers[t.ip] = t

    def detach(self, t):
        with self.lock:
            if self.peers.get(t.ip) is t:
                del self.peers[t.ip]

    def sendto(self, data, addr):
        try:
            self.sock.sendto(data, addr)
        except OSError as e:
            raise TransportError("send to %s: %s" % (addr[0], e))

    def _rx(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(65535)
            except OSError as e:
                log.error("ControlSurface: UDP listener stopped: %s", e)
                self.error = str(e)
                return
            t = self.peers.get(addr[0])
            if t is not None:
                t._datagram(data)


_HUBS = {}
_HUBS_LOCK = threading.Lock()


def _hub(port):
    with _HUBS_LOCK:
        return _HUBS.setdefault(port, _UdpHub(port))


class NetworkTransport(Transport):
    """Mode réseau natif de la surface (mesuré, cf. en-tête) : UDP 10111, appel / interrogation toutes
    les 2 s, MCU dans les datagrammes. `port` = port de la surface (0 = 10111)."""

    name = "network"

    def __init__(self, host, port=None):
        self.host = str(host or "")
        self.ip = None                       # résolu à l'ouverture : une adresse fausse = « injoignable »
        self.port = int(port or 0) or NET_PORT
        self.hub = _hub(NET_PORT)
        self._inbox = collections.deque()
        self._cv = threading.Condition()
        self._parser = None
        self._open = False
        self.last_heard = None
        self.last_query = 0.0
        self.link_msgs = 0

    def _datagram(self, data):
        with self._cv:
            self.last_heard = time.monotonic()
            for m in self._parser.feed(data):
                if _link_level(m):
                    self.link_msgs += 1
                else:
                    self._inbox.append(m)
            self._cv.notify_all()

    def _query(self, force=False):
        now = time.monotonic()
        if force or now - self.last_query >= HEARTBEAT_S:
            self.last_query = now
            self.hub.sendto(HOST_QUERY, (self.ip, self.port))

    def _check_alive(self):
        if self.last_heard is None or time.monotonic() - self.last_heard > SILENT_S:
            self._open = False
            raise TransportError("surface %s silent for %.0f s" % (self.ip, SILENT_S))

    def open(self):
        from .mcu import MidiParser
        self._parser = MidiParser()
        if not self.host:
            raise TransportError("no address")
        try:
            self.ip = socket.gethostbyname(self.host)
        except OSError as e:
            raise TransportError("address %s: %s" % (self.host, e))
        self.last_heard = None
        self.hub.attach(self)
        self._query(force=True)
        with self._cv:
            end = time.monotonic() + OPEN_WAIT_S
            while self.last_heard is None or time.monotonic() - self.last_heard > SILENT_S:
                left = end - time.monotonic()
                if left <= 0:
                    self.hub.detach(self)
                    raise TransportError("no answer from %s on UDP %d (is the surface set to this "
                                         "controller's address?)" % (self.ip, self.port))
                self._cv.wait(left)
        self._open = True

    def close(self):
        self._open = False
        self.hub.detach(self)

    def is_open(self):
        return self._open

    def send(self, messages):
        if not self._open:
            raise TransportError("link down")
        self._query()
        for m in messages:                   # un message par datagramme : seule forme vérifiée sur l'appareil
            self.hub.sendto(bytes(m), (self.ip, self.port))

    def receive(self, timeout):
        if not self._open:
            raise TransportError("link down")
        self._query()
        with self._cv:
            if not self._inbox and timeout:
                self._cv.wait(timeout)
            self._check_alive()
            out = list(self._inbox)
            self._inbox.clear()
        return out


SND_DIR = "/dev/snd"
ASOUND_DIR = "/proc/asound"


def usb_midi_ports(snd_dir=SND_DIR, asound_dir=ASOUND_DIR):
    """Ports MIDI bruts de CETTE machine : [{"dev", "card_id", "name"}]. `name` = nom long de la carte
    (« X-TOUCH COMPACT »), `card_id` = son identifiant ALSA (« COMPACT »)."""
    import re
    out = []
    try:
        names = sorted(os.listdir(snd_dir))
    except OSError:
        return out
    for n in names:
        m = re.match(r"^midiC(\d+)D(\d+)$", n)
        if not m:
            continue
        card = int(m.group(1))

        def _read(rel):
            try:
                with open(os.path.join(asound_dir, "card%d" % card, rel), encoding="utf-8", errors="replace") as f:
                    return f.readline().strip()
            except OSError:
                return ""
        out.append({"dev": os.path.join(snd_dir, n), "card_id": _read("id"),
                    "name": _read("midi%s" % m.group(2)) or _read("id")})
    return out


class UsbMidiTransport(Transport):
    """Surface branchée en USB sur le CONTRÔLEUR (installation tout-en-un, 2026-10-26 : surface compacte
    sur la Z8) : port MIDI brut ALSA (`/dev/snd/midiCxDy`), MCU tel quel dans les deux sens.
    `host` = nom (ou partie du nom) du port, sans casse ; vide = le seul port MIDI de la machine. Pas
    d'appel périodique en USB : la liaison tombe quand le port disparaît (débranchement)."""

    name = "usb"

    def __init__(self, host=None, port=None, ports=usb_midi_ports):
        self.host = str(host or "").strip()
        self._ports = ports
        self.dev = None
        self.fd = None
        self._parser = None
        self._open = False
        self._buf = collections.deque()

    def _pick(self):
        ports = self._ports()
        want = self.host.lower()
        if want:
            hit = [p for p in ports if want in p["name"].lower() or want == p["card_id"].lower()
                   or want == p["dev"]]
        else:
            hit = ports
        if not hit:
            raise TransportError("no USB MIDI port%s on this controller" % (" matching %r" % self.host if want else ""))
        if len(hit) > 1:
            raise TransportError("several USB MIDI ports (%s): name the one to use"
                                 % ", ".join(p["name"] for p in hit))
        return hit[0]["dev"]

    def open(self):
        from .mcu import MidiParser
        self._parser = MidiParser()
        self.dev = self._pick()
        try:
            self.fd = os.open(self.dev, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            raise TransportError("open %s: %s" % (self.dev, e))
        self._buf.clear()
        self._open = True

    def close(self):
        self._open = False
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def is_open(self):
        return self._open

    def _fail(self, what, e):
        self.close()
        raise TransportError("%s %s: %s" % (what, self.dev, e))

    def send(self, messages):
        if not self._open:
            raise TransportError("link down")
        data = b"".join(bytes(m) for m in messages)
        while data:
            try:
                n = os.write(self.fd, data)
            except BlockingIOError:
                select.select([], [self.fd], [], 0.05)
                continue
            except OSError as e:
                self._fail("write", e)
            data = data[n:]

    def receive(self, timeout):
        if not self._open:
            raise TransportError("link down")
        try:
            r, _w, _x = select.select([self.fd], [], [], timeout or 0)
        except (OSError, ValueError) as e:
            self._fail("poll", e)
        while r:
            try:
                chunk = os.read(self.fd, 4096)
            except BlockingIOError:
                break
            except OSError as e:                 # débranchement : ENODEV / EIO
                self._fail("read", e)
            if not chunk:
                self._fail("read", "end of file")
            self._buf.extend(self._parser.feed(chunk))
        out = list(self._buf)
        self._buf.clear()
        return out


# Transports disponibles, par nom (cf. profils). « network » : mode réseau natif, mesuré le 2026-10-19 ;
# « usb » : port MIDI brut du contrôleur (2026-10-26).
TRANSPORTS = {"network": NetworkTransport, "usb": UsbMidiTransport}


def make(name, host, port):
    """Instancie le transport `name`, ou None s'il n'existe pas (encore)."""
    cls = TRANSPORTS.get(name)
    return cls(host, port) if cls else None
