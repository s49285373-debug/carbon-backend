"""系統管理者功能（第四章 4.2）。

4.2.1.1 審核語意對齊結果：查詢對齊結果()、篩選低信心品項()、重新計算碳排()、更新對齊狀態()
4.2.1.2 查看全站碳排統計數據／AI 語意對齊數據
4.2.1.3 維護標準碳排放係數：查詢標準係數()、檢查數值格式()、儲存標準碳係數()、更新向量資料庫()
4.2.2.1 接收異常示警推播：統計待確認筆數()、查詢異常推估摘要()
"""
import re
from collections import Counter, defaultdict
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ai_carbon_aligner import build_correction_record, rebuild_vector_index, remember_correction
from alert_service import check_low_confidence_alert
from auth import require_admin
from carbon_moenv_service import get_all_emission_factors, get_carbon_split, get_factor_by_code, invalidate_factor_cache
from carbon_normalization import normalize_item_query
from carbon_record_service import confidence_threshold, serialize_record, validate_range
from db import db_cursor
from ledger_service import DISPLAY_CATEGORIES, apply_factor_to_record

router = APIRouter(prefix="/api/admin", tags=["系統管理者"])

CATEGORY_LABELS = {
    "food": "餐飲食物",
    "beverage": "樂活飲品",
    "living": "生活民生",
    "packaging": "包裝耗材",
    "transport": "運輸交通",
    "utility": "水電瓦斯",
    "electronics": "電子產品",
}


def _range_clause(start: Optional[date], end: Optional[date], col: str = "record_date"):
    sql, params = "", []
    if start:
        sql += f" AND {col} >= %s"
        params.append(start)
    if end:
        sql += f" AND {col} <= %s"
        params.append(end)
    return sql, params


