"""數據收集：掃描電子發票／手動輸入消費明細（第四章 4.1.2.2）。

流程（表 4-1-2-1-1-4-4 掃描電子發票 AC 循序圖）：
  上傳發票資料 → 發票解析模組（解析發票表頭()、解析商品明細()）
  → AI 語意對齊模組（語意對齊品名()、產生信心分數()）
  → 計算碳排並寫入資料庫（儲存發票明細()、儲存推估紀錄()）→ 回傳計算結果
"""
import base64
import json
import re
import urllib.parse
import urllib.request
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import pymysql
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from alert_service import check_low_confidence_alert
from notification_service import check_weekly_high_carbon
from auth import get_current_user
from carbon_record_service import (
    DISCOUNT_PATTERN as DISCOUNT_NAME,
    align_many,
    confidence_threshold,
    build_record_row,
    insert_records,
    is_carbon_item,
    refresh_parent_totals,
    serialize_record,
)
from db import db_cursor, try_get_db_connection

router = APIRouter(prefix="/api/invoices", tags=["數據收集-發票"])

INVOICE_NO_PATTERN = re.compile(r"^[A-Z]{2}\d{8}$")

TRACK_CATEGORY_MAP: Dict[str, str] = {"FT": "一般消費", "FG": "餐飲消費"}

KNOWN_MERCHANT_MAP: Dict[str, Tuple[str, str]] = {
    "80344914": ("統一超商", "便利商店"),
    "22618874": ("全家便利商店", "便利商店"),
    "53152396": ("萊爾富", "便利商店"),
    "22099131": ("OK超商", "便利商店"),
}

FOOD_MERCHANT_CATEGORIES = ("餐飲消費", "餐飲食品", "便利商店")


# ---------------------------------------------------------------------------
# 資料模型
# ---------------------------------------------------------------------------
class InvoiceExtractRequest(BaseModel):
    invoice_type: str = Field("electronic", description="electronic 或 traditional")
    source_type: str = Field("qr", description="qr 或 manual")
    qr_raw_data: str = Field(..., description="發票 QR Code 原始字串或手動輸入 JSON")


class InvoiceItemInput(BaseModel):
    item_name: str = Field(..., min_length=1, max_length=120)
    quantity: float = Field(1.0, gt=0, description="數量（> 0，可為小數）")
    unit_price: float = Field(0.0, description="單價（折扣列可為負數）")
    amount: Optional[float] = Field(None, description="小計；未提供時以 數量 × 單價 計算")


class InvoiceCreateRequest(BaseModel):
    invoice_number: Optional[str] = Field(
        None, description="發票號碼：2 碼英文 + 8 碼數字；手動輸入消費明細時可留空，系統自動編號"
    )
    purchase_date: str = Field(..., description="開立日期 YYYY-MM-DD 或 YYYY/MM/DD")
    random_code: Optional[str] = Field(None, max_length=4)
    seller_tax_id: Optional[str] = Field(None, max_length=8)
    store_name: Optional[str] = Field(None, max_length=100)
    category_name: Optional[str] = Field(None, max_length=30)
    total_amount: float = Field(0.0, ge=0)
    source_type: str = Field("qr", description="qr / electronic / traditional")
    items: List[InvoiceItemInput] = Field(default_factory=list)
    overwrite: bool = Field(False, description="發票已存在時是否覆蓋")


# ---------------------------------------------------------------------------
# 發票解析模組
# ---------------------------------------------------------------------------
def format_date_slash(date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    cleaned = str(date_str).strip().replace("-", "/")
    if re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", cleaned):
        y, m, d = cleaned.split("/")
        return f"{int(y):04d}/{int(m):02d}/{int(d):02d}"
    return cleaned


def parse_purchase_date(raw: str) -> date:
    """開立日期：須為有效日期且不得晚於今日（表 4-1-2-1-2-2-1）。"""
    cleaned = str(raw or "").strip().replace("/", "-")
    roc = re.fullmatch(r"(\d{2,3})-(\d{1,2})-(\d{1,2})", cleaned)
    if roc:
        cleaned = f"{int(roc.group(1)) + 1911}-{roc.group(2)}-{roc.group(3)}"
    try:
        d = datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="發票日期格式錯誤，請使用 YYYY-MM-DD")
    if d > date.today():
        raise HTTPException(status_code=400, detail="發票日期不得晚於今日")
    return d


