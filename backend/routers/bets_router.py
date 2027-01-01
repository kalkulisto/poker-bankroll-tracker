"""Sidebets: Wetten zwischen zwei Spielern auf ein Turnier, eine Etappe, die Challenge oder frei.

- Ein Vorschlag wird erst durch die Annahme des Gegners zum Vertrag.
- Ein Vertrag laesst sich nur aufloesen, wenn beide zustimmen.
- Den Sieger ermittelt die App aus den eingetragenen Ergebnissen. Fehlen Angaben
  oder ist es eine freie Wette, tragen die beiden den Ausgang selbst ein.
"""
from datetime import date, datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import sheets
from auth import get_current_user
from routers.stats_router import is_challenge_eligible

router = APIRouter(prefix="/bets", tags=["bets"])

TABLE = "poker_sidebets"
STAGE_LEN = 10          # wie STAGE_LEN im Frontend
CHALLENGE_LEN = 100


class BetCreate(BaseModel):
    tournament_id: Optional[int] = None
    stage_no: Optional[int] = None
    opponent_id: int
    # Einsatz: entweder ein Dollarbetrag oder ein Sachpreis als Freitext
    amount: Optional[float] = Field(default=None, gt=0, le=10000, allow_inf_nan=False)
    prize: Optional[str] = Field(default=None, max_length=60)
    kind: Literal["place", "profit", "custom", "stage", "challenge"] = "place"
    text: Optional[str] = Field(default=None, max_length=140)


class ClaimBody(BaseModel):
    winner_id: int   # 0 = unentschieden


def _empty(v) -> bool:
    return v in ("", None)


def _entry(tid: int, uid: int) -> dict | None:
    return next((e for e in sheets.all_rows("poker_entries")
                 if e["tournament_id"] == tid and e["user_id"] == uid), None)


def _has_result(e: dict | None) -> bool:
    return bool(e) and bool(e["result_position"] or e["prize_money"])


def _profit(t: dict, e: dict) -> float:
    return round(float(e["prize_money"] or 0) - float(t["buy_in"] or 0) * (1 + int(e["reentries"] or 0)), 2)


def _challenge_list() -> list[tuple[dict, list[dict]]]:
    """Gemeinsame Challenge-Turniere mit ihren Eintraegen, aeltestes zuerst (wie in der Rangliste)."""
    entries = {}
    for e in sheets.all_rows("poker_entries"):
        entries.setdefault(e["tournament_id"], []).append(e)
    rows = [(t, entries.get(t["id"], [])) for t in sheets.all_rows("poker_tournaments") if is_challenge_eligible(t)]
    rows = [(t, es) for t, es in rows if len({e["user_id"] for e in es}) >= 2]
    return sorted(rows, key=lambda r: (r[0]["start_date"] or "", r[0]["id"]))


def _complete(part: list, length: int) -> bool:
    """Alle Turniere gespielt? Turniere von heute ohne Platz und Preisgeld laufen vermutlich noch."""
    today = date.today().isoformat()
    return len(part) == length and not any(
        (t["start_date"] or "") >= today and any(not _has_result(e) for e in es) for t, es in part)


def _section(bet: dict) -> tuple[list, int]:
    """(Turniere der Wette, Anzahl bis zum Ende) fuer Etappen- und Challenge-Wetten"""
    rows = _challenge_list()
    if bet["kind"] == "challenge":
        return rows[:CHALLENGE_LEN], CHALLENGE_LEN
    start = (int(bet["stage_no"]) - 1) * STAGE_LEN
    return rows[start:start + STAGE_LEN], STAGE_LEN


def _sum(part: list, uid: int) -> float:
    return round(sum(_profit(t, e) for t, es in part for e in es if e["user_id"] == uid), 2)


