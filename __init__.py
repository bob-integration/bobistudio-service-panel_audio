# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Surfaces de contrôle pour la console audio — pilote générique « MCU / HUI » + profils.

Cahier des charges : docs/chantiers/SURFACE_CONTROLE.md (décisions de l'exploitant, 2026-10-17).

Une surface est liée à UNE console (par sa référence d'emplacement ou d'instance — jamais le vmid,
cf. « Identité d'un conteneur » du CLAUDE.md) et à UN opérateur : elle agit avec SES droits (zones de
la console) et son PFL va dans SON monitoring. Plusieurs surfaces du même opérateur sur la même
console forment une surface élargie : pages consécutives (1-8, 9-16), mode d'encodeur commun.
Les faders portent deux COUCHES : les tranches, dans l'ordre et les pages d'une DISPOSITION de la
console (la générale par défaut), et les bus (cf. adapter.py).

Un fil par surface (session.py) ; la logique est dans adapter.py (sans E/S), le protocole dans mcu.py
(sans E/S), le transport dans transport.py (INTERFACE seule : le transport réel est à mesurer sur
l'appareil, cf. tools/bancs/control_surface_capture.py).

Servi par le contrôleur ACTIF seul (HA) : `start()` re-vérifie `ha.is_active()`, comme SNMP — deux
contrôleurs qui pilotent la même surface se battraient pour ses moteurs.
"""
import logging
import threading
import uuid

from . import profiles as pf
from .session import Groups, RealWorld, Session

log = logging.getLogger(__name__)

SETTING_ENABLED = "control_surface_enabled"
SETTING_SURFACES = "control_surface_surfaces"
STATE_SLOTS = 8                     # états de macro « surface N » (N = rang dans la liste des réglages)
NAME_MAX = 64

_lock = threading.Lock()
_sessions = {}                      # id → Session
_groups = Groups()
WORLD = RealWorld()


# ─── Configuration ────────────────────────────────────────────────────────────────────────────

class ConfigError(ValueError):
    def __init__(self, code, **params):
        super().__init__(code)
        self.code, self.params = code, params


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def normalize_surface(data, base=None):
    """Champs d'une surface, validés. `base` = surface existante (mise à jour partielle).
    Lève ConfigError(code) — les codes sont traduits par l'interface (`err.<code>`)."""
    s = dict(base or {})
    d = data if isinstance(data, dict) else {}
    if "name" in d or not base:
        s["name"] = str(d.get("name") or "").strip()[:NAME_MAX]
    if "host" in d or not base:
        s["host"] = str(d.get("host") or "").strip()
    if "port" in d or not base:
        p = _int(d.get("port"), 0)
        if p is None or not 0 <= p <= 65535:
            raise ConfigError("bad_port")
        s["port"] = p
    if "profile" in d or not base:
        prof = str(d.get("profile") or pf.DEFAULT_PROFILE)
        if not pf.is_known(prof):
            raise ConfigError("bad_profile", profile=prof)
        s["profile"] = prof
    if "console" in d or not base:
        ref = str(d.get("console") or "").strip()
        kind, _, val = ref.partition(":")
        if ref and (kind not in ("role", "uuid") or not val):
            raise ConfigError("bad_console")
        s["console"] = ref
    if "operator_id" in d or not base:
        op = d.get("operator_id")
        s["operator_id"] = None if op in (None, "") else _int(op)
        if op not in (None, "") and s["operator_id"] is None:
            raise ConfigError("bad_operator")
    if "order" in d or not base:
        s["order"] = max(0, _int(d.get("order"), 1) or 0)
    if "start_page" in d or not base:
        s["start_page"] = max(1, _int(d.get("start_page"), 1) or 1)
    if "listen_bus" in d or not base:
        s["listen_bus"] = str(d.get("listen_bus") or "").strip()      # SURCHARGE facultative du monitoring
    if "layout" in d or not base:
        s["layout"] = str(d.get("layout") or "").strip()[:64]           # "" = disposition générale
    if "enabled" in d or not base:
        s["enabled"] = bool(d.get("enabled", True))
    if not s.get("name"):
        raise ConfigError("name_required")
    s.setdefault("id", str(uuid.uuid4()))
    return s


def group_index(surfaces, sid):
    """Rang de la surface `sid` parmi les surfaces ACTIVÉES du même opérateur sur la même console
    (ordre croissant, puis nom) : 0 = tranches 1-8 de la page, 1 = 9-16, etc."""
    me = next((s for s in surfaces if s.get("id") == sid), None)
    if not me:
        return 0
    mates = [s for s in surfaces if s.get("enabled") and s.get("operator_id") == me.get("operator_id")
             and s.get("console") == me.get("console")]
    mates.sort(key=lambda s: (int(s.get("order") or 0), str(s.get("name") or ""), str(s.get("id"))))
    ids = [s["id"] for s in mates]
    return ids.index(sid) if sid in ids else 0


def _surfaces():
    from app.database import db_get_setting
    return [s for s in (db_get_setting(SETTING_SURFACES, []) or []) if isinstance(s, dict) and s.get("id")]


def _save(surfaces):
    from app.database import db_set_setting
    db_set_setting(SETTING_SURFACES, surfaces)


def _enabled():
    from app.database import db_get_setting
    return bool(db_get_setting(SETTING_ENABLED, False))


# ─── Cycle de vie ─────────────────────────────────────────────────────────────────────────────

def _is_active():
    try:
        from app import ha
        return ha.is_active()
    except Exception:
        return True


def start():
    """Démarre une session par surface activée — contrôleur ACTIF seul, service activé seul."""
    if not _is_active():
        log.info("ControlSurface: standby controller — sessions not started")
        return
    if not _enabled():
        log.info("ControlSurface: service disabled (%s=false)", SETTING_ENABLED)
        return
    reload_sessions()


def stop():
    with _lock:
        sess = list(_sessions.values())
        _sessions.clear()
    for s in sess:
        s.stop()


def reload_sessions():
    """(Re)lance toutes les sessions d'après la configuration. Une surface modifiée est reconnectée ;
    le rang dans le groupe peut changer pour toutes, d'où la relance complète (quelques surfaces)."""
    stop()
    if not _is_active() or not _enabled():
        return
    surfaces = _surfaces()
    started = []
    for s in surfaces:
        if not s.get("enabled"):
            continue
        sess = Session(s, WORLD, _groups, group_index(surfaces, s["id"]))
        started.append(sess)
    with _lock:
        for sess in started:
            _sessions[sess.cfg["id"]] = sess
    for sess in started:
        sess.start()
    log.info("ControlSurface: %d session(s) started", len(started))


def status_all():
    surfaces = _surfaces()
    with _lock:
        live = dict(_sessions)
    out = []
    for i, s in enumerate(surfaces):
        row = dict(s)
        row["slot"] = i + 1
        row["index"] = group_index(surfaces, s["id"])
        sess = live.get(s["id"])
        row["live"] = sess.status() if sess else {"state": "stopped", "connected": False}
        out.append(row)
    return out


def status_dict():
    """Activité (pas santé : une surface éteinte n'est pas une panne)."""
    rows = status_all()
    return {"surfaces": rows, "connectes": sum(1 for r in rows if r["live"].get("connected"))}


# ─── Macros (règle « Exposer aux macros » du CLAUDE.md) ───────────────────────────────────────

def _session_of(surface_id):
    with _lock:
        sess = _sessions.get(surface_id)
    if sess is None:
        raise RuntimeError("surface « %s » non démarrée (désactivée, service coupé, ou contrôleur de "
                           "secours)" % surface_id)
    return sess


def set_page(surface_id, page, layer=None):
    """Met la surface `surface_id` sur la page `page` (1-based) de la couche `layer` (None = celle
    affichée) — ses voisines suivent."""
    from .adapter import LAYERS
    sess = _session_of(surface_id)
    if layer and layer not in LAYERS:
        raise RuntimeError("couche inconnue : %s" % layer)
    n = sess.adapter.n
    off = (max(1, int(page)) - 1 - sess.index) * n
    if layer:
        _groups.update(sess.group_key, layer=layer)
    _groups.update(sess.group_key, offset=max(0, off))
    return sess.page()


def step_page(surface_id, delta):
    sess = _session_of(surface_id)
    _groups.shift(sess.group_key, int(delta) * sess.adapter.n, sess.adapter.slot_count())
    return sess.page()


def set_layer(surface_id, layer):
    from .adapter import LAYERS
    if layer not in LAYERS:
        raise RuntimeError("couche inconnue : %s" % layer)
    sess = _session_of(surface_id)
    _groups.update(sess.group_key, layer=layer)
    return True


def set_encoder_mode(surface_id, mode, aux=None):
    from .adapter import MODES
    if mode not in MODES:
        raise RuntimeError("mode d'encodeur inconnu : %s" % mode)
    sess = _session_of(surface_id)
    g = _groups.get(sess.group_key)
    _groups.update(sess.group_key, mode=mode, aux=(aux or g.get("aux")))
    return True


def attach_operator(surface_id, operator_id):
    surfaces = _surfaces()
    s = next((x for x in surfaces if x.get("id") == surface_id), None)
    if not s:
        raise RuntimeError("surface inconnue : %s" % surface_id)
    s.update(normalize_surface({"operator_id": operator_id}, s))
    _save(surfaces)
    reload_sessions()
    return True


def action_options(action_id, key, pid=None):
    if key == "surface":
        return [{"value": s["id"], "label": s.get("name") or s["id"]} for s in _surfaces()]
    if key == "operator":
        from app.database import db_list_users
        return [{"value": str(u["id"]), "label": _user_label(u)} for u in db_list_users() or []]
    if key == "mode":
        return [{"value": m, "label": m} for m in ("pan", "trim", "send")]
    if key == "aux":
        out = [{"value": "", "label": "—"}]
        for c in consoles():
            out += [{"value": b["id"], "label": "%s · %s" % (c["label"], b["label"])} for b in c["aux"]]
        return out
    return []


def run_action(action_id, params, ctx):
    p = params or {}
    sid = str(p.get("surface") or "").strip()
    if not sid:
        raise RuntimeError("surface à choisir")
    if action_id == "set_page":
        return set_page(sid, _int(p.get("page"), 1) or 1, str(p.get("layer") or "") or None)
    if action_id == "set_layer":
        return set_layer(sid, str(p.get("layer") or "strips"))
    if action_id == "step_page":
        return step_page(sid, _int(p.get("delta"), 1) or 0)
    if action_id == "set_encoder_mode":
        return set_encoder_mode(sid, str(p.get("mode") or "pan"), str(p.get("aux") or "") or None)
    if action_id == "attach_operator":
        return attach_operator(sid, p.get("operator"))
    raise RuntimeError("action inconnue : %s" % action_id)


def read_state(state_id, ctx):
    rows = status_all()
    if state_id == "connected_count":
        return sum(1 for r in rows if r["live"].get("connected"))
    head, _, what = str(state_id).partition("_")
    if head.startswith("s") and head[1:].isdigit():
        i = int(head[1:]) - 1
        if not 0 <= i < len(rows):
            return None
        live = rows[i]["live"]
        if what == "connected":
            return bool(live.get("connected"))
        if what == "page":
            return live.get("page")
        if what == "layer":
            return live.get("layer")
    return None


# ─── Listes pour l'interface ──────────────────────────────────────────────────────────────────

def _user_label(u):
    return " ".join(x for x in (u.get("prenom"), u.get("nom")) if x) or u.get("username") or str(u.get("id"))


def consoles():
    """Consoles adressables : [{ref, label, vmid, listens, aux, layouts}]. Référence =
    l'emplacement s'il y en a un (survit au remplacement), sinon l'instance. Lu dans le document
    PERSISTÉ : aucun appel réseau pour remplir un formulaire."""
    import json
    from app.database import db_get_containers, db_role_for_instance
    from app import plugin_zones
    out = []
    for c in db_get_containers() or []:
        dc = c.get("deploy_config")
        try:
            dc = json.loads(dc) if isinstance(dc, str) else (dc or {})
        except ValueError:
            continue
        if dc.get("type") != "audio_console" or not c.get("instance_uuid"):
            continue
        role = db_role_for_instance(c["instance_uuid"])
        ref = ("role:%s" % role["key"]) if role else ("uuid:%s" % c["instance_uuid"])
        doc = plugin_zones.load_doc(c["vmid"], "console")
        buses = [b for b in doc.get("buses") or [] if isinstance(b, dict) and b.get("id")]
        pick = lambda k: [{"id": b["id"], "label": b.get("label") or b["id"]} for b in buses if b.get("kind") == k]
        try:
            layouts = WORLD.layouts().list_for(c, None) or []
        except Exception:
            layouts = []
        out.append({"ref": ref, "label": (role or {}).get("label") or c.get("hostname") or str(c["vmid"]),
                    "vmid": c["vmid"], "listens": pick("listen"), "aux": pick("aux"), "layouts": layouts})
    return sorted(out, key=lambda x: str(x["label"]).lower())


# ─── Routes ───────────────────────────────────────────────────────────────────────────────────

def register_routes(bp):
    from flask import jsonify, request
    from app.auth import require_login, require_perm

    def _err(e):
        return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), 400

    @bp.route("/api/control_surface/status", methods=["GET"])
    @require_login
    def control_surface_status():
        return jsonify({"enabled": _enabled(), "active": _is_active(), "surfaces": status_all()})

    @bp.route("/api/control_surface/options", methods=["GET"])
    @require_perm("settings.edit")
    def control_surface_options():
        from app.database import db_list_users
        return jsonify({
            "profiles": [{"id": k, "protocol": v["protocol"], "strips": v["strips"], "master": v["master"]}
                         for k, v in pf.PROFILES.items()],
            "consoles": consoles(),
            "users": [{"id": u["id"], "label": _user_label(u)} for u in db_list_users() or []],
        })

    @bp.route("/api/control_surface/enabled", methods=["POST"])
    @require_perm("settings.edit")
    def control_surface_enabled():
        from app.database import db_set_setting
        on = bool((request.get_json(silent=True) or {}).get("enabled"))
        db_set_setting(SETTING_ENABLED, on)
        if on:
            start()
        else:
            stop()
        return jsonify({"ok": True, "enabled": on})

    @bp.route("/api/control_surface/surfaces", methods=["POST"])
    @require_perm("settings.edit")
    def control_surface_create():
        surfaces = _surfaces()
        try:
            s = normalize_surface(request.get_json(silent=True) or {})
        except ConfigError as e:
            return _err(e)
        surfaces.append(s)
        _save(surfaces)
        reload_sessions()
        return jsonify(s), 201

    @bp.route("/api/control_surface/surfaces/<sid>", methods=["PUT"])
    @require_perm("settings.edit")
    def control_surface_update(sid):
        surfaces = _surfaces()
        s = next((x for x in surfaces if x.get("id") == sid), None)
        if not s:
            return jsonify({"error": "not_found", "error_code": "not_found"}), 404
        try:
            s.update(normalize_surface(request.get_json(silent=True) or {}, s))
        except ConfigError as e:
            return _err(e)
        _save(surfaces)
        reload_sessions()
        return jsonify(s)

    @bp.route("/api/control_surface/surfaces/<sid>", methods=["DELETE"])
    @require_perm("settings.edit")
    def control_surface_delete(sid):
        _save([x for x in _surfaces() if x.get("id") != sid])
        reload_sessions()
        return jsonify({"ok": True})