# ---------------------------------------------------------------------------
# 審核語意對齊結果
# ---------------------------------------------------------------------------
@router.get("/review")
def list_review_items(
    status: str = Query(default="pending", description="pending / all / confirmed / corrected"),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    _admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    start, end = validate_range(start_date, end_date)
    sql = "SELECT * FROM carbon_records WHERE 1=1"
    params: List[Any] = []
    if status != "all":
        sql += " AND audit_status=%s"
        params.append(status)
    rs, rp = _range_clause(start, end)
    sql += rs + " ORDER BY confidence ASC, record_date DESC LIMIT %s"
    params += rp + [limit]
    with db_cursor() as cur:
        cur.execute(sql, tuple(params))
        rows = [serialize_record(r) for r in cur.fetchall()]
    return {"status": "success", "threshold": confidence_threshold(), "data": rows}


class ReviewDecision(BaseModel):
    factor_code: Optional[str] = Field(default=None, description="選擇正確係數；空值代表確認原結果")
    remember: bool = Field(default=True, description="是否寫入校正記憶，讓相同品名之後自動套用")


class BatchReviewRequest(BaseModel):
    record_ids: List[int] = Field(default_factory=list, description="要確認的推估紀錄；all_pending=true 時可留空")
    all_pending: bool = Field(default=False, description="true＝確認目前所有待審核品項")


@router.post("/review/batch")
def batch_confirm_review(req: BatchReviewRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """批次確認：沿用 AI 對齊（或類別平均估算）結果，一次把多筆待審核品項標為已確認。

    審核不是強制的——待審核品項本來就已計入碳帳本，這個功能只是讓管理者快速清掉清單。
    """
    with db_cursor(commit=True) as cur:
        if req.all_pending:
            cur.execute("UPDATE carbon_records SET audit_status='confirmed' WHERE audit_status='pending'")
        else:
            ids = sorted({int(i) for i in req.record_ids})[:500]
            if not ids:
                raise HTTPException(status_code=400, detail="請至少勾選一筆待審核品項")
            ph = ",".join(["%s"] * len(ids))
            cur.execute(
                f"UPDATE carbon_records SET audit_status='confirmed' WHERE audit_status='pending' AND id IN ({ph})",
                ids,
            )
        count = cur.rowcount
    return {"status": "success", "message": f"已確認 {count} 筆品項", "confirmed_count": count}


@router.post("/review/{record_id}")
def decide_review_item(
    record_id: int, req: ReviewDecision, admin: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM carbon_records WHERE id=%s", (record_id,))
        record = cur.fetchone()
        if not record:
            raise HTTPException(status_code=404, detail="找不到該筆推估紀錄")

        if not req.factor_code:
            cur.execute("UPDATE carbon_records SET audit_status='confirmed' WHERE id=%s", (record_id,))
            cur.execute("SELECT * FROM carbon_records WHERE id=%s", (record_id,))
            return {"status": "success", "message": "已確認原對齊結果", "data": serialize_record(cur.fetchone())}

        factor = get_factor_by_code(req.factor_code)
        if factor is None:
            raise HTTPException(status_code=404, detail="找不到指定的碳排放係數")
        updated = apply_factor_to_record(cur, record, factor, "corrected")

    if req.remember:
        key = normalize_item_query(record["raw_item_name"])["cleaned_name"] or record["raw_item_name"]
        remember_correction(key, build_correction_record(factor, factor["category_key"], None), admin.get("phone"))
    return {"status": "success", "message": "已修正係數並重新計算碳排", "data": updated}


# ---------------------------------------------------------------------------
# 維護標準碳排放係數
# ---------------------------------------------------------------------------
class FactorInput(BaseModel):
    factor_name: str = Field(..., min_length=1, max_length=50, description="標準品名")
    category_key: str = Field(..., description="food / beverage / living / packaging / transport / utility / electronics")
    declared_unit: str = Field(default="件", max_length=30, description="功能單位")
    unit_to_base_gram: float = Field(default=1.0, gt=0)
    is_weight_unit: bool = False
    kg_co2e: float = Field(..., ge=0, description="單位碳係數 kg CO2e／單位量")
    hidden_supply_kg_co2e: Optional[float] = Field(default=None, ge=0, description="隱形碳成本係數")
    keywords: List[str] = Field(default_factory=list)
    source_name: str = Field(default="環境部產品碳足跡資訊網", max_length=60, description="資料來源")


def _validate_factor(req: FactorInput) -> Dict[str, Any]:
    if req.category_key not in CATEGORY_LABELS:
        raise HTTPException(status_code=400, detail="消費類別不正確")
    if req.hidden_supply_kg_co2e is not None and req.hidden_supply_kg_co2e > req.kg_co2e:
        raise HTTPException(status_code=400, detail="隱形碳成本係數不可大於單位碳係數")
    split = get_carbon_split()
    hidden = req.hidden_supply_kg_co2e if req.hidden_supply_kg_co2e is not None else round(req.kg_co2e * split["hidden_ratio"], 6)
    keywords = [k.strip() for k in req.keywords if k.strip()] or [req.factor_name.strip()]
    return {
        "factor_name": req.factor_name.strip(),
        "category_key": req.category_key,
        "category_label": CATEGORY_LABELS[req.category_key],
        "declared_unit": req.declared_unit.strip() or "件",
        "unit_to_base_gram": req.unit_to_base_gram,
        "is_weight_unit": 1 if req.is_weight_unit else 0,
        "kg_co2e": req.kg_co2e,
        "direct_kg_co2e": round(req.kg_co2e - hidden, 6),
        "hidden_supply_kg_co2e": hidden,
        "keywords": ",".join(dict.fromkeys(keywords)),
        "source_name": req.source_name.strip() or "管理者維護",
    }


def _next_factor_code(cur) -> str:
    prefix = f"CF{date.today().year}"
    cur.execute("SELECT factor_code FROM emission_factors WHERE factor_code LIKE %s", (prefix + "%",))
    nums = [int(m.group(1)) for r in cur.fetchall() if (m := re.fullmatch(prefix + r"(\d{3,})", r["factor_code"]))]
    return f"{prefix}{(max(nums) + 1 if nums else 1):03d}"


def _sync_vectors() -> Dict[str, Any]:
    invalidate_factor_cache()
    try:
        return {"vector_synced": True, "vector_count": rebuild_vector_index()}
    except Exception as exc:
        return {"vector_synced": False, "vector_error": str(exc)}


@router.get("/factors")
def admin_list_factors(
    q: Optional[str] = Query(default=None),
    category_key: Optional[str] = Query(default=None),
    _admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    kw = (q or "").strip().lower()
    rows = []
    for f in get_all_emission_factors():
        if category_key and f["category_key"] != category_key:
            continue
        if kw and kw not in f["factor_name"].lower() and kw not in f["factor_code"].lower():
            continue
        rows.append({
            "factor_code": f["factor_code"],
            "factor_name": f["factor_name"],
            "category_key": f["category_key"],
            "category_label": f["category_label"],
            "declared_unit": f.get("declared_unit"),
            "unit_to_base_gram": f.get("unit_to_base_gram"),
            "is_weight_unit": bool(f.get("is_weight_unit")),
            "kg_co2e": f["kg_co2e"],
            "hidden_supply_kg_co2e": f.get("hidden_supply_kg_co2e"),
            "keywords": f.get("keywords") or [],
            "source": f.get("source") or f.get("source_name"),
        })
    return {"status": "success", "categories": CATEGORY_LABELS, "data": rows}


_FACTOR_COLS = ("factor_name", "category_key", "category_label", "declared_unit", "unit_to_base_gram",
                "is_weight_unit", "kg_co2e", "direct_kg_co2e", "hidden_supply_kg_co2e", "keywords", "source_name")


@router.post("/factors")
def admin_create_factor(req: FactorInput, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    data = _validate_factor(req)
    with db_cursor(commit=True) as cur:
        code = _next_factor_code(cur)
        cols = ("factor_code",) + _FACTOR_COLS
        cur.execute(
            f"INSERT INTO emission_factors ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
            (code,) + tuple(data[c] for c in _FACTOR_COLS),
        )
    return {"status": "success", "message": f"已新增係數 {code}", "factor_code": code, **_sync_vectors()}


@router.put("/factors/{factor_code}")
def admin_update_factor(
    factor_code: str, req: FactorInput, _admin: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    data = _validate_factor(req)
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"UPDATE emission_factors SET {', '.join(c + '=%s' for c in _FACTOR_COLS)} WHERE factor_code=%s",
            tuple(data[c] for c in _FACTOR_COLS) + (factor_code,),
        )
        if cur.rowcount == 0:
            cur.execute("SELECT 1 FROM emission_factors WHERE factor_code=%s", (factor_code,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="找不到該係數")
    return {"status": "success", "message": f"已更新係數 {factor_code}", **_sync_vectors()}


# ---------------------------------------------------------------------------
# 全站碳排統計數據 ＋ AI 語意對齊數據
# ---------------------------------------------------------------------------
@router.get("/stats")
def admin_stats(
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    _admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    start, end = validate_range(start_date, end_date)
    threshold = confidence_threshold()
    rs, rp = _range_clause(start, end)
    with db_cursor() as cur:
        cur.execute(
            "SELECT record_date, display_category, total_carbon, hidden_carbon, confidence, is_estimated, "
            "audit_status, raw_item_name FROM carbon_records WHERE 1=1" + rs,
            tuple(rp),
        )
        records = cur.fetchall()
        inv_sql, inv_params = "SELECT COUNT(*) AS c FROM invoices WHERE 1=1", []
        if start:
            inv_sql += " AND purchase_date >= %s"
            inv_params.append(start.strftime("%Y/%m/%d"))
        if end:
            inv_sql += " AND purchase_date <= %s"
            inv_params.append(end.strftime("%Y/%m/%d"))
        cur.execute(inv_sql, tuple(inv_params))
        invoice_count = int((cur.fetchone() or {}).get("c") or 0)
        cur.execute("SELECT COUNT(*) AS c FROM users")
        user_count = int((cur.fetchone() or {}).get("c") or 0)

    total = sum(float(r["total_carbon"] or 0) for r in records)
    hidden = sum(float(r["hidden_carbon"] or 0) for r in records)
    by_cat = {c: 0.0 for c in DISPLAY_CATEGORIES}
    daily: Dict[str, float] = defaultdict(float)
    for r in records:
        cat = r["display_category"] if r["display_category"] in by_cat else "日用品"
        by_cat[cat] += float(r["total_carbon"] or 0)
        daily[r["record_date"].isoformat()] += float(r["total_carbon"] or 0)

    confs = [float(r["confidence"] or 0) for r in records]
    n = len(records)
    estimated = sum(1 for r in records if r["is_estimated"] or float(r["confidence"] or 0) < threshold)
    auto_confirmed = sum(
        1 for r in records if r["audit_status"] == "auto" and not r["is_estimated"] and float(r["confidence"] or 0) >= threshold
    )
    buckets = [(0.0, 0.5), (0.5, 0.75), (0.75, 0.9), (0.9, 1.01)]
    histogram = [
        {"range": f"{lo:.2f}–{min(hi, 1.0):.2f}", "count": sum(1 for c in confs if lo <= c < hi)}
        for lo, hi in buckets
    ]
    pending_names = Counter(r["raw_item_name"] for r in records if r["audit_status"] == "pending")

    return {
        "status": "success",
        "data": {
            "carbon": {
                "invoice_count": invoice_count,
                "user_count": user_count,
                "record_count": n,
                "total_carbon_kg": round(total, 4),
                "hidden_carbon_kg": round(hidden, 4),
                "category_breakdown": [
                    {"name": c, "kg": round(v, 4), "percent": round(v / total * 100) if total > 0 else 0}
                    for c, v in by_cat.items()
                ],
                "daily_series": [{"date": d, "kg": round(v, 4)} for d, v in sorted(daily.items())],
            },
            "alignment": {
                "threshold": threshold,
                "avg_confidence": round(sum(confs) / n, 2) if n else 0,
                "auto_confirm_rate": round(auto_confirmed / n * 100, 1) if n else 0,
                "estimated_ratio": round(estimated / n * 100, 1) if n else 0,
                "pending_count": sum(1 for r in records if r["audit_status"] == "pending"),
                "confidence_histogram": histogram,
                "top_pending_items": [{"name": k, "count": v} for k, v in pending_names.most_common(10)],
            },
        },
    }


# ---------------------------------------------------------------------------
# 異常示警
# ---------------------------------------------------------------------------
@router.get("/alerts")
def admin_alerts(_admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    with db_cursor() as cur:
        cur.execute("SELECT * FROM alert_logs ORDER BY created_at DESC LIMIT 50")
        logs = cur.fetchall()
        cur.execute(
            "SELECT COUNT(*) AS c, COALESCE(AVG(confidence),0) AS avg_conf FROM carbon_records"
        )
        agg = cur.fetchone() or {}
        cur.execute(
            "SELECT raw_item_name, COUNT(*) AS c FROM carbon_records WHERE audit_status='pending' "
            "GROUP BY raw_item_name ORDER BY c DESC LIMIT 1"
        )
        top = cur.fetchone()
        cur.execute("SELECT COUNT(*) AS c FROM carbon_records WHERE audit_status='pending'")
        pending = int((cur.fetchone() or {}).get("c") or 0)
    return {
        "status": "success",
        "summary": {
            "pending_count": pending,
            "avg_confidence": round(float(agg.get("avg_conf") or 0), 2),
            "top_unmatched_item": top["raw_item_name"] if top else None,
            "review_link": "/admin/review?status=pending",
        },
        "data": [
            {**l, "created_at": l["created_at"].isoformat(sep=" ") if l.get("created_at") else None} for l in logs
        ],
    }


@router.post("/alerts/check")
def admin_check_alerts(_admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    return {"status": "success", "data": check_low_confidence_alert(force=True)}
