# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Modes EQ et Plug-in : les 8 encodeurs règlent la tranche SÉLECTIONNÉE (décidé 2026-10-20).

La sélection est celle de l'opérateur (Select ou clic dans le navigateur, services/audio/console_operator.py) ; les
faders restent des faders. Ce module ne fait que DÉCRIRE les 8 emplacements d'encodeur — l'adaptateur
décide quand s'en servir.

  EQ (module `eq4`), deux pages, le bouton EQ passe de l'une à l'autre :
    page 0 : B1 Freq · B1 Gain · B2 Freq · B2 Gain · … · B4 Gain
    page 1 : B1 Q · B1 Type · … · B4 Type
    appui sur un encodeur : bande en / hors service (`enabled`).
  Plug-in : les modules de traitement de la chaîne, dans l'ordre (filtre, dynamiques, retard…) ; le bouton
  Plug-in passe au suivant, l'encodeur 1 aussi (en tournant) :
    encodeur 1 : le module (nom ; appui = bypass) ; encodeurs 2 à 8 : ses réglages, dans l'ordre du catalogue,
    appui = valeur par défaut.
  Le module `plugin` (traitement tiers) est écarté : ses réglages ne sont connus que de l'instance qui
  tourne (map `values`), pas du catalogue. L'égaliseur a son propre mode.

Bornes, pas et défauts viennent du CATALOGUE livré avec la console (modules.json, lu par la session) —
jamais inventés ici. Un réglage absent du document vaut le défaut du catalogue.
"""
import math

from . import mcu

EQ_TYPE = "eq4"
EQ_BANDS = ("b1", "b2", "b3", "b4")
NOT_IN_PLUGIN_MODE = (EQ_TYPE, "plugin")
LOG_UNITS = ("Hz", "ms", ":1")
LOG_DETENTS_PER_OCTAVE = 12          # 20 Hz → 20 kHz en ~120 crans
LOG_FLOOR = 1.0                      # réglage log dont le minimum est 0 (« coupé ») : premier cran non nul
DB_STEP = 0.5
LIN_STEPS = 100

MODULE_SHORT = {"gain": "Gain", "filter": "Filter", "comp": "Comp", "gate": "Gate", "duck": "Duck",
                "limiter": "Limit", "limiter_tp": "LimitTP", "delay": "Delay"}
PARAM_SHORT = {"gain_db": "Gain", "invert": "Invert", "mode": "Mode", "freq": "Freq", "slope": "Slope",
               "threshold": "Thresh", "ratio": "Ratio", "attack_ms": "Attack", "release_ms": "Release",
               "makeup_db": "Makeup", "knee_db": "Knee", "key_hpf": "Key HPF", "link": "Link",
               "range_db": "Range", "hold_ms": "Hold", "ceiling_db": "Ceiling", "lookahead_ms": "Lookahd",
               "ms": "Time", "gain": "Gain", "q": "Q", "type": "Type"}
ENUM_SHORT = {"lowshelf": "LoShelf", "highshelf": "HiShelf", "peak": "Peak", "hpf": "HPF", "lpf": "LPF"}


def _modules(catalog):
    return (catalog or {}).get("modules") or {}


def _chain_modules(chain):
    return [e for e in chain or [] if isinstance(e, dict) and e.get("kind") == "module" and e.get("id")]


def eq_module(chain):
    return next((m for m in _chain_modules(chain) if m.get("type") == EQ_TYPE), None)


def plugin_modules(chain, catalog):
    """Modules réglables en mode Plug-in, dans l'ordre de la chaîne."""
    mods = _modules(catalog)
    return [m for m in _chain_modules(chain) if m.get("type") not in NOT_IN_PLUGIN_MODE and m.get("type") in mods]


def _slot(label, holder, key, path, spec, push=None):
    return {"label": label, "holder": holder, "key": key, "path": path, "spec": spec or {}, "push": push}


def eq_slots(base, chain, catalog, page):
    """8 emplacements de la page `page` (0 ou 1) de l'égaliseur, ou None s'il n'y a pas d'égaliseur."""
    m = eq_module(chain)
    group = ((_modules(catalog).get(EQ_TYPE) or {}).get("params") or {})
    if m is None or not group:
        return None
    params = m.setdefault("params", {})
    keys = ("freq", "gain") if not page else ("q", "type")
    out = []
    for b in EQ_BANDS:
        spec = (group.get(b) or {}).get("params") or {}
        holder = params.setdefault(b, {})
        pb = "%s.chain.%s.params.%s." % (base, m["id"], b)
        on = _slot("", holder, "enabled", pb + "enabled", spec.get("enabled"))
        for k in keys:
            out.append(_slot("B%s %s" % (b[1:], PARAM_SHORT[k]), holder, k, pb + k, spec.get(k), push=on))
    return out


def plugin_slots(base, module, catalog):
    """Emplacement 0 = le module (nom, appui = bypass), puis ses réglages dans l'ordre du catalogue."""
    specs = (_modules(catalog).get(module.get("type")) or {}).get("params") or {}
    params = module.setdefault("params", {})
    pb = "%s.chain.%s.params." % (base, module["id"])
    head = _slot(MODULE_SHORT.get(module.get("type"), str(module.get("type"))[:7]), params, "bypass",
                 pb + "bypass", specs.get("bypass") or {"type": "bool", "default": False})
    head["module"] = True
    rest = [(k, s) for k, s in specs.items() if k != "bypass" and isinstance(s, dict)]
    rest.sort(key=lambda ks: ks[1].get("type") == "bool")       # réglages continus d'abord, interrupteurs après
    out = [head]
    for k, s in rest:
        if s.get("type") in ("float", "int", "enum", "bool") and len(out) < mcu.STRIPS:
            out.append(_slot(PARAM_SHORT.get(k, k[:7]), params, k, pb + k, s))
    return out


