# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Couche protocole « MCU » — fonctions PURES, sans aucune entrée/sortie.

Le protocole MCU est la convention MIDI répandue des surfaces de mixage à faders motorisés : chaque
geste de la surface est un message MIDI de 2 ou 3 octets, chaque retour (moteur, LED, écran) aussi.
Ce module ne fait que traduire, dans les deux sens, entre ces octets et des objets Python simples ;
il ne connaît ni la console, ni le réseau, ni la base.

⚠ SOURCE DES VALEURS (2026-10-17) : la documentation PUBLIQUE de la convention, pas une mesure.
L'appareil réel n'est pas encore là. Tout ce qui suit est donc à CONFIRMER sur lui, avec l'outil
de capture (tools/bancs/control_surface_capture.py) — en particulier : la résolution réelle des
faders (14 bits annoncés, souvent 10 utiles), le sens du bit de direction des encodeurs, la forme
du relâcher d'un bouton (Note On vélocité 0 ou Note Off), et la table des vu-mètres. Une valeur
contredite par la capture se corrige ICI, et le commentaire dit alors ce qui a été mesuré.

Messages (voie MIDI = numéro de tranche 0..7, 8 = master) :

  Fader (les deux sens)   Pitch Bend  En <lsb 7 bits> <msb 7 bits>      valeur 0..16383
  Toucher de fader        Note On     90 <0x68 + voie> <7F | 00>        7F = touché, 00 = relâché
                                      (master : note 0x70)
  Bouton (entrée)         Note On     90 <note> <7F | 00>               7F = appui, 00 = relâcher
  LED de bouton (sortie)  Note On     90 <note> <00 | 01 | 7F>          éteinte | clignote | allumée
  Encodeur (entrée)       CC          B0 <0x10 + voie> <s d d d d d d>  s = 1 : sens inverse ; d = crans
  Couronne (sortie)       CC          B0 <0x30 + voie> <0 c m m p p p p> c = LED centrale, m = mode, p = 0..11
  Vu-mètre (sortie)       Channel Pressure  D0 <voie << 4 | niveau>     niveau 0..0x0C ; 0x0E = surcharge,
                                                                         0x0F = effacer la surcharge
  Écran (sortie)          SysEx F0 00 00 66 <appareil> 12 <position> <ASCII…> F7
                          2 lignes × 56 caractères ; position 0..111 (ligne 2 = 56) ;
                          appareil 0x14 = surface principale, 0x15 = extension.
  Afficheur de temps      CC          B0 <0x40 + chiffre> <caractère>     10 chiffres à 7 segments, chiffre 0 =
  (principale seule)                  le plus à DROITE ; caractère 0x30..0x39 = chiffre, 0x20 = vide,
                                      +0x40 = point allumé. Groupes de 3-2-2-3 chiffres.
