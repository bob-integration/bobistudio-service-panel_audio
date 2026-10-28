# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Profils de surfaces : ce qu'une famille d'appareils A (nombre de tranches, master, boutons
globaux) et comment elle parle (protocole, transport).

Un profil décrit un TYPE de matériel, jamais une marque (règle du projet) : « surface 8 faders
motorisés », « extension 8 faders ». Le libellé affiché vient de l'i18n du service
(`service.control_surface.profile.<id>`).

`transport` nomme une entrée de transport.TRANSPORTS — vide tant que le transport réel n'est pas
mesuré (cf. transport.py).
"""

PROFILES = {
    # Surface principale : 8 tranches + master, boutons globaux (modes d'encodeur, pages).
    "motor_fader_8": {
        "protocol": "mcu", "strips": 8, "master": True, "globals": True,
        "device": 0x14, "transport": "network", "default_port": 0,
        # Écrans : un par tranche, à couleur de fond (« scribble ») — la commande d'écran de la convention
        # est ignorée en mode réseau natif (mesuré 2026-10-19). "mcu" = l'écran unique de 2 × 56 caractères.
        "lcd": "scribble",
        # Afficheurs à 7 segments : "native" = segments bruts en CC 96-107 (mode réseau natif, cf. mcu.encode_segments) ;
        # "mcu" = caractères de la convention en CC 0x40-0x4B (ignorés en mode réseau natif, constaté 2026-10-20).
        "segments": "native",
        # Bouton global → mode d'encodeur. La convention n'a pas de bouton « trim » : on prend le
        # bouton d'affectation « piste », le plus proche par l'esprit. À revoir devant l'appareil.
        # EQ / Plug-in : les 8 encodeurs règlent la tranche sélectionnée (channel_params.py, 2026-10-20).
        "mode_buttons": {"assign_pan": "pan", "assign_track": "trim", "assign_send": "send",
                         "assign_eq": "eq", "assign_plugin": "plugin"},
        # Raccourcis : première banque qui contient une tranche / un bus (adapter.first_bank_of).
        "jump_buttons": {"view_tracks": "strip", "view_buses": "bus"},
    },
    # Extension : 8 tranches, ni master ni boutons globaux ; suit les pages de la principale.
    "extension_8": {
        "protocol": "mcu", "strips": 8, "master": False, "globals": False,
        "device": 0x15, "transport": "network", "default_port": 0,
        "lcd": "mcu",                  # extension pas encore mesurée sur l'appareil : forme de la convention
        "mode_buttons": {},
        "jump_buttons": {},
    },
    # Surface compacte USB (2026-10-26, branchée sur la Z8) : 8 tranches + master, encodeurs à couronne, ni
    # écran ni afficheur à 7 segments, en mode MCU. Branchée sur le CONTRÔLEUR : port MIDI brut (transport
    # « usb »). Touches mesurées devant l'appareil le 2026-10-28 : celles qui n'envoient rien (rotation des
    # encodeurs 9-14, appui des 15-16) n'ont évidemment aucune fonction.
    "compact_8_usb": {
        "protocol": "mcu", "strips": 8, "master": True, "globals": True,
        "device": 0x14, "transport": "usb", "default_port": 0,
        "lcd": "none", "segments": "none",
        # Les appuis des encodeurs 9 à 14 envoient les notes d'affectation 0x28-0x2D (mesuré 2026-10-28).
        "mode_buttons": {"assign_pan": "pan", "assign_track": "trim", "assign_send": "send",
                         "assign_eq": "eq", "assign_plugin": "plugin"},
        "jump_buttons": {"view_tracks": "strip", "view_buses": "bus"},
        # Touches physiques → fonction (décidé 2026-10-28) : LAYER A/B = banque −/+ (l'encodeur 15 le fait
        # aussi), MAIN (flip) = bascule tranches ↔ bus, les 6 touches transport = touches assignables
        # (fonction ou macro, comme F1-F8) dans l'ordre de la façade.
        "button_map": {"marker": "bank_left", "nudge": "bank_right", "flip": "view_toggle",
                       "rewind": "f1", "fast_forward": "f2", "cycle": "f3",
                       "record": "f4", "stop": "f5", "play": "f6"},
        "fkey_labels": ["rewind", "fast_forward", "cycle", "record", "stop", "play"],
    },
}

DEFAULT_PROFILE = "motor_fader_8"
PROTOCOLS = ("mcu", "hui")


def get(profile_id):
    return PROFILES.get(profile_id) or PROFILES[DEFAULT_PROFILE]


def is_known(profile_id):
    return profile_id in PROFILES
