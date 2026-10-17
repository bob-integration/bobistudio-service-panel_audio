# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Transport : envoyer / recevoir des messages MIDI BRUTS avec une surface.

Seule l'INTERFACE est livrée, plus un transport FACTICE pour les tests.

★ AUCUN TRANSPORT RÉSEAU ICI, ET C'EST VOULU (2026-10-17). La surface visée parle MIDI sur Ethernet,
mais on ignore encore COMMENT : RTP-MIDI (RFC 6295 : session, deux ports UDP, horloge de synchro) ou
un mode réseau natif de l'appareil. Écrire l'un des deux sans l'avoir mesuré, c'est écrire un
transport qui se connecte à rien et ne le dit pas. Le jour où l'appareil arrive :
  1. tools/bancs/control_surface_capture.py en relais → on SAIT ce qui passe sur le fil ;
  2. on écrit le transport contre cette capture, ici, en sous-classe de `Transport` ;
  3. on l'inscrit dans `TRANSPORTS` sous le nom que le profil réclame.
Tant que ce n'est pas fait, une surface activée affiche « transport non disponible » (et pas
« connectée »).
"""
import collections
import threading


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


# Transports disponibles, par nom (cf. profils). VIDE en production tant que le transport réel n'est
# pas mesuré : c'est ce vide qui fait afficher « transport non disponible ».
TRANSPORTS = {}


def make(name, host, port):
    """Instancie le transport `name`, ou None s'il n'existe pas (encore)."""
    cls = TRANSPORTS.get(name)
    return cls(host, port) if cls else None
