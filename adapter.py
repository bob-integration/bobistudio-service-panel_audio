# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Adaptateur console ↔ surface — la LOGIQUE, sans entrée/sortie.

Entrées : le document de la console (/doc?live=1), la vue faders (/doc?faders=1), la DISPOSITION
suivie, les événements décodés de la surface (mcu.decode), les mesures. Sorties : des ÉCRITURES pour
la console (`("set", chemin, valeur)` / `("mute", id, on)`), des COMMANDES de groupe (pages, couche,
mode d'encodeur — partagés par les surfaces d'un même opérateur) et des messages MIDI. Le fil de la
session (session.py) fait les entrées/sorties ; tout ce qui se décide se décide ici, et se teste hors
ligne (tests/verif_control_surface.py).

DEUX COUCHES sur les faders :
  - « tranches » : la DISPOSITION de la console (ordre et pages, comme les dispositions de
    l'interface) ; par défaut la disposition générale = toutes les tranches dans l'ordre du document.
    Chaque page de la disposition commence sur une nouvelle banque de 8 (une page de 5 laisse 3 voies
    vides plutôt que de mêler deux pages sur la surface) ;
  - « bus » : les bus qui portent un fader (groupes, master, aux, matrices…), dans l'ordre du
    document, par banques de 8. Les monitorings (bus d'écoute) n'y sont pas : ils se règlent ailleurs.
  Boutons (convention MCU, à confirmer sur l'appareil) : « pistes audio » → tranches, « bus » →
  bus, « global » → bascule entre les deux. Banque ◀ ▶ : ±8 dans la couche affichée ; canal ◀ ▶ : ±1.

Règles reprises de l'interface de la console (plugins/audio_console/control.js), pas réinventées :
  - DROITS (`canOperate`) : un opérateur restreint n'opère que ce qui est dans une zone qui lui est
    attribuée, plus ce qui n'est dans aucune zone. Une voie qu'il ne peut pas opérer GARDE SA PLACE
    dans la disposition et reste INERTE : écran vide, moteur garé en bas (il ne suit plus la console),
    couronne et LED éteintes, gestes ignorés. Le proxy reste juge (le client refiltre chaque écriture).
  - PFL UN PAR UN (`soloApply`) : allumer le PFL d'une voie dans un monitoring éteint les autres PFL
    DE CE MONITORING (et de lui seul) ; l'éteindre n'éteint qu'elle. Bus : seuls ceux qui portent un
    PFL (PFL_KINDS de la console).
  - Loi de fader : fader_law (copie de DB_KNOTS / SP_FADER).

Retour moteur : tant qu'un fader est TOUCHÉ, on ne lui renvoie AUCUNE position (la main et le moteur
se battraient) ; au relâcher, on renvoie la valeur de la console, même inchangée. Un mouvement reçu
sans toucher vaut toucher pendant IMPLICIT_TOUCH_S.

Rafraîchissement : la vue faders porte `rev`, qui change à CHAQUE écriture acceptée par la console
(réglage, mute, PFL, ordre, structure). `update_faders` dit quand il a changé (égalité seulement) :
la session relit alors /doc?live=1 (pan, trim, départs, PFL…).
"""
import time

from . import fader_law as fl
from . import mcu

MODES = ("pan", "trim", "send")
LAYERS = ("strips", "buses")
PFL_BUS_KINDS = ("group", "master", "aux", "matrix")   # PFL_KINDS de la console
PAN_STEP = 0.02                 # par cran d'encodeur : -1..1 en 100 crans
TRIM_STEP_DB = 0.25
TRIM_MIN_DB, TRIM_MAX_DB = -24.0, 24.0      # SP_TRIM de l'interface
SEND_STEP = 0.01                # fraction de course de la loi de fader, par cran
SEND_MAX_DB = 10.0              # SP_SEND
IMPLICIT_TOUCH_S = 0.5
NEG_INF = float("-inf")
_NO_REV = object()


def operable_ids(doc, granted_zones, restricted):
    """Ids de tranches/bus qu'un opérateur peut opérer — règle de `canOperate` (control.js) et de
    app/plugin_zones.filter_request : non restreint → tout ; sinon zones attribuées + hors zone.
    Un élément appartient aussi aux zones qui listent un de ses ANCÊTRES (plugin_zones.element_zones)."""
    from app import plugin_zones
    ids = [o.get("id") for o in (doc.get("strips") or []) + (doc.get("buses") or [])
           if isinstance(o, dict) and o.get("id")]
    if not restricted:
        return set(ids)
    mine = set(granted_zones or ())
    out = set()
    for i in ids:
        zs = plugin_zones.element_zones(doc, i)
        if not zs or zs & mine:
            out.add(i)
    return out


def default_disposition(doc):
    """Disposition générale : une seule page, toutes les tranches dans l'ordre du document."""
    return {"id": "", "pages": [[o["id"] for o in doc.get("strips") or [] if isinstance(o, dict) and o.get("id")]]}


def slots_from_disposition(disp, known, n):
    """Disposition {pages: [[id, …], …]} → voies à plat ; chaque page commence sur une banque de `n`.
    Un id inconnu du document (tranche supprimée) devient une voie vide : la position est gardée."""
    out = []
    for page in (disp or {}).get("pages") or []:
        if not isinstance(page, list):
            continue
        ids = [x if isinstance(x, str) and x in known else None for x in page]
        if not ids:
            continue
        out += ids
        while len(out) % n:
            out.append(None)
    return out


def resolve_listen(listens, override="", operator_listen=None):
    """Monitoring où va le PFL de la surface — fonction UNIQUE :
       1. la SURCHARGE de la surface (réglage facultatif), si ce monitoring existe ;
       2. celui de l'OPÉRATEUR (lien côté serveur, source abstraite — cf. sources.py) ;
       3. en dernier repli, le premier (défaut de l'interface)."""
    for cand in (override, operator_listen):
        if cand and cand in listens:
            return cand
    return listens[0] if listens else None


def _elem(o, kind):
    for e in o.get("chain") or []:
        if isinstance(e, dict) and e.get("kind") == kind:
            return e
    return None


def fmt_db(db, plus=True):
    if db == NEG_INF:
        return "-inf"
    s = "%.1f" % db
    return ("+" + s) if plus and db > 0 else s


def fmt_pan(pos):
    p = int(round(abs(pos) * 100))
    if p == 0:
        return "<C>"
    return ("L%d" if pos < 0 else "R%d") % p


class Adapter:
    """Une surface (8 voies, master optionnel) face à une console."""

    def __init__(self, profile, now=time.monotonic, log=None):
        self.profile = profile
        self.n = int(profile.get("strips", 8))
        self.has_master = bool(profile.get("master"))
        self.has_globals = bool(profile.get("globals"))
        self.device = int(profile.get("device", mcu.DEVICE_MAIN))
        self.mode_buttons = dict(profile.get("mode_buttons") or {})
        self.layer_buttons = dict(profile.get("layer_buttons") or {})
        self.now = now
        self.log = log
        self.doc = {}
        self.items = {}             # id → {kind: strip|bus, bus_kind, label, fader, pan, trim, mute, sends}
        self.slots = {"strips": [], "buses": []}
        self.disposition = None     # None = disposition générale
        self.operable = set()
        self.listens = []
        self.listen = None          # id du bus d'écoute (monitoring) où va le PFL
        self.listen_override = ""   # réglage facultatif de la surface
        self.operator_listen = None  # monitoring de l'opérateur (source côté serveur)
        self.aux = []               # ids des bus aux, ordre de la console
        self.master = None          # {id, fader eid}
        self.gain, self.muted = {}, {}
        self.layer = "strips"
        self.offset = 0             # index de la voie 0 dans self.slots[self.layer]
        self.mode, self.aux_bus = "pan", None
        self.writable = True
        self.touched = set()
        self.implicit = {}          # voie → échéance du toucher implicite
        self.sent = {}              # clé → derniers octets envoyés (on n'envoie que ce qui change)
        self.connected_text = ""    # message plein écran (console hors ligne…), "" = normal
        self.version = None
        self.rev = _NO_REV

    # ── entrées : console ─────────────────────────────────────────────────────────────────────
    def load_doc(self, doc, operable=None):
        """Document vivant (/doc?live=1). `operable` = ids opérables (operable_ids), None = tout."""
        self.doc = doc if isinstance(doc, dict) else {}
        self.version = self.doc.get("version")
        items = {}
        for kind, coll in (("strip", "strips"), ("bus", "buses")):
            for o in self.doc.get(coll) or []:
                if not isinstance(o, dict) or not o.get("id"):
                    continue
                fad, pan, trim, mute = (_elem(o, k) for k in ("fader", "pan", "trim", "mute"))
                items[o["id"]] = {
                    "kind": kind, "bus_kind": o.get("kind") if kind == "bus" else None,
                    "label": o.get("short") or o.get("label") or o["id"],
                    "fader": fad, "pan": pan, "trim": trim, "mute": mute,
                    "sends": {s.get("bus"): s for s in o.get("sends") or [] if isinstance(s, dict) and s.get("id")},
                }
                if fad is not None:
                    self.gain[o["id"]] = fl.from_wire((fad.get("params") or {}).get("gain_db", 0.0))
                if mute is not None:
                    self.muted[o["id"]] = bool((mute.get("params") or {}).get("on"))
        self.items = items
        buses = [b for b in self.doc.get("buses") or [] if isinstance(b, dict) and b.get("id")]
        self.aux = [b["id"] for b in buses if b.get("kind") == "aux"]
        self.listens = [b["id"] for b in buses if b.get("kind") == "listen"]
        self.listen = resolve_listen(self.listens, self.listen_override, self.operator_listen)
        self.master = None
        for b in buses:
            if b.get("kind") == "master" and _elem(b, "fader") is not None:
                self.master = {"id": b["id"], "fader": _elem(b, "fader")["id"]}
                break
        if self.aux_bus not in self.aux:
            self.aux_bus = self.aux[0] if self.aux else None
        self._build_slots()
        self.set_operable(operable)

    def set_disposition(self, disp):
        """Disposition suivie (None = générale). Les voies sont recalculées tout de suite."""
        self.disposition = disp if isinstance(disp, dict) and disp.get("pages") else None
        self._build_slots()

    def set_operator_listen(self, listen_id):
        self.operator_listen = listen_id or None
        self.listen = resolve_listen(self.listens, self.listen_override, self.operator_listen)

    def _build_slots(self):
        strips = {k for k, v in self.items.items() if v["kind"] == "strip"}
        disp = self.disposition or default_disposition(self.doc)
        self.slots["strips"] = slots_from_disposition(disp, strips, self.n)
        self.slots["buses"] = [b["id"] for b in self.doc.get("buses") or []
                               if isinstance(b, dict) and b.get("id") in self.items
                               and b.get("kind") != "listen" and self.items[b["id"]]["fader"] is not None]

    def set_operable(self, operable):
        all_ids = set(self.items)
        self.operable = set(all_ids) if operable is None else set(operable) & all_ids

    def update_faders(self, view):
        """Vue faders (/doc?faders=1) : niveaux et mutes. Rend True quand `rev` a changé (égalité
        seulement) : le document est à relire. Console d'avant `rev` : repli sur `version`."""
        if not isinstance(view, dict):
            return False
        for fid, f in (view.get("faders") or {}).items():
            if not isinstance(f, dict):
                continue
            self.gain[fid] = fl.from_wire(f.get("gain_db"))
            self.muted[fid] = bool(f.get("mute"))
        if "rev" in view:
            changed = self.rev is not _NO_REV and view["rev"] != self.rev
            self.rev = view["rev"]
            return changed
        return view.get("version") is not None and view.get("version") != self.version

    # ── pagination ────────────────────────────────────────────────────────────────────────────
    def set_view(self, layer, offset):
        layer = layer if layer in LAYERS else "strips"
        offset = max(0, int(offset))
        if (layer, offset) != (self.layer, self.offset):
            self.layer, self.offset = layer, offset
            self.touched.clear()
            self.implicit.clear()

    def set_offset(self, offset):
        self.set_view(self.layer, offset)

    def strip_at(self, ch):
        """Id affiché sur la voie `ch` (opérable ou non), ou None (voie vide)."""
        sl = self.slots.get(self.layer) or []
        i = self.offset + ch
        return sl[i] if 0 <= i < len(sl) else None

    def active_at(self, ch):
        """Id de la voie `ch` s'il est OPÉRABLE, sinon None (voie vide ou inerte)."""
        sid = self.strip_at(ch)
        return sid if sid in self.operable else None

    def page_ids(self):
        """Ids opérables de la page affichée (ceux dont on demande les mesures)."""
        return [x for x in (self.active_at(c) for c in range(self.n)) if x]

    def slot_count(self):
        return len(self.slots.get(self.layer) or [])

    # ── écritures ─────────────────────────────────────────────────────────────────────────────
    def _can(self, sid):
        return self.writable and sid in self.operable

    def _base(self, sid):
        it = self.items.get(sid)
        return ("strips." if it and it["kind"] == "strip" else "buses.") + sid

    def _fader_path(self, sid):
        if self.master and sid == self.master["id"]:
            return "buses.%s.chain.%s.params.gain_db" % (sid, self.master["fader"])
        it = self.items.get(sid)
        if not it or it["fader"] is None:
            return None
        return "%s.chain.%s.params.gain_db" % (self._base(sid), it["fader"]["id"])

    def solo_path(self, sid):
        return "buses.%s.solo.%s" % (self.listen, sid)

    def _pfl_capable(self, sid):
        it = self.items.get(sid) or {}
        return it.get("kind") == "strip" or it.get("bus_kind") in PFL_BUS_KINDS

    def _solo_dict(self):
        for b in self.doc.get("buses") or []:
            if isinstance(b, dict) and b.get("id") == self.listen:
                if not isinstance(b.get("solo"), dict):
                    b["solo"] = {}
                return b["solo"]
        return {}

    def solo_apply(self, sid, on):
        """PFL de `sid` dans le monitoring de l'opérateur — règle de `soloApply` (control.js) : en
        allumer un éteint les autres DU MÊME monitoring ; l'éteindre n'éteint que lui."""
        if self.listen is None:
            return []
        so = self._solo_dict()
        writes = []
        if on:
            for k in sorted(so):
                if so[k] and k != sid:
                    so[k] = False
                    writes.append(("set", self.solo_path(k), False))
        so[sid] = bool(on)
        writes.append(("set", self.solo_path(sid), bool(on)))
        return writes

    def is_pfl(self, sid):
        return bool(self._solo_dict().get(sid)) if self.listen else False

    # ── entrées : surface ─────────────────────────────────────────────────────────────────────
    def handle(self, ev):
        """Événement décodé → (écritures console, commandes de groupe)."""
        writes, cmds = [], []
        if not isinstance(ev, dict):
            return writes, cmds
        t, ch = ev.get("type"), ev.get("channel")
        if t == "touch":
            if ev.get("on"):
                self.touched.add(ch)
            else:
                self.touched.discard(ch)
                self.implicit.pop(ch, None)
                self.sent.pop(("fader", ch), None)     # relâcher : on renvoie la console, même inchangée
            return writes, cmds
        if t == "fader":
            if ch not in self.touched:
                self.implicit[ch] = self.now() + IMPLICIT_TOUCH_S
            self.sent.pop(("fader", ch), None)         # la position physique a bougé : à resynchroniser
            sid = self.master["id"] if (ch == mcu.MASTER_CHANNEL and self.master and self.has_master) \
                else (self.active_at(ch) if ch is not None and ch < self.n else None)
            path = self._fader_path(sid) if sid else None
            if path and self._can(sid):
                db = fl.from_14(ev.get("value", 0))
                self.gain[sid] = db
                writes.append(("set", path, fl.to_wire(db)))
            return writes, cmds
        if t == "encoder":
            sid = self.active_at(ch) if ch is not None else None
            if sid and self._can(sid):
                writes += self._encoder(sid, int(ev.get("delta") or 0))
            return writes, cmds
        if t == "button":
            if not ev.get("pressed"):
                return writes, cmds
            name = ev.get("name")
            if ch is not None:
                sid = self.active_at(ch)
                if not sid or not self._can(sid):
                    return writes, cmds
                if name == "solo":
                    # Droit jugé sur la VOIE, pas sur le bus d'écoute : c'est la règle du manifeste
                    # de la console (`owner` saute « buses.<écoute>.solo. »).
                    if self.listen is not None and self._pfl_capable(sid):
                        writes += self.solo_apply(sid, not self.is_pfl(sid))
                elif name == "mute":
                    if self.items.get(sid, {}).get("mute") is not None:
                        on = not self.muted.get(sid, False)
                        self.muted[sid] = on
                        writes.append(("mute", sid, on))
                elif name == "vpot_push":
                    writes += self._encoder_push(sid)
                return writes, cmds
            if not self.has_globals:
                return writes, cmds
            if name in self.mode_buttons:
                mode = self.mode_buttons[name]
                if mode == "send" and self.mode == "send" and self.aux:
                    i = self.aux.index(self.aux_bus) if self.aux_bus in self.aux else -1
                    cmds.append(("mode", "send", self.aux[(i + 1) % len(self.aux)]))
                else:
                    cmds.append(("mode", mode, self.aux_bus))
            elif name in self.layer_buttons:
                cmds.append(("layer", self.layer_buttons[name]))
            elif name == "global":
                cmds.append(("layer", "buses" if self.layer == "strips" else "strips"))
            elif name == "bank_left":
                cmds.append(("shift", -self.n))
            elif name == "bank_right":
                cmds.append(("shift", self.n))
            elif name == "channel_left":
                cmds.append(("shift", -1))
            elif name == "channel_right":
                cmds.append(("shift", 1))
        return writes, cmds

    def set_mode(self, mode, aux_bus=None):
        if mode not in MODES:
            raise ValueError("unknown encoder mode: %r" % (mode,))
        self.mode = mode
        if aux_bus in self.aux:
            self.aux_bus = aux_bus
        elif self.aux_bus not in self.aux:
            self.aux_bus = self.aux[0] if self.aux else None

    def _encoder(self, sid, delta):
        it = self.items.get(sid) or {}
        base = self._base(sid)
        if self.mode == "pan" and it.get("pan") is not None:
            p = it["pan"].setdefault("params", {})
            v = round(max(-1.0, min(1.0, float(p.get("pos", 0.0)) + delta * PAN_STEP)), 2)
            p["pos"] = v
            return [("set", "%s.chain.%s.params.pos" % (base, it["pan"]["id"]), v)]
        if self.mode == "trim" and it.get("trim") is not None:
            p = it["trim"].setdefault("params", {})
            v = round(max(TRIM_MIN_DB, min(TRIM_MAX_DB, float(p.get("gain_db", 0.0)) + delta * TRIM_STEP_DB)), 2)
            p["gain_db"] = v
            return [("set", "%s.chain.%s.params.gain_db" % (base, it["trim"]["id"]), v)]
        if self.mode == "send" and it.get("kind") == "strip":
            s = (it.get("sends") or {}).get(self.aux_bus)
            if s is None:
                return []
            q = fl.db_to_position(fl.from_wire(s.get("level_db", NEG_INF)), SEND_MAX_DB) + delta * SEND_STEP
            db = fl.position_to_db(q, SEND_MAX_DB)
            s["level_db"] = fl.to_wire(db)
            return [("set", "strips.%s.sends.%s.level_db" % (sid, s["id"]), fl.to_wire(db))]
        return []

    def _encoder_push(self, sid):
        it = self.items.get(sid) or {}
        base = self._base(sid)
        if self.mode == "pan" and it.get("pan") is not None:
            it["pan"].setdefault("params", {})["pos"] = 0.0
            return [("set", "%s.chain.%s.params.pos" % (base, it["pan"]["id"]), 0.0)]
        if self.mode == "trim" and it.get("trim") is not None:
            it["trim"].setdefault("params", {})["gain_db"] = 0.0
            return [("set", "%s.chain.%s.params.gain_db" % (base, it["trim"]["id"]), 0.0)]
        if self.mode == "send" and it.get("kind") == "strip":
            s = (it.get("sends") or {}).get(self.aux_bus)
            if s is not None:
                s["on"] = not (s.get("on") is not False)
                return [("set", "strips.%s.sends.%s.on" % (sid, s["id"]), s["on"])]
        return []

    # ── sorties : surface ─────────────────────────────────────────────────────────────────────
    def _put(self, out, key, msg):
        if self.sent.get(key) != msg:
            self.sent[key] = msg
            out.append(msg)

    def motor_suppressed(self, ch):
        if ch in self.touched:
            return True
        until = self.implicit.get(ch)
        if until is not None:
            if self.now() < until:
                return True
            del self.implicit[ch]
        return False

    def _value_text(self, sid):
        it = self.items.get(sid) or {}
        if self.mode == "pan":
            return fmt_pan(float(it["pan"].get("params", {}).get("pos", 0.0))) if it.get("pan") else ""
        if self.mode == "trim":
            return fmt_db(float(it["trim"].get("params", {}).get("gain_db", 0.0))) if it.get("trim") else ""
        s = (it.get("sends") or {}).get(self.aux_bus) if it.get("kind") == "strip" else None
        if s is None:
            return ""
        if s.get("on") is False:
            return "off"
        return fmt_db(fl.from_wire(s.get("level_db", NEG_INF)), plus=True)

    def _ring(self, ch, sid):
        if not sid:
            return mcu.encode_ring(ch, 0)
        it = self.items.get(sid) or {}
        if self.mode == "pan" and it.get("pan") is not None:
            pos = float(it["pan"].get("params", {}).get("pos", 0.0))
            return mcu.encode_ring(ch, mcu.ring_position((pos + 1) / 2), mcu.RING_DOT, center=abs(pos) < 0.005)
        if self.mode == "trim" and it.get("trim") is not None:
            g = float(it["trim"].get("params", {}).get("gain_db", 0.0))
            return mcu.encode_ring(ch, mcu.ring_position((g - TRIM_MIN_DB) / (TRIM_MAX_DB - TRIM_MIN_DB)),
                                   mcu.RING_BOOST_CUT, center=abs(g) < 0.05)
        if self.mode == "send" and it.get("kind") == "strip":
            s = (it.get("sends") or {}).get(self.aux_bus)
            if s is not None and s.get("on") is not False:
                db = fl.from_wire(s.get("level_db", NEG_INF))
                if db != NEG_INF:
                    return mcu.encode_ring(ch, mcu.ring_position(fl.db_to_position(db, SEND_MAX_DB)), mcu.RING_WRAP)
        return mcu.encode_ring(ch, 0)

    def render(self):
        """Messages MIDI à envoyer pour que la surface reflète l'état (seulement ce qui a changé).
        Une voie vide ou INERTE (non opérable) : moteur en bas, écran vide, couronne et LED éteintes."""
        out = []
        if self.connected_text:
            text = mcu.lcd_text(self.connected_text)[:mcu.LCD_COLS].ljust(mcu.LCD_COLS)
            self._put(out, ("lcd", "banner"), mcu.encode_lcd(text + " " * mcu.LCD_COLS, 0, self.device))
            for ch in range(self.n):
                self.sent.pop(("lcd", 0, ch), None)
                self.sent.pop(("lcd", 1, ch), None)
            return out
        self.sent.pop(("lcd", "banner"), None)
        for ch in range(self.n):
            sid = self.active_at(ch)
            it = self.items.get(sid) or {}
            if not self.motor_suppressed(ch):
                v = fl.db_to_14(self.gain.get(sid, NEG_INF)) if sid and it.get("fader") is not None else 0
                self._put(out, ("fader", ch), mcu.encode_fader(ch, v))
            self._put(out, ("lcd", 0, ch), mcu.encode_lcd_strip(ch, 0, it.get("label", "") if sid else "", self.device))
            self._put(out, ("lcd", 1, ch), mcu.encode_lcd_strip(ch, 1, self._value_text(sid) if sid else "", self.device))
            self._put(out, ("ring", ch), self._ring(ch, sid))
            self._put(out, ("led", "solo", ch), mcu.encode_led(mcu.strip_note("solo", ch), bool(sid) and self.is_pfl(sid)))
            self._put(out, ("led", "mute", ch), mcu.encode_led(mcu.strip_note("mute", ch), bool(sid) and self.muted.get(sid, False)))
        if self.has_master and not self.motor_suppressed(mcu.MASTER_CHANNEL):
            mid = self.master["id"] if self.master and self.master["id"] in self.operable else None
            v = fl.db_to_14(self.gain.get(mid, NEG_INF)) if mid else 0
            self._put(out, ("fader", mcu.MASTER_CHANNEL), mcu.encode_fader(mcu.MASTER_CHANNEL, v))
        if self.has_globals:
            for btn, mode in self.mode_buttons.items():
                self._put(out, ("led", btn), mcu.encode_led(mcu.GLOBAL_NOTES[btn], self.mode == mode))
            for btn, layer in self.layer_buttons.items():
                self._put(out, ("led", btn), mcu.encode_led(mcu.GLOBAL_NOTES[btn], self.layer == layer))
        return out

    def meter_messages(self, peaks):
        """`peaks` = {id: crête dBFS (max des canaux)} → messages vu-mètres des voies de la page
        (voie vide ou inerte : éteint)."""
        out = []
        for ch in range(self.n):
            sid = self.active_at(ch)
            out += mcu.meter_messages(ch, peaks.get(sid, mcu.METER_FLOOR_DB) if sid else mcu.METER_FLOOR_DB)
        return out

    def invalidate(self):
        """Tout renvoyer au prochain rendu (reconnexion de la surface)."""
        self.sent.clear()
