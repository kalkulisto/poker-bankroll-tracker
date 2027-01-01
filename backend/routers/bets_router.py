"""Sidebets: Wetten zwischen zwei Spielern auf ein einzelnes Turnier.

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

router = APIRouter(prefix="/bets", tags=["bets"])

TABLE = "poker_sidebets"


class BetCreate(BaseModel):
    tournament_id: int
    opponent_id: int
    amount: float = Field(gt=0, le=10000, allow_inf_nan=False)
    kind: Literal["place", "profit", "custom"] = "place"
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


def _auto_winner(bet: dict, t: dict | None) -> int | None:
    """Sieger aus den Turnierergebnissen: Nutzer-ID, 0 bei Gleichstand, None wenn noch offen."""
    if not t or bet["kind"] == "custom":
        return None
    a, b = bet["creator_id"], bet["opponent_id"]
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
        raise HTTPException(status_code=400, detail="F\u00fcr das Turnier ist schon ein Ergebnis eingetragen")


def _bet_dict(bet: dict, tournaments: dict, names: dict) -> dict:
    t = tournaments.get(bet["tournament_id"])
    winner, auto = _outcome(bet, t)
    return {
        "id": bet["id"], "tournament_id": bet["tournament_id"],
        "tournament_name": t["name"] if t else "Gel\u00f6schtes Turnier",
        "start_date": (t["start_date"] or None) if t else None,
        "creator_id": bet["creator_id"], "creator_name": names.get(bet["creator_id"], "?"),
        "opponent_id": bet["opponent_id"], "opponent_name": names.get(bet["opponent_id"], "?"),
        "amount": float(bet["amount"] or 0), "kind": bet["kind"], "text": bet["text"] or None,
        "status": bet["status"],
        "winner_id": winner, "auto": auto,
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
    amount = round(req.amount, 2)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Bitte einen Betrag eingeben")
    if req.kind == "custom" and not text:
        raise HTTPException(status_code=400, detail="Bitte beschreiben, worum gewettet wird")
    with sheets.LOCK:
        if req.opponent_id == uid or not sheets.get_row("poker_users", req.opponent_id):
            raise HTTPException(status_code=400, detail="Bitte einen Gegner ausw\u00e4hlen")
        t = sheets.get_row("poker_tournaments", req.tournament_id)
        if not t:
            raise HTTPException(status_code=404, detail="Turnier nicht gefunden")
        _check_open_for_bets(t, (uid, req.opponent_id))
        data = sheets.insert_row(TABLE, {
            "tournament_id": req.tournament_id, "creator_id": uid, "opponent_id": req.opponent_id,
            "amount": amount, "kind": req.kind, "text": text if req.kind == "custom" else "",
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
        t = sheets.get_row("poker_tournaments", bet["tournament_id"])
        _require(bet["status"] == "accepted" and _outcome(bet, t)[0] is None)
        other = bet["opponent_id"] if uid == bet["creator_id"] else bet["creator_id"]
        if body.winner_id not in (0, uid, other):
            raise HTTPException(status_code=400, detail="Ung\u00fcltiger Sieger")
        agreed = bet["claim_by"] == other and bet["claim_winner"] == body.winner_id
        if body.winner_id == other or agreed:
            sheets.update_row(TABLE, bet_id, {"winner_id": body.winner_id, "claim_by": "", "claim_winner": "", "cancel_by": ""})
        else:
            sheets.update_row(TABLE, bet_id, {"claim_by": uid, "claim_winner": body.winner_id})
    return {"ok": True}


@router.post("/{bet_id}/{action}")
def act(bet_id: int, action: Literal["accept", "decline", "withdraw", "cancel", "keep", "claim_reject"],
        current_user: dict = Depends(get_current_user)):
    uid = int(current_user["id"])
    with sheets.LOCK:
        bet = _load(bet_id, uid)
        t = sheets.get_row("poker_tournaments", bet["tournament_id"])
        if action in ("accept", "decline"):
            _require(bet["status"] == "open")
            if uid != bet["opponent_id"]:
                raise HTTPException(status_code=403, detail="Annehmen kann nur der Gegner")
            if action == "accept":
                if not t:
                    raise HTTPException(status_code=404, detail="Turnier nicht gefunden")
                _check_open_for_bets(t, (bet["creator_id"], bet["opponent_id"]))
                change = {"status": "accepted", "accepted_at": datetime.utcnow().isoformat()}
            else:
                change = {"status": "declined"}
        elif action == "withdraw":
            _require(bet["status"] == "open")
            if uid != bet["creator_id"]:
                raise HTTPException(status_code=403, detail="Zur\u00fcckziehen kann nur, wer die Wette vorgeschlagen hat")
            change = {"status": "withdrawn"}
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
