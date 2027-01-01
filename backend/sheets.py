"""Google-Sheets-Datenschicht.

Grundsaetze:
- Lesen kommt aus einem Kurzzeit-Cache (CACHE_TTL Sekunden). Jeder Schreibvorgang
  leert den Cache der betroffenen Tabelle.
- Vor jedem Schreiben wird die Tabelle frisch gelesen, damit Zeilennummern und
  IDs stimmen. Alle Zugriffe laufen unter einer Sperre (LOCK), damit zwei
  gleichzeitige Anfragen keine doppelten IDs oder Eintraege erzeugen.
- Geschrieben wird immer mit RAW, gelesen mit UNFORMATTED_VALUE. Dadurch
  interpretiert Google keine Werte um (z.B. "12.5" als Datum in deutschen Sheets).
- Bei Quota-Fehlern (429) wird mit Wartezeit wiederholt.
"""
import os
import json
import time
import logging
import threading
from datetime import date, timedelta

import gspread
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials
from google.auth.exceptions import TransportError

log = logging.getLogger("sheets")

SPREADSHEET_ID = "1TwTc5_24NcM2qV5JRNY5RQjO8ClckGGzNivG5RNFQ4Y"

SCOPES = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive",
]

SHEET_SCHEMAS = {
    "poker_users":       ["id", "name", "pin_hash", "is_admin", "pin_changed", "created_at"],
    "poker_sessions":    ["id", "user_id", "date", "location", "game_type", "stakes", "buy_in", "cash_out", "duration_minutes", "notes", "created_at"],
    "poker_tournaments": ["id", "name", "series", "location", "start_date", "end_date", "buy_in", "game_type", "is_global", "created_by", "field_size", "tournament_type", "challenge_eligible", "created_at"],
    "poker_entries":     ["id", "user_id", "tournament_id", "result_position", "prize_money", "reentries", "notes", "created_at"],
    "poker_sidebets":    ["id", "tournament_id", "creator_id", "opponent_id", "amount", "kind", "text", "status", "winner_id", "cancel_by", "claim_by", "claim_winner", "created_at", "accepted_at", "stage_no", "snapshot", "prize", "paid_to"],
}

INT_COLS = {"id", "user_id", "tournament_id", "created_by", "duration_minutes",
            "reentries", "result_position", "field_size",
            "creator_id", "opponent_id", "winner_id", "cancel_by", "claim_by", "claim_winner", "stage_no", "paid_to"}
FLOAT_COLS = {"buy_in", "cash_out", "prize_money", "amount"}
BOOL_COLS = {"is_admin", "pin_changed", "is_global", "challenge_eligible"}
DATE_COLS = {"date", "start_date", "end_date"}

CACHE_TTL = 30          # Sekunden
RETRY_DELAYS = [2, 5, 10]

LOCK = threading.RLock()

_client = None
_spreadsheet = None
_worksheets = {}
_ready = False
_cache = {}             # name -> {"ts", "headers", "rows", "nums", "rownum"}


class SheetsUnavailable(Exception):
    """Google Sheets ist voruebergehend nicht erreichbar oder ueberlastet."""


# ── Verbindung ──────────────────────────────────────────────────────────────

def get_client():
    global _client
    if _client is None:
        creds_json = os.environ.get("GOOGLE_CREDENTIALS")
        if creds_json:
            creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=SCOPES)
        else:
            creds = Credentials.from_service_account_file("freckenhorst2-4eb32a77e61f.json", scopes=SCOPES)
        _client = gspread.authorize(creds)
    return _client


def get_spreadsheet():
    global _spreadsheet
    if _spreadsheet is None:
        _spreadsheet = get_client().open_by_key(SPREADSHEET_ID)
    return _spreadsheet


def reset_connection():
    """Verbindung verwerfen (nach Netzwerkfehlern). Der Daten-Cache bleibt."""
    global _client, _spreadsheet, _worksheets, _ready
    _client = None
    _spreadsheet = None
    _worksheets = {}
    _ready = False