def decode_text_safely(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) >= 4 and len(cleaned) % 4 == 0 and re.fullmatch(r"[A-Za-z0-9+/=]+", cleaned):
        try:
            decoded_bytes = base64.b64decode(cleaned, validate=True)
            for enc in ("utf-8", "big5", "cp950"):
                try:
                    decoded_str = decoded_bytes.decode(enc).strip()
                    if (
                        decoded_str
                        and "�" not in decoded_str
                        and all(ord(ch) >= 32 or ch in "\r\n\t" for ch in decoded_str)
                    ):
                        return decoded_str
                except UnicodeDecodeError:
                    continue
        except Exception:
            pass
    return cleaned


def parse_roc_date_to_slash(roc_7digits: str) -> Optional[str]:
    if len(roc_7digits) == 7 and roc_7digits.isdigit():
        y, m, d = int(roc_7digits[0:3]) + 1911, int(roc_7digits[3:5]), int(roc_7digits[5:7])
        try:
            return date(y, m, d).strftime("%Y/%m/%d")
        except ValueError:
            return None
    return None


def parse_qr_header_amount(header: str) -> float:
    """總計額（第 30–37 碼）優先，其次銷售額（第 22–29 碼），皆為 16 進位。"""
    for start, end in ((29, 37), (21, 29)):
        seg = header[start:end].strip()
        if not re.fullmatch(r"[0-9A-Fa-f]{8}", seg):
            continue
        val = int(seg, 16)
        if val > 0:
            return float(val)
    return 0.0


def is_valid_item_name(name: str) -> bool:
    cleaned = name.strip()
    if not cleaned or re.fullmatch(r"\*+", cleaned) or re.fullmatch(r"-?\d+(\.\d+)?", cleaned):
        return False
    return True


def parse_detail_tokens(detail_section: str) -> List[Dict[str, Any]]:
    """解析 QR 明細：營業人自用區(**********):品目筆數:總品目筆數:中文編碼參數:品名:數量:單價...

    舊版只略過前 2 個數字欄位，但規格中品名前有「品目筆數、總品目筆數、編碼參數」3 個欄位。
    """
    tokens = [decode_text_safely(t).strip() for t in decode_text_safely(detail_section).split(":")]
    tokens = [t for t in tokens if t != "" and not re.fullmatch(r"\*+", t)]
    if len(tokens) >= 3 and tokens[0].isdigit() and tokens[1].isdigit() and tokens[2] in ("0", "1", "2"):
        tokens = tokens[3:]
    elif len(tokens) >= 2 and tokens[0].isdigit() and tokens[1] in ("0", "1", "2"):
        tokens = tokens[2:]

    items: List[Dict[str, Any]] = []
    idx = 0
    while idx + 2 < len(tokens):
        name = decode_text_safely(tokens[idx]).strip()
        try:
            qty = float(tokens[idx + 1].replace(",", ""))
            price = float(tokens[idx + 2].replace(",", ""))
        except ValueError:
            idx += 1
            continue
        if not is_valid_item_name(name) or qty == 0 or price == 0:
            idx += 1
            continue
        items.append(
            {
                "item_name": name,
                "quantity": abs(qty),
                "unit_price": price,
                "amount": round(abs(qty) * price, 2),
            }
        )
        idx += 3
    return items


