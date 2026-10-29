# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Adaptateur console ↔ surface — la LOGIQUE, sans entrée/sortie.

Entrées : le document de la console (/doc?live=1, pour les CHEMINS et les valeurs), la vue faders
(/doc?faders=1), la RÉPARTITION suivie (déjà résolue par l'orchestrateur, services/audio/console_operator.py), les
événements décodés de la surface (mcu.decode), les mesures. Sorties : des ÉCRITURES pour la console
(`("set", chemin, valeur)` / `("mute", id, on)`), des COMMANDES de groupe (pages, mode d'encodeur) et des
messages MIDI. Le fil de la session (session.py) fait les entrées/sorties ; tout ce qui se décide se
décide ici, et se teste hors ligne (tests/verif_control_surface.py).

RÉPARTITION (docs/chantiers/CONSOLE_MEMOIRES.md, décisions du 2026-10-17) : des pages ordonnées dont les
éléments MÊLENT tranches, bus et VCA, une taille de page. La surface en reçoit la forme résolue
— pages déjà coupées, page « Reste » déjà calculée, `operable` déjà jugé par la règle des zones : on n'en
recalcule AUCUNE seconde version ici. Défaut d'une surface : la disposition générale (`whole_console_for`,
tranches puis bus puis VCA). Chaque page commence sur une banque de 8 : une page de 12 occupe deux banques
(8 + 4, le reste vide), jamais à cheval sur la page suivante.

FADER FIXE (décision de l'exploitant, 2026-10-17) : réglé sur la SURFACE quand on lui affecte une répartition,
plus dans la répartition (le `master` d'une répartition ancienne n'est plus lu). Rien, PGM (le bus master),
le monitoring de la surface (celui de l'opérateur, ou la surcharge), un bus ou un VCA ; indépendant de la page.

★ PLUS DE « COUCHE BUS » (retirée le 2026-10-17, phase 1c) : elle n'existait que parce que la disposition
ne connaissait que des tranches. Une répartition place les bus où l'opérateur les veut, et la disposition
générale les range après les tranches : une seconde couche ferait voir deux fois les mêmes bus, avec deux
pages courantes à garder en tête. Les boutons de vue de la convention restent, en RACCOURCIS : « bus » saute
à la première banque qui contient un bus, « pistes audio » à la première qui contient une tranche.

Ce que pilote une voie, selon le genre :
  - tranche : fader, mute (/mute), PFL, pan, trim, départs aux ;
  - bus : fader (ou, pour un monitoring, son niveau d'écoute `buses.<id>.level_db`), mute s'il en a un,
    PFL pour les bus qui en portent (PFL_KINDS de la console), pan / trim s'il en a ;
  - VCA : son niveau `vcas.<id>.level_db` et son mute `vcas.<id>.mute` (écrits ainsi par l'interface,
    control.js : SP_VCA, bindFlag) ; ni PFL, ni pan, ni trim — la couronne reste éteinte.
Une voie NON OPÉRABLE garde sa place et reste INERTE : écran vide, moteur garé en bas (il ne suit plus la
console), couronne, LED et vu-mètre éteints, gestes ignorés. Le proxy reste juge (le client refiltre).

PFL UN PAR UN (`soloApply` de control.js) : allumer le PFL d'une voie dans un monitoring éteint les autres
PFL DE CE MONITORING (et de lui seul) ; l'éteindre n'éteint qu'elle.

ÉCRAN D'ATTENTE (demande de l'exploitant, 2026-10-18) : liaison établie mais aucune console en service
(pas d'opérateur, pas de console choisie, console hors ligne). Les écrans font défiler le produit, la version
du service, la date et l'heure — la preuve que la liaison vit — et disent quoi faire ; l'horloge s'affiche
aussi sur l'afficheur de temps. Le reste est garé (cf. `_render_waiting`).

Retour moteur : tant qu'un fader est TOUCHÉ, on ne lui renvoie AUCUNE position ; au relâcher, on renvoie la
valeur de la console, même inchangée. Un mouvement reçu sans toucher vaut toucher pendant IMPLICIT_TOUCH_S.

CE QUE MONTRE LE MOTEUR (réglage de la surface `motor_follows`, 2026-10-29) : la consigne du fader, plus, au choix,
l'effet de l'AFV et celui des VCA — le niveau RÉEL du son. Défaut : AFV. Le geste reste lisible : avec les VCA, la
position est le niveau réel et la consigne écrite en est déduite (VCA à −∞ : rien d'écrit, aucune consigne ne
correspond) ; avec l'AFV, bouger un fader que l'AFV atténue la force OUVERTE tant qu'il est tenu (`afv.hold`, bail
renouvelé toutes les HOLD_REFRESH_S, relâché au lâcher) — décision de l'utilisateur : toucher = reprendre la main.
Le fader part alors de là où est le doigt : le son suit le doigt, sans saut.

Rafraîchissement : la vue faders porte `rev`, qui change à CHAQUE écriture acceptée ; `update_faders` dit
quand il a changé (égalité seulement) et la session relit alors le document.
"""
import textwrap
import time

from . import channel_params as cp
from . import fader_law as fl
from . import mcu

MODES = ("pan", "trim", "send", "eq", "plugin")
# Modes où les 8 encodeurs règlent la tranche SÉLECTIONNÉE (channel_params.py) — surface à boutons globaux
# seulement : une extension liée garde ses voies, encodeurs inertes, plutôt que de répéter les mêmes réglages.
PARAM_MODES = ("eq", "plugin")
PFL_BUS_KINDS = ("group", "master", "aux", "matrix")   # PFL_KINDS de la console
PAN_STEP = 0.02                 # par cran d'encodeur : -1..1 en 100 crans
TRIM_STEP_DB = 0.25
TRIM_MIN_DB, TRIM_MAX_DB = -24.0, 24.0      # SP_TRIM de l'interface
SEND_STEP = 0.01                # fraction de course de la loi de fader, par cran
SEND_MAX_DB = 10.0              # SP_SEND
IMPLICIT_TOUCH_S = 0.5
# LED : la surface allume d'elle-même la LED d'un bouton qu'on presse (constaté 2026-10-20 en mode réseau natif :
# Pan, EQ et Plug-in restés allumés ensemble). On n'envoie que ce qui change, donc on ne la corrigeait jamais :
# un appui fait renvoyer les LED concernées, et toutes les LED_REFRESH_S on les renvoie toutes.
LED_REFRESH_S = 2.0
# Mode Trim (décidé 2026-10-20) : un appui sur l'encodeur INVERSE LA POLARITÉ (console 0.4.155, `trim.params.invert`),
# un double appui remet le trim à 0 dB. L'appui simple attend la fin de la fenêtre du double : jamais de polarité
# inversée une fraction de seconde sur un signal en direct.
DOUBLE_PUSH_S = 0.35
# Touches F1-F8 (décidé 2026-10-20) : une fonction toute faite OU une macro par touche, réglage de la surface
# (`fkeys`). Le monitoring visé est celui où va le PFL de la surface (self.listen). LED : état de la fonction
# (atténuation, coupure, mono, un PFL allumé), macro en cours ; scènes : aucune LED, leur nom passe à l'écran.
FKEY_FUNCTIONS = ("", "scene_next", "scene_prev", "pfl_clear", "mon_dim", "mon_cut", "mon_mono", "macro")
FKEY_MON = {"mon_dim": "dim", "mon_cut": "cut", "mon_mono": "mono"}
FKEY_SCENES = {"scene_next": "/scenes/next", "scene_prev": "/scenes/prev"}
FLASH_S = 1.5                   # nom du mode / de l'aux / du module, montré sur les 8 écrans à chaque changement
WAIT_SCROLL_S = 0.25            # écran d'attente : un caractère de défilement tous les quarts de seconde
NEG_INF = float("-inf")
_NO_REV = object()


def slots_from_arrangement(arr, known, n):
    """Répartition résolue → voies à plat ; chaque page commence sur une banque de `n`.
    Un élément inconnu du document vivant devient une voie vide : la position est gardée."""
    out = []
    for page in (arr or {}).get("pages") or []:
        items = [it.get("id") if isinstance(it, dict) and it.get("id") in known else None
                 for it in (page or {}).get("items") or []]
        if not items:
            continue
        out += items
        while len(out) % n:
            out.append(None)
    return out


def operable_of(*arrangements):
    """Ids marqués `operable` par l'orchestrateur, dans une ou plusieurs répartitions résolues."""
    out = set()
    for arr in arrangements:
        for page in (arr or {}).get("pages") or []:
            for it in (page or {}).get("items") or []:
                if isinstance(it, dict) and it.get("operable"):
                    out.add(it.get("id"))
        m = (arr or {}).get("master")
        if isinstance(m, dict) and m.get("operable"):
            out.add(m.get("id"))
    return out


FIXED_FADER_DEFAULT = "pgm"
MOTOR_FOLLOWS = ("afv", "vca")              # ce que le moteur ajoute à la consigne (cf. docstring)
MOTOR_FOLLOWS_DEFAULT = ("afv",)
HOLD_REFRESH_S = 0.4                        # bail `afv.hold` de la console : AFV_HOLD_S = 1 s (+ 1 s de ménage au plus)


def parse_fixed_fader(v):
    """Réglage « fader fixe » d'une surface → (genre, id) ou None si invalide.
    "" = rien · "pgm" = le bus master · "monitor" = le monitoring de la surface · "bus:<id>" · "vca:<id>"."""
    v = str(v if v is not None else FIXED_FADER_DEFAULT).strip()
    if v in ("", "pgm", "monitor"):
        return (v, None)
    kind, _, eid = v.partition(":")
    if kind in ("bus", "vca") and eid:
        return (kind, eid)
    return None


def resolve_listen(listens, override="", operator_listen=None):
    """Monitoring où va le PFL de la surface — fonction UNIQUE :
       1. la SURCHARGE de la surface (réglage facultatif), si ce monitoring existe ;
       2. le monitoring COURANT de l'opérateur (console_operator.monitor_for → `current`) ;
       3. en dernier repli, le premier."""
    for cand in (override, operator_listen):
        if cand and cand in listens:
            return cand
    return listens[0] if listens else None


def _elem(o, kind):
    for e in o.get("chain") or []:
        if isinstance(e, dict) and e.get("kind") == kind:
            return e
    return None


def fkey_index(name):
    """« f1 » … « f8 » → 0..7, sinon None."""
    if isinstance(name, str) and name[:1] == "f" and name[1:].isdigit() and 1 <= int(name[1:]) <= mcu.FUNCTION_KEYS:
        return int(name[1:]) - 1
    return None


def screen_cells(text, n):
    """Message réparti sur les `n` écrans SANS couper un mot entre deux écrans (demande de l'exploitant,
    2026-10-20 : « trop divisé, compliqué à lire »). `|` sépare les écrans, `/` les deux lignes d'un écran ;
    un morceau sans `/` trop long pour une ligne passe à la ligne au mot. Le groupe est centré."""
    w = mcu.SCRIBBLE_CELL
    cells = []
    for tok in str(text or "").split("|"):
        tok = mcu.lcd_text(tok.strip())
        if "/" in tok:
            lines = [x.strip() for x in tok.split("/", 1)]
        else:
            lines = textwrap.wrap(tok, w) or [""]
        lines = (lines + ["", ""])[:2]
        cells.append(tuple(x[:w].center(w).rstrip() for x in lines))
    cells = cells[:n]
    start = (n - len(cells)) // 2
    return [("", "")] * start + cells + [("", "")] * (n - start - len(cells))


def screen_line(text, n):
    """Message sur la seule ligne du HAUT des `n` écrans, un mot (ou un groupe de `|`) par écran, jamais coupé ;
    `/` vaut `|` ici. Centré."""
    w = mcu.SCRIBBLE_CELL
    cells = []
    for tok in str(text or "").replace("/", "|").split("|"):
        cells += textwrap.wrap(mcu.lcd_text(tok.strip()), w) or [""]
    cells = [c[:w].center(w).rstrip() for c in cells[:n]]
    start = (n - len(cells)) // 2
    return [""] * start + cells + [""] * (n - start - len(cells))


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
        self.scribble = profile.get("lcd") == "scribble"
        self.native_segments = profile.get("segments") == "native"
        self.no_lcd = profile.get("lcd") == "none"                 # surface sans écran : rien à envoyer
        self.no_segments = profile.get("segments") == "none"       # ni afficheur à 7 segments
        self.mode_buttons = dict(profile.get("mode_buttons") or {})
        self.jump_buttons = dict(profile.get("jump_buttons") or {})
        # Touche physique → fonction (profil) ; les LED partent sur la note de la touche PHYSIQUE.
        self.button_map = dict(profile.get("button_map") or {})
        self.fkey_count = len(profile.get("fkey_labels") or ()) or mcu.FUNCTION_KEYS
        self.led_notes = dict(mcu.GLOBAL_NOTES)
        for phys, logical in self.button_map.items():
            if phys in mcu.GLOBAL_NOTES:
                self.led_notes[logical] = mcu.GLOBAL_NOTES[phys]
        self.now = now
        self.log = log
        self.doc = {}
        self.items = {}             # id → {kind: strip|bus|vca, bus_kind, label, fader, pan, trim, mute, sends}
        self.slots = []
        self.arrangement = None     # répartition résolue suivie (None = rien encore)
        self.master = None          # {kind, id} — le FADER FIXE résolu (None = inerte)
        # Fader fixe : réglage de la SURFACE (décision de l'exploitant, 2026-10-17), plus de la répartition —
        # le champ `master` d'une répartition ancienne n'est plus lu. Indépendant de la page.
        self.fixed_fader = FIXED_FADER_DEFAULT
        self.fixed_missing = False  # réglé sur un élément que la console n'a pas (ou plus)
        self.operable = set()
        self.listens = []
        self.listen = None          # id du bus d'écoute où va le PFL
        self.listen_override = ""   # réglage facultatif de la surface
        self.operator_listen = None  # monitoring courant de l'opérateur (côté serveur)
        self.aux = []               # ids des bus aux, ordre de la console
        self.gain, self.muted = {}, {}
        self.offset = 0             # index de la voie 0 dans self.slots
        self.mode, self.aux_bus = "pan", None
        self.sub = 0                # page de l'EQ (0/1) ou rang du module en mode Plug-in
        self.pending_push = None    # (voie, id, échéance) : appui simple en mode Trim, en attente d'un éventuel double
        self.led_refresh_at = None  # prochain renvoi de toutes les LED (cf. LED_REFRESH_S)
        self.flash = None           # (texte, couleur, échéance) : changement de mode / d'aux / de module à montrer
        self.fkeys = []             # touches F1-F8 : [{"fn", "macro"}] (réglage de la surface, cf. FKEY_FUNCTIONS)
        self.macro_running = set()  # rangs des touches dont la macro tourne (posé par la session)
        self.catalog = {}           # catalogue de la console (modules.json) : bornes des réglages EQ / Plug-in
        self.param_hints = {}       # textes d'écran localisés (session) : messages EQ / Plug-in, noms de mode (flash_*)
        # SÉLECTION de l'opérateur, partagée avec ses navigateurs (services/audio/console_operator.py) : Select la pose
        # (commande « select », la session l'écrit), la LED Select la montre, d'où qu'elle vienne.
        self.selected = None
        self.writable = True
        self.touched = set()
        self.implicit = {}          # voie → échéance du toucher implicite
        self.sent = {}              # clé → derniers octets envoyés (on n'envoie que ce qui change)
        # ÉCRAN D'ATTENTE (aucune console en service) : {"top", "bottom", "clock"} ou None = normal.
        # Rempli par la session ; c'est lui qui montre que la LIAISON est établie (cf. render).
        self.waiting = None
        self.clock = ""             # afficheur de temps en service : l'heure (session), seuls les chiffres changés partent
        self.version = None
        self.rev = _NO_REV
        self.follows = set(MOTOR_FOLLOWS_DEFAULT)
        self.afv = {}               # id -> {gain_db, hold} : nœuds que l'AFV atténue ou qu'une surface tient (vue faders)
        self.vca_of = {}            # id (tranche, bus, VCA) -> ses VCA directs (vue faders)
        self.holding = {}           # id -> dernière écriture `afv.hold` vraie (bail en cours, tenu par CETTE surface)

    # ── entrées : console ─────────────────────────────────────────────────────────────────────
    def load_doc(self, doc):
        """Document vivant (/doc?live=1) : chemins, valeurs, monitorings, PFL."""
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
                    "color": o.get("color"),
                    "fader": fad, "pan": pan, "trim": trim, "mute": mute, "chain": o.get("chain") or [],
                    "sends": {s.get("bus"): s for s in o.get("sends") or [] if isinstance(s, dict) and s.get("id")},
                }
                if fad is not None:
                    self.gain[o["id"]] = fl.from_wire((fad.get("params") or {}).get("gain_db", 0.0))
                elif kind == "bus" and o.get("kind") == "listen":
                    self.gain[o["id"]] = fl.from_wire(o.get("level_db", 0.0))
                if mute is not None:
                    self.muted[o["id"]] = bool((mute.get("params") or {}).get("on"))
        for v in self.doc.get("vcas") or []:
            if isinstance(v, dict) and v.get("id"):
                items[v["id"]] = {"kind": "vca", "bus_kind": None, "label": v.get("short") or v.get("label") or v["id"],
                                  "fader": None, "pan": None, "trim": None, "mute": None, "chain": [], "sends": {}}
                self.gain[v["id"]] = fl.from_wire(v.get("level_db", 0.0))
                self.muted[v["id"]] = bool(v.get("mute"))
        self.items = items
        buses = [b for b in self.doc.get("buses") or [] if isinstance(b, dict) and b.get("id")]
        self.aux = [b["id"] for b in buses if b.get("kind") == "aux"]
        self.listens = [b["id"] for b in buses if b.get("kind") == "listen"]
        self.listen = resolve_listen(self.listens, self.listen_override, self.operator_listen)
        if self.aux_bus not in self.aux:
            self.aux_bus = self.aux[0] if self.aux else None
        self._build()

    def set_arrangement(self, arr, whole=None):
        """Répartition RÉSOLUE à suivre (forme de console_operator) ; `whole` = la disposition générale
        résolue, qui sert de repli pour le master et pour la règle `operable` du master de repli."""
        self.arrangement = arr if isinstance(arr, dict) else None
        self._whole = whole if isinstance(whole, dict) else None
        self._build()

    def set_operator_listen(self, listen_id):
        self.operator_listen = listen_id or None
        self.listen = resolve_listen(self.listens, self.listen_override, self.operator_listen)
        self._resolve_fixed()

    def _build(self):
        arr = getattr(self, "arrangement", None)
        whole = getattr(self, "_whole", None)
        self.slots = slots_from_arrangement(arr, self.items, self.n)
        self.operable = operable_of(arr, whole) & set(self.items)
        self._resolve_fixed()

    def set_motor_follows(self, value):
        self.follows = set(MOTOR_FOLLOWS_DEFAULT if value is None else [x for x in value if x in MOTOR_FOLLOWS])

    def _vca_total(self, sid):
        """Somme (dB) des VCA de `sid` et de leurs ancêtres, chacun une fois ; None si l'un est à −∞ (cm.vca_effect)."""
        seen, todo, total = set(), list(self.vca_of.get(sid) or []), 0.0
        while todo:
            vid = todo.pop(0)
            if vid in seen or vid not in self.gain:
                continue
            seen.add(vid)
            todo += self.vca_of.get(vid) or []
            lv = self.gain[vid]
            if lv <= -120.0:
                return None
            total += lv
        return total

    def motor_db(self, sid):
        """Niveau que montre le moteur : la consigne, plus l'AFV et / ou les VCA selon `motor_follows`."""
        g = self.gain.get(sid, NEG_INF)
        it = self.items.get(sid) or {}
        if g == NEG_INF or it.get("kind") == "vca":
            return g
        if "vca" in self.follows:
            t = self._vca_total(sid)
            if t is None:
                return NEG_INF
            g += t
        if "afv" in self.follows and sid in self.afv:
            a = self.afv[sid].get("gain_db", 0.0)
            if a <= -119.9:
                return NEG_INF
            g += a
        return min(fl.FADER_MAX_DB, g)

    def _hold_path(self, sid):
        return self._base(sid) + ".afv.hold"

    def set_fixed_fader(self, value):
        self.fixed_fader = FIXED_FADER_DEFAULT if value is None else str(value)
        self._resolve_fixed()

    def _resolve_fixed(self):
        """Fader fixe → {kind, id} d'un élément du document vivant, ou None (rien, ou introuvable)."""
        self.master, self.fixed_missing = None, False
        if not self.has_master:
            return
        parsed = parse_fixed_fader(self.fixed_fader)
        kind, eid = parsed or ("", None)
        if kind == "pgm":
            eid = next((b["id"] for b in self.doc.get("buses") or []
                        if isinstance(b, dict) and b.get("kind") == "master" and _elem(b, "fader") is not None), None)
            kind = "bus"
        elif kind == "monitor":
            eid, kind = self.listen, "bus"
        elif kind == "":
            return
        it = self.items.get(eid) if eid else None
        want = "vca" if kind == "vca" else "bus"
        if it and it["kind"] == want and self._fader_path(eid):
            self.master = {"kind": want, "id": eid}
        else:
            self.fixed_missing = True

    def update_faders(self, view):
        """Vue faders (/doc?faders=1) : niveaux et mutes (tranches, bus, VCA). Rend True quand `rev` a
        changé (égalité seulement) : le document est à relire. Console d'avant `rev` : repli sur `version`."""
        if not isinstance(view, dict):
            return False
        for fid, f in (view.get("faders") or {}).items():
            if isinstance(f, dict):
                self.gain[fid] = fl.from_wire(f.get("gain_db"))
                self.muted[fid] = bool(f.get("mute"))
                self.vca_of[fid] = list(f.get("vcas") or ([f["vca"]] if f.get("vca") else []))
        for vid, v in (view.get("vcas") or {}).items():
            if isinstance(v, dict):
                self.gain[vid] = fl.from_wire(v.get("level_db"))
                self.muted[vid] = bool(v.get("mute"))
                self.vca_of[vid] = list(v.get("vcas") or ([v["vca"]] if v.get("vca") else []))
        av = view.get("afv")
        self.afv = {k: x for k, x in av.items() if isinstance(x, dict)} if isinstance(av, dict) else {}
        if "rev" in view:
            changed = self.rev is not _NO_REV and view["rev"] != self.rev
            self.rev = view["rev"]
            return changed
        return view.get("version") is not None and view.get("version") != self.version

    # ── pagination ────────────────────────────────────────────────────────────────────────────
    def set_offset(self, offset):
        offset = max(0, int(offset))
        if offset != self.offset:
            self.offset = offset
            self.touched.clear()
            self.implicit.clear()

    def strip_at(self, ch):
        """Id affiché sur la voie `ch` (opérable ou non), ou None (voie vide)."""
        i = self.offset + ch
        return self.slots[i] if 0 <= i < len(self.slots) else None

    def active_at(self, ch):
        """Id de la voie `ch` s'il est OPÉRABLE, sinon None (voie vide ou inerte)."""
        sid = self.strip_at(ch)
        return sid if sid in self.operable else None

    def page_ids(self):
        """Ids opérables de la page affichée (ceux dont on demande les mesures)."""
        return [x for x in (self.active_at(c) for c in range(self.n)) if x]

    def slot_count(self):
        return len(self.slots)

    def first_bank_of(self, kind):
        """Index de la première banque qui CONTIENT un élément de ce genre, ou None. (« Contient » et non
        « commence par » : la disposition générale range les premiers bus juste après les dernières
        tranches, dans la même banque — c'est là qu'on veut arriver.)"""
        for i in range(0, len(self.slots), self.n):
            if any(sid and (self.items.get(sid) or {}).get("kind") == kind for sid in self.slots[i:i + self.n]):
                return i
        return None

    # ── écritures ─────────────────────────────────────────────────────────────────────────────
    def _can(self, sid):
        return self.writable and sid in self.operable

    def _fader_path(self, sid):
        it = self.items.get(sid)
        if not it:
            return None
        if it["kind"] == "vca":
            return "vcas.%s.level_db" % sid
        if it["fader"] is not None:
            return "%s.%s.chain.%s.params.gain_db" % ("strips" if it["kind"] == "strip" else "buses", sid, it["fader"]["id"])
        if it["bus_kind"] == "listen":
            return "buses.%s.level_db" % sid
        return None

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

    def _has_mute(self, sid):
        it = self.items.get(sid) or {}
        return it.get("kind") == "vca" or it.get("mute") is not None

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
                writes += self._hold_release(self._fader_sid(ch))
            return writes, cmds
        if t == "fader":
            if ch not in self.touched:
                self.implicit[ch] = self.now() + IMPLICIT_TOUCH_S
            self.sent.pop(("fader", ch), None)         # la position physique a bougé : à resynchroniser
            sid = self._fader_sid(ch)
            path = self._fader_path(sid) if sid else None
            if path and self._can(sid):
                db = fl.from_14(ev.get("value", 0))
                it = self.items.get(sid) or {}
                if "vca" in self.follows and it.get("kind") != "vca" and db != NEG_INF:
                    t = self._vca_total(sid)
                    if t is None:                       # VCA à −∞ : aucune consigne ne donne cette position
                        return writes, cmds
                    db = min(fl.FADER_MAX_DB, db - t)
                if "afv" in self.follows and (sid in self.afv or sid in self.holding) and it.get("kind") != "vca":
                    if sid not in self.holding:         # bouger un fader atténué par l'AFV : on la tient ouverte
                        writes.append(("set", self._hold_path(sid), True))
                    self.holding[sid] = self.now()
                self.gain[sid] = db
                writes.append(("set", path, fl.to_wire(db)))
            return writes, cmds
        if t == "encoder":
            if self._param_active():
                return self._param_turn(ch, int(ev.get("delta") or 0))
            sid = self.active_at(ch) if ch is not None else None
            if sid and self._can(sid):
                writes += self._encoder(sid, int(ev.get("delta") or 0))
            return writes, cmds
        if t == "button":
            name = ev.get("name")
            if ch is None:
                name = self.button_map.get(name, name)
            if ch is not None:
                self.sent.pop(("led", name, ch), None)
            else:
                for btn in self.mode_buttons:
                    self.sent.pop(("led", btn), None)
                self.sent.pop(("led", name), None)
            if not ev.get("pressed"):
                return writes, cmds
            if name == "vpot_push" and ch is not None and self._param_active():
                return self._param_push(ch), cmds
            if ch is not None:
                sid = self.active_at(ch)
                if not sid or not self._can(sid):
                    return writes, cmds
                if name == "solo":
                    # Droit jugé sur la VOIE, pas sur le bus d'écoute : règle du manifeste de la console
                    # (`owner` saute « buses.<écoute>.solo. »).
                    if self.listen is not None and self._pfl_capable(sid):
                        writes += self.solo_apply(sid, not self.is_pfl(sid))
                elif name == "mute" and self._has_mute(sid):
                    on = not self.muted.get(sid, False)
                    self.muted[sid] = on
                    if self.items[sid]["kind"] == "vca":
                        writes.append(("set", "vcas.%s.mute" % sid, on))
                    else:
                        writes.append(("mute", sid, on))
                elif name == "vpot_push":
                    writes += self._encoder_push(sid)
                elif name == "select":
                    self.selected = sid            # LED tout de suite, sans attendre la relecture
                    cmds.append(("select", sid))
                return writes, cmds
            if not self.has_globals:
                return writes, cmds
            if name in self.mode_buttons:
                mode = self.mode_buttons[name]
                if mode == "send" and self.mode == "send" and self.aux:
                    i = self.aux.index(self.aux_bus) if self.aux_bus in self.aux else -1
                    cmds.append(("mode", "send", self.aux[(i + 1) % len(self.aux)]))
                elif mode == "eq" and self.mode == "eq":
                    cmds.append(("mode", "eq", self.aux_bus, 1 - (self.sub % 2)))     # page suivante
                elif mode == "plugin" and self.mode == "plugin":
                    n = len(self._plugin_modules())
                    cmds.append(("mode", "plugin", self.aux_bus, (self.sub + 1) % n if n else 0))
                else:
                    cmds.append(("mode", mode, self.aux_bus))
            elif fkey_index(name) is not None and fkey_index(name) < self.fkey_count:
                w, c = self._fkey_press(fkey_index(name))
                writes += w
                cmds += c
            elif name in self.jump_buttons:
                i = self.first_bank_of(self.jump_buttons[name])
                if i is not None:
                    cmds.append(("goto", i))
            elif name == "view_toggle":
                # Bus affichés → retour aux tranches ; sinon → première banque qui contient un bus.
                i = self.first_bank_of("strip" if self._buses_shown() else "bus")
                if i is not None:
                    cmds.append(("goto", i))
            elif name == "bank_left":
                cmds.append(("shift", -self.n))
            elif name == "bank_right":
                cmds.append(("shift", self.n))
            elif name == "channel_left":
                cmds.append(("shift", -1))
            elif name == "channel_right":
                cmds.append(("shift", 1))
        return writes, cmds

    def _buses_shown(self):
        return any((self.items.get(sid) or {}).get("kind") == "bus" for sid in self.page_ids())

    # ── touches de fonction ──────────────────────────────────────────────────────────────────
    def set_fkeys(self, keys):
        self.fkeys = [dict(k) if isinstance(k, dict) else {} for k in (keys or [])][:mcu.FUNCTION_KEYS]

    def _fkey(self, i):
        return self.fkeys[i] if 0 <= i < len(self.fkeys) else {}

    def _listen_bus(self):
        return next((b for b in self.doc.get("buses") or [] if isinstance(b, dict) and b.get("id") == self.listen), None)

    def show(self, text, color=None):
        """Message sur la ligne du haut des écrans pendant FLASH_S (« | » sépare les écrans)."""
        self.flash = (text, mcu.SCRIBBLE_COLORS["white"] if color is None else color, self.now() + FLASH_S)

    def _fkey_press(self, i):
        k = self._fkey(i)
        fn = k.get("fn") or ""
        if fn in FKEY_SCENES:
            self.show(self.param_hints.get("flash_" + fn, fn))
            return [("post", FKEY_SCENES[fn], {})], []
        if fn == "pfl_clear":
            so = self._solo_dict() if self.listen else {}
            writes = []
            for sid in sorted(so):
                if so[sid]:
                    so[sid] = False
                    writes.append(("set", self.solo_path(sid), False))
            return writes, []
        if fn in FKEY_MON:
            b = self._listen_bus()
            if b is None:
                return [], []
            b[FKEY_MON[fn]] = not bool(b.get(FKEY_MON[fn]))
            return [("set", "buses.%s.%s" % (b["id"], FKEY_MON[fn]), b[FKEY_MON[fn]])], []
        if fn == "macro" and k.get("macro"):
            return [], [("macro", str(k["macro"]), i)]
        return [], []

    def fkey_led(self, i):
        fn = self._fkey(i).get("fn") or ""
        if fn == "pfl_clear":
            return bool(self.listen) and any(self._solo_dict().values())
        if fn in FKEY_MON:
            return bool((self._listen_bus() or {}).get(FKEY_MON[fn]))
        if fn == "macro":
            return i in self.macro_running
        return False

    def set_mode(self, mode, aux_bus=None, sub=0):
        if mode not in MODES:
            raise ValueError("unknown encoder mode: %r" % (mode,))
        before = (self.mode, self.aux_bus if self.mode == "send" else None, self.sub if self.mode in PARAM_MODES else 0)
        self.mode = mode
        self.sub = max(0, int(sub or 0))
        if aux_bus in self.aux:
            self.aux_bus = aux_bus
        elif self.aux_bus not in self.aux:
            self.aux_bus = self.aux[0] if self.aux else None
        after = (self.mode, self.aux_bus if self.mode == "send" else None, self.sub if self.mode in PARAM_MODES else 0)
        if after != before and self.has_globals:
            self._flash_mode()

    def _flash_mode(self):
        """Ce que règlent désormais les encodeurs, sur les 8 écrans pendant FLASH_S (demande de l'exploitant,
        2026-10-20 : rien n'indiquait quel aux le bouton Send avait choisi)."""
        h = self.param_hints
        color = mcu.SCRIBBLE_COLORS["white"]
        if self.mode == "send":
            it = self.items.get(self.aux_bus) or {}
            text = h.get("flash_send", "Sends|{name}").format(name=it.get("label") or self.aux_bus or "-")
            color = mcu.scribble_color(it.get("color"))
        elif self.mode == "eq":
            text = h.get("flash_eq%d" % (self.sub % 2 + 1), "EQ")
        elif self.mode == "plugin":
            mods = self._plugin_modules()
            m = mods[self.sub % len(mods)] if mods else None
            text = h.get("flash_plugin", "Plug-in|{name}").format(
                name=cp.MODULE_SHORT.get(m.get("type"), m.get("type")) if m else "-")
        else:
            text = h.get("flash_" + self.mode, self.mode.capitalize())
        if self.mode in PARAM_MODES and self._param_target():
            color = mcu.scribble_color(self.items[self._param_target()].get("color"))
        self.show(text, color)

    def assignment_text(self):
        """2 caractères du mode : PN, TR, A1…A9 (aux), E1/E2 (page de l'EQ), P1… (module en Plug-in)."""
        if self.mode == "send":
            i = self.aux.index(self.aux_bus) + 1 if self.aux_bus in self.aux else 0
            return ("A%d" % i if i < 10 else "%d" % i) if i else "A "
        if self.mode == "eq":
            return "E%d" % (self.sub % 2 + 1)
        if self.mode == "plugin":
            n = len(self._plugin_modules())
            i = self.sub % n + 1 if n else 0
            return ("P%d" % i if i < 10 else "%d" % i) if i else "P "
        return {"pan": "PN", "trim": "TR"}.get(self.mode, "  ")

    def set_catalog(self, catalog):
        self.catalog = catalog if isinstance(catalog, dict) else {}

    # ── modes EQ / Plug-in : la tranche SÉLECTIONNÉE ─────────────────────────────────────────
    def _param_active(self):
        return self.has_globals and self.mode in PARAM_MODES

    def _param_target(self):
        """Tranche (ou bus) sélectionnée que règlent les encodeurs, ou None."""
        sid = self.selected
        return sid if sid in self.items and self.items[sid]["kind"] != "vca" else None

    def _plugin_modules(self):
        sid = self._param_target()
        return cp.plugin_modules(self.items[sid]["chain"], self.catalog) if sid else []

    def _param_slots(self):
        """(8 emplacements ou None chacun, code du message d'écran ou None)."""
        sid = self._param_target()
        empty = [None] * self.n
        if sid is None:
            return empty, self.mode + "_select"
        base, chain = self._base(sid), self.items[sid]["chain"]
        if self.mode == "eq":
            slots = cp.eq_slots(base, chain, self.catalog, self.sub % 2)
        else:
            mods = cp.plugin_modules(chain, self.catalog)
            slots = cp.plugin_slots(base, mods[self.sub % len(mods)], self.catalog) if mods else None
        if slots is None:
            return empty, self.mode + "_none"
        return (slots + empty)[:self.n], None

    def _param_turn(self, ch, delta):
        writes, cmds = [], []
        sid = self._param_target()
        if ch is None or not 0 <= ch < self.n or not sid or not self._can(sid):
            return writes, cmds
        slot = self._param_slots()[0][ch]
        if slot is None:
            return writes, cmds
        if slot.get("module"):                # encodeur 1 en Plug-in : module précédent / suivant
            n = len(self._plugin_modules())
            if n > 1 and delta:
                cmds.append(("mode", "plugin", self.aux_bus, (self.sub % n + (1 if delta > 0 else -1)) % n))
            return writes, cmds
        return cp.turn(slot, delta), cmds

    def _param_push(self, ch):
        sid = self._param_target()
        if not 0 <= ch < self.n or not sid or not self._can(sid):
            return []
        slot = self._param_slots()[0][ch]
        return cp.push(slot) if slot is not None else []

    def _strip_view(self, ch, pv=None):
        """(haut, bas, couleur, couronne) de la voie `ch` — en mode EQ / Plug-in, le réglage de la tranche
        sélectionnée (fond à SA couleur) ; un message d'écran court sur les huit écrans s'il n'y a rien.
        Pendant FLASH_S après un changement de mode : son nom sur la ligne du HAUT, les valeurs restent en bas
        (demande de l'exploitant, 2026-10-20 : ne pas attendre la fin du message pour lire les valeurs)."""
        if self.flash is not None:
            text, _color, until = self.flash
            if self.now() < until:
                top, bottom, color, ring = self._strip_view_base(ch, pv)
                return screen_line(text, self.n)[ch], bottom, color, ring
            self.flash = None
        return self._strip_view_base(ch, pv)

    def _strip_view_base(self, ch, pv=None):
        if self._param_active():
            slots, msg = pv or self._param_slots()
            sid = self._param_target()
            color = mcu.scribble_color((self.items.get(sid) or {}).get("color")) if sid else mcu.SCRIBBLE_COLORS["white"]
            if msg:
                top, bottom = screen_cells(self.param_hints.get(msg, msg), self.n)[ch]
                return top, bottom, color, mcu.encode_ring(ch, 0)
            top, bottom = cp.text(slots[ch])
            return top, bottom, color, cp.ring(ch, slots[ch])
        sid = self.active_at(ch)
        it = self.items.get(sid) or {}
        if not sid:
            return "", "", mcu.SCRIBBLE_COLORS["black"], self._ring(ch, None)
        return it.get("label", ""), self._value_text(sid), mcu.scribble_color(it.get("color")), self._ring(ch, sid)

    def _base(self, sid):
        return ("strips." if self.items[sid]["kind"] == "strip" else "buses.") + sid

    def _encoder(self, sid, delta):
        it = self.items.get(sid) or {}
        if it.get("kind") == "vca":
            return []
        if self.mode == "pan" and it.get("pan") is not None:
            p = it["pan"].setdefault("params", {})
            v = round(max(-1.0, min(1.0, float(p.get("pos", 0.0)) + delta * PAN_STEP)), 2)
            p["pos"] = v
            return [("set", "%s.chain.%s.params.pos" % (self._base(sid), it["pan"]["id"]), v)]
        if self.mode == "trim" and it.get("trim") is not None:
            p = it["trim"].setdefault("params", {})
            v = round(max(TRIM_MIN_DB, min(TRIM_MAX_DB, float(p.get("gain_db", 0.0)) + delta * TRIM_STEP_DB)), 2)
            p["gain_db"] = v
            return [("set", "%s.chain.%s.params.gain_db" % (self._base(sid), it["trim"]["id"]), v)]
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
        if it.get("kind") == "vca":
            return []
        if self.mode == "pan" and it.get("pan") is not None:
            it["pan"].setdefault("params", {})["pos"] = 0.0
            return [("set", "%s.chain.%s.params.pos" % (self._base(sid), it["pan"]["id"]), 0.0)]
        if self.mode == "trim" and it.get("trim") is not None:
            p = self.pending_push
            if p and p[1] == sid and self.now() < p[2]:            # double appui : trim à 0 dB, polarité inchangée
                self.pending_push = None
                it["trim"].setdefault("params", {})["gain_db"] = 0.0
                return [("set", "%s.chain.%s.params.gain_db" % (self._base(sid), it["trim"]["id"]), 0.0)]
            out = self.tick(force=True)
            self.pending_push = (None, sid, self.now() + DOUBLE_PUSH_S)
            return out
        if self.mode == "send" and it.get("kind") == "strip":
            s = (it.get("sends") or {}).get(self.aux_bus)
            if s is not None:
                s["on"] = not (s.get("on") is not False)
                return [("set", "strips.%s.sends.%s.on" % (sid, s["id"]), s["on"])]
        return []

    def _fader_sid(self, ch):
        if ch == mcu.MASTER_CHANNEL:
            return self.master["id"] if (self.master and self.has_master) else None
        return self.active_at(ch) if ch is not None and ch < self.n else None

    def _hold_release(self, sid):
        if sid in self.holding:
            del self.holding[sid]
            if sid in self.items:
                return [("set", self._hold_path(sid), False)]
        return []

    def _hold_tick(self):
        """Bail `afv.hold` : renouvelé tant que le fader est tenu (toucher, ou mouvement depuis moins de
        IMPLICIT_TOUCH_S), relâché sinon."""
        out, now = [], self.now()
        held = {self._fader_sid(c) for c in list(self.touched) + list(self.implicit) if self.motor_suppressed(c)}
        for sid in list(self.holding):
            if sid not in held:
                out += self._hold_release(sid)
            elif now - self.holding[sid] >= HOLD_REFRESH_S:
                self.holding[sid] = now
                out.append(("set", self._hold_path(sid), True))
        return out

    def tick(self, force=False):
        """Écritures différées : l'appui simple en mode Trim, une fois la fenêtre du double appui passée
        (`force` : tout de suite, quand un autre appui arrive) ; le bail `afv.hold` des faders tenus."""
        hold = self._hold_tick() if self.holding else []
        return hold + self._tick_push(force)

    def _tick_push(self, force=False):
        p = self.pending_push
        if not p or (not force and self.now() < p[2]):
            return []
        self.pending_push = None
        sid = p[1]
        it = self.items.get(sid) or {}
        if it.get("trim") is None or not self._can(sid):
            return []
        prm = it["trim"].setdefault("params", {})
        prm["invert"] = not prm.get("invert", False)
        return [("set", "%s.chain.%s.params.invert" % (self._base(sid), it["trim"]["id"]), prm["invert"])]

    def trim_inverted(self, sid):
        it = self.items.get(sid) or {}
        return bool(((it.get("trim") or {}).get("params") or {}).get("invert"))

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
        if it.get("kind") == "vca":
            return fmt_db(self.gain.get(sid, NEG_INF))
        if self.mode == "pan":
            return fmt_pan(float(it["pan"].get("params", {}).get("pos", 0.0))) if it.get("pan") else ""
        if self.mode == "trim":
            return fmt_db(float(it["trim"].get("params", {}).get("gain_db", 0.0))) if it.get("trim") else ""
        if self.mode != "send":           # EQ / Plug-in sur une extension liée : rien à montrer ici
            return ""
        s = (it.get("sends") or {}).get(self.aux_bus) if it.get("kind") == "strip" else None
        if s is None:
            return ""
        if s.get("on") is False:
            return "off"
        return fmt_db(fl.from_wire(s.get("level_db", NEG_INF)), plus=True)

    def _ring(self, ch, sid):
        it = self.items.get(sid) or {} if sid else {}
        if not sid or it.get("kind") == "vca":
            return mcu.encode_ring(ch, 0)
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
        if self.waiting is not None:
            return self._render_waiting(out)
        for k in [k for k in self.sent if k[0] in ("wait", "meter")]:
            self.sent.pop(k)
        now = self.now()
        if self.led_refresh_at is None or now >= self.led_refresh_at:
            if self.led_refresh_at is not None:
                for k in [k for k in self.sent if k[0] == "led"]:
                    self.sent.pop(k)
            self.led_refresh_at = now + LED_REFRESH_S
        if self.has_globals:
            self._put_digits(out, self.assignment_text(), self.clock)
        pv = self._param_slots() if self._param_active() else None
        for ch in range(self.n):
            sid = self.active_at(ch)
            if not self.motor_suppressed(ch):
                v = fl.db_to_14(self.motor_db(sid)) if sid and self._fader_path(sid) else 0
                self._put(out, ("fader", ch), mcu.encode_fader(ch, v))
            top, bottom, color, ring = self._strip_view(ch, pv)
            if self.no_lcd:
                pass
            elif self.scribble:            # écran éteint (noir) pour une voie vide ou inerte ; polarité inversée en Trim : bas en négatif
                inv = self.mode == "trim" and not self._param_active() and bool(sid) and self.trim_inverted(sid)
                self._put(out, ("lcd", "s", ch), mcu.encode_scribble(ch, top, bottom, color, invert_bottom=inv))
            else:
                self._put(out, ("lcd", 0, ch), mcu.encode_lcd_strip(ch, 0, top, self.device))
                self._put(out, ("lcd", 1, ch), mcu.encode_lcd_strip(ch, 1, bottom, self.device))
            self._put(out, ("ring", ch), ring)
            self._put(out, ("led", "solo", ch), mcu.encode_led(mcu.strip_note("solo", ch), bool(sid) and self.is_pfl(sid)))
            self._put(out, ("led", "mute", ch), mcu.encode_led(mcu.strip_note("mute", ch), bool(sid) and self.muted.get(sid, False)))
            self._put(out, ("led", "select", ch), mcu.encode_led(mcu.strip_note("select", ch), bool(sid) and sid == self.selected))
        if self.has_master and not self.motor_suppressed(mcu.MASTER_CHANNEL):
            mid = self.master["id"] if self.master and self.master["id"] in self.operable else None
            v = fl.db_to_14(self.motor_db(mid)) if mid and self._fader_path(mid) else 0
            self._put(out, ("fader", mcu.MASTER_CHANNEL), mcu.encode_fader(mcu.MASTER_CHANNEL, v))
        if self.has_globals:
            for btn, mode in self.mode_buttons.items():     # 2e page de l'EQ : la LED clignote
                st = self.mode == mode and ("blink" if mode == "eq" and self.sub % 2 else True)
                self._put(out, ("led", btn), mcu.encode_led(self.led_notes[btn], st))
            for i in range(self.fkey_count):
                name = "f%d" % (i + 1)
                self._put(out, ("led", name), mcu.encode_led(self.led_notes[name], self.fkey_led(i)))
            if "view_toggle" in self.led_notes:             # MAIN allumée = bus affichés
                self._put(out, ("led", "view_toggle"), mcu.encode_led(self.led_notes["view_toggle"], self._buses_shown()))
        return out

    def _put_digits(self, out, assign, clock):
        """Afficheur d'affectation (2) et afficheur de temps (10), dans la forme du profil. En mode réseau natif,
        seule l'affectation a une commande connue : l'heure n'y est pas affichée (cf. mcu.CC_SEGMENTS)."""
        if self.no_segments:
            return
        if self.native_segments:
            for i, m in enumerate(mcu.encode_segments(assign)):
                self._put(out, ("seg", i), m)
            return
        for i, m in enumerate(mcu.encode_timecode(clock)):
            self._put(out, ("tc", i), m)
        for i, m in enumerate(mcu.encode_assignment(assign)):
            self._put(out, ("assign", i), m)

    def _render_waiting(self, out):
        """Écran d'attente : la liaison est établie, aucune console n'est en service. Ligne 1 défilante
        (produit, version, date et heure), ligne 2 = ce qu'il faut faire ; horloge sur l'afficheur de
        temps de la principale. Tout le reste est GARÉ : moteurs en bas, couronnes, LED et vu-mètres
        éteints — une surface qui garde les positions d'une console perdue ment sur l'état du mix."""
        w = self.waiting
        phase = self.now() / WAIT_SCROLL_S
        lines = mcu.marquee(w.get("top", ""), phase) + mcu.marquee(w.get("bottom", ""), phase)
        if self.no_lcd:
            pass
        elif self.scribble:                # la ligne de 56 découpée en 8 écrans de 7
            w7 = mcu.SCRIBBLE_CELL
            for ch in range(self.n):
                self._put(out, ("wait", "lcd", ch), mcu.encode_scribble(
                    ch, lines[ch * w7:(ch + 1) * w7], lines[mcu.LCD_COLS + ch * w7:mcu.LCD_COLS + (ch + 1) * w7]))
        else:
            self._put(out, ("wait", "lcd"), mcu.encode_lcd(lines, 0, self.device))
        for ch in range(self.n):
            self.sent.pop(("lcd", 0, ch), None)
            self.sent.pop(("lcd", 1, ch), None)
            self.sent.pop(("lcd", "s", ch), None)
            if not self.motor_suppressed(ch):
                self._put(out, ("fader", ch), mcu.encode_fader(ch, 0))
            self._put(out, ("ring", ch), mcu.encode_ring(ch, 0))
            self._put(out, ("led", "solo", ch), mcu.encode_led(mcu.strip_note("solo", ch), False))
            self._put(out, ("led", "mute", ch), mcu.encode_led(mcu.strip_note("mute", ch), False))
            self._put(out, ("led", "select", ch), mcu.encode_led(mcu.strip_note("select", ch), False))
            self._put(out, ("meter", ch), mcu.encode_meter(ch, 0))
        if self.has_master and not self.motor_suppressed(mcu.MASTER_CHANNEL):
            self._put(out, ("fader", mcu.MASTER_CHANNEL), mcu.encode_fader(mcu.MASTER_CHANNEL, 0))
        if self.has_globals:
            for btn in self.mode_buttons:
                self._put(out, ("led", btn), mcu.encode_led(self.led_notes[btn], False))
            self._put_digits(out, "", w.get("clock") or "")
        return out

    def meter_messages(self, peaks):
        """`peaks` = {id: crête dBFS (max des canaux)} → messages vu-mètres des voies de la page
        (voie vide, inerte, ou VCA sans signal : éteint)."""
        out = []
        for ch in range(self.n):
            sid = self.active_at(ch)
            out += mcu.meter_messages(ch, peaks.get(sid, mcu.METER_FLOOR_DB) if sid else mcu.METER_FLOOR_DB)
        return out

    def invalidate(self):
        """Tout renvoyer au prochain rendu (reconnexion de la surface)."""
        self.sent.clear()
