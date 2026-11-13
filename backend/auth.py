import hashlib
import hmac
import os
import time
from datetime import datetime, timedelta
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import sheets

SECRET_KEY = os.getenv("SECRET_KEY", "poker-tracker-dev-secret-change-in-prod")
ALGORITHM = "HS256"
TOKEN_EXPIRE_DAYS = 30

security = HTTPBearer()


def hash_pin(pin: str) -> str:
    return hashlib.sha256(pin.encode()).hexdigest()


def verify_pin(pin: str, pin_hash: str) -> bool:
    return hmac.compare_digest(hash_pin(pin), str(pin_hash))


# ── Schutz gegen PIN-Raten: nach MAX_FAILS Fehlversuchen LOCK_SECONDS Sperre ──
MAX_FAILS = 5
LOCK_SECONDS = 300
_fails: dict[str, list] = {}   # name -> [anzahl, gesperrt_bis]


def login_locked_for(name: str) -> int:
    """Sekunden, die der Login fuer diesen Namen noch gesperrt ist (0 = frei)."""
    entry = _fails.get(name)
    if not entry:
        return 0
    return max(0, int(entry[1] - time.time()))


def register_login(name: str, ok: bool):
    if ok:
        _fails.pop(name, None)
        return
    entry = _fails.setdefault(name, [0, 0.0])
    entry[0] += 1
    if entry[0] >= MAX_FAILS:
        entry[0] = 0
        entry[1] = time.time() + LOCK_SECONDS


def create_token(user_id: int) -> str:
    expire = datetime.utcnow() + timedelta(days=TOKEN_EXPIRE_DAYS)
    return jwt.encode({"sub": str(user_id), "exp": expire}, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Ungültiges Token")

    user = sheets.get_row("poker_users", user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Benutzer nicht gefunden")
    return user


def require_admin(current_user: dict = Depends(get_current_user)) -> dict:
    if str(current_user.get("is_admin", "")).lower() not in ("true", "1"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin-Rechte erforderlich")
    return current_user
