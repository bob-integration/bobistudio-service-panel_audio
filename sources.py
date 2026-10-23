# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Ce que la surface demande à l'ORCHESTRATEUR sur l'opérateur : son monitoring, ses répartitions.

Contrat de la session Audio (services/audio/console_operator.py, 2026-10-17 — fonctions Python appelables sans
contexte de requête ; doc, scope, get et granted injectables pour les tests) :

  monitor_for(vmid, user_id)         → {assigned, default, current, choice, listens:[{id, label}]}
  arrangements_for(vmid, user_id)    → [répartition résolue, …] (partagées offertes, puis les siennes)
  whole_console_for(vmid, user_id, page_size=8) → la DISPOSITION GÉNÉRALE (toute la console), même forme
  screen_for(vmid, user_id)          → {mode, arrangement, surface}
  selection_for(vmid, user_id)       → {id, seq} : la tranche que l'opérateur a sélectionnée (mémoire seule)
  select_for(vmid, user_id, id)      → idem, après l'avoir sélectionnée

Répartition résolue : {id, name, origin, for_user, page_size, rows_layout,
                       master: {kind, id, label, operable, monitor} | None,
                       pages: [{name, part, rest, items: [{kind, id, label, operable}]}]}

La surface prend `current` pour son PFL (sa surcharge éventuelle reste prioritaire, cf.
adapter.resolve_listen), et suit la répartition choisie dans ses réglages, sinon la disposition générale.
"""


class OperatorSource:
    """Contrat lu par la session. `console` = le conteneur (dict), `user` = l'opérateur (dict)."""

    def monitor(self, console, user):
        raise NotImplementedError

    def arrangements(self, console, user):
        raise NotImplementedError

    def whole(self, console, user, page_size):
        raise NotImplementedError

    def selection(self, console, user):
        """{id, seq} : la sélection de l'opérateur, PARTAGÉE avec ses navigateurs (Select ↔ clic)."""
        raise NotImplementedError

    def select(self, console, user, eid):
        raise NotImplementedError


class ConsoleOperatorSource(OperatorSource):
    """Les fonctions de services/audio/console_operator.py. `doc`, `scope`, `get`, `granted` sont passés tels quels
    (None = la base et le document persisté — le cas réel) : les tests injectent les leurs et
    exercent ainsi le VRAI code de résolution, pas une copie."""

    def __init__(self, doc=None, scope=None, get=None, granted=None):
        self.kw = {"doc": doc, "scope": scope, "get": get}
        self.granted = granted

    def monitor(self, console, user):
        from services.audio import console_operator as co
        return co.monitor_for(console["vmid"], (user or {}).get("id"), **self.kw)

    def arrangements(self, console, user):
        from services.audio import console_operator as co
        return co.arrangements_for(console["vmid"], (user or {}).get("id"), granted=self.granted, **self.kw)

    def whole(self, console, user, page_size):
        from services.audio import console_operator as co
        return co.whole_console_for(console["vmid"], (user or {}).get("id"), int(page_size),
                                    granted=self.granted, **self.kw)

    def selection(self, console, user):
        from services.audio import console_operator as co
        return co.selection_for(console["vmid"], (user or {}).get("id"), scope=self.kw["scope"])

    def select(self, console, user, eid):
        from services.audio import console_operator as co
        return co.select_for(console["vmid"], (user or {}).get("id"), eid, scope=self.kw["scope"])


class FakeOperatorSource(OperatorSource):
    """Faux : renvoie ce qu'on lui donne (formes du contrat)."""

    def __init__(self, monitor=None, arrangements=None, whole=None):
        self.mon, self.arrs, self.wh = monitor, list(arrangements or []), whole
        self.sel = {"id": None, "seq": 0}

    def monitor(self, console, user):
        return self.mon

    def arrangements(self, console, user):
        return list(self.arrs)

    def whole(self, console, user, page_size):
        return self.wh

    def selection(self, console, user):
        return dict(self.sel)

    def select(self, console, user, eid):
        if eid != self.sel["id"]:
            self.sel = {"id": eid, "seq": self.sel["seq"] + 1}
        return dict(self.sel)


def pick_arrangement(arrangements, arrangement_id):
    """La répartition `arrangement_id` parmi celles offertes à l'opérateur, ou None."""
    if not arrangement_id:
        return None
    return next((a for a in arrangements or [] if isinstance(a, dict) and a.get("id") == arrangement_id), None)
