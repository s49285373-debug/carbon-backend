"""新增餐點記錄（第四章 4.1.1.1.2）。

檢核與計算控制器：檢查資料格式()、查詢食材碳係數()、計算碳足跡()、計算隱形碳成本()
餐點記錄管理物件：產生記錄編號()、儲存餐點記錄()、回傳新增結果()
"""
import re
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from alert_service import check_low_confidence_alert
from notification_service import check_weekly_high_carbon
from auth import get_current_user
from carbon_normalization import convert_unit_to_factor, lookup_dish_recipe
from carbon_record_service import (
    align_many,
    build_record_row,
    insert_records,
    parse_date_input,
    refresh_parent_totals,
    serialize_record,
    to_slash_date,
    validate_range,
)
from db import db_cursor

router = APIRouter(prefix="/api/meals", tags=["新增餐點記錄"])

MEAL_NAME_PATTERN = re.compile(r"^[一-鿿A-Za-z\s]{1,20}$")
WEIGHT_UNITS = ("公克 (g)", "公斤 (kg)")
ALLOWED_UNITS = ("公克 (g)", "公斤 (kg)", "毫升 (ml)", "份")


class MealIngredientInput(BaseModel):
    ingredient_name: str = Field(..., min_length=1, max_length=30, description="食材品項")
    quantity: float = Field(default=150.0, gt=0, le=999.99, description="食用份量 decimal(5,2)")
    unit: str = Field(default="公克 (g)", description="公克 (g) / 公斤 (kg) / 毫升 (ml) / 份")


class MealCreateRequest(BaseModel):
    meal_name: str = Field(..., description="餐點名稱（1～20 個中英文字元）")
    meal_date: Optional[str] = Field(default=None, description="用餐日期 YYYY-MM-DD，預設今日")
    meal_time_slot: str = Field(default="正餐", max_length=10)
    amount: float = Field(default=0.0, ge=0, description="餐點金額（元）")
    category_key: str = Field(default="food")
    note: Optional[str] = Field(default=None, max_length=255)
    items: List[MealIngredientInput] = Field(default_factory=list)


def _normalize_unit(unit: str) -> str:
    u = (unit or "").strip().lower()
    if u in ("g", "公克", "公克 (g)", "克"):
        return "公克 (g)"
    if u in ("kg", "公斤", "公斤 (kg)"):
        return "公斤 (kg)"
    if u in ("ml", "毫升", "毫升 (ml)", "cc"):
        return "毫升 (ml)"
    if u in ("份", "顆", "個", "碗", "杯"):
        return "份"
    raise HTTPException(status_code=400, detail=f"不支援的份量單位：{unit}")


