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
La surface suit une RÉPARTITION de la console (pages mêlant tranches, bus et VCA, résolues par
services/audio/console_operator.py), la disposition générale par défaut.

ENCHAÎNEMENT DES SURFACES D'UN MÊME OPÉRATEUR (décision de l'exploitant, docs/chantiers/
CONSOLE_MEMOIRES.md : « liées (bancs consécutifs) ou indépendantes, au choix par surface ») :
  - LIÉE (défaut) : la surface rejoint les autres surfaces liées du même opérateur sur la même console ;
    rangées par ordre, elles montrent des banques consécutives (1-8, 9-16…), partagent page et mode
    d'encodeur, et suivent UNE répartition — celle de la première du groupe (une surface élargie n'en a
    qu'une ; le réglage des suivantes est ignoré, et l'onglet le dit) ;
  - INDÉPENDANTE : la surface a sa page, son mode et sa répartition à elle.

« Celle de ma surface » à l'écran : le service publie `console_surface_arrangement:<scope>` =
{"<id opérateur>": "<id de répartition>"} (lu par console_operator.screen_for). RÈGLE quand un opérateur a
plusieurs surfaces sur une console avec des répartitions différentes : on publie celle de sa PREMIÈRE
surface activée (ordre croissant) — la surface principale, celle qu'il a devant lui. Disposition générale
= pas d'entrée (l'écran propose alors « toute la console »).