def value(slot):
    v = slot["holder"].get(slot["key"])
    return slot["spec"].get("default") if v is None else v


def _is_log(slot):
    return slot["spec"].get("unit") in LOG_UNITS or slot["key"] == "q"


def _round(v, spec, log_):
    if log_ and v > 0:
        v = round(v, 2 - int(math.floor(math.log10(abs(v)))))       # 3 chiffres significatifs
    step = float(spec.get("step") or 0)
    if step > 0:
        v = round(round(v / step) * step, 6)
    return int(round(v)) if spec.get("type") == "int" else v


def turn(slot, delta):
    """Un geste d'encodeur sur un emplacement → écritures [("set", chemin, valeur)] (et la valeur locale)."""
    spec, t = slot["spec"], slot["spec"].get("type")
    if not delta or slot.get("module") or t == "bool":
        return []
    v = value(slot)
    if t == "enum":
        opts = [str(o) for o in spec.get("options") or []]
        i = opts.index(str(v)) if str(v) in opts else 0
        j = max(0, min(len(opts) - 1, i + (1 if delta > 0 else -1)))
        if not opts or j == i:
            return []
        nv = opts[j]
    else:
        lo, hi = float(spec.get("min", 0.0)), float(spec.get("max", 1.0))
        v = float(v if v is not None else lo)
        log_ = _is_log(slot)
        if log_:
            floor = lo if lo > 0 else LOG_FLOOR
            if v < floor:
                nv = floor if delta > 0 else lo
            else:
                nv = v * 2 ** (delta / LOG_DETENTS_PER_OCTAVE)
                if nv < floor:
                    nv = lo if lo < floor else floor
        else:
            nv = v + delta * (DB_STEP if str(spec.get("unit") or "").startswith("dB") else (hi - lo) / LIN_STEPS)
        nv = _round(max(lo, min(hi, nv)), spec, log_)
        if nv == v:
            return []
    slot["holder"][slot["key"]] = nv
    return [("set", slot["path"], nv)]


def push(slot):
    """Appui sur l'encodeur : bande EQ en / hors service, bypass du module, sinon valeur par défaut."""
    tgt = slot.get("push")
    if tgt is not None or slot.get("module") or slot["spec"].get("type") == "bool":
        tgt = tgt or slot
        nv = not bool(value(tgt))
    else:
        nv = slot["spec"].get("default")
        if nv is None or nv == value(slot):
            return []
    tgt = tgt or slot
    tgt["holder"][tgt["key"]] = nv
    return [("set", tgt["path"], nv)]


def fmt(v, spec):
    u = str(spec.get("unit") or "")
    t = spec.get("type")
    if t == "bool":
        return "on" if v else "off"
    if t == "enum":
        s = ENUM_SHORT.get(str(v), str(v))
        return s + " dB" if u == "dB/oct" else s
    v = float(v)
    if u == "Hz":
        return "%d" % round(v) if v < 1000 else ("%.2fk" % (v / 1000) if v < 10000 else "%.1fk" % (v / 1000))
    if u.startswith("dB"):
        return ("+%.1f" % v) if v > 0 else "%.1f" % v
    if u == ":1":
        return ("%.1f:1" if v < 10 else "%d:1") % v
    if u == "ms":
        return ("%.1f" if v < 100 else "%d") % v
    return ("%.2f" if v < 10 else "%.1f") % v


def text(slot):
    """(ligne du haut, ligne du bas) d'un emplacement."""
    if slot is None:
        return "", ""
    if slot.get("module"):
        return slot["label"], "bypass" if value(slot) else "on"
    on = slot.get("push")
    if on is not None and slot["key"] in ("gain", "type") and not value(on):
        return slot["label"], "off"                  # bande hors service : son gain / son type ne s'entend pas
    return slot["label"], fmt(value(slot), slot["spec"])


def ring(ch, slot):
    """Couronne d'un emplacement : position du réglage (log pour les fréquences, temps, Q, rapports)."""
    if slot is None:
        return mcu.encode_ring(ch, 0)
    spec, t, v = slot["spec"], slot["spec"].get("type"), value(slot)
    if slot.get("module") or t == "bool":
        on = not v if slot.get("module") else bool(v)
        return mcu.encode_ring(ch, mcu.RING_POSITIONS if on else 0, mcu.RING_WRAP)
    if t == "enum":
        opts = [str(o) for o in spec.get("options") or []]
        i = opts.index(str(v)) if str(v) in opts else 0
        return mcu.encode_ring(ch, mcu.ring_position(i / max(1, len(opts) - 1)), mcu.RING_DOT)
    lo, hi, v = float(spec.get("min", 0.0)), float(spec.get("max", 1.0)), float(v if v is not None else 0.0)
    if _is_log(slot):
        flo = lo if lo > 0 else LOG_FLOOR
        f = 0.0 if v < flo else math.log(v / flo) / math.log(hi / flo) if hi > flo else 0.0
    else:
        f = (v - lo) / (hi - lo) if hi > lo else 0.0
    if lo < 0 < hi and abs(lo + hi) < 1e-9:
        return mcu.encode_ring(ch, mcu.ring_position(f), mcu.RING_BOOST_CUT, center=abs(v) < 0.05)
    return mcu.encode_ring(ch, mcu.ring_position(f), mcu.RING_DOT)