def fetch_merchant_from_public_api(seller_tax_id: str) -> Tuple[Optional[str], Optional[str]]:
    """以政府資料開放平臺（商工登記）查詢統編對應之營業人名稱。"""
    if not re.fullmatch(r"\d{8}", seller_tax_id):
        return None, None
    url = (
        "https://data.gcis.nat.gov.tw/od/data/api/5F64D864-61CB-4D0D-8AD9-492047CC1EA6"
        f"?$format=json&$filter=Business_Accounting_NO%20eq%20{urllib.parse.quote(seller_tax_id)}&$skip=0&$top=1"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if isinstance(payload, list) and payload:
            row = payload[0]
            name = (row.get("Business_Name") or row.get("Company_Name") or "").strip()
            industry = str(row.get("Industry") or row.get("Business_Item") or "")
            category = "餐飲消費" if any(k in industry for k in ("餐飲", "食品", "飲料", "咖啡")) else "一般消費"
            if name:
                return name, category
    except Exception:
        pass
    return None, None


def lookup_merchant_category(seller_tax_id: Optional[str], invoice_number: str = "") -> Tuple[Optional[str], str]:
    prefix = invoice_number[:2].upper() if len(invoice_number) >= 2 else ""
    default_category = TRACK_CATEGORY_MAP.get(prefix, "一般消費")
    if not seller_tax_id:
        return None, default_category
    tax_key = seller_tax_id.strip()

    conn = try_get_db_connection()
    try:
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT merchant_name, category_name FROM merchant_categories WHERE seller_tax_id=%s",
                    (tax_key,),
                )
                row = cur.fetchone()
            if row and row.get("merchant_name"):
                return row["merchant_name"], row.get("category_name") or default_category

        name, cat = fetch_merchant_from_public_api(tax_key)
        if not name and tax_key in KNOWN_MERCHANT_MAP:
            name, cat = KNOWN_MERCHANT_MAP[tax_key]
        if not name:
            return None, default_category

        final_cat = cat or default_category
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO merchant_categories (seller_tax_id, merchant_name, category_name) "
                    "VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE merchant_name=VALUES(merchant_name), "
                    "category_name=VALUES(category_name)",
                    (tax_key, name[:100], final_cat),
                )
            conn.commit()
        return name, final_cat
    except Exception:
        return None, default_category
    finally:
        if conn is not None:
            conn.close()


def extract_invoice_content(raw_data: str, source_type: str = "qr") -> Dict[str, Any]:
    """解析發票表頭()、解析商品明細()。只做解析，不寫入資料庫。"""
    raw = decode_text_safely(raw_data)
    if not raw:
        raise ValueError("發票內容為空，無法解析")

    if source_type == "manual":
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("手動輸入資料需為 JSON 格式")
        invoice_number = str(payload.get("invoiceNumber") or payload.get("invoice_number") or "").strip().upper()
        purchase_date = format_date_slash(payload.get("invoiceDate") or payload.get("purchase_date"))
        seller_tax_id = str(payload.get("seller_tax_id") or "").strip() or None
        total_amount = round(float(payload.get("totalAmount") or payload.get("total_amount") or 0), 2)
        items = payload.get("items") or []
        random_code = str(payload.get("randomCode") or payload.get("random_code") or "").strip() or None
    else:
        header = raw[:77]
        if len(header) < 21 or not INVOICE_NO_PATTERN.fullmatch(header[0:10].upper()):
            raise ValueError("無法辨識的發票 QR Code（左側 QR 前 10 碼需為發票號碼）")
        invoice_number = header[0:10].upper()
        purchase_date = parse_roc_date_to_slash(header[10:17])
        random_code = header[17:21].strip() or None
        seller_tax_id = header[45:53].strip() if len(header) >= 53 else None
        total_amount = parse_qr_header_amount(header)
        items = parse_detail_tokens(raw[77:]) if len(raw) > 77 else []

    merchant_raw, category_name = lookup_merchant_category(seller_tax_id, invoice_number)
    return {
        "invoice_number": invoice_number,
        "purchase_date": purchase_date,
        "random_code": random_code,
        "seller_tax_id": seller_tax_id,
        "store_name": merchant_raw,
        "category_name": category_name,
        "total_amount": total_amount,
        "items": items,
    }


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@router.post("/extract")
def extract_invoice(req: InvoiceExtractRequest, _user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    try:
        parsed = extract_invoice_content(req.qr_raw_data, req.source_type)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "success", "source_type": req.source_type, "data": parsed}


def _merchant_label(store: Optional[str], seller_tax_id: Optional[str], invoice_number: str, category: str) -> str:
    label = store or (f"統編 {seller_tax_id}" if seller_tax_id else f"{invoice_number[:2]}字軌")
    return f"{label} · {category}"


def _auto_invoice_number(phone: str) -> str:
    """手動輸入消費明細未提供發票號碼時，產生 MN + 8 碼流水號（同一使用者內不重複）。"""
    with db_cursor() as cur:
        cur.execute(
            "SELECT invoice_number FROM invoices WHERE phone=%s AND invoice_number LIKE 'MN%%' "
            "ORDER BY invoice_number DESC LIMIT 1",
            (phone,),
        )
        row = cur.fetchone()
    last = int(row["invoice_number"][2:]) if row and row["invoice_number"][2:].isdigit() else 0
    return f"MN{last + 1:08d}"