def _snapshot(bet: dict) -> str:
    """Spielstand beim Vorschlag. Hat er sich geaendert, darf nicht mehr angenommen werden."""
    part, _ = _section(bet)
    return f"{len(part)}|{_sum(part, bet['creator_id'])}|{_sum(part, bet['opponent_id'])}"


def _check_section_open(kind: str, stage_no: int | None):
    rows = _challenge_list()
    if kind == "challenge":
        if len(rows) >= CHALLENGE_LEN:
            raise HTTPException(status_code=400, detail="Die Challenge ist schon gespielt")
        return
    current = 1
    while _complete(rows[(current - 1) * STAGE_LEN:current * STAGE_LEN], STAGE_LEN):
        current += 1
    full = len(rows[(current - 1) * STAGE_LEN:current * STAGE_LEN]) >= STAGE_LEN
    if stage_no not in ({current + 1} if full else {current, current + 1}):
        raise HTTPException(status_code=400, detail="Wetten geht nur auf die laufende oder die nächste Etappe")


def _auto_winner(bet: dict, t: dict | None) -> int | None:
    """Sieger aus den Turnierergebnissen: Nutzer-ID, 0 bei Gleichstand, None wenn noch offen."""
    a, b = bet["creator_id"], bet["opponent_id"]
    if bet["kind"] in ("stage", "challenge"):
        part, length = _section(bet)
        if not _complete(part, length):
            return None
        va, vb = _sum(part, a), _sum(part, b)
        return 0 if va == vb else (a if va > vb else b)
    if not t or bet["kind"] == "custom":
        return None
    ea, eb = _entry(t["id"], a), _entry(t["id"], b)
    if not ea or not eb:
        return None
    if bet["kind"] == "place":
        if not ea["result_position"] or not eb["result_position"]:
            return None
        va, vb = -ea["result_position"], -eb["result_position"]
    else:
        if not _has_result(ea) or not _has_result(eb):
            return None
        va, vb = _profit(t, ea), _profit(t, eb)
    return 0 if va == vb else (a if va > vb else b)


def _outcome(bet: dict, t: dict | None) -> tuple[int | None, bool]:
    """(Sieger, automatisch ermittelt)"""
    if bet["status"] != "accepted":
        return None, False
    if not _empty(bet["winner_id"]):
        return int(bet["winner_id"]), False
    w = _auto_winner(bet, t)
    return w, w is not None


def _check_open_for_bets(t: dict, uids: tuple[int, int]):
    if str(t["is_global"]).lower() != "true":
        raise HTTPException(status_code=400, detail="Sidebets gehen nur bei gemeinsamen (globalen) Turnieren")
    start = t.get("start_date")
    if start:
        try:
            # Ein Tag Spielraum wegen Zeitzonen und Turnieren über Mitternacht
            if date.fromisoformat(start) + timedelta(days=1) < date.today():
                raise HTTPException(status_code=400, detail="Das Turnier ist schon vorbei")
        except ValueError:
            pass
    if any(_has_result(_entry(t["id"], u)) for u in uids):
        raise HTTPException(status_code=400, detail="Für das Turnier ist schon ein Ergebnis eingetragen")


def _subject(bet: dict, t: dict | None) -> str:
    if bet["kind"] == "stage":
        return f"Etappe {bet['stage_no']}"
    if bet["kind"] == "challenge":
        return "100-Turniere-Challenge"
    if not bet["tournament_id"]:
        return "ohne Turnier"
    return t["name"] if t else "Gelöschtes Turnier"


