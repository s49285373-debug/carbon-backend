"""為改版前建立、尚無「碳排推估紀錄」的發票與餐點補做語意對齊與碳排推估。

使用方式（與主程式相同的資料庫環境變數）：
    python backfill_carbon_records.py            # 只補建沒有推估紀錄的發票／餐點
    python backfill_carbon_records.py --realign  # 係數庫更新後，全部重新對齊（保留管理者校正過的）
可重複執行；已有推估紀錄的發票／餐點會略過。
係數種子檔更新後，後端啟動時也會自動執行 realign_all()。
"""
import sys
from datetime import datetime

from meal_service import _normalize_unit, _query_text
from carbon_record_service import align_many, build_record_row, insert_records, is_carbon_item, refresh_parent_totals
from db import db_cursor, ensure_schema


def _to_date(text):
    return datetime.strptime(str(text).replace("-", "/")[:10], "%Y/%m/%d").date()


def backfill_invoices() -> int:
    with db_cursor() as cur:
        cur.execute(
            "SELECT i.* FROM invoices i WHERE NOT EXISTS "
            "(SELECT 1 FROM carbon_records c WHERE c.source_kind='invoice' AND c.parent_id=i.id)"
        )
        invoices = cur.fetchall()
    done = 0
    for inv in invoices:
        with db_cursor() as cur:
            cur.execute("SELECT * FROM invoice_items WHERE invoice_id=%s ORDER BY id", (inv["id"],))
            items = [i for i in cur.fetchall() if is_carbon_item(i["item_name"], float(i["amount"] or 0))]
        if not items:
            continue
        fallback = "food" if inv.get("category_name") in ("餐飲消費", "餐飲食品", "便利商店") else "living"
        aligned = align_many([(i["item_name"], float(i["quantity"] or 1), fallback) for i in items])
        day = _to_date(inv["purchase_date"])
        rows = [
            build_record_row(
                phone=inv["phone"], source_kind="invoice", parent_id=inv["id"], detail_id=it["id"],
                record_date=day, raw_item_name=it["item_name"], quantity=float(it["quantity"] or 1),
                unit_label=None, amount=float(it["amount"] or 0), aligned=res,
            )
            for it, res in zip(items, aligned)
        ]
        with db_cursor(commit=True) as cur:
            insert_records(cur, rows)
            refresh_parent_totals(cur, "invoice", inv["id"])
        done += 1
    return done


def backfill_meals() -> int:
    with db_cursor() as cur:
        cur.execute(
            "SELECT m.* FROM meal_records m WHERE NOT EXISTS "
            "(SELECT 1 FROM carbon_records c WHERE c.source_kind='meal' AND c.parent_id=m.id)"
        )
        meals = cur.fetchall()
    done = 0
    for meal in meals:
        with db_cursor() as cur:
            cur.execute("SELECT * FROM meal_items WHERE meal_id=%s ORDER BY id", (meal["id"],))
            items = cur.fetchall()
        if not items:
            continue
        queries = []
        for it in items:
            # 與新增餐點（meal_service）相同的規則：重量／容量寫進品名、數量 1；「份」以份數為數量
            try:
                unit = _normalize_unit(it.get("unit") or "公克 (g)")
            except Exception:
                unit = "份"
            qty = float(it["quantity"] or 0)
            queries.append((_query_text(it["ingredient_name"], qty, unit), (qty or 1.0) if unit == "份" else 1.0))
        aligned = align_many([(q, n, "food") for q, n in queries])
        day = _to_date(meal["meal_date"])
        rows = [
            build_record_row(
                phone=meal["phone"], source_kind="meal", parent_id=meal["id"], detail_id=it["id"],
                record_date=day, raw_item_name=q, quantity=n, unit_label=it.get("unit"),
                amount=0, aligned=res,
            )
            for it, (q, n), res in zip(items, queries, aligned)
        ]
        with db_cursor(commit=True) as cur:
            insert_records(cur, rows)
            refresh_parent_totals(cur, "meal", meal["id"])
        done += 1
    return done


def clear_uncorrected_records() -> int:
    """刪除「沒有任何管理者校正」的發票／餐點推估紀錄，以便用新係數重新推估。"""
    with db_cursor() as cur:
        cur.execute("SELECT DISTINCT source_kind, parent_id FROM carbon_records WHERE audit_status='corrected'")
        keep = {(r["source_kind"], r["parent_id"]) for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT source_kind, parent_id FROM carbon_records")
        targets = [(r["source_kind"], r["parent_id"]) for r in cur.fetchall() if (r["source_kind"], r["parent_id"]) not in keep]
    removed = 0
    for kind, pid in targets:
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM carbon_records WHERE source_kind=%s AND parent_id=%s", (kind, pid))
            removed += cur.rowcount
    return removed


def realign_all() -> str:
    """係數庫更新後重新對齊所有未經校正的紀錄。"""
    from carbon_moenv_service import invalidate_factor_cache

    invalidate_factor_cache()
    removed = clear_uncorrected_records()
    inv = backfill_invoices()
    meals = backfill_meals()
    return f"清除 {removed} 筆舊推估，重新推估 {inv} 張發票、{meals} 筆餐點"


if __name__ == "__main__":
    ensure_schema()
    if "--realign" in sys.argv:
        print(realign_all())
    else:
        print(f"已補建 {backfill_invoices()} 張發票、{backfill_meals()} 筆餐點的碳排推估紀錄")