def _status(exc) -> int | None:
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if code is None:
        code = getattr(exc, "code", None)
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def _call(fn, write: bool = False):
    """Fuehrt einen Google-Aufruf aus und wiederholt ihn bei voruebergehenden Fehlern.

    Schreibvorgaenge werden nur bei 429 wiederholt (dann wurde sicher nichts
    geschrieben). Bei unklaren Fehlern koennte eine Wiederholung doppelt schreiben.
    """
    last = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return fn()
        except gspread.exceptions.APIError as e:
            last = e
            code = _status(e)
            retryable = code == 429 or (not write and code in (500, 502, 503, 504))
            if retryable and attempt < len(RETRY_DELAYS):
                log.warning("Sheets-Fehler %s, neuer Versuch in %ss", code, RETRY_DELAYS[attempt])
                time.sleep(RETRY_DELAYS[attempt])
                continue
            if code in (429, 500, 502, 503, 504):
                raise SheetsUnavailable(str(e)) from e
            raise
        except gspread.exceptions.GSpreadException:
            raise
        except (OSError, TransportError) as e:   # Netzwerkfehler (requests, Socket, Timeout)
            last = e
            reset_connection()
            if not write and attempt < len(RETRY_DELAYS):
                log.warning("Verbindungsfehler %r, neuer Versuch", e)
                time.sleep(1)
                continue
            raise SheetsUnavailable(str(e)) from e
    raise SheetsUnavailable(str(last))


def _init_once():
    """Arbeitsblaetter einmalig ermitteln und fehlende anlegen."""
    global _ready, _worksheets
    if _ready:
        return
    ss = get_spreadsheet()
    existing = {ws.title: ws for ws in _call(ss.worksheets)}
    for name, schema in SHEET_SCHEMAS.items():
        ws = existing.get(name)
        if ws is None:
            ws = _call(lambda: ss.add_worksheet(title=name, rows=1000, cols=len(schema)), write=True)
            _call(lambda: ws.append_row(schema, value_input_option="RAW"), write=True)
        _worksheets[name] = ws
    _ready = True


def _ws(name: str):
    _init_once()
    return _worksheets[name]


def get_sheet(name: str):
    with LOCK:
        return _ws(name)


def init_sheets():
    """Beim Start: Blaetter anlegen und fehlende Spalten ergaenzen."""
    with LOCK:
        for name in SHEET_SCHEMAS:
            _load(name, force=True)


# ── Werte-Umwandlung ────────────────────────────────────────────────────────

def _to_number(v, as_int: bool):
    if v is None or v == "" or isinstance(v, bool):
        return ""
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).strip().replace(" ", "")
        if not s:
            return ""
        if "," in s and "." not in s:
            s = s.replace(",", ".")
        try:
            f = float(s)
        except ValueError:
            return ""
    if as_int:
        return int(round(f))
    return f


def _to_bool(v):
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        return "True" if v else "False"
    s = str(v).strip().lower()
    if s in ("true", "wahr", "1", "1.0", "yes", "ja"):
        return "True"
    if s in ("false", "falsch", "0", "0.0", "no", "nein"):
        return "False"
    return str(v)


def _to_date(v):
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        return ""
    if isinstance(v, (int, float)):
        # Google-Sheets-Seriennummer (Tage seit 30.12.1899)
        try:
            return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
        except (OverflowError, ValueError):
            return ""
    s = str(v).strip()
    parts = s.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):   # 02.10.2026
        d, m, y = parts
        if len(y) == 2:
            y = "20" + y
        try:
            return date(int(y), int(m), int(d)).isoformat()
        except ValueError:
            return s
    return s[:10] if len(s) >= 10 and s[4:5] == "-" else s