"""

# ─── Constantes de la convention ──────────────────────────────────────────────────────────────

STRIPS = 8
MASTER_CHANNEL = 8                      # voie MIDI du fader master
FADER_MAX = 0x3FFF                      # 14 bits

NOTE_ON = 0x90
NOTE_OFF = 0x80
CONTROL_CHANGE = 0xB0
CHANNEL_PRESSURE = 0xD0
PITCH_BEND = 0xE0
SYSEX_START = 0xF0
SYSEX_END = 0xF7

SYSEX_HEADER = (0x00, 0x00, 0x66)       # identifiant de fabricant de la convention
DEVICE_MAIN = 0x14
DEVICE_EXTENDER = 0x15
SYSEX_LCD = 0x12

LCD_COLS = 56
LCD_ROWS = 2
LCD_CELL = 7                            # 56 / 8 : une cellule par tranche

# Notes des boutons par tranche (base + voie)
NOTE_REC = 0x00
NOTE_SOLO = 0x08
NOTE_MUTE = 0x10
NOTE_SELECT = 0x18
NOTE_VPOT_PUSH = 0x20
NOTE_FADER_TOUCH = 0x68
NOTE_MASTER_TOUCH = 0x70

# Boutons globaux (surface principale seulement)
NOTE_ASSIGN_TRACK = 0x28
NOTE_ASSIGN_SEND = 0x29
NOTE_ASSIGN_PAN = 0x2A
NOTE_ASSIGN_PLUGIN = 0x2B
NOTE_ASSIGN_EQ = 0x2C
NOTE_ASSIGN_INSTRUMENT = 0x2D
NOTE_BANK_LEFT = 0x2E
NOTE_BANK_RIGHT = 0x2F
NOTE_CHANNEL_LEFT = 0x30
NOTE_CHANNEL_RIGHT = 0x31
NOTE_FLIP = 0x32
NOTE_GLOBAL = 0x33
# Boutons de « vue » de la convention (rangée des types de pistes) : deux servent de RACCOURCIS —
# pistes audio → première banque de tranches, bus → première banque de bus. Numéros de la
# documentation publique, à confirmer à la capture.
NOTE_VIEW_AUDIO_TRACKS = 0x40
NOTE_VIEW_BUSES = 0x43
# Touches de fonction F1-F8 (0x36-0x3D de la convention) : fonction ou macro au choix, réglage de la surface
# (2026-10-20). Numéros de la documentation publique ; une note inconnue est journalisée (session) pour la capture.
NOTE_F1 = 0x36
FUNCTION_KEYS = 8
# Rangée transport de la convention. Mesurée sur la surface compacte USB en mode MCU (2026-10-28) : ses deux
# touches LAYER A/B envoient 0x54/0x55 (marqueur/nudge de la convention), LOOP envoie 0x56 (cycle).
NOTE_MARKER = 0x54
NOTE_NUDGE = 0x55
NOTE_CYCLE = 0x56
NOTE_REWIND = 0x5B
NOTE_FAST_FORWARD = 0x5C
NOTE_STOP = 0x5D
NOTE_PLAY = 0x5E
NOTE_RECORD = 0x5F

CC_VPOT = 0x10                          # rotation : 0x10 + voie
CC_VPOT_RING = 0x30                     # couronne : 0x30 + voie
CC_TIMECODE = 0x40                      # afficheur de temps : 0x40 + chiffre (0 = le plus à droite)
TIMECODE_DIGITS = 10

LED_OFF, LED_BLINK, LED_ON = 0x00, 0x01, 0x7F

RING_DOT, RING_BOOST_CUT, RING_WRAP, RING_SPREAD = 0, 1, 2, 3
RING_POSITIONS = 11                     # positions 1..11 ; 0 = couronne éteinte

METER_MAX = 0x0C
METER_OVERLOAD = 0x0E
METER_CLEAR_OVERLOAD = 0x0F

# Noms des boutons connus (décodage lisible ; une note absente reste un « button » numéroté)
_STRIP_BUTTONS = ((NOTE_REC, "rec"), (NOTE_SOLO, "solo"), (NOTE_MUTE, "mute"),
                  (NOTE_SELECT, "select"), (NOTE_VPOT_PUSH, "vpot_push"))
GLOBAL_BUTTONS = {
    NOTE_ASSIGN_TRACK: "assign_track", NOTE_ASSIGN_SEND: "assign_send", NOTE_ASSIGN_PAN: "assign_pan",
    NOTE_ASSIGN_PLUGIN: "assign_plugin", NOTE_ASSIGN_EQ: "assign_eq",
    NOTE_ASSIGN_INSTRUMENT: "assign_instrument", NOTE_BANK_LEFT: "bank_left",
    NOTE_BANK_RIGHT: "bank_right", NOTE_CHANNEL_LEFT: "channel_left",
    NOTE_CHANNEL_RIGHT: "channel_right", NOTE_FLIP: "flip", NOTE_GLOBAL: "global",
    NOTE_VIEW_AUDIO_TRACKS: "view_tracks", NOTE_VIEW_BUSES: "view_buses",
    **{NOTE_F1 + i: "f%d" % (i + 1) for i in range(FUNCTION_KEYS)},
    NOTE_MARKER: "marker", NOTE_NUDGE: "nudge", NOTE_CYCLE: "cycle", NOTE_REWIND: "rewind",
    NOTE_FAST_FORWARD: "fast_forward", NOTE_STOP: "stop", NOTE_PLAY: "play", NOTE_RECORD: "record",
}
GLOBAL_NOTES = {v: k for k, v in GLOBAL_BUTTONS.items()}
STRIP_BUTTON_BASE = {name: base for base, name in _STRIP_BUTTONS}


def _check_channel(ch, allow_master=False):
    hi = MASTER_CHANNEL if allow_master else STRIPS - 1
    if not isinstance(ch, int) or not 0 <= ch <= hi:
        raise ValueError("channel out of range: %r" % (ch,))


# ─── Encodage (orchestrateur → surface) ───────────────────────────────────────────────────────

def encode_fader(channel, value):
    """Position de moteur d'un fader : Pitch Bend 14 bits. `channel` 0..7, 8 = master."""
    _check_channel(channel, allow_master=True)
    v = max(0, min(FADER_MAX, int(value)))
    return bytes((PITCH_BEND | channel, v & 0x7F, (v >> 7) & 0x7F))


