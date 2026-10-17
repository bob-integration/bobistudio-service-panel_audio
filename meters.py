# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Sources de mesures (vu-mètres) pour les surfaces.

On n'interroge PAS /state (≈ 15 Ko, trop pour 10 Hz × N surfaces) : la console publie depuis la
0.4.65 un flux compact, `GET /meters[?ids=a,b,…][&step=0.5]` :

    {"seq": 62, "every_ms": 100, "m": [["s_in1", "s", 2, -8.5, -8.5, -17, -18.5], …]}

une ligne par tranche (« s ») ou bus (« b ») : [id, genre, nb canaux, crête c1…cn, rms c1…cn], en
dBFS arrondis au pas `step`, plancher -120 (= silence ou -∞). `seq` change à chaque relève (toutes
les `every_ms`) ; la crête d'une relève est le maximum de toute la fenêtre écoulée. On demande les
seules tranches de la page affichée, et on n'envoie à la surface que quand `seq` a changé — la
retombée des LED est faite par la surface elle-même.
"""

FLOOR_DB = -120.0


def parse_meters(resp):
    """Réponse de /meters → (seq, {id: crête max des canaux, dBFS}). (None, {}) si illisible."""
    if not isinstance(resp, dict) or not isinstance(resp.get("m"), list):
        return None, {}
    peaks = {}
    for row in resp["m"]:
        if not isinstance(row, list) or len(row) < 3 or not isinstance(row[0], str):
            continue
        try:
            n = int(row[2])
        except (TypeError, ValueError):
            continue
        vals = [v for v in row[3:3 + n] if isinstance(v, (int, float))]
        peaks[row[0]] = max(vals) if vals else FLOOR_DB
    return resp.get("seq"), peaks


class MetersSource:
    """Contrat : `read(ids)` → (seq, {id: crête dBFS}) ; seq None = rien de lisible."""

    def read(self, ids):
        raise NotImplementedError


class ConsoleMetersSource(MetersSource):
    """Le flux /meters de la console, via le client de console (même adresse, mêmes en-têtes)."""

    def __init__(self, client, step=0.5):
        self.client, self.step = client, step

    def read(self, ids):
        if not ids:
            return None, {}
        return parse_meters(self.client.get_meters(ids, self.step))


class FakeMetersSource(MetersSource):
    """Faux pour les tests : renvoie la réponse /meters qu'on lui donne, et garde les ids demandés."""

    def __init__(self, response=None):
        self.response = response
        self.asked = []

    def read(self, ids):
        self.asked.append(list(ids))
        return parse_meters(self.response)
