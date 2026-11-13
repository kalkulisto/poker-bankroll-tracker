from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from datetime import datetime
import sheets
from auth import (hash_pin, verify_pin, create_token, get_current_user, require_admin,
                  login_locked_for, register_login)

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    name: str
    pin: str


class CreateUserRequest(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    pin: str = Field(min_length=4, max_length=12)
    is_admin: bool = False


class ChangePinRequest(BaseModel):
    new_pin: str = Field(min_length=4, max_length=12)


def user_dict(u: dict) -> dict:
    return {
        "id": int(u["id"]),
        "name": u["name"],
        "is_admin": str(u.get("is_admin", "")).lower() == "true",
        "pin_changed": str(u.get("pin_changed", "")).lower() == "true",
    }


@router.get("/users")
def list_users():
    return [{"id": int(u["id"]), "name": u["name"], "is_admin": str(u["is_admin"]).lower() == "true"}
            for u in sheets.all_rows("poker_users")]


@router.post("/login")
def login(req: LoginRequest):
    locked = login_locked_for(req.name)
    if locked:
        raise HTTPException(status_code=429,
                            detail=f"Zu viele Fehlversuche. Bitte in {locked // 60 + 1} Minuten nochmal versuchen.")
    users = sheets.all_rows("poker_users")
    user = next((u for u in users if u["name"] == req.name), None)
    if not user or not verify_pin(req.pin, user["pin_hash"]):
        register_login(req.name, False)
        raise HTTPException(status_code=401, detail="Falscher Name oder PIN")
    register_login(req.name, True)
    return {"token": create_token(int(user["id"])), "user": user_dict(user)}


@router.get("/me")
def me(current_user: dict = Depends(get_current_user)):
    return user_dict(current_user)


@router.post("/users")
def create_user(req: CreateUserRequest, admin: dict = Depends(require_admin)):
    name = req.name.strip()
    with sheets.LOCK:
        users = sheets.all_rows("poker_users")
        if any(u["name"] == name for u in users):
            raise HTTPException(status_code=400, detail="Name bereits vergeben")
        data = sheets.insert_row("poker_users", {
            "name": name, "pin_hash": hash_pin(req.pin),
            "is_admin": str(req.is_admin), "pin_changed": "False",
            "created_at": datetime.utcnow().isoformat()
        })
    return {"id": data["id"], "name": name, "is_admin": req.is_admin}


@router.put("/users/{user_id}/pin")
def change_pin(user_id: int, body: ChangePinRequest, current_user: dict = Depends(get_current_user)):
    if int(current_user["id"]) != user_id and str(current_user.get("is_admin", "")).lower() != "true":
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
    if not sheets.update_row("poker_users", user_id, {
        "pin_hash": hash_pin(body.new_pin),
        "pin_changed": "True"
    }):
        raise HTTPException(status_code=404, detail="Benutzer nicht gefunden")
    return {"ok": True}