def _bet_dict(bet: dict, tournaments: dict, names: dict) -> dict:
    t = tournaments.get(bet["tournament_id"])
    winner, auto = _outcome(bet, t)
    return {
        "id": bet["id"], "tournament_id": bet["tournament_id"] or None,
        "subject": _subject(bet, t), "stage_no": bet["stage_no"] or None,
        "start_date": (t["start_date"] or None) if t else None,
        "creator_id": bet["creator_id"], "creator_name": names.get(bet["creator_id"], "?"),
        "opponent_id": bet["opponent_id"], "opponent_name": names.get(bet["opponent_id"], "?"),
        "amount": float(bet["amount"] or 0), "prize": bet["prize"] or None, "kind": bet["kind"], "text": bet["text"] or None,
        "status": bet["status"],
        "winner_id": winner, "auto": auto,
        # gilt nur fuer den aktuellen Sieger, falls ein Ergebnis nachtraeglich korrigiert wird
        "paid": bool(winner) and bet["paid_to"] == winner,
        "cancel_by": bet["cancel_by"] or None,
        "claim_by": bet["claim_by"] or None,
        "claim_winner": None if _empty(bet["claim_winner"]) else int(bet["claim_winner"]),
        "created_at": bet["created_at"], "accepted_at": bet["accepted_at"] or None,
    }


def _lookup() -> tuple[dict, dict]:
    return ({t["id"]: t for t in sheets.all_rows("poker_tournaments")},
            {u["id"]: u["name"] for u in sheets.all_rows("poker_users")})


@router.get("/")
def list_bets(current_user: dict = Depends(get_current_user)):
    uid = int(current_user["id"])
    tournaments, names = _lookup()
    rows = [b for b in sheets.all_rows(TABLE) if uid in (b["creator_id"], b["opponent_id"])]
    return [_bet_dict(b, tournaments, names) for b in sorted(rows, key=lambda b: b["id"], reverse=True)]


@router.post("/")
def create_bet(req: BetCreate, current_user: dict = Depends(get_current_user)):
    uid = int(current_user["id"])
    text = (req.text or "").strip()
    prize = " ".join((req.prize or "").split())
    amount = round(req.amount or 0, 2)
    if prize and req.amount is not None:
        raise HTTPException(status_code=400, detail="Bitte entweder einen Betrag oder einen Sachpreis angeben")
    if not prize and amount <= 0:
        raise HTTPException(status_code=400, detail="Bitte einen Einsatz eingeben")
    if req.kind == "custom" and not text:
        raise HTTPException(status_code=400, detail="Bitte beschreiben, worum gewettet wird")
    with sheets.LOCK:
        if req.opponent_id == uid or not sheets.get_row("poker_users", req.opponent_id):
            raise HTTPException(status_code=400, detail="Bitte einen Gegner auswählen")
        section = req.kind in ("stage", "challenge")
        tid = None if section else req.tournament_id
        stage_no = req.stage_no if req.kind == "stage" else None
        if section:
            _check_section_open(req.kind, stage_no)
        elif tid is not None or req.kind != "custom":    # nur freie Wetten gehen ohne Turnier
            t = sheets.get_row("poker_tournaments", tid) if tid is not None else None
            if not t:
                raise HTTPException(status_code=404, detail="Turnier nicht gefunden")
            _check_open_for_bets(t, (uid, req.opponent_id))
        who = {"creator_id": uid, "opponent_id": req.opponent_id, "kind": req.kind, "stage_no": stage_no or ""}
        data = sheets.insert_row(TABLE, {
            **who, "tournament_id": tid or "", "snapshot": _snapshot(who) if section else "",
            "amount": "" if prize else amount, "prize": prize, "text": text if req.kind == "custom" else "",
            "status": "open", "created_at": datetime.utcnow().isoformat(),
        })
    return {"id": data["id"]}


def _load(bet_id: int, uid: int) -> dict:
    bet = sheets.get_row(TABLE, bet_id)
    if not bet or uid not in (bet["creator_id"], bet["opponent_id"]):
        raise HTTPException(status_code=404, detail="Wette nicht gefunden")
    return bet


def _require(cond: bool, detail: str = "Das geht bei dieser Wette gerade nicht. Bitte neu laden."):
    if not cond:
        raise HTTPException(status_code=409, detail=detail)


