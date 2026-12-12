"""推播與異常監控（第四章 4.2.2.1 接收異常示警推播）。

異常偵測控制器：統計待確認筆數()、發送管理者推播()
- 待確認品項 = 信心分數 < 門檻（預設 0.75）且尚未人工審核（audit_status = 'pending'）
- 達門檻（預設 15 筆）時寫入 alert_logs；冷卻時間內不重複示警
- 若已安裝 firebase-admin 並設定 FIREBASE_CREDENTIALS_JSON（服務帳戶金鑰 JSON 內容），
  會以 Firebase Cloud Messaging HTTP v1 推播給已開啟通知且有 fcm_token 的系統管理者；
  未設定時僅記錄於 alert_logs（舊版 FCM legacy API 已於 2024 年停用，故不使用）。
"""
import json
import logging
import os
from typing import Any, Dict, List

from carbon_moenv_service import load_estimation_config
from db import try_get_db_connection

logger = logging.getLogger("carbon.alert")


def _alert_settings() -> Dict[str, Any]:
    cfg = load_estimation_config().get("alert") or {}
    return {
        "pending_threshold": int(cfg.get("pending_threshold", 15)),
        "cooldown_hours": float(cfg.get("cooldown_hours", 6)),
    }


_FIREBASE_APP = None


def _firebase_messaging():
    global _FIREBASE_APP
    raw = os.getenv("FIREBASE_CREDENTIALS_JSON")
    if not raw:
        return None
    try:
        import firebase_admin
        from firebase_admin import credentials, messaging
    except ImportError:
        logger.warning("已設定 FIREBASE_CREDENTIALS_JSON 但未安裝 firebase-admin")
        return None
    if _FIREBASE_APP is None:
        _FIREBASE_APP = firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
    return messaging


def _send_fcm(tokens: List[str], title: str, body: str) -> str:
    if not tokens:
        return "logged"
    try:
        messaging = _firebase_messaging()
        if messaging is None:
            return "logged"
        msg = messaging.MulticastMessage(
            tokens=tokens,
            notification=messaging.Notification(title=title, body=body),
            data={"link": "/admin/review?status=pending"},
        )
        resp = messaging.send_each_for_multicast(msg)
        return "sent" if resp.success_count > 0 else "failed"
    except Exception as exc:
        logger.warning("FCM 推播失敗：%s", exc)
        return "failed"


def count_pending() -> int:
    conn = try_get_db_connection()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM carbon_records WHERE audit_status='pending'")
            return int((cur.fetchone() or {}).get("c") or 0)
    finally:
        conn.close()


def check_low_confidence_alert(force: bool = False) -> Dict[str, Any]:
    """在每次新增發票／餐點後呼叫；也提供管理者手動觸發。失敗不影響主流程。"""
    settings = _alert_settings()
    conn = try_get_db_connection()
    if conn is None:
        return {"alerted": False, "reason": "資料庫無法連線"}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM carbon_records WHERE audit_status='pending'")
            pending = int((cur.fetchone() or {}).get("c") or 0)
            if pending == 0:
                return {"alerted": False, "pending_count": 0, "reason": "目前沒有待確認品項"}
            if pending < settings["pending_threshold"] and not force:
                return {"alerted": False, "pending_count": pending}

            cur.execute(
                "SELECT created_at FROM alert_logs WHERE alert_type='low_confidence' "
                "AND created_at >= NOW() - INTERVAL %s HOUR ORDER BY created_at DESC LIMIT 1",
                (settings["cooldown_hours"],),
            )
            if cur.fetchone() and not force:
                return {"alerted": False, "pending_count": pending, "reason": "冷卻時間內"}

            cur.execute(
                "SELECT fcm_token FROM users WHERE role='admin' AND notify_enabled=1 "
                "AND fcm_token IS NOT NULL AND fcm_token<>''"
            )
            tokens = [r["fcm_token"] for r in cur.fetchall()]
            message = f"待確認低信心品項已達 {pending} 筆，可至審核頁批次確認"
            status = _send_fcm(tokens, "碳排推估異常示警", message)
            cur.execute(
                "INSERT INTO alert_logs (alert_type, message, pending_count, push_status) VALUES (%s,%s,%s,%s)",
                ("low_confidence", message, pending, status),
            )
        conn.commit()
        return {"alerted": True, "pending_count": pending, "push_status": status, "message": message}
    except Exception as exc:
        logger.warning("異常示警檢查失敗：%s", exc)
        return {"alerted": False, "reason": str(exc)}
    finally:
        conn.close()