def encode_led(note, state):
    """LED d'un bouton : `state` = False/True/"blink" (ou LED_OFF/LED_ON/LED_BLINK)."""
    if not isinstance(note, int) or not 0 <= note <= 0x7F:
        raise ValueError("note out of range: %r" % (note,))
    # ⚠ Les booléens D'ABORD : en Python True == 1 == LED_BLINK — testé dans l'autre ordre, toute
    # LED « allumée » clignotait.
    if isinstance(state, bool):
        vel = LED_ON if state else LED_OFF
    elif state == "blink" or state == LED_BLINK:
        vel = LED_BLINK
    elif state == LED_ON:
        vel = LED_ON
    else:
        vel = LED_OFF
    return bytes((NOTE_ON, note, vel))


def strip_note(button, channel):
    """Note d'un bouton de tranche (« solo », « mute »…) sur la voie `channel`."""
    _check_channel(channel)
    return STRIP_BUTTON_BASE[button] + channel


def encode_ring(channel, position, mode=RING_DOT, center=False):
    """Couronne de LED d'un encodeur. `position` 0..11 (0 = éteinte), `mode` RING_*."""
    _check_channel(channel)
    p = max(0, min(RING_POSITIONS, int(position)))
    m = int(mode) & 0x03
    return bytes((CONTROL_CHANGE, CC_VPOT_RING + channel, (0x40 if center else 0) | (m << 4) | p))


def encode_meter(channel, level):
    """Vu-mètre d'une tranche : Channel Pressure, voie dans le quartet haut, niveau dans le bas.
    `level` 0..0x0C, ou METER_OVERLOAD / METER_CLEAR_OVERLOAD."""
    _check_channel(channel)
    lv = int(level)
    if lv not in (METER_OVERLOAD, METER_CLEAR_OVERLOAD):
        lv = max(0, min(METER_MAX, lv))
    return bytes((CHANNEL_PRESSURE, (channel << 4) | lv))


def lcd_text(s):
    """Texte affichable : ASCII imprimable seulement (l'écran n'a pas d'accents). « é » → « e »,
    tout autre caractère hors plage → « ? ». Un caractère jamais envoyé vaut mieux qu'un octet
    ≥ 0x80 qui terminerait le SysEx chez l'appareil."""
    import unicodedata
    out = []
    for ch in str(s or ""):
        base = unicodedata.normalize("NFKD", ch)
        base = "".join(c for c in base if not unicodedata.combining(c))
        for c in base or "?":
            out.append(c if 0x20 <= ord(c) <= 0x7E else "?")
    return "".join(out)