def _prepare_invoice(req: InvoiceCreateRequest, phone: str) -> Dict[str, Any]:
    """檢查欄位格式()、解析商品明細並語意對齊品名()、計算碳排()（不寫入資料庫）。"""
    raw_no = (req.invoice_number or "").strip().upper().replace("-", "")
    if raw_no:
        invoice_number = raw_no
        if not INVOICE_NO_PATTERN.fullmatch(invoice_number):
            raise HTTPException(status_code=400, detail="發票號碼格式錯誤，需為 2 碼英文 + 8 碼數字")
    elif req.source_type in ("traditional", "electronic", "manual"):
        invoice_number = _auto_invoice_number(phone)
    else:
        raise HTTPException(status_code=400, detail="掃描發票缺少發票號碼")
    purchase_day = parse_purchase_date(req.purchase_date)
    seller_tax_id = (req.seller_tax_id or "").strip() or None
    if seller_tax_id and not re.fullmatch(r"\d{8}", seller_tax_id):
        seller_tax_id = None
    source_type = req.source_type if req.source_type in ("qr", "electronic", "traditional") else (
        "traditional" if req.source_type == "manual" else "qr"
    )

    store_name = (req.store_name or "").strip() or None
    category_name = (req.category_name or "").strip()
    if not store_name or not category_name:
        looked_name, looked_cat = lookup_merchant_category(seller_tax_id, invoice_number)
        store_name = store_name or looked_name
        category_name = category_name or looked_cat

    items = []
    for it in req.items:
        # 手動輸入：單價需 ≥ 0（表 4-1-2-1-2-2-1）；掃描的發票明細可能含負數折扣列，照實記錄
        manual = req.source_type in ("traditional", "electronic", "manual")
        if manual and float(it.unit_price) < 0 and not DISCOUNT_NAME.search(it.item_name):
            raise HTTPException(status_code=400, detail=f"「{it.item_name}」的單價不可為負數")
        name = decode_text_safely(it.item_name).strip()[:120]
        qty = round(float(it.quantity), 2)
        amount = round(float(it.amount) if it.amount is not None else qty * float(it.unit_price), 2)
        unit_price = round(float(it.unit_price) or (amount / qty if qty else 0), 2)
        if name:
            items.append({"item_name": name, "quantity": qty, "unit_price": unit_price, "amount": amount})

    items_sum = round(sum(i["amount"] for i in items), 2)
    total_amount = round(req.total_amount, 2) if req.total_amount > 0 else max(items_sum, 0.0)
    if total_amount <= 0 and not items:
        raise HTTPException(status_code=400, detail="請輸入發票金額或至少一筆商品明細")

    fallback_cat = "food" if category_name in FOOD_MERCHANT_CATEGORIES else "living"
    carbon_targets = [
        (idx, it) for idx, it in enumerate(items) if is_carbon_item(it["item_name"], it["amount"])
    ]
    # 先對齊（可能呼叫外部模型），再開啟資料庫交易，避免長時間佔用連線
    aligned_results = align_many([(it["item_name"], it["quantity"], fallback_cat) for _, it in carbon_targets])
    if not items and total_amount > 0:
        # 無逐項明細：以整張發票金額對應之類別平均推估（標示為估算）
        aligned_results = align_many([(f"{category_name}消費", 1.0, fallback_cat)])

    return {
        "invoice_number": invoice_number,
        "purchase_day": purchase_day,
        "seller_tax_id": seller_tax_id,
        "source_type": source_type,
        "store_name": store_name,
        "category_name": category_name,
        "items": items,
        "total_amount": total_amount,
        "carbon_targets": carbon_targets,
        "aligned_results": aligned_results,
        "merchant_name": _merchant_label(store_name, seller_tax_id, invoice_number, category_name),
        "calc_label": "逐項商品明細推估" if items else f"無逐項明細，依「{category_name}」類別平均推估",
    }