def _from_cell(header: str, v):
    if header in INT_COLS:
        return _to_number(v, True)
    if header in FLOAT_COLS:
        return _to_number(v, False)
    if header in BOOL_COLS:
        return _to_bool(v)
    if header in DATE_COLS:
        return _to_date(v)
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _to_cell(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "True" if v else "False"
    if isinstance(v, (int, float)):
        return v
    return str(v)


# ── Laden / Cache ───────────────────────────────────────────────────────────

def _ensure_columns(name: str, headers: list) -> list:
    missing = [c for c in SHEET_SCHEMAS[name] if c not in headers]
    if not missing:
        return headers
    ws = _ws(name)
    needed = len(headers) + len(missing)
    if ws.col_count < needed:
        _call(lambda: ws.add_cols(needed - ws.col_count), write=True)
    data = [{"range": rowcol_to_a1(1, len(headers) + i + 1), "values": [[col]]}
            for i, col in enumerate(missing)]
    _call(lambda: ws.batch_update(data, value_input_option="RAW"), write=True)
    return headers + missing


def _load(name: str, force: bool = False) -> dict:
    with LOCK:
        c = _cache.get(name)
        if c and not force and time.time() - c["ts"] < CACHE_TTL:
            return c
        _ws(name)   # stellt sicher, dass das Blatt existiert

        def read():
            _ws(name)
            return get_spreadsheet().values_get(
                f"'{name}'", params={"valueRenderOption": "UNFORMATTED_VALUE"}
            ).get("values", [])

        values = _call(read)
        headers = [str(h).strip() for h in (values[0] if values else [])]
        headers = _ensure_columns(name, headers)

        rows, nums, rownum = [], [], {}
        for i, raw in enumerate(values[1:], start=2):
            rec = {}
            for col, h in enumerate(headers):
                if not h:
                    continue
                rec[h] = _from_cell(h, raw[col] if col < len(raw) else "")
            if rec.get("id", "") == "":
                continue   # leere oder kaputte Zeile ueberspringen
            rows.append(rec)
            nums.append(i)
            rownum.setdefault(rec["id"], i)

        c = {"ts": time.time(), "headers": headers, "rows": rows, "nums": nums, "rownum": rownum}
        _cache[name] = c
        return c


def invalidate(name: str | None = None):
    with LOCK:
        if name is None:
            _cache.clear()
        else:
            _cache.pop(name, None)


# ── Oeffentliche Funktionen ─────────────────────────────────────────────────

def all_rows(sheet_name: str) -> list[dict]:
    return [dict(r) for r in _load(sheet_name)["rows"]]


def get_row(sheet_name: str, row_id: int) -> dict | None:
    for r in _load(sheet_name)["rows"]:
        if r["id"] == row_id:
            return dict(r)
    return None


def next_id(sheet_name: str) -> int:
    with LOCK:
        rows = _load(sheet_name, force=True)["rows"]
        return max((r["id"] for r in rows), default=0) + 1


def insert_row(sheet_name: str, data: dict) -> dict:
    """Fuegt eine Zeile an. Fehlt "id", wird sie unter der Sperre vergeben."""
    with LOCK:
        c = _load(sheet_name, force=True)
        if data.get("id") in (None, ""):
            data["id"] = max((r["id"] for r in c["rows"]), default=0) + 1
        row = [_to_cell(data.get(h, "")) for h in c["headers"]]
        ws = _ws(sheet_name)
        try:
            _call(lambda: ws.append_row(row, value_input_option="RAW", table_range="A1"), write=True)
        finally:
            invalidate(sheet_name)
        return data


def update_row(sheet_name: str, row_id: int, data: dict) -> bool:
    """Aendert die angegebenen Spalten einer Zeile in einem einzigen API-Aufruf."""
    with LOCK:
        c = _load(sheet_name, force=True)
        sheet_row = c["rownum"].get(row_id)
        if sheet_row is None:
            return False
        updates = [{"range": rowcol_to_a1(sheet_row, col), "values": [[_to_cell(data[h])]]}
                   for col, h in enumerate(c["headers"], start=1) if h in data]
        if not updates:
            return True
        ws = _ws(sheet_name)
        try:
            _call(lambda: ws.batch_update(updates, value_input_option="RAW"), write=True)
        finally:
            invalidate(sheet_name)
        return True


def delete_where(sheet_name: str, predicate) -> int:
    """Loescht alle Zeilen, fuer die predicate(row) wahr ist. Gibt die Anzahl zurueck."""
    with LOCK:
        c = _load(sheet_name, force=True)
        numbers = [n for r, n in zip(c["rows"], c["nums"]) if predicate(dict(r))]
        if not numbers:
            return 0
        ws = _ws(sheet_name)
        try:
            for n in sorted(numbers, reverse=True):
                _call(lambda n=n: ws.delete_rows(n), write=True)
        finally:
            invalidate(sheet_name)
        return len(numbers)


def delete_row(sheet_name: str, row_id: int) -> bool:
    with LOCK:
        c = _load(sheet_name, force=True)
        sheet_row = c["rownum"].get(row_id)
        if sheet_row is None:
            return False
        ws = _ws(sheet_name)
        try:
            _call(lambda: ws.delete_rows(sheet_row), write=True)
        finally:
            invalidate(sheet_name)
        return True