def encode_lcd(text, offset=0, device=DEVICE_MAIN):
    """SysEx d'écriture à l'écran, à partir de `offset` (0..111). Texte tronqué à la fin de l'écran."""
    if not 0 <= int(offset) < LCD_COLS * LCD_ROWS:
        raise ValueError("lcd offset out of range: %r" % (offset,))
    t = lcd_text(text)[:LCD_COLS * LCD_ROWS - int(offset)]
    return bytes((SYSEX_START,) + SYSEX_HEADER + (int(device), SYSEX_LCD, int(offset))
                 + tuple(ord(c) for c in t) + (SYSEX_END,))


def lcd_cell(text, width=LCD_CELL):
    """Une cellule de tranche : `width - 1` caractères utiles + une espace de séparation, pour que
    deux noms voisins ne se collent jamais (« Voix1Voix2 » se lit mal à deux mètres)."""
    return lcd_text(text)[:width - 1].ljust(width)


def encode_lcd_strip(channel, row, text, device=DEVICE_MAIN):
    """Écrit la cellule d'UNE tranche sur la ligne `row` (0 ou 1)."""
    _check_channel(channel)
    if row not in (0, 1):
        raise ValueError("lcd row: 0 or 1")
    return encode_lcd(lcd_cell(text), row * LCD_COLS + channel * LCD_CELL, device)


# ── Afficheurs à couleur de fond, un écran par tranche (mode réseau natif, mesuré le 2026-10-19) ──
# La commande d'écran de la convention (SYSEX_LCD) est IGNORÉE dans ce mode : rien ne s'affiche. Ce qui
# s'affiche : F0 00 00 66 58 <0x20 + tranche> <couleur (+0x40 = ligne du bas inversée)> <7 car.> <7 car.> F7
# (forme publiée par un pilote libre, vérifiée sur l'appareil). 7 caractères par ligne, sans séparateur :
# chaque tranche a son propre écran.
SCRIBBLE_DEVICE = 0x58
SCRIBBLE_CELL = 7
SCRIBBLE_INVERT_BOTTOM = 0x40
SCRIBBLE_COLORS = {"black": 0, "red": 1, "green": 2, "yellow": 3, "blue": 4, "pink": 5, "cyan": 6, "white": 7}
# palette FERMÉE de la console → les 7 couleurs de l'écran (pas d'orange, de violet ni de gris)
CONSOLE_TO_SCRIBBLE = {"red": "red", "orange": "yellow", "yellow": "yellow", "green": "green", "cyan": "cyan",
                       "blue": "blue", "violet": "pink", "pink": "pink", "gray": "white"}


def scribble_color(console_color):
    """Couleur de fond pour une couleur de la console (None ou inconnue = blanc)."""
    return SCRIBBLE_COLORS[CONSOLE_TO_SCRIBBLE.get(console_color, "white")]


def encode_scribble(channel, top, bottom, color=SCRIBBLE_COLORS["white"], invert_bottom=False):
    """Écran d'UNE tranche, deux lignes de 7 caractères et sa couleur de fond (0 = éteint)."""
    _check_channel(channel)
    c = (int(color) & 0x07) | (SCRIBBLE_INVERT_BOTTOM if invert_bottom else 0)
    cell = lambda t: lcd_text(t)[:SCRIBBLE_CELL].ljust(SCRIBBLE_CELL)
    return bytes((SYSEX_START,) + SYSEX_HEADER + (SCRIBBLE_DEVICE, 0x20 + channel, c)
                 + tuple(ord(x) for x in cell(top) + cell(bottom)) + (SYSEX_END,))