@router.post("/preview")
def preview_invoice(req: InvoiceCreateRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """掃描結果 UI（4.1.2.2.1）：解析、語意對齊並計算碳排後回傳，不寫入資料庫，供使用者修正後再確認儲存。"""
    prep = _prepare_invoice(req, user["phone"])
    aligned_by_idx = {idx: res for (idx, _), res in zip(prep["carbon_targets"], prep["aligned_results"])}
    threshold = confidence_threshold()
    out_items = []
    for idx, it in enumerate(prep["items"]):
        res = aligned_by_idx.get(idx)
        conf = float(res.get("confidence") or 0) if res else None
        out_items.append({
            **it,
            "standard_name": res.get("factor_name") if res else None,
            "carbon_kg": float(res.get("total_kg_co2e") or 0) if res else 0.0,
            "confidence": round(conf, 2) if conf is not None else None,
            "is_estimated": (bool(res.get("is_estimated")) or conf < threshold) if res else None,
        })
    with db_cursor() as cur:
        cur.execute(
            "SELECT 1 FROM invoices WHERE phone=%s AND invoice_number=%s", (user["phone"], prep["invoice_number"])
        )
        duplicate = bool(cur.fetchone())
    return {
        "status": "success",
        "data": {
            "invoice_number": prep["invoice_number"] if (req.invoice_number or "").strip() else None,
            "purchase_date": prep["purchase_day"].isoformat(),
            "seller_tax_id": prep["seller_tax_id"],
            "store_name": prep["store_name"],
            "category_name": prep["category_name"],
            "total_amount": prep["total_amount"],
            "items": out_items,
            "carbon_kg": round(sum(float(r.get("total_kg_co2e") or 0) for r in prep["aligned_results"]), 4),
            "is_duplicate": duplicate,
        },
    }


@router.post("")
def create_invoice(req: InvoiceCreateRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """確認儲存()：儲存發票主檔與明細，並寫入碳排推估紀錄。碳排一律由伺服器計算。"""
    phone = user["phone"]
    prep = _prepare_invoice(req, phone)
    invoice_number = prep["invoice_number"]
    purchase_day = prep["purchase_day"]
    seller_tax_id = prep["seller_tax_id"]
    source_type = prep["source_type"]
    store_name = prep["store_name"]
    category_name = prep["category_name"]
    items = prep["items"]
    total_amount = prep["total_amount"]
    carbon_targets = prep["carbon_targets"]
    aligned_results = prep["aligned_results"]
    merchant_name = prep["merchant_name"]
    calc_label = prep["calc_label"]

    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT id FROM invoices WHERE phone=%s AND invoice_number=%s", (phone, invoice_number)
        )
        existing = cur.fetchone()
        if existing and not req.overwrite:
            # Invoice.checkDuplicate()
            raise HTTPException(status_code=409, detail="此發票已登錄過")
        if existing:
            cur.execute("DELETE FROM carbon_records WHERE source_kind='invoice' AND parent_id=%s", (existing["id"],))
            cur.execute("DELETE FROM invoices WHERE id=%s", (existing["id"],))

        try:
            cur.execute(
                """
                INSERT INTO invoices (phone, invoice_number, purchase_date, random_code, seller_tax_id,
                    merchant_name, store_name, category_name, total_amount, calc_label, source_type)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (phone, invoice_number, purchase_day.strftime("%Y/%m/%d"), (req.random_code or None),
                 seller_tax_id, merchant_name[:150], store_name, category_name, total_amount,
                 calc_label, source_type),
            )
        except pymysql.err.IntegrityError:
            raise HTTPException(status_code=409, detail="此發票已登錄過")
        invoice_id = cur.lastrowid

        item_ids: List[int] = []
        for it in items:
            cur.execute(
                "INSERT INTO invoice_items (invoice_id, item_name, quantity, unit_price, amount) "
                "VALUES (%s,%s,%s,%s,%s)",
                (invoice_id, it["item_name"], it["quantity"], it["unit_price"], it["amount"]),
            )
            item_ids.append(cur.lastrowid)

        rows = []
        if items:
            for (idx, it), aligned in zip(carbon_targets, aligned_results):
                rows.append(build_record_row(
                    phone=phone, source_kind="invoice", parent_id=invoice_id, detail_id=item_ids[idx],
                    record_date=purchase_day, raw_item_name=it["item_name"], quantity=it["quantity"],
                    unit_label=None, amount=it["amount"], aligned=aligned,
                ))
        elif aligned_results:
            rows.append(build_record_row(
                phone=phone, source_kind="invoice", parent_id=invoice_id, detail_id=None,
                record_date=purchase_day, raw_item_name=f"{category_name}（無逐項明細）", quantity=1,
                unit_label=None, amount=total_amount, aligned={**aligned_results[0], "is_estimated": True},
            ))
        insert_records(cur, rows)
        totals = refresh_parent_totals(cur, "invoice", invoice_id)

    check_low_confidence_alert()
    weekly = check_weekly_high_carbon(phone, purchase_day)
    return {
        "status": "success",
        "message": "發票已儲存並完成碳排推估",
        "weekly_alert": weekly,
        "data": _load_invoice(invoice_id, phone),
        "totals": totals,
    }


def _serialize_invoice(inv: Dict[str, Any], items: List[Dict[str, Any]], records: List[Dict[str, Any]]) -> Dict[str, Any]:
    rec_by_detail = {r["detail_id"]: r for r in records if r.get("detail_id")}
    out_items = []
    for it in items:
        rec = rec_by_detail.get(it["id"])
        out_items.append({
            "id": it["id"],
            "item_name": decode_text_safely(it["item_name"]),
            "quantity": float(it["quantity"]),
            "unit_price": float(it["unit_price"]),
            "amount": float(it["amount"]),
            "carbon_kg": float(rec["total_carbon"]) if rec else 0.0,
            "confidence": round(float(rec["confidence"]), 2) if rec else None,
            "is_estimated": bool(rec["is_estimated"]) if rec else None,
            "standard_name": rec.get("standard_name") if rec else None,
            "record_id": rec["id"] if rec else None,
        })
    return {
        "id": inv["id"],
        "invoice_number": inv["invoice_number"],
        "purchase_date": format_date_slash(inv.get("purchase_date")),
        "random_code": inv.get("random_code"),
        "seller_tax_id": inv.get("seller_tax_id"),
        "merchant_name": inv["merchant_name"],
        "store_name": inv.get("store_name"),
        "category_name": inv["category_name"],
        "total_amount": float(inv["total_amount"]),
        "carbon_kg": float(inv.get("carbon_kg") or 0),
        "hidden_carbon_kg": float(inv.get("hidden_carbon_kg") or 0),
        "calc_label": inv.get("calc_label"),
        "source_type": inv.get("source_type") or "qr",
        "items": out_items,
        "records": [serialize_record(r) for r in records],
    }


def _load_invoices(phone: str, invoice_id: Optional[int] = None) -> List[Dict[str, Any]]:
    with db_cursor() as cur:
        if invoice_id is None:
            cur.execute("SELECT * FROM invoices WHERE phone=%s ORDER BY purchase_date DESC, id DESC", (phone,))
        else:
            cur.execute("SELECT * FROM invoices WHERE phone=%s AND id=%s", (phone, invoice_id))
        invoices = cur.fetchall()
        if not invoices:
            return []
        ids = [inv["id"] for inv in invoices]
        ph = ",".join(["%s"] * len(ids))
        cur.execute(f"SELECT * FROM invoice_items WHERE invoice_id IN ({ph}) ORDER BY id", ids)
        items = cur.fetchall()
        cur.execute(
            f"SELECT * FROM carbon_records WHERE source_kind='invoice' AND parent_id IN ({ph}) ORDER BY id", ids
        )
        records = cur.fetchall()

    items_by: Dict[int, list] = {i: [] for i in ids}
    for it in items:
        items_by[it["invoice_id"]].append(it)
    recs_by: Dict[int, list] = {i: [] for i in ids}
    for r in records:
        recs_by[r["parent_id"]].append(r)
    return [_serialize_invoice(inv, items_by[inv["id"]], recs_by[inv["id"]]) for inv in invoices]


def _load_invoice(invoice_id: int, phone: str) -> Dict[str, Any]:
    found = _load_invoices(phone, invoice_id)
    if not found:
        raise HTTPException(status_code=404, detail="找不到該筆發票")
    return found[0]


@router.get("")
def list_invoices(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"status": "success", "data": _load_invoices(user["phone"])}


@router.get("/{invoice_id}")
def get_invoice(invoice_id: int, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"status": "success", "data": _load_invoice(invoice_id, user["phone"])}


@router.delete("/{invoice_id}")
def delete_invoice(invoice_id: int, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM invoices WHERE id=%s AND phone=%s", (invoice_id, user["phone"]))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="找不到該筆發票或無權刪除")
        cur.execute("DELETE FROM carbon_records WHERE source_kind='invoice' AND parent_id=%s", (invoice_id,))
    return {"status": "success", "message": "發票已刪除"}
