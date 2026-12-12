"""一般民眾推播：每週高碳排提醒（第四章 表 4-3-3-1 一般民眾 APP 端類別表）。

推播監控控制器：每週碳排門檻值；檢查每週高碳排()、發送推播警示()
APP 推播通知 UI：推播標題、推播內容、通知開關；接收推播()、開啟減碳建議頁()

- 每次新增發票或餐點後，檢查該消費日期所在的那一週（週一至週日）總碳排
- 超過門檻（carbon_estimation_config.json 的 weekly_alert.threshold_kg）且使用者開啟通知時，
  建立一則站內通知；同一週只提醒一次
- 若使用者 APP 已回傳 fcm_token，且後端設定了 Firebase，會同時送出手機推播
"""
from datetime import date, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

from alert_service import _send_fcm
from auth import get_current_user
from carbon_moenv_service import load_estimation_config
from db import db_cursor, try_get_db_connection

router = APIRouter(prefix="/api/notifications", tags=["推播通知"])

ADVICE_LINK = "/advice"


def weekly_threshold_kg() -> float:
    try:
        return float((load_estimation_config().get("weekly_alert") or {}).get("threshold_kg", 15))
    except (TypeError, ValueError):
        return 15.0


def week_range(d: date):
    start = d - timedelta(days=d.weekday())
    return start, start + timedelta(days=6)


def check_weekly_high_carbon(phone: str, on_date: Optional[date] = None) -> Dict[str, Any]:
    """檢查每週高碳排()：失敗不影響發票／餐點的儲存。"""
    on_date = on_date or date.today()
    start, end = week_range(on_date)
    threshold = weekly_threshold_kg()
    conn = try_get_db_connection()
    if conn is None:
        return {"notified": False, "reason": "資料庫無法連線"}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT notify_enabled, fcm_token FROM users WHERE phone=%s", (phone,))
            user = cur.fetchone()
            if not user:
                return {"notified": False, "reason": "找不到使用者"}
            cur.execute(
                "SELECT COALESCE(SUM(total_carbon),0) AS kg FROM carbon_records "
                "WHERE phone=%s AND record_date BETWEEN %s AND %s",
                (phone, start, end),
            )
            week_kg = round(float((cur.fetchone() or {}).get("kg") or 0), 2)
            result = {"week_start": start.isoformat(), "week_end": end.isoformat(),
                      "week_carbon_kg": week_kg, "threshold_kg": threshold}
            if week_kg <= threshold:
                return {**result, "notified": False, "reason": "未超過每週門檻"}
            if not user.get("notify_enabled"):
                return {**result, "notified": False, "reason": "使用者已關閉通知"}

            title = "本週碳排偏高"
            message = (
                f"{start.month}/{start.day}–{end.month}/{end.day} 這週消費碳排已達 {week_kg} kg CO₂e，"
                f"超過每週門檻 {threshold:g} kg，點此查看低碳替代建議"
            )
            cur.execute(
                "INSERT IGNORE INTO user_notifications (phone, notify_type, title, message, link, "
                "period_key, carbon_kg, threshold_kg) VALUES (%s,'weekly_high_carbon',%s,%s,%s,%s,%s,%s)",
                (phone, title, message, ADVICE_LINK, start.isoformat(), week_kg, threshold),
            )
            if cur.rowcount == 0:
                return {**result, "notified": False, "reason": "本週已提醒過"}
            notify_id = cur.lastrowid
            token = (user.get("fcm_token") or "").strip()
            status = _send_fcm([token], title, message) if token else "in_app"
            if status == "logged":
                status = "in_app"
            cur.execute("UPDATE user_notifications SET push_status=%s WHERE id=%s", (status, notify_id))
        conn.commit()
        return {**result, "notified": True, "push_status": status}
    except Exception as exc:
        return {"notified": False, "reason": str(exc)}
    finally:
        conn.close()


def _serialize(n: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": n["id"],
        "type": n["notify_type"],
        "title": n["title"],
        "message": n["message"],
        "link": n.get("link"),
        "week_start": n["period_key"],
        "carbon_kg": float(n["carbon_kg"]),
        "threshold_kg": float(n["threshold_kg"]),
        "is_read": bool(n["is_read"]),
        "created_at": n["created_at"].isoformat(sep=" ") if n.get("created_at") else None,
    }


@router.get("")
def list_notifications(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """接收推播()：列出站內通知與未讀數。"""
    with db_cursor() as cur:
        cur.execute(
            "SELECT * FROM user_notifications WHERE phone=%s ORDER BY created_at DESC, id DESC LIMIT 50",
            (user["phone"],),
        )
        rows = cur.fetchall()
    start, end = week_range(date.today())
    return {
        "status": "success",
        "unread_count": sum(1 for r in rows if not r["is_read"]),
        "notify_enabled": bool(user.get("notify_enabled", 1)),
        "weekly_threshold_kg": weekly_threshold_kg(),
        "data": [_serialize(r) for r in rows],
    }


@router.post("/{notify_id}/read")
def mark_read(notify_id: int, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """開啟減碳建議頁()前先標示已讀，回傳要開啟的頁面。"""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT link FROM user_notifications WHERE id=%s AND phone=%s", (notify_id, user["phone"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="找不到該則通知")
        cur.execute("UPDATE user_notifications SET is_read=1 WHERE id=%s", (notify_id,))
    return {"status": "success", "link": row.get("link") or ADVICE_LINK}


@router.post("/read-all")
def mark_all_read(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE user_notifications SET is_read=1 WHERE phone=%s AND is_read=0", (user["phone"],))
    return {"status": "success"}