@router.post("/{bet_id}/claim")
def claim(bet_id: int, body: ClaimBody, current_user: dict = Depends(get_current_user)):
    """Ausgang melden. Wer den Gegner als Sieger meldet, braucht keine Bestaetigung."""
    uid = int(current_user["id"])
    with sheets.LOCK:
        bet = _load(bet_id, uid)
        t = sheets.get_row("poker_tournaments", bet["tournament_id"]) if bet["tournament_id"] else None
        _require(bet["status"] == "accepted" and _outcome(bet, t)[0] is None)
        _require(bet["kind"] not in ("stage", "challenge"), "Diese Wette entscheidet die App selbst")
        other = bet["opponent_id"] if uid == bet["creator_id"] else bet["creator_id"]
        if body.winner_id not in (0, uid, other):
            raise HTTPException(status_code=400, detail="Ungültiger Sieger")
        agreed = bet["claim_by"] == other and bet["claim_winner"] == body.winner_id
        if body.winner_id == other or agreed:
            sheets.update_row(TABLE, bet_id, {"winner_id": body.winner_id, "claim_by": "", "claim_winner": "", "cancel_by": ""})
        else:
            sheets.update_row(TABLE, bet_id, {"claim_by": uid, "claim_winner": body.winner_id})
    return {"ok": True}


@router.post("/{bet_id}/{action}")
def act(bet_id: int, action: Literal["accept", "decline", "withdraw", "cancel", "keep", "claim_reject", "paid", "unpaid"],
        current_user: dict = Depends(get_current_user)):
    uid = int(current_user["id"])
    with sheets.LOCK:
        bet = _load(bet_id, uid)
        t = sheets.get_row("poker_tournaments", bet["tournament_id"]) if bet["tournament_id"] else None
        if action in ("accept", "decline"):
            _require(bet["status"] == "open")
            if uid != bet["opponent_id"]:
                raise HTTPException(status_code=403, detail="Annehmen kann nur der Gegner")
            if action == "accept":
                if bet["kind"] in ("stage", "challenge"):
                    _check_section_open(bet["kind"], bet["stage_no"])
                    _require(_snapshot(bet) == bet["snapshot"],
                             "Seit dem Vorschlag hat sich der Spielstand geändert. Bitte neu vorschlagen.")
                elif bet["tournament_id"]:
                    if not t:
                        raise HTTPException(status_code=404, detail="Turnier nicht gefunden")
                    _check_open_for_bets(t, (bet["creator_id"], bet["opponent_id"]))
                change = {"status": "accepted", "accepted_at": datetime.utcnow().isoformat()}
            else:
                change = {"status": "declined"}
        elif action == "withdraw":
            _require(bet["status"] == "open")
            if uid != bet["creator_id"]:
                raise HTTPException(status_code=403, detail="Zurückziehen kann nur, wer die Wette vorgeschlagen hat")
            change = {"status": "withdrawn"}
        elif action in ("paid", "unpaid"):      # Einsatz erhalten: Haken setzt nur der Gewinner
            winner = _outcome(bet, t)[0]
            _require(bool(winner))
            if uid != winner:
                raise HTTPException(status_code=403, detail="Den Haken setzt, wer gewonnen hat")
            change = {"paid_to": uid if action == "paid" else ""}
        else:
            _require(bet["status"] == "accepted" and _outcome(bet, t)[0] is None)
            if action == "cancel":      # Auflösen: erster Klick fragt an, der andere bestätigt
                both = bet["cancel_by"] and bet["cancel_by"] != uid
                change = {"status": "cancelled", "cancel_by": ""} if both else {"cancel_by": uid}
            elif action == "keep":      # Anfrage zum Auflösen ablehnen oder zurücknehmen
                change = {"cancel_by": ""}
            else:                       # gemeldeten Ausgang ablehnen oder zurücknehmen
                change = {"claim_by": "", "claim_winner": ""}
        sheets.update_row(TABLE, bet_id, change)
    return {"ok": True}
