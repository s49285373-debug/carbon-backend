"""數據呈現（一般民眾）：第四章 4.1.1.1.3 選擇查看碳排時間區段、4.1.1.2 查看碳帳本／碳排明細／低碳替代建議。

- 時間查詢控制物件：檢核時間區間()、查詢時段碳排資料()
- 統計控制物件：統計類別佔比()、統計週別碳排()、統計碳排趨勢()；換算：換算用電度數()
- 查詢控制物件：查詢發票明細()、查詢係數來源()（一般民眾只能查看；修正係數由管理者於 4.2.1.1 審核）
- 偵測／建議控制物件：彙整高碳排品項()、比對替代商品()、計算預估減碳量()
"""
import re
from collections import OrderedDict, defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ai_carbon_aligner import compute_with_factor
from auth import get_current_user
from carbon_moenv_service import (
    get_all_emission_factors,
    get_electricity_factor,
    load_estimation_config,
    to_display_category,
)
from carbon_record_service import confidence_threshold, refresh_parent_totals, serialize_record, validate_range
from db import db_cursor

router = APIRouter(prefix="/api", tags=["數據呈現"])

DISPLAY_CATEGORIES = ("食品飲料", "日用品", "包裝耗材")


def _query_records(phone: str, start: Optional[date], end: Optional[date]) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM carbon_records WHERE phone=%s"
    params: List[Any] = [phone]
    if start:
        sql += " AND record_date >= %s"
        params.append(start)
    if end:
        sql += " AND record_date <= %s"
        params.append(end)
    sql += " ORDER BY record_date DESC, id DESC"
    with db_cursor() as cur:
        cur.execute(sql, tuple(params))
        return cur.fetchall()


def _parent_counts(phone: str, start: Optional[date], end: Optional[date]) -> Dict[str, int]:
    counts = {}
    for table, col in (("invoices", "purchase_date"), ("meal_records", "meal_date")):
        sql = f"SELECT COUNT(*) AS c FROM {table} WHERE phone=%s"
        params: List[Any] = [phone]
        if start:
            sql += f" AND {col} >= %s"
            params.append(start.strftime("%Y/%m/%d"))
        if end:
            sql += f" AND {col} <= %s"
            params.append(end.strftime("%Y/%m/%d"))
        with db_cursor() as cur:
            cur.execute(sql, tuple(params))
            counts[table] = int((cur.fetchone() or {}).get("c") or 0)
    return {"invoice_count": counts["invoices"], "meal_count": counts["meal_records"]}


def _weekly_series(records: List[Dict[str, Any]], start: Optional[date], end: Optional[date]) -> List[Dict[str, Any]]:
    """以起始日起每 7 天為一週加總（舊版以「當月第幾天」分週，跨月區間會把不同月份混在同一週）。"""
    if not records:
        return []
    dates = [r["record_date"] for r in records]
    s = start or min(dates)
    e = end or max(dates)
    weeks: "OrderedDict[int, Dict[str, Any]]" = OrderedDict()
    n_weeks = (e - s).days // 7 + 1
    for i in range(n_weeks):
        ws = s + timedelta(days=7 * i)
        we = min(ws + timedelta(days=6), e)
        weeks[i] = {"label": f"第{i + 1}週", "start": ws.isoformat(), "end": we.isoformat(), "kg": 0.0}
    for r in records:
        idx = (r["record_date"] - s).days // 7
        if idx in weeks:
            weeks[idx]["kg"] += float(r["total_carbon"] or 0)
    return [{**w, "kg": round(w["kg"], 4)} for w in weeks.values()]


