"""會員功能（第四章 4.1.1.1 / 4.1.2.1）。

- 註冊會員：檢查格式是否正確()、檢查手機號碼是否重複()、加密密碼()、儲存會員資料()
- 登入：比對密碼雜湊()、簽發 JWT Token()
- 綁定載具條碼：檢查條碼格式()、檢查條碼是否重複()、更新載具條碼()
- 更新個人資料、推播設定（fcm_token / notify_enabled）
"""
from typing import Any, Dict, Optional

import pymysql
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import (
    CARRIER_PATTERN,
    PASSWORD_PATTERN,
    PHONE_PATTERN,
    admin_phones,
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from db import db_cursor

router = APIRouter(prefix="/api", tags=["會員功能"])


class RegisterRequest(BaseModel):
    phone: str = Field(..., description="手機號碼（09 開頭 10 碼）")
    password: str = Field(..., description="密碼（6～20 碼英數字）")
    nickname: str = Field(..., description="暱稱（1～20 字）")
    # 舊版前端會送 role，為相容保留欄位但一律忽略，避免使用者自行註冊成管理者
    role: Optional[str] = Field(default=None, description="已停用，伺服器一律設為一般民眾")


class LoginRequest(BaseModel):
    phone: str
    password: str


class ProfileUpdateRequest(BaseModel):
    nickname: str = Field(..., description="暱稱（1～20 字）")


class CarrierRequest(BaseModel):
    carrier_barcode: str = Field(..., description="手機條碼，/ 開頭共 8 碼")


class NotifyRequest(BaseModel):
    fcm_token: Optional[str] = Field(default=None, max_length=255)
    notify_enabled: Optional[bool] = None


def _clean_nickname(raw: str) -> str:
    nickname = (raw or "").strip()
    if not 1 <= len(nickname) <= 20:
        raise HTTPException(status_code=400, detail="暱稱需為 1～20 個字元")
    return nickname


def _public_user(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "phone": row["phone"],
        "nickname": row["nickname"],
        "role": row.get("role") or "general",
        "carrier_barcode": row.get("carrier_barcode"),
        "notify_enabled": bool(row.get("notify_enabled", 1)),
    }


@router.post("/register")
def register_user(req: RegisterRequest) -> Dict[str, Any]:
    phone = req.phone.strip()
    if not PHONE_PATTERN.fullmatch(phone):
        raise HTTPException(status_code=400, detail="手機號碼格式錯誤，需為 09 開頭之 10 碼數字")
    if not PASSWORD_PATTERN.fullmatch(req.password):
        raise HTTPException(status_code=400, detail="密碼需為 6～20 碼英文字母或數字")
    nickname = _clean_nickname(req.nickname)

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT 1 FROM users WHERE phone = %s", (phone,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="此手機號碼已被註冊過！")
        role = "admin" if phone in admin_phones() else "general"
        try:
            cur.execute(
                "INSERT INTO users (phone, password, nickname, role) VALUES (%s, %s, %s, %s)",
                (phone, hash_password(req.password), nickname, role),
            )
        except pymysql.err.IntegrityError:
            raise HTTPException(status_code=400, detail="此手機號碼已被註冊過！")

    return {
        "status": "success",
        "message": "註冊成功，請使用手機號碼登入",
        "data": {"phone": phone, "nickname": nickname, "role": role},
    }


@router.post("/login")
def login_user(req: LoginRequest) -> Dict[str, Any]:
    phone = req.phone.strip()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM users WHERE phone = %s", (phone,))
        user = cur.fetchone()
        # 帳號不存在與密碼錯誤回傳相同訊息，避免被用來探測哪些手機號碼已註冊
        if not user or not verify_password(req.password, user["password"]):
            raise HTTPException(status_code=400, detail="手機號碼或密碼錯誤")
        role = user.get("role") or "general"
        if phone in admin_phones() and role != "admin":
            role = "admin"
            cur.execute("UPDATE users SET role='admin' WHERE phone=%s", (phone,))

    user["role"] = role
    return {
        "status": "success",
        "message": "登入成功！",
        "token": create_access_token(phone, role),
        "token_type": "bearer",
        "nickname": user["nickname"],
        "role": role,
        "user": _public_user(user),
    }


@router.get("/users/me")
def get_me(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"status": "success", "data": _public_user(user)}


@router.put("/users/me")
def update_profile(
    req: ProfileUpdateRequest, user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    nickname = _clean_nickname(req.nickname)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE users SET nickname=%s WHERE phone=%s", (nickname, user["phone"]))
    return {"status": "success", "message": "個人資料已更新", "data": {**_public_user(user), "nickname": nickname}}


@router.put("/users/me/carrier")
def bind_carrier(req: CarrierRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    barcode = req.carrier_barcode.strip().upper()
    if not CARRIER_PATTERN.fullmatch(barcode):
        raise HTTPException(
            status_code=400,
            detail="載具條碼格式錯誤：需以 / 開頭，後接 7 碼大寫英數字或 + - . 符號",
        )
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT phone FROM users WHERE carrier_barcode=%s AND phone<>%s",
            (barcode, user["phone"]),
        )
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="此載具條碼已被其他帳號綁定")
        cur.execute("UPDATE users SET carrier_barcode=%s WHERE phone=%s", (barcode, user["phone"]))
    return {"status": "success", "message": f"載具條碼綁定成功：{barcode}", "data": {"carrier_barcode": barcode}}


@router.delete("/users/me/carrier")
def unbind_carrier(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE users SET carrier_barcode=NULL WHERE phone=%s", (user["phone"],))
    return {"status": "success", "message": "已解除載具條碼綁定"}


@router.put("/users/me/notify")
def update_notify(req: NotifyRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    sets, params = [], []
    if req.fcm_token is not None:
        sets.append("fcm_token=%s")
        params.append(req.fcm_token.strip() or None)
    if req.notify_enabled is not None:
        sets.append("notify_enabled=%s")
        params.append(1 if req.notify_enabled else 0)
    if not sets:
        raise HTTPException(status_code=400, detail="沒有要更新的推播設定")
    params.append(user["phone"])
    with db_cursor(commit=True) as cur:
        cur.execute(f"UPDATE users SET {', '.join(sets)} WHERE phone=%s", tuple(params))
    return {"status": "success", "message": "推播設定已更新"}