def encode_timecode(text):
    """Afficheur de temps (10 chiffres à 7 segments) : `text` lu de GAUCHE à droite, complété par des
    blancs à droite. Un « . » allume le point du chiffre qui le précède. Seuls chiffres et blancs
    s'affichent proprement ; le reste devient un blanc. Renvoie 10 messages, du chiffre de gauche au
    chiffre de droite."""
    digits = []
    for c in str(text or ""):
        if c == "." and digits:
            digits[-1] |= 0x40
        else:
            digits.append(ord(c) if "0" <= c <= "9" else 0x20)
    digits = (digits + [0x20] * TIMECODE_DIGITS)[:TIMECODE_DIGITS]
    return [bytes((CONTROL_CHANGE, CC_TIMECODE + (TIMECODE_DIGITS - 1 - i), v)) for i, v in enumerate(digits)]


CC_ASSIGNMENT_RIGHT, CC_ASSIGNMENT_LEFT = 0x4A, 0x4B   # afficheur à 2 caractères de la convention — NON VÉRIFIÉ sur l'appareil (2026-10-20)


def _seg7(c):
    """Code d'un caractère à 7 segments : lettres A-Z → 0x01-0x1A, chiffres → 0x30-0x39, le reste = blanc."""
    c = c.upper()
    if "A" <= c <= "Z":
        return ord(c) - 0x40
    return ord(c) if "0" <= c <= "9" else 0x20


def encode_assignment(text):
    """Afficheur d'affectation (2 caractères, à côté de l'afficheur de temps) : [gauche, droite]."""
    t = (str(text or "") + "  ")[:2]
    return [bytes((CONTROL_CHANGE, CC_ASSIGNMENT_LEFT, _seg7(t[0]))),
            bytes((CONTROL_CHANGE, CC_ASSIGNMENT_RIGHT, _seg7(t[1])))]


# ─── Afficheurs à 7 segments en mode réseau NATIF ───────────────────────────────────────────────
# La surface ignore les CC 0x40-0x4B de la convention en mode réseau natif (constaté 2026-10-20 : afficheurs
# éteints). Elle prend des SEGMENTS BRUTS (bit 0 = a en haut … bit 6 = g au milieu) : affectation en CC 96-97
# (source : github.com/johnsudaar/xtouchgma2, xtouch/digits.go) — VÉRIFIÉ sur l'appareil le 2026-10-20 (« E1 », « P1 »).
# CC 112-113 = les mêmes chiffres AVEC le point (vu sur l'appareil). Les 10 chiffres du TEMPS ne répondent à rien de
# ce qui a été essayé le 2026-10-20 devant l'appareil : CC 98-107 et 114-123 (segments), CC 0x40-0x49 (segments et
# caractères), CC 64-127 un par un, canaux 2 et 16, SysEx 37 (en-têtes 00 00 66 58 / 00 20 32 58|14|15), SysEx 10.
# On n'y envoie donc rien (banc : scratchpad segprobe.py / ccsweep.py de la session du 2026-10-20).
CC_SEGMENTS = 96
SEGMENT_DIGITS = 12
SEG7 = {" ": 0, "-": 0b1000000, "_": 0b0001000,
        "0": 0b0111111, "1": 0b0000110, "2": 0b1011011, "3": 0b1001111, "4": 0b1100110,
        "5": 0b1101101, "6": 0b1111101, "7": 0b0000111, "8": 0b1111111, "9": 0b1101111,
        "A": 0b1110111, "B": 0b1111100, "C": 0b0111001, "D": 0b1011110, "E": 0b1111001, "F": 0b1110001,
        "G": 0b0111101, "H": 0b1110110, "I": 0b0000110, "J": 0b0011110, "L": 0b0111000, "N": 0b1010100,
        "O": 0b1011100, "P": 0b1110011, "Q": 0b1100111, "R": 0b1010000, "S": 0b1101101, "T": 0b1111000,
        "U": 0b0111110, "Y": 0b1101110}


def _segs(text):
    t = (str(text or "").upper() + " " * SEGMENT_DIGITS)[:SEGMENT_DIGITS]
    return [SEG7.get(c, 0) for c in t]


