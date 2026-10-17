# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Couche protocole « HUI » — SQUELETTE, rien d'implémenté (À FAIRE).

Le HUI est l'autre convention MIDI des surfaces de mixage. Il ne ressemble pas au MCU : les boutons y
passent par un système de « zones » et de « ports » (paires de Control Change), les faders par deux
CC (octet haut, octet bas), l'écran par un SysEx en blocs de 4 caractères, et la liaison réclame un
battement de cœur périodique, faute de quoi la surface se déclare déconnectée.

★ RIEN N'EST DEVINÉ ICI, À DESSEIN. La décision du chantier (2026-10-17) : mesurer le protocole sur
l'appareil réel avant de se fier à une documentation. Un décodeur écrit de mémoire « marcherait » en
test, contre ses propres fixtures, et échouerait en silence sur la surface — c'est précisément la
panne la plus coûteuse de ce produit. Ce module expose donc la MÊME interface que `mcu` (encoder /
décoder) et lève NotImplementedError partout ; le service refuse une surface HUI avec un état
explicite (`protocol_not_implemented`) au lieu de la laisser muette.

À FAIRE, dans l'ordre :
  1. capturer une session réelle (tools/bancs/control_surface_capture.py, en relais entre la surface et
     un logiciel qui la pilote déjà) : appuis, toucher/relâcher, faders lents, écran ;
  2. écrire le décodeur CONTRE la capture (fixtures = octets mesurés, datés) ;
  3. le battement de cœur et sa période — mesurés, pas supposés.
"""

PROTOCOL = "hui"
IMPLEMENTED = False


def _todo(*_a, **_k):
    raise NotImplementedError("HUI protocol not implemented yet: capture the real device first "
                              "(tools/bancs/control_surface_capture.py)")


encode_fader = encode_led = encode_ring = encode_meter = encode_lcd = encode_lcd_strip = _todo
decode = _todo
