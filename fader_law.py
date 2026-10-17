# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Loi de fader : dB ↔ position 14 bits, ALIGNÉE sur celle de l'interface.

Une main qui pose le fader physique à 75 % de sa course doit lire 0 dB, exactement comme le fader
de l'écran au même endroit. La loi est donc RECOPIÉE de l'interface, pas réinventée :

  - genoux [position, dB] : `DB_KNOTS` de static/js/bobi-controls.js (« 0 dB à 75 % de course ») ;
  - fader de tranche : `SP_FADER` de plugins/audio_console/control.js = {min: -∞, max: +10 dB} ;
  - sous 0,5 % de course : -∞ (`DB_CUT`, le cran de coupure) ;
  - sur le fil, -∞ s'écrit -120 (`WIRE_FLOOR` / `toWire`), et toute valeur ≤ -120 se lit -∞
    (`fromWire`) — c'est aussi le plancher de /doc?faders=1.

Une garde (tests/verif_control_surface.py) relit ces constantes DANS les deux fichiers JS : si
l'interface change de loi, le test casse au lieu de laisser la surface diverger en silence.
"""

DB_KNOTS = ((0.0, -90.0), (0.05, -60.0), (0.25, -30.0), (0.5, -12.0), (0.75, 0.0), (1.0, 10.0))
DB_FLOOR = DB_KNOTS[0][1]
DB_CUT = 0.005
FADER_MIN_DB = float("-inf")
FADER_MAX_DB = 10.0
WIRE_FLOOR = -120.0
STEPS = 0x3FFF                    # 14 bits
DB_DECIMALS = 1                   # résolution écrite à la console (0,1 dB)
NEG_INF = float("-inf")


def p_to_db(p):
    """Position 0..1 → dB, par segments (extrapolé hors [0,1] comme pToDb)."""
    k = DB_KNOTS
    i = 0
    while i < len(k) - 2 and p > k[i + 1][0]:
        i += 1
    a, b = k[i], k[i + 1]
    return a[1] + (p - a[0]) * (b[1] - a[1]) / (b[0] - a[0])


def db_to_p(db):
    """dB → position 0..1 (dbToP)."""
    k = DB_KNOTS
    i = 0
    while i < len(k) - 2 and db > k[i + 1][1]:
        i += 1
    a, b = k[i], k[i + 1]
    return a[0] + (db - a[1]) * (b[0] - a[0]) / (b[1] - a[1])


def from_wire(v):
    """Valeur lue à la console → dB (-∞ compris)."""
    if not isinstance(v, (int, float)) or v != v:
        return NEG_INF
    return NEG_INF if v <= WIRE_FLOOR else float(v)


def to_wire(db):
    """dB → valeur à écrire (-∞ → -120)."""
    return WIRE_FLOOR if db == NEG_INF else float(db)


def db_to_position(db, max_db=FADER_MAX_DB):
    """dB → fraction de course 0..1, pour un fader -∞..max_db (toPos de makeScale)."""
    db = from_wire(db)
    if db == NEG_INF:
        return 0.0
    db = min(db, max_db)
    p_max = db_to_p(max_db)
    return max(0.0, min(1.0, db_to_p(db) / p_max))


def position_to_db(q, max_db=FADER_MAX_DB):
    """Fraction de course 0..1 → dB (fromPos de makeScale, plancher -∞ sous DB_CUT)."""
    q = max(0.0, min(1.0, float(q)))
    if q >= 1.0:
        return float(max_db)
    p = q * db_to_p(max_db)
    if p < DB_CUT:
        return NEG_INF
    return round(min(p_to_db(p), max_db), DB_DECIMALS)


def db_to_14(db, max_db=FADER_MAX_DB):
    """dB → position de moteur 0..16383."""
    return int(round(db_to_position(db, max_db) * STEPS))


def from_14(v, max_db=FADER_MAX_DB):
    """Position 0..16383 reçue de la surface → dB."""
    return position_to_db(max(0, min(STEPS, int(v))) / STEPS, max_db)