def encode_segments(text):
    """Les 2 chiffres d'affectation (CC 96-97, forme vérifiée), `text` lu de gauche à droite ; un caractère
    sans forme devient un blanc. Renvoie 2 messages, de gauche à droite."""
    return [bytes((CONTROL_CHANGE, CC_SEGMENTS + i, v)) for i, v in enumerate(_segs(text)[:2])]



def marquee(text, phase, width=LCD_COLS, gap=8):
    """Une ligne d'écran : `text` centré s'il tient, sinon défilant (un caractère par `phase`), en boucle
    avec `gap` blancs entre la fin et la reprise."""
    t = lcd_text(text)
    if len(t) <= width:
        return t.center(width)
    loop = t + " " * gap
    k = int(phase) % len(loop)
    return (loop[k:] + loop[:k] + loop)[:width]


# ─── Décodage (surface → orchestrateur) ───────────────────────────────────────────────────────

def decode(msg):
    """Un message MIDI complet (bytes) → événement dict, ou None si le message n'a pas de sens ici.

    Événements :
      {"type": "fader", "channel": 0..8, "value": 0..16383}
      {"type": "touch", "channel": 0..8, "on": bool}
      {"type": "button", "name": "solo"|"mute"|…, "channel": 0..7, "pressed": bool}
      {"type": "button", "name": "bank_left"|…, "channel": None, "pressed": bool}
      {"type": "button", "name": None, "note": n, "channel": None, "pressed": bool}   (note inconnue)
      {"type": "encoder", "channel": 0..7, "delta": ±n}
      {"type": "sysex", "data": bytes}                                                  (brut, à étudier)
    """
    if not msg:
        return None
    b = bytes(msg)
    st = b[0]
    kind, ch = st & 0xF0, st & 0x0F
    if kind == PITCH_BEND and len(b) >= 3:
        if ch > MASTER_CHANNEL:
            return None
        return {"type": "fader", "channel": ch, "value": (b[1] & 0x7F) | ((b[2] & 0x7F) << 7)}
    if kind in (NOTE_ON, NOTE_OFF) and len(b) >= 3:
        note, vel = b[1] & 0x7F, b[2] & 0x7F
        on = kind == NOTE_ON and vel > 0           # Note Off, ou Note On vélocité 0 = relâcher
        if NOTE_FADER_TOUCH <= note < NOTE_FADER_TOUCH + STRIPS:
            return {"type": "touch", "channel": note - NOTE_FADER_TOUCH, "on": on}
        if note == NOTE_MASTER_TOUCH:
            return {"type": "touch", "channel": MASTER_CHANNEL, "on": on}
        for base, name in _STRIP_BUTTONS:
            if base <= note < base + STRIPS:
                return {"type": "button", "name": name, "channel": note - base, "pressed": on}
        return {"type": "button", "name": GLOBAL_BUTTONS.get(note), "note": note, "channel": None,
                "pressed": on}
    if kind == CONTROL_CHANGE and len(b) >= 3:
        cc, v = b[1] & 0x7F, b[2] & 0x7F
        if CC_VPOT <= cc < CC_VPOT + STRIPS:
            n = v & 0x3F
            return {"type": "encoder", "channel": cc - CC_VPOT, "delta": -n if v & 0x40 else n}
        return None
    if st == SYSEX_START:
        return {"type": "sysex", "data": b}
    return None


