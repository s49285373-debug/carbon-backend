"""會員驗證（第四章 4.1.2.1.1 APP 會員註冊與登入：加密密碼()、比對密碼雜湊()、簽發 JWT Token()）。"""
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from db import db_cursor

logger = logging.getLogger("carbon.auth")

JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "72"))

_JWT_SECRET = os.getenv("JWT_SECRET")
if not _JWT_SECRET:
    _JWT_SECRET = secrets.token_urlsafe(48)
    logger.warning("未設定 JWT_SECRET，已產生暫時金鑰；伺服器重啟後所有使用者需重新登入。")

# 資料詞彙規則（表 4-1-2-1-1-2-2、表 4-1-2-1-2-2-1）
PHONE_PATTERN = re.compile(r"^09\d{8}$")
PASSWORD_PATTERN = re.compile(r"^[A-Za-z0-9]{6,20}$")
CARRIER_PATTERN = re.compile(r"^/[0-9A-Z+\-.]{7}$")


def admin_phones() -> set:
    raw = os.getenv("ADMIN_PHONES", "")
    return {p.strip() for p in raw.split(",") if p.strip()}


def hash_password(raw: str) -> str:
    return bcrypt.hashpw(raw.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(raw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(raw.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(phone: str, role: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": phone,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=JWT_EXPIRE_HOURS)).timestamp()),
    }
    return jwt.encode(payload, _JWT_SECRET, algorithm=JWT_ALGORITHM)


_bearer = HTTPBearer(auto_error=False)


def get_current_user(
    cred: HTTPAuthorizationCredentials = Depends(_bearer),
) -> Dict[str, Any]:
    if cred is None or not cred.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="請先登入")
    try:
        payload = jwt.decode(cred.credentials, _JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="登入已逾時，請重新登入")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="登入憑證無效，請重新登入")

    phone = str(payload.get("sub") or "")
    with db_cursor() as cur:
        cur.execute(
            "SELECT id, phone, nickname, role, carrier_barcode, notify_enabled "
            "FROM users WHERE phone = %s",
            (phone,),
        )
        user = cur.fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="帳號不存在，請重新登入")
    return user


def require_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="此功能僅限系統管理者使用")
    return user
