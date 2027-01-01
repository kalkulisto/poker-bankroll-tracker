from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from datetime import date, datetime
import sheets
from auth import get_current_user

router = APIRouter(prefix="/tournaments", tags=["tournaments"])


class TournamentCreate(BaseModel):
    name: str
    series: Optional[str] = None
    location: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    buy_in: Optional[float] = None
    game_type: str = "NL Hold'em"
    is_global: bool = False
    field_size: Optional[int] = None
    tournament_type: Optional[str] = "Live"  # Live / Online
    challenge_eligible: bool = True


class EntryUpsert(BaseModel):
    result_position: Optional[int] = None
    prize_money: float = 0.0
    reentries: int = 0
    notes: Optional[str] = None


def is_admin(user: dict) -> bool:
    return str(user.get("is_admin", "")).lower() == "true"


def owns(t: dict, user: dict) -> bool:
    return t.get("created_by") not in ("", None) and int(t["created_by"]) == int(user["id"])


def t_dict(t: dict, entry: dict | None = None, user_names: dict | None = None) -> dict:
    if user_names is None:
        user_names = {str(u["id"]): u["name"] for u in sheets.all_rows("poker_users")}
    creator_name = user_names.get(str(t["created_by"]))
    return {
        "id": int(t["id"]),
        "name": t["name"],
        "series": t["series"] or None,
        "location": t["location"] or None,
        "start_date": t["start_date"] or None,
        "end_date": t["end_date"] or None,
        "buy_in": float(t["buy_in"]) if t["buy_in"] else None,
        "game_type": t["game_type"],
        "is_global": str(t["is_global"]).lower() == "true",
        "field_size": int(t["field_size"]) if t.get("field_size") else None,
        "tournament_type": t.get("tournament_type") or "Live",
        "challenge_eligible": str(t.get("challenge_eligible", "True")).lower() != "false",
        "created_by_name": creator_name or "System",
        "entry": {
            "id": int(entry["id"]),
            "result_position": int(entry["result_position"]) if entry["result_position"] else None,
            "prize_money": float(entry["prize_money"]) if entry["prize_money"] else 0.0,
            "reentries": int(entry["reentries"]) if entry.get("reentries") else 0,
            "notes": entry["notes"] or None,
        } if entry else None,
    }


@router.get("/")
def get_tournaments(current_user: dict = Depends(get_current_user)):
    uid = int(current_user["id"])
    tournaments = sheets.all_rows("poker_tournaments")
    my_entries = {e["tournament_id"]: e for e in reversed(sheets.all_rows("poker_entries"))
                  if e["user_id"] == uid}
    user_names = {str(u["id"]): u["name"] for u in sheets.all_rows("poker_users")}

    result = []
    for t in tournaments:
        is_global = str(t["is_global"]).lower() == "true"
        created_by = int(t["created_by"]) if t["created_by"] != "" else None
        if not is_global and created_by != uid:
            continue
        result.append(t_dict(t, my_entries.get(t["id"]), user_names))

    # Neuestes Turnier zuerst; Turniere ohne Datum stehen ganz oben
    return sorted(result, key=lambda x: x["start_date"] or "9999", reverse=True)


@router.post("/")
def create_tournament(req: TournamentCreate, current_user: dict = Depends(get_current_user)):
    if req.is_global and str(current_user.get("is_admin", "")).lower() != "true":
        raise HTTPException(status_code=403, detail="Nur Admins können globale Turniere anlegen")
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Bitte einen Turniernamen eingeben")
    data = {
        "name": req.name.strip(), "series": req.series or "",
        "location": req.location or "", "start_date": str(req.start_date) if req.start_date else "",
        "end_date": str(req.end_date) if req.end_date else "",
        "buy_in": req.buy_in or "", "game_type": req.game_type,
        "is_global": str(req.is_global), "created_by": int(current_user["id"]),
        "field_size": req.field_size or "",
        "tournament_type": req.tournament_type or "Live",
        "challenge_eligible": str(req.challenge_eligible),
        "created_at": datetime.utcnow().isoformat()
    }
    data = sheets.insert_row("poker_tournaments", data)
    return t_dict(data)


@router.put("/{tournament_id}")
def update_tournament(tournament_id: int, req: TournamentCreate, current_user: dict = Depends(get_current_user)):
    t = sheets.get_row("poker_tournaments", tournament_id)
    if not t:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    if not owns(t, current_user) and not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
    if req.is_global and str(current_user.get("is_admin", "")).lower() != "true":
        raise HTTPException(status_code=403, detail="Nur Admins können global setzen")
    data = {
        "name": req.name, "series": req.series or "", "location": req.location or "",
        "start_date": str(req.start_date) if req.start_date else "",
        "end_date": str(req.end_date) if req.end_date else "",
        "buy_in": req.buy_in or "", "game_type": req.game_type, "is_global": str(req.is_global),
        "field_size": req.field_size or "",
        "tournament_type": req.tournament_type or "Live",
        "challenge_eligible": str(req.challenge_eligible),
    }
    sheets.update_row("poker_tournaments", tournament_id, data)
    return t_dict({**t, **data})


@router.delete("/{tournament_id}")
def delete_tournament(tournament_id: int, current_user: dict = Depends(get_current_user)):
    t = sheets.get_row("poker_tournaments", tournament_id)
    if not t:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    if not owns(t, current_user) and not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
    with sheets.LOCK:
        if any(b["tournament_id"] == tournament_id and b["status"] == "accepted"
               for b in sheets.all_rows("poker_sidebets")):
            raise HTTPException(status_code=409, detail="Zu diesem Turnier gibt es einen Sidebet-Vertrag, deshalb kann es nicht gelöscht werden.")
        sheets.delete_row("poker_tournaments", tournament_id)
        sheets.delete_where("poker_sidebets", lambda b: b["tournament_id"] == tournament_id)
        sheets.delete_where("poker_entries", lambda e: e["tournament_id"] == tournament_id)
    return {"ok": True}


@router.put("/{tournament_id}/entry")
def upsert_entry(tournament_id: int, req: EntryUpsert, current_user: dict = Depends(get_current_user)):
    t = sheets.get_row("poker_tournaments", tournament_id)
    if not t:
        raise HTTPException(status_code=404, detail="Turnier nicht gefunden")
    uid = int(current_user["id"])
    if req.reentries < 0 or req.prize_money < 0:
        raise HTTPException(status_code=400, detail="Reentries und Preisgeld d\u00fcrfen nicht negativ sein")
    fields = {
        "result_position": req.result_position or "",
        "prize_money": req.prize_money,
        "reentries": req.reentries,
        "notes": req.notes or "",
    }
    with sheets.LOCK:
        entries = sheets.all_rows("poker_entries")
        existing = next((e for e in entries if e["tournament_id"] == tournament_id and e["user_id"] == uid), None)
        if existing:
            sheets.update_row("poker_entries", existing["id"], fields)
            eid = existing["id"]
        else:
            data = sheets.insert_row("poker_entries", {
                "user_id": uid, "tournament_id": tournament_id, **fields,
                "created_at": datetime.utcnow().isoformat()
            })
            eid = data["id"]
    return {"id": eid, "result_position": req.result_position,
            "prize_money": req.prize_money, "reentries": req.reentries}


@router.delete("/{tournament_id}/entry")
def delete_entry(tournament_id: int, current_user: dict = Depends(get_current_user)):
    uid = int(current_user["id"])
    sheets.delete_where("poker_entries",
                        lambda e: e["tournament_id"] == tournament_id and e["user_id"] == uid)
    return {"ok": True}
