"""為改版前建立、尚無「碳排推估紀錄」的發票與餐點補做語意對齊與碳排推估。

使用方式（與主程式相同的資料庫環境變數）：
    python backfill_carbon_records.py
可重複執行；已有推估紀錄的發票／餐點會略過。
"""
from datetime import datetime

from carbon_normalization import convert_unit_to_factor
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
            unit = it.get("unit") or "公克 (g)"
            qty = float(it["quantity"] or 0)
            if "公克" in unit or "公斤" in unit or unit.lower() in ("g", "kg"):
                grams = convert_unit_to_factor(qty, unit) * 1000.0
                queries.append((f"{it['ingredient_name']} {round(grams, 2):g}g", 1.0))
            else:
                queries.append((it["ingredient_name"], qty or 1.0))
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


if __name__ == "__main__":
    ensure_schema()
    print(f"已補建 {backfill_invoices()} 張發票、{backfill_meals()} 筆餐點的碳排推估紀錄")
