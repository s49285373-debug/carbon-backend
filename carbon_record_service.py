"""碳排推估紀錄（CarbonRecord）共用邏輯。

對應第四章：
  - 表 4-1-2-1-1-4-3 計算控制物件：計算碳排()；儲存控制物件：儲存推估紀錄()
  - 表 4-3-1-1 碳排推估紀錄：record_id, detail_id, factor_id, confidence_score,
    is_estimated, direct_carbon, hidden_carbon, audit_status
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

from ai_carbon_aligner import AlignItemRequest, align_item
from carbon_moenv_service import load_estimation_config, to_display_category

DISCOUNT_PATTERN = re.compile(r"折扣|折讓|折抵|特價調整|調整|滿額贈|點數折|差額")
# 費用、儲值、點數等非實體商品，不列入碳排推估
NON_CARBON_KEYWORDS = (
    "代收", "代繳", "手續費", "跨行", "物流費", "運費", "服務費",
    "平台費", "外送費", "外送服務", "小費", "會員費", "月費", "年費", "訂閱",
    "儲值", "加值", "點數", "禮券", "禮物卡", "購物金", "預購訂金", "訂金",
    "停車費", "清潔費", "保證金", "押金", "規費", "稅額", "營業稅",
)
ALIGN_WORKERS = 4


def confidence_threshold() -> float:
    try:
        return float(load_estimation_config().get("confidence_threshold", 0.75))
    except (TypeError, ValueError):
        return 0.75


def parse_date_input(value: Optional[str], field: str = "日期") -> Optional[date]:
    """接受 YYYY-MM-DD 或 YYYY/MM/DD，格式錯誤時回傳 400（表 4-1-1-1-3-2-1）。"""
    if value in (None, ""):
        return None
    cleaned = str(value).strip().replace("/", "-")
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field}格式錯誤，請使用 YYYY-MM-DD")


def validate_range(start: Optional[str], end: Optional[str]) -> Tuple[Optional[date], Optional[date]]:
    """時間查詢控制物件：檢核時間區間()。"""
    s = parse_date_input(start, "起始時間")
    e = parse_date_input(end, "結束時間")
    if s and e and e < s:
        raise HTTPException(status_code=400, detail="結束時間不可早於起始時間")
    return s, e


def to_slash_date(d: date) -> str:
    return d.strftime("%Y/%m/%d")


def is_carbon_item(name: str, amount: float) -> bool:
    """折扣、代收費用等不是實體商品，不列入碳排推估。

    金額為 0 的品項（例：套餐內含的「雪碧-小」）仍是實際消費的商品，照常推估；
    負數金額（折扣、優惠）才排除。
    """
    if not name or amount < 0:
        return False
    if DISCOUNT_PATTERN.search(name):
        return False
    if any(k in name for k in NON_CARBON_KEYWORDS):
        return False
    return True


def align_many(requests: List[Tuple[str, float, str]]) -> List[Dict[str, Any]]:
    """平行執行多筆語意對齊；(品名, 數量, 退回類別)。"""
    if not requests:
        return []

    def _one(args: Tuple[str, float, str]) -> Dict[str, Any]:
        name, qty, fallback = args
        return align_item(
            AlignItemRequest(item_name=name, quantity=max(qty, 0.01), fallback_category_key=fallback)
        )

    if len(requests) == 1:
        return [_one(requests[0])]
    with ThreadPoolExecutor(max_workers=min(ALIGN_WORKERS, len(requests))) as pool:
        return list(pool.map(_one, requests))


def build_record_row(
    *,
    phone: str,
    source_kind: str,
    parent_id: int,
    detail_id: Optional[int],
    record_date: date,
    raw_item_name: str,
    quantity: float,
    unit_label: Optional[str],
    amount: float,
    aligned: Dict[str, Any],
) -> Dict[str, Any]:
    threshold = confidence_threshold()
    confidence = float(aligned.get("confidence") or 0.0)
    is_estimated = bool(aligned.get("is_estimated")) or confidence < threshold
    category_key = str(aligned.get("category_key") or "living")
    candidates = [
        {
            "factor_code": c.get("factor_code"),
            "factor_name": c.get("factor_name"),
            "kg_co2e": c.get("kg_co2e"),
            "declared_unit": c.get("declared_unit"),
            "similarity": c.get("similarity"),
        }
        for c in (aligned.get("top3_candidates") or [])[:3]
    ]
    return {
        "phone": phone,
        "source_kind": source_kind,
        "parent_id": parent_id,
        "detail_id": detail_id,
        "record_date": record_date,
        "raw_item_name": raw_item_name[:120],
        "quantity": round(float(quantity), 2),
        "unit_label": unit_label,
        "amount": round(float(amount or 0), 2),
        "factor_code": aligned.get("factor_code"),
        "standard_name": (aligned.get("factor_name") or "")[:120],
        "category_key": category_key,
        "category_label": aligned.get("category_label"),
        "display_category": to_display_category(category_key, raw_item_name),
        "unit_factor": float(aligned.get("unit_kg_co2e") or 0.0),
        "declared_unit": aligned.get("declared_unit"),
        "effective_units": float(aligned.get("effective_units") or 0.0),
        "confidence": round(confidence, 3),
        "is_estimated": 1 if is_estimated else 0,
        "direct_carbon": float(aligned.get("direct_kg_co2e") or 0.0),
        "hidden_carbon": float(aligned.get("hidden_carbon_cost_kg") or 0.0),
        "total_carbon": float(aligned.get("total_kg_co2e") or 0.0),
        # 信心不足者列入待審核，供管理者於「審核語意對齊結果」修正
        "audit_status": "pending" if is_estimated else "auto",
        "factor_source": (aligned.get("factor_source") or aligned.get("source") or "")[:150],
        "basis": (aligned.get("basis") or "")[:400],
        "candidates_json": json.dumps(candidates, ensure_ascii=False),
    }


_RECORD_COLUMNS = (
    "phone", "source_kind", "parent_id", "detail_id", "record_date", "raw_item_name",
    "quantity", "unit_label", "amount", "factor_code", "standard_name", "category_key",
    "category_label", "display_category", "unit_factor", "declared_unit", "effective_units",
    "confidence", "is_estimated", "direct_carbon", "hidden_carbon", "total_carbon",
    "audit_status", "factor_source", "basis", "candidates_json",
)


def insert_records(cursor, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    cols = ", ".join(_RECORD_COLUMNS)
    placeholders = ", ".join(["%s"] * len(_RECORD_COLUMNS))
    cursor.executemany(
        f"INSERT INTO carbon_records ({cols}) VALUES ({placeholders})",
        [tuple(r[c] for c in _RECORD_COLUMNS) for r in rows],
    )


def refresh_parent_totals(cursor, source_kind: str, parent_id: int) -> Dict[str, float]:
    """依推估紀錄重算發票／餐點的總碳排，並回寫明細表的 carbon_kg。"""
    cursor.execute(
        "SELECT COALESCE(SUM(total_carbon),0) AS total, COALESCE(SUM(hidden_carbon),0) AS hidden, "
        "COALESCE(AVG(confidence),0) AS conf, COALESCE(MAX(is_estimated),0) AS est "
        "FROM carbon_records WHERE source_kind=%s AND parent_id=%s",
        (source_kind, parent_id),
    )
    agg = cursor.fetchone() or {}
    total = round(float(agg.get("total") or 0), 4)
    hidden = round(float(agg.get("hidden") or 0), 4)
    if source_kind == "invoice":
        cursor.execute(
            "UPDATE invoices SET carbon_kg=%s, hidden_carbon_kg=%s WHERE id=%s",
            (total, hidden, parent_id),
        )
        cursor.execute(
            "UPDATE invoice_items ii JOIN carbon_records cr "
            "ON cr.detail_id = ii.id AND cr.source_kind='invoice' "
            "SET ii.carbon_kg = cr.total_carbon WHERE ii.invoice_id=%s",
            (parent_id,),
        )
    else:
        cursor.execute(
            "UPDATE meal_records SET carbon_kg=%s, hidden_carbon_kg=%s, confidence=%s, is_estimated=%s "
            "WHERE id=%s",
            (total, hidden, round(float(agg.get("conf") or 0), 3), int(agg.get("est") or 0), parent_id),
        )
        cursor.execute(
            "UPDATE meal_items mi JOIN carbon_records cr "
            "ON cr.detail_id = mi.id AND cr.source_kind='meal' "
            "SET mi.carbon_kg = cr.total_carbon, mi.factor_code = cr.factor_code, "
            "mi.factor_name = cr.standard_name, mi.confidence = cr.confidence, "
            "mi.is_estimated = cr.is_estimated WHERE mi.meal_id=%s",
            (parent_id,),
        )
    return {"carbon_kg": total, "hidden_carbon_kg": hidden}


def serialize_record(r: Dict[str, Any]) -> Dict[str, Any]:
    threshold = confidence_threshold()
    conf = float(r.get("confidence") or 0)
    try:
        candidates = json.loads(r.get("candidates_json") or "[]")
    except (TypeError, ValueError):
        candidates = []
    rd = r.get("record_date")
    return {
        "record_id": r["id"],
        "source_kind": r["source_kind"],
        "parent_id": r["parent_id"],
        "detail_id": r.get("detail_id"),
        "date": rd.isoformat() if hasattr(rd, "isoformat") else str(rd or ""),
        "raw_item_name": r["raw_item_name"],
        "quantity": float(r.get("quantity") or 0),
        "unit_label": r.get("unit_label"),
        "amount": float(r.get("amount") or 0),
        "factor_code": r.get("factor_code"),
        "standard_name": r.get("standard_name"),
        "category_key": r.get("category_key"),
        "category_label": r.get("category_label"),
        "display_category": r.get("display_category"),
        "unit_factor": float(r.get("unit_factor") or 0),
        "declared_unit": r.get("declared_unit"),
        "effective_units": float(r.get("effective_units") or 0),
        "confidence": round(conf, 2),
        "is_estimated": bool(r.get("is_estimated")) or conf < threshold,
        "direct_carbon": float(r.get("direct_carbon") or 0),
        "hidden_carbon": float(r.get("hidden_carbon") or 0),
        "total_carbon": float(r.get("total_carbon") or 0),
        "audit_status": r.get("audit_status"),
        "factor_source": r.get("factor_source"),
        "basis": r.get("basis"),
        "candidates": candidates,
    }