@router.get("/ledger")
def get_ledger(
    start_date: Optional[str] = Query(default=None, description="起始時間 YYYY-MM-DD"),
    end_date: Optional[str] = Query(default=None, description="結束時間 YYYY-MM-DD"),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    start, end = validate_range(start_date, end_date)
    records = _query_records(user["phone"], start, end)
    threshold = confidence_threshold()
    high_kg = float(load_estimation_config().get("high_carbon_item_kg", 0.5))
    elec_factor = get_electricity_factor()

    total = sum(float(r["total_carbon"] or 0) for r in records)
    hidden = sum(float(r["hidden_carbon"] or 0) for r in records)
    direct = sum(float(r["direct_carbon"] or 0) for r in records)

    by_cat = {c: 0.0 for c in DISPLAY_CATEGORIES}
    for r in records:
        cat = r.get("display_category") if r.get("display_category") in by_cat else "日用品"
        by_cat[cat] += float(r["total_carbon"] or 0)
    category_breakdown = [
        {"name": c, "kg": round(v, 4), "percent": round(v / total * 100, 1) if total > 0 else 0.0}
        for c, v in by_cat.items()
    ]

    daily: Dict[str, float] = defaultdict(float)
    for r in records:
        daily[r["record_date"].isoformat()] += float(r["total_carbon"] or 0)

    high_count = sum(1 for r in records if float(r["total_carbon"] or 0) >= high_kg)
    estimated = sum(1 for r in records if r["is_estimated"] or float(r["confidence"] or 0) < threshold)

    return {
        "status": "success",
        "data": {
            "range": {"start_date": start.isoformat() if start else None, "end_date": end.isoformat() if end else None},
            "summary": {
                "total_carbon_kg": round(total, 4),
                "direct_carbon_kg": round(direct, 4),
                "hidden_carbon_kg": round(hidden, 4),
                "record_count": len(records),
                "estimated_count": estimated,
                "high_carbon_count": high_count,
                "low_carbon_count": len(records) - high_count,
                "high_carbon_threshold_kg": high_kg,
                "electricity_factor": elec_factor,
                "electricity_kwh": round(total / elec_factor, 1) if elec_factor > 0 else 0,
                "confidence_threshold": threshold,
                **_parent_counts(user["phone"], start, end),
            },
            "category_breakdown": category_breakdown,
            "weekly_series": _weekly_series(records, start, end),
            "daily_series": [{"date": d, "kg": round(v, 4)} for d, v in sorted(daily.items())],
        },
    }


@router.get("/ledger/details")
def get_ledger_details(
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    only_estimated: bool = Query(default=False),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    start, end = validate_range(start_date, end_date)
    rows = [serialize_record(r) for r in _query_records(user["phone"], start, end)]
    if only_estimated:
        rows = [r for r in rows if r["is_estimated"]]
    return {"status": "success", "data": rows}


def apply_factor_to_record(cur, record: Dict[str, Any], factor: Dict[str, Any], audit_status: str) -> Dict[str, Any]:
    """以指定係數重算單筆推估紀錄並更新所屬發票／餐點總量。"""
    calc = compute_with_factor(record["raw_item_name"], float(record["quantity"] or 1), factor)
    cur.execute(
        """
        UPDATE carbon_records SET factor_code=%s, standard_name=%s, category_key=%s, category_label=%s,
            display_category=%s, unit_factor=%s, declared_unit=%s, effective_units=%s, confidence=1.0,
            is_estimated=0, direct_carbon=%s, hidden_carbon=%s, total_carbon=%s, audit_status=%s,
            factor_source=%s, basis=%s
        WHERE id=%s
        """,
        (calc["factor_code"], calc["factor_name"], calc["category_key"], calc["category_label"],
         to_display_category(calc["category_key"], record["raw_item_name"]), calc["unit_kg_co2e"],
         calc["declared_unit"], calc["effective_units"], calc["direct_kg_co2e"],
         calc["hidden_carbon_cost_kg"], calc["total_kg_co2e"], audit_status,
         calc["factor_source"][:150], calc["basis"][:400], record["id"]),
    )
    refresh_parent_totals(cur, record["source_kind"], record["parent_id"])
    cur.execute("SELECT * FROM carbon_records WHERE id=%s", (record["id"],))
    return serialize_record(cur.fetchone())


# ---------------------------------------------------------------------------
# 低碳替代建議（4.1.1.2.3）與低碳購物清單（4.3 EcoSuggestion）
#   偵測控制物件：彙整高碳排品項()
#   建議控制物件：比對替代商品()、查詢替代係數()、計算預估減碳量()
# ---------------------------------------------------------------------------
def _alt_candidates(group: Dict[str, Any], exclude_code: Optional[str]) -> List[Dict[str, Any]]:
    """從標準碳排放係數庫找出同一相似機能群組的候選替代品。"""
    out = []
    for f in get_all_emission_factors():
        if f["factor_code"] == exclude_code:
            continue
        if any(kw and kw in f["factor_name"] for kw in group.get("alt_keywords") or []):
            out.append(f)
    return out


def match_alternative(record: Dict[str, Any], groups: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """比對替代商品()：以相同份量計算各候選替代品碳排，取最低且低於原品項者。

    第四章例外狀況 2「查無相似機能之替代商品」時回傳 None。
    """
    text = f"{record['raw_item_name']} {record.get('standard_name') or ''}"
    orig_kg = float(record["total_carbon"] or 0)
    for group in groups:
        if not re.search(group.get("match") or "^$", text):
            continue
        best = None
        for f in _alt_candidates(group, record.get("factor_code")):
            calc = compute_with_factor(record["raw_item_name"], float(record["quantity"] or 1), f)
            alt_kg = float(calc["total_kg_co2e"])
            if 0 < alt_kg < orig_kg and (best is None or alt_kg < best[1]):
                best = (f, alt_kg, calc)
        if best:
            f, alt_kg, calc = best
            qty = max(1.0, float(record["quantity"] or 1)) if record["source_kind"] == "invoice" else 1.0
            return {
                "group": group.get("name"),
                "alternative_item": f["factor_name"],
                "alternative_factor_code": f["factor_code"],
                "alt_carbon_kg": round(alt_kg, 4),
                "saved_carbon": round(orig_kg - alt_kg, 4),
                "saved_money": int(round(float(group.get("saving_ntd_per_unit", 0)) * qty)),
                "basis": (
                    f"相同份量改用「{f['factor_name']}」（{f['kg_co2e']} kg CO2e/{f.get('declared_unit')}）"
                    f"約 {round(alt_kg, 3)} kg，原品項 {round(orig_kg, 3)} kg"
                )[:300],
            }
    return None


def _serialize_suggestion(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "suggestion_id": r["suggestion_id"],
        "record_id": r["record_id"],
        "high_carbon_item": r["high_carbon_item"],
        "original_carbon_kg": float(r["original_carbon"]),
        "suggested_alternative": r["alternative_item"],
        "alternative_factor_code": r["alternative_factor_code"],
        "estimated_reduction_kg": float(r["saved_carbon"]),
        "estimated_savings_ntd": int(r["saved_money"]),
        "basis": r.get("basis"),
        "in_shopping_list": bool(r["in_shopping_list"]),
        "date": r["record_date"].isoformat() if r.get("record_date") else None,
    }


@router.get("/advice")
def get_advice(
    start_date: Optional[str] = Query(default=None, description="預設為本週（最近 7 天）"),
    end_date: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    if not start_date and not end_date:
        end_d = date.today()
        start_d = end_d - timedelta(days=6)
    else:
        start_d, end_d = validate_range(start_date, end_date)

    cfg = load_estimation_config()
    groups = cfg.get("advice_groups") or []
    high_kg = float(cfg.get("high_carbon_item_kg", 0.5))
    # 彙整高碳排品項()：本週單筆碳排達門檻者
    records = [r for r in _query_records(user["phone"], start_d, end_d) if float(r["total_carbon"] or 0) >= high_kg]
    records.sort(key=lambda x: float(x["total_carbon"] or 0), reverse=True)

    with db_cursor(commit=True) as cur:
        for r in records[:20]:
            alt = match_alternative(r, groups)
            if alt is None:
                continue
            cur.execute(
                """
                INSERT INTO eco_suggestions (phone, record_id, high_carbon_item, original_factor_code,
                    alternative_item, alternative_factor_code, original_carbon, saved_carbon, saved_money, basis)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE high_carbon_item=VALUES(high_carbon_item),
                    original_factor_code=VALUES(original_factor_code), alternative_item=VALUES(alternative_item),
                    alternative_factor_code=VALUES(alternative_factor_code), original_carbon=VALUES(original_carbon),
                    saved_carbon=VALUES(saved_carbon), saved_money=VALUES(saved_money), basis=VALUES(basis)
                """,
                (user["phone"], r["id"], r["raw_item_name"], r.get("factor_code"), alt["alternative_item"],
                 alt["alternative_factor_code"], r["total_carbon"], alt["saved_carbon"], alt["saved_money"],
                 alt["basis"]),
            )
        ids = [r["id"] for r in records]
        rows: List[Dict[str, Any]] = []
        if ids:
            ph = ",".join(["%s"] * len(ids))
            cur.execute(
                "SELECT s.*, c.record_date FROM eco_suggestions s JOIN carbon_records c ON c.id = s.record_id "
                f"WHERE s.phone=%s AND s.record_id IN ({ph}) ORDER BY s.saved_carbon DESC",
                [user["phone"], *ids],
            )
            rows = cur.fetchall()

    suggestions = [_serialize_suggestion(r) for r in rows]
    if not records:
        message = "本週沒有高碳排品項"
    elif not suggestions:
        message = "本週的高碳排品項在係數庫中查無相似機能的低碳替代商品"
    else:
        message = None
    return {
        "status": "success",
        "data": {
            "range": {"start_date": start_d.isoformat(), "end_date": end_d.isoformat()},
            "high_carbon_threshold_kg": high_kg,
            "suggestions": suggestions,
            "total_reduction_kg": round(sum(s["estimated_reduction_kg"] for s in suggestions), 4),
            "total_savings_ntd": sum(s["estimated_savings_ntd"] for s in suggestions),
            "message": message,
            "basis": cfg.get("advice_basis"),
        },
    }


class ShoppingListRequest(BaseModel):
    add: bool = Field(True, description="true 加入、false 移出低碳購物清單")


@router.post("/advice/{suggestion_id}/shopping-list")
def add_to_shopping_list(
    suggestion_id: int, req: ShoppingListRequest, user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    """addToShoppingList()：把建議替代商品加入（或移出）低碳購物清單。"""
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE eco_suggestions SET in_shopping_list=%s WHERE suggestion_id=%s AND phone=%s",
            (1 if req.add else 0, suggestion_id, user["phone"]),
        )
        cur.execute(
            "SELECT s.*, c.record_date FROM eco_suggestions s LEFT JOIN carbon_records c ON c.id = s.record_id "
            "WHERE s.suggestion_id=%s AND s.phone=%s",
            (suggestion_id, user["phone"]),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="找不到該筆替代建議")
    return {
        "status": "success",
        "message": "已加入低碳購物清單" if req.add else "已從低碳購物清單移除",
        "data": _serialize_suggestion(row),
    }


@router.get("/shopping-list")
def get_shopping_list(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    with db_cursor() as cur:
        cur.execute(
            "SELECT s.*, c.record_date FROM eco_suggestions s LEFT JOIN carbon_records c ON c.id = s.record_id "
            "WHERE s.phone=%s AND s.in_shopping_list=1 ORDER BY s.updated_at DESC",
            (user["phone"],),
        )
        rows = [_serialize_suggestion(r) for r in cur.fetchall()]
    return {
        "status": "success",
        "data": rows,
        "total_reduction_kg": round(sum(r["estimated_reduction_kg"] for r in rows), 4),
        "total_savings_ntd": sum(r["estimated_savings_ntd"] for r in rows),
    }