def _format_quantity(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else str(round(val, 2))


def _query_text(name: str, qty: float, unit: str) -> str:
    """把份量帶入品名，讓對齊模組能依重量／容量換算有效單位。"""
    if unit in WEIGHT_UNITS:
        grams = convert_unit_to_factor(qty, unit) * 1000.0
        return f"{name} {_format_quantity(grams)}g"
    if unit == "毫升 (ml)":
        return f"{name} {_format_quantity(qty)}ml"
    return name


@router.post("")
def create_meal_record(req: MealCreateRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    phone = user["phone"]
    meal_name = (req.meal_name or "").strip()
    if not MEAL_NAME_PATTERN.fullmatch(meal_name):
        raise HTTPException(status_code=400, detail="餐點名稱需為 1～20 個中英文字元")
    meal_day = parse_date_input(req.meal_date, "用餐日期") or date.today()
    if meal_day > date.today():
        raise HTTPException(status_code=400, detail="用餐日期不得晚於今日")

    ingredients = [
        {"name": it.ingredient_name.strip(), "qty": round(float(it.quantity), 2), "unit": _normalize_unit(it.unit)}
        for it in req.items
        if it.ingredient_name.strip()
    ]
    if not ingredients:
        recipe = lookup_dish_recipe(meal_name)
        for ing in (recipe or {}).get("ingredients") or []:
            grams = round(float(ing.get("amount_kg") or 0) * 1000.0, 2)
            if ing.get("ingredient_name") and grams > 0:
                ingredients.append({"name": ing["ingredient_name"], "qty": grams, "unit": "公克 (g)"})
    if not ingredients:
        raise HTTPException(status_code=400, detail="請至少輸入一項食材品項與食用份量")

    # 對齊用的品名與數量：重量／容量帶入品名（如「國產豬肉 150g」、數量 1），「份」則以份數為數量。
    # 推估紀錄保存同一組品名與數量，管理者重新計算時才能得到一致的有效單位。
    for i in ingredients:
        i["query"] = _query_text(i["name"], i["qty"], i["unit"])
        i["align_qty"] = i["qty"] if i["unit"] == "份" else 1.0
    aligned = align_many([(i["query"], i["align_qty"], req.category_key or "food") for i in ingredients])

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO meal_records (phone, meal_name, meal_date, meal_time_slot, amount,
                category_key, category_label, note)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (phone, meal_name, to_slash_date(meal_day), req.meal_time_slot.strip() or "正餐",
             float(req.amount), req.category_key or "food", "餐飲食物", req.note),
        )
        meal_id = cur.lastrowid
        rows = []
        for ing, res in zip(ingredients, aligned):
            cur.execute(
                "INSERT INTO meal_items (meal_id, ingredient_name, quantity, unit) VALUES (%s,%s,%s,%s)",
                (meal_id, ing["name"][:30], ing["qty"], ing["unit"]),
            )
            rows.append(build_record_row(
                phone=phone, source_kind="meal", parent_id=meal_id, detail_id=cur.lastrowid,
                record_date=meal_day, raw_item_name=ing["query"],
                quantity=ing["align_qty"], unit_label=ing["unit"], amount=0, aligned=res,
            ))
        insert_records(cur, rows)
        refresh_parent_totals(cur, "meal", meal_id)

    check_low_confidence_alert()
    weekly = check_weekly_high_carbon(phone, meal_day)
    meals = _load_meals(phone, meal_id=meal_id)
    return {
        "status": "success",
        "message": "餐點與食材碳排已儲存",
        "data": meals[0] if meals else None,
        "weekly_alert": weekly,
    }


def _load_meals(phone: str, start: Optional[date] = None, end: Optional[date] = None,
                meal_id: Optional[int] = None) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM meal_records WHERE phone=%s"
    params: List[Any] = [phone]
    if meal_id is not None:
        sql += " AND id=%s"
        params.append(meal_id)
    if start:
        sql += " AND meal_date >= %s"
        params.append(to_slash_date(start))
    if end:
        sql += " AND meal_date <= %s"
        params.append(to_slash_date(end))
    sql += " ORDER BY meal_date DESC, id DESC"

    with db_cursor() as cur:
        cur.execute(sql, tuple(params))
        meals = cur.fetchall()
        if not meals:
            return []
        ids = [m["id"] for m in meals]
        ph = ",".join(["%s"] * len(ids))
        cur.execute(f"SELECT * FROM meal_items WHERE meal_id IN ({ph}) ORDER BY id", ids)
        items = cur.fetchall()
        cur.execute(f"SELECT * FROM carbon_records WHERE source_kind='meal' AND parent_id IN ({ph})", ids)
        records = cur.fetchall()

    rec_by_detail = {r["detail_id"]: r for r in records}
    items_by: Dict[int, list] = {i: [] for i in ids}
    for it in items:
        rec = rec_by_detail.get(it["id"])
        items_by[it["meal_id"]].append({
            "id": it["id"],
            "ingredient_name": it["ingredient_name"],
            "quantity": float(it["quantity"]),
            "unit": it["unit"],
            "factor_code": rec.get("factor_code") if rec else it.get("factor_code"),
            "factor_name": rec.get("standard_name") if rec else it.get("factor_name"),
            "confidence": round(float((rec or it).get("confidence") or 0), 2),
            "is_estimated": bool((rec or it).get("is_estimated")),
            "carbon_kg": float(rec["total_carbon"]) if rec else float(it.get("carbon_kg") or 0),
            "record": serialize_record(rec) if rec else None,
        })

    out = []
    for m in meals:
        est = bool(m.get("is_estimated"))
        out.append({
            "id": m["id"],
            "record_no": f"REC{str(m['meal_date']).replace('/', '')}{m['id']:03d}",
            "meal_name": m["meal_name"],
            "meal_date": m["meal_date"],
            "meal_time_slot": m.get("meal_time_slot") or "正餐",
            "amount": float(m.get("amount") or 0),
            "confidence": round(float(m.get("confidence") or 0), 2),
            "is_estimated": est,
            "label": "估算品項" if est else "已對齊碳係數",
            "carbon_kg": float(m.get("carbon_kg") or 0),
            "hidden_carbon_kg": float(m.get("hidden_carbon_kg") or 0),
            "note": m.get("note"),
            "items": items_by.get(m["id"], []),
        })
    return out


@router.get("")
def list_meal_records(
    start_date: Optional[str] = Query(default=None, description="起始日期 YYYY-MM-DD"),
    end_date: Optional[str] = Query(default=None, description="結束日期 YYYY-MM-DD"),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    start, end = validate_range(start_date, end_date)
    return {"status": "success", "data": _load_meals(user["phone"], start, end)}


@router.delete("/{meal_id}")
def delete_meal_record(meal_id: int, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM meal_records WHERE id=%s AND phone=%s", (meal_id, user["phone"]))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="找不到該筆餐點紀錄或無權刪除")
        cur.execute("DELETE FROM carbon_records WHERE source_kind='meal' AND parent_id=%s", (meal_id,))
    return {"status": "success", "message": "餐點紀錄已刪除"}