class MidiParser:
    """Découpe un flux d'octets MIDI en messages complets — état de « running status » et SysEx
    compris. Sert au transport (un octet peut arriver seul) et au rejeu d'une capture.

    `feed(bytes)` → liste de messages (bytes). Les octets de temps réel (≥ 0xF8) sont ignorés là où
    ils tombent, même au milieu d'un message, comme le veut la norme MIDI."""

    _LEN = {0x80: 3, 0x90: 3, 0xA0: 3, 0xB0: 3, 0xC0: 2, 0xD0: 2, 0xE0: 3}
    SYSEX_MAX = 4096

    def __init__(self):
        self.running = None
        self.buf = []
        self.sysex = None

    def feed(self, data):
        out = []
        for byte in bytes(data):
            if byte >= 0xF8:                       # temps réel : ignoré, n'interrompt rien
                continue
            if self.sysex is not None:
                if byte == SYSEX_END:
                    self.sysex.append(byte)
                    out.append(bytes(self.sysex))
                    self.sysex = None
                elif byte & 0x80:                  # statut inattendu : SysEx tronqué, abandonné
                    self.sysex = None
                    self._status(byte, out)
                else:
                    self.sysex.append(byte)
                    if len(self.sysex) > self.SYSEX_MAX:
                        self.sysex = None
                continue
            if byte & 0x80:
                self._status(byte, out)
                continue
            if self.running is None:
                continue                           # donnée orpheline (début de capture) : ignorée
            if not self.buf:
                self.buf = [self.running]
            self.buf.append(byte)
            if len(self.buf) >= self._LEN[self.running & 0xF0]:
                out.append(bytes(self.buf))
                self.buf = []
        return out

    def _status(self, byte, out):
        self.buf = []
        if byte == SYSEX_START:
            self.sysex = [byte]
            self.running = None
        elif byte < 0xF0:
            self.running = byte
            self.buf = [byte]
        else:
            self.running = None                    # message système commun : non utilisé ici


# ─── Vu-mètres : dBFS → niveau de la surface ──────────────────────────────────────────────────
#
# 12 segments (niveaux 1..12) ; niveau 0 = éteint. Seuil BAS de chaque segment, en dBFS :
#
#   niveau   1    2    3    4    5    6    7    8    9   10   11   12
#   dBFS   -60  -50  -40  -30  -24  -18  -14  -10   -6   -4   -2    0
#
# Le niveau 12 (« 0 dBFS ») n'est atteint qu'à pleine échelle : c'est l'écrêtage numérique, il
# porte en plus la SURCHARGE (0x0E), que la surface garde allumée jusqu'à l'effacement (0x0F).
# Le haut de l'échelle est serré (2 dB par segment) là où se joue un niveau d'antenne, le bas
# lâche (10 dB) : en dessous de -40 dBFS on veut savoir qu'il y a du signal, pas combien.
# ⚠ Choix de lecture, PAS une mesure de l'appareil : la loi de retombée et la luminosité de chaque
# segment sont celles de la surface, à regarder sur l'appareil réel avant de figer la table.
METER_THRESHOLDS_DB = (-60.0, -50.0, -40.0, -30.0, -24.0, -18.0, -14.0, -10.0, -6.0, -4.0, -2.0, 0.0)
METER_FLOOR_DB = -120.0                 # plancher du flux de mesures de la console = silence / -∞


def meter_level(db):
    """dBFS (crête) → niveau 0..12 de la surface. Toute valeur illisible ou ≤ -120 → 0."""
    if not isinstance(db, (int, float)) or db != db or db <= METER_FLOOR_DB:
        return 0
    lv = 0
    for th in METER_THRESHOLDS_DB:
        if db >= th:
            lv += 1
        else:
            break
    return lv


def meter_messages(channel, db):
    """Messages vu-mètre d'une tranche pour une crête `db` : le niveau, plus la surcharge à 0 dBFS."""
    lv = meter_level(db)
    out = [encode_meter(channel, lv)]
    if lv >= METER_MAX:
        out.append(encode_meter(channel, METER_OVERLOAD))
    return out


# ─── Couronnes ────────────────────────────────────────────────────────────────────────────────

def ring_position(fraction):
    """Fraction 0..1 → position 1..11 (une couronne allumée a toujours au moins une LED)."""
    f = max(0.0, min(1.0, float(fraction)))
    return 1 + int(round(f * (RING_POSITIONS - 1)))