Un fil par surface (session.py) ; la logique est dans adapter.py (sans E/S), le protocole dans mcu.py
(sans E/S), le transport dans transport.py (INTERFACE seule : le transport réel est à mesurer sur
l'appareil, cf. tools/bancs/control_surface_capture.py).

Servi par le contrôleur ACTIF seul (HA) : `start()` re-vérifie `ha.is_active()`, comme SNMP — deux
contrôleurs qui pilotent la même surface se battraient pour ses moteurs.
"""
import logging
import threading
import uuid

from . import adapter as ad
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
    if "fixed_fader" in d or not base:
        ff = d.get("fixed_fader")
        ff = ad.FIXED_FADER_DEFAULT if ff is None else str(ff).strip()
        if ad.parse_fixed_fader(ff) is None or len(ff) > 128:
            raise ConfigError("bad_fixed_fader", value=ff[:64])
        s["fixed_fader"] = ff                                           # fader fixe : "" pgm monitor bus:<id> vca:<id>
    if "fkeys" in d or not base:
        s["fkeys"] = normalize_fkeys(d.get("fkeys"))                   # touches F1-F8 : fonction ou macro
    if "motor_follows" in d or not base:
        mf = d.get("motor_follows", list(ad.MOTOR_FOLLOWS_DEFAULT))
        if not isinstance(mf, list) or any(x not in ad.MOTOR_FOLLOWS for x in mf):
            raise ConfigError("bad_motor_follows")
        s["motor_follows"] = [x for x in ad.MOTOR_FOLLOWS if x in mf]   # ce que le moteur ajoute à la consigne
    if "linked" in d or not base:
        s["linked"] = bool(d.get("linked", True))                       # liée à ses voisines (bancs consécutifs)
    if "enabled" in d or not base:
        s["enabled"] = bool(d.get("enabled", True))
    if not s.get("name"):
        raise ConfigError("name_required")
    s.setdefault("id", str(uuid.uuid4()))
    return s


def normalize_fkeys(raw):
    """[{fn, macro}] × mcu.FUNCTION_KEYS. Fonction inconnue → ConfigError ; une macro sans macro choisie = rien."""
    from . import mcu
    out = []
    for i in range(mcu.FUNCTION_KEYS):
        k = raw[i] if isinstance(raw, list) and i < len(raw) and isinstance(raw[i], dict) else {}
        fn = str(k.get("fn") or "")
        if fn not in ad.FKEY_FUNCTIONS:
            raise ConfigError("bad_fkey", key="F%d" % (i + 1))
        mid = str(k.get("macro") or "").strip() if fn == "macro" else ""
        if fn == "macro" and _int(mid) is None:
            fn, mid = "", ""
        out.append({"fn": fn, "macro": mid})
    return out


def macro_choices():
    """Macros proposées aux touches F : système, puis celles de chaque projet (libellé « projet · macro »).
    Le droit de lancer est jugé à l'appui, avec l'opérateur de la surface (session.RealWorld.run_macro)."""
    from app.database import db_get_projects, db_project_macros, db_system_macros
    out = [{"value": str(m["id"]), "label": m.get("name") or str(m["id"])} for m in db_system_macros() or []]
    for pr in db_get_projects() or []:
        out += [{"value": str(m["id"]), "label": "%s · %s" % (pr.get("name") or pr["id"], m.get("name") or m["id"])}
                for m in db_project_macros(pr["id"]) or []]
    return out


def _mates(surfaces, me):
    """Surfaces LIÉES activées du même opérateur sur la même console, rangées (ordre, nom, id)."""
    m = [x for x in surfaces if x.get("enabled") and x.get("linked", True)
         and x.get("operator_id") == me.get("operator_id") and x.get("console") == me.get("console")]
    m.sort(key=lambda x: (int(x.get("order") or 0), str(x.get("name") or ""), str(x.get("id"))))
    return m


def group_of(surfaces, sid):
    """(clé de groupe, rang, répartition suivie) de la surface `sid`.
    Liée : groupe (opérateur, console), rang parmi les liées, répartition de la PREMIÈRE du groupe.
    Indépendante : un groupe à elle seule, rang 0, sa propre répartition."""
    me = next((x for x in surfaces if x.get("id") == sid), None)
    if not me:
        return (None, None, sid), 0, ""
    if not me.get("linked", True):
        return (me.get("operator_id"), me.get("console"), sid), 0, me.get("layout") or ""
    mates = _mates(surfaces, me)
    ids = [x["id"] for x in mates]
    lead = mates[0] if mates else me
    return (me.get("operator_id"), me.get("console")), (ids.index(sid) if sid in ids else 0), lead.get("layout") or ""


def group_index(surfaces, sid):
    """Rang de la surface `sid` dans son groupe : 0 = tranches 1-8 de la page, 1 = 9-16, etc."""
    return group_of(surfaces, sid)[1]


def surface_arrangements(surfaces):
    """Ce qu'on publie pour l'écran « celle de ma surface » : {console ref: {"<uid>": répartition}}.
    Règle : la répartition SUIVIE par la PREMIÈRE surface activée de l'opérateur sur cette console."""
    out = {}
    first = {}
    for x in sorted((x for x in surfaces if x.get("enabled") and x.get("console") and x.get("operator_id") is not None),
                    key=lambda x: (int(x.get("order") or 0), str(x.get("name") or ""), str(x.get("id")))):
        first.setdefault((x["console"], x["operator_id"]), x)
    for (ref, uid), x in first.items():
        lay = group_of(surfaces, x["id"])[2]
        out.setdefault(ref, {})
        if lay:
            out[ref][str(uid)] = lay
    return out


SETTING_PUBLISHED = "control_surface_published_scopes"


def publish_surface_arrangements(surfaces=None):
    """Écrit `console_surface_arrangement:<scope>` pour chaque console des surfaces ; vide les scopes
    publiés auparavant qui ne servent plus (surface supprimée, console changée). Le service est seul à
    écrire cette clé : elle est réécrite entière, jamais fusionnée."""
    from app.database import db_get_setting, db_set_setting
    from app import plugin_zones
    from services.audio.console_operator import SURFACE_PREFIX
    from .console_client import resolve_console
    surfaces = _surfaces() if surfaces is None else surfaces
    now = {}
    for ref, by_user in surface_arrangements(surfaces).items():
        c = resolve_console(ref)
        if c:
            now[plugin_zones.scope_of(c["vmid"])] = by_user
    before = set(db_get_setting(SETTING_PUBLISHED, []) or [])
    for scope in before - set(now):
        db_set_setting(SURFACE_PREFIX + scope, {})
    for scope, by_user in now.items():
        db_set_setting(SURFACE_PREFIX + scope, by_user)
    db_set_setting(SETTING_PUBLISHED, sorted(now))
    return now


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
        key, index, layout = group_of(surfaces, s["id"])
        sess = Session(dict(s, _group=list(key), _layout=layout), WORLD, _groups, index)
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
        key, row["index"], row["effective_layout"] = group_of(surfaces, s["id"])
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


def set_page(surface_id, page):
    """Met la surface `surface_id` sur la page `page` (1-based) — ses voisines liées suivent."""
    sess = _session_of(surface_id)
    n = sess.adapter.n
    off = (max(1, int(page)) - 1 - sess.index) * n
    _groups.update(sess.group_key, offset=max(0, off))
    return sess.page()


def step_page(surface_id, delta):
    sess = _session_of(surface_id)
    _groups.shift(sess.group_key, int(delta) * sess.adapter.n, sess.adapter.slot_count())
    return sess.page()


def set_encoder_mode(surface_id, mode, aux=None):
    from .adapter import MODES
    if mode not in MODES:
        raise RuntimeError("mode d'encodeur inconnu : %s" % mode)
    sess = _session_of(surface_id)
    g = _groups.get(sess.group_key)
    _groups.update(sess.group_key, mode=mode, aux=(aux or g.get("aux")), sub=0)
    return True


def attach_operator(surface_id, operator_id):
    surfaces = _surfaces()
    s = next((x for x in surfaces if x.get("id") == surface_id), None)
    if not s:
        raise RuntimeError("surface inconnue : %s" % surface_id)
    s.update(normalize_surface({"operator_id": operator_id}, s))
    _save(surfaces)
    _publish()
    reload_sessions()
    return True


def action_options(action_id, key, pid=None):
    if key == "surface":
        return [{"value": s["id"], "label": s.get("name") or s["id"]} for s in _surfaces()]
    if key == "operator":
        from app.database import db_list_users
        return [{"value": str(u["id"]), "label": _user_label(u)} for u in db_list_users() or []]
    if key == "mode":
        from .adapter import MODES
        return [{"value": m, "label": m} for m in MODES]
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
        return set_page(sid, _int(p.get("page"), 1) or 1)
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
    return None


# ─── Listes pour l'interface ──────────────────────────────────────────────────────────────────

def _publish():
    try:
        publish_surface_arrangements()
    except Exception as e:
        log.warning("ControlSurface: surface arrangements not published: %s", e)


def arrangements_choice(console_ref, operator_id):
    """Ce que propose le sélecteur « Disposition » : la disposition générale en tête, puis les
    répartitions offertes à l'opérateur (partagées, puis les siennes)."""
    from .console_client import resolve_console
    out = [{"id": "", "name": None, "origin": "console"}]
    c = resolve_console(console_ref)
    if not c:
        return out
    try:
        uid = int(operator_id) if operator_id not in (None, "") else None
    except (TypeError, ValueError):
        uid = None
    try:
        arrs = WORLD.operator().arrangements(c, {"id": uid} if uid is not None else None)
    except Exception as e:
        log.warning("ControlSurface: arrangements of console #%s unreadable: %s", c["vmid"], e)
        arrs = []
    return out + [{"id": a.get("id"), "name": a.get("name"), "origin": a.get("origin"), "for_user": a.get("for_user"),
                   "page_size": a.get("page_size")} for a in arrs if isinstance(a, dict) and a.get("id")]


def _user_label(u):
    return " ".join(x for x in (u.get("prenom"), u.get("nom")) if x) or u.get("username") or str(u.get("id"))


def surfaces_on_console(vmid, resolve=None, user=None, rows=None):
    """Surfaces ACTIVÉES qui pilotent la console `vmid` : [{name, operator_id, operator, connected}].
    Affiché dans la console (décision 2026-10-19) : la sélection est partagée PAR OPÉRATEUR, et rien ne
    disait à l'écran de qui la surface suit la sélection — un navigateur sous un autre compte croyait Select
    en panne. Console de la session vivante, sinon la référence configurée résolue."""
    from .console_client import resolve_console
    if user is None:
        from app.database import db_get_user_by_id as user
    resolve = resolve or resolve_console
    out = []
    for r in (status_all() if rows is None else rows):
        if not r.get("enabled") or r.get("operator_id") is None:
            continue
        live = r.get("live") or {}
        cv = live.get("console_vmid")
        if cv is None and r.get("console"):
            cv = (resolve(r["console"]) or {}).get("vmid")
        if cv is None or int(cv) != int(vmid):
            continue
        u = user(int(r["operator_id"])) or {"id": r["operator_id"]}
        out.append({"name": r.get("name") or "", "operator_id": r["operator_id"], "operator": _user_label(u),
                    "connected": bool(live.get("connected"))})
    return out


def consoles():
    """Consoles adressables : [{ref, label, vmid, listens, aux}]. Référence =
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
        vcas = [{"id": v["id"], "label": v.get("label") or v["id"]} for v in doc.get("vcas") or []
                if isinstance(v, dict) and v.get("id")]
        out.append({"ref": ref, "label": (role or {}).get("label") or c.get("hostname") or str(c["vmid"]),
                    "vmid": c["vmid"], "listens": pick("listen"), "aux": pick("aux"),
                    # choix du FADER FIXE : tous les bus (avec leur genre) et les VCA
                    "buses": [{"id": b["id"], "label": b.get("label") or b["id"], "kind": b.get("kind")} for b in buses],
                    "vcas": vcas})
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
            "profiles": [{"id": k, "protocol": v["protocol"], "strips": v["strips"], "master": v["master"],
                          "globals": v["globals"], "transport": v.get("transport"),
                          "fkey_labels": v.get("fkey_labels") or []}
                         for k, v in pf.PROFILES.items()],
            "consoles": consoles(),
            "users": [{"id": u["id"], "label": _user_label(u)} for u in db_list_users() or []],
            "fkey_functions": list(ad.FKEY_FUNCTIONS),
            "macros": macro_choices(),
        })

    @bp.route("/api/control_surface/arrangements", methods=["GET"])
    @require_perm("settings.edit")
    def control_surface_arrangements():
        return jsonify({"arrangements": arrangements_choice(request.args.get("console"), request.args.get("operator"))})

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
        _publish()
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
        _publish()
        reload_sessions()
        return jsonify(s)

    @bp.route("/api/control_surface/surfaces/<sid>", methods=["DELETE"])
    @require_perm("settings.edit")
    def control_surface_delete(sid):
        _save([x for x in _surfaces() if x.get("id") != sid])
        _publish()
        reload_sessions()
        return jsonify({"ok": True})
