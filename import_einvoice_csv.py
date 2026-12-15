"""匯入「財政部電子發票整合服務平台 → 手機條碼發票查詢」下載的 CSV 消費明細。

用法（在 carbon-backend 資料夾執行，只用 Python 內建套件）：
    python import_einvoice_csv.py 14599914_20261213012926.csv
    python import_einvoice_csv.py 檔名.csv --phone 0912345678

執行後會詢問網站帳號的手機與密碼（密碼輸入時不會顯示），
接著依「發票號碼」把同一張發票的品項合併，逐張寫入你的帳號；
碳排由後端依環境部係數與 AI 語意對齊自動計算。

注意：
  - 請直接用平台下載的原始 CSV，不要先用 Excel 另存（Excel 可能改掉號碼或日期格式）。
  - 已匯入過的發票會自動略過（不會重複）。
  - 「作廢」的發票不匯入；負數金額（優惠、折扣）會照實記錄，但不計碳排。
"""
import argparse
import csv
import getpass
import io
import json
import re
import sys
import urllib.error
import urllib.request
from collections import OrderedDict

DEFAULT_BASE = "https://carbon-backend-production-fcf9bbe5.up.railway.app"


def api(base, path, method="GET", body=None, token=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            return e.code, {}


def read_csv_rows(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp950", "big5", "utf-16"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        sys.exit("無法辨識 CSV 編碼，請確認是平台下載的原始檔案")
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if len(rows) < 2:
        sys.exit("CSV 沒有資料")
    return rows[0], rows[1:]


def find_col(header, *must, exclude=()):
    for i, h in enumerate(header):
        name = h.strip()
        if all(m in name for m in must) and not any(x in name for x in exclude):
            return i
    return None


def to_number(s, default=0.0):
    s = str(s or "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return default


def to_date(s):
    s = re.sub(r"\D", "", str(s or ""))
    if len(s) == 8:
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) == 7:  # 民國年 1141030
        return f"{int(s[0:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"
    return None


def guess_category(store):
    s = store or ""
    if re.search(r"便利|統一超商|全家|萊爾富|OK|來來", s):
        return "便利商店"
    if re.search(r"全聯|家樂福|大潤發|好市多|愛買|美廉社|超市|量販", s):
        return "量販超市"
    if re.search(r"餐|食|飯|麵|堡|咖啡|茶|飲|小吃|廚|鍋|麥當勞|肯德基|摩斯|優食|外送", s):
        return "餐飲消費"
    return "一般消費"


def build_invoices(header, rows):
    c_no = find_col(header, "發票號碼")
    c_date = find_col(header, "發票日期")
    c_total = find_col(header, "發票金額")
    c_status = find_col(header, "發票狀態")
    c_seller_id = find_col(header, "賣方", "統")
    c_seller = find_col(header, "賣方名稱")
    c_name = find_col(header, "品名")
    c_qty = find_col(header, "數量")
    c_price = find_col(header, "單價")
    c_amount = find_col(header, "消費明細", "金額")
    missing = [n for n, c in [("發票號碼", c_no), ("發票日期", c_date), ("品名", c_name)] if c is None]
    if missing:
        sys.exit(f"CSV 缺少欄位：{'、'.join(missing)}。標題列為：{header}")

    def cell(r, c):
        return r[c].strip() if c is not None and c < len(r) else ""

    invoices = OrderedDict()
    skipped_void = set()
    for r in rows:
        raw_no = re.sub(r"[^A-Za-z0-9*]", "", cell(r, c_no)).upper()
        if not re.fullmatch(r"[A-Z]{2}[0-9*]{8}", raw_no):
            continue
        if "作廢" in cell(r, c_status):
            skipped_void.add(raw_no)
            continue
        # 蝦皮等平台的號碼末 3 碼被遮成 ***：依日期＋賣方補上固定數字（與網站匯入相同算法）
        group_key = f"{raw_no}|{cell(r, c_date)}|{cell(r, c_seller_id)}"
        no = fill_masked(raw_no, group_key)
        inv = invoices.get(group_key)
        if inv is None:
            store = cell(r, c_seller)
            tax_id = re.sub(r"\D", "", cell(r, c_seller_id))
            inv = invoices[group_key] = {
                "invoice_number": no,
                "purchase_date": to_date(cell(r, c_date)),
                "store_name": store or None,
                "seller_tax_id": tax_id if len(tax_id) == 8 else None,
                "category_name": guess_category(store),
                "total_amount": to_number(cell(r, c_total)),
                "source_type": "qr",
                "items": [],
            }
        name = cell(r, c_name)
        if not name:
            continue
        qty = to_number(cell(r, c_qty), 1.0)
        price = to_number(cell(r, c_price), 0.0)
        amount = to_number(cell(r, c_amount), qty * price)
        if qty <= 0:
            # 平台把贈品記為數量 0、金額 0（例：套餐附的飲料），仍以 1 份計碳排、金額 0
            qty, price, amount = 1.0, 0.0, 0.0
        if amount < 0 and price > 0:
            price = -price
        inv["items"].append({"item_name": name[:120], "quantity": qty, "unit_price": price, "amount": amount})
    # 店名看不出類別時（如連鎖餐廳的公司名稱），改由品項判斷是否為餐飲
    food = re.compile(r"堡|飯|麵|薯|派|蛋|雞|豬|牛|奶|茶|咖啡|飲|餐|便當|飯糰|巧克力|餅|湯|麵包|吐司|沙拉|可樂|雪碧|果汁|豆漿|乳|零食|洋芋片|海苔|糖")
    for inv in invoices.values():
        non_food = re.compile(r"飯店|茶樹|菜瓜布|奶瓶")  # 含食物字但不是食物
        if inv["category_name"] == "一般消費" and any(
            food.search(non_food.sub("", it["item_name"])) and it["amount"] >= 0 for it in inv["items"]
        ):
            inv["category_name"] = "餐飲消費"
        # 財政部 CSV 的「發票金額」欄每列填的是該品項金額，不是整張總額：改用明細加總（含折扣負數）
        items_sum = round(sum(float(it["amount"] or 0) for it in inv["items"]), 2)
        if len(inv["items"]) > 1 or items_sum > 0:
            inv["total_amount"] = max(items_sum, 0.0)
    return list(invoices.values()), skipped_void


def fill_masked(no: str, key: str) -> str:
    stars = no.count("*")
    if not stars:
        return no
    h = 0
    for ch in key:
        h = (h * 31 + ord(ch)) % 1000000007
    digits = str(h % 10 ** stars).zfill(stars)
    it = iter(digits)
    return re.sub(r"\*", lambda _m: next(it), no)


def main():
    ap = argparse.ArgumentParser(description="匯入電子發票整合服務平台下載的 CSV")
    ap.add_argument("csv", help="平台下載的 CSV 檔案路徑")
    ap.add_argument("--base", default=DEFAULT_BASE, help="後端網址")
    ap.add_argument("--phone", help="網站登入手機（未提供會詢問）")
    ap.add_argument("--password", help="網站登入密碼（未提供會詢問，輸入時不顯示）")
    ap.add_argument("--dry-run", action="store_true", help="只解析、不寫入，先看看會匯入哪些資料")
    args = ap.parse_args()

    header, rows = read_csv_rows(args.csv)
    invoices, void = build_invoices(header, rows)
    item_count = sum(len(i["items"]) for i in invoices)
    print(f"讀到 {len(invoices)} 張發票、{item_count} 個品項（略過作廢 {len(void)} 張）")
    if args.dry_run:
        for inv in invoices[:10]:
            names = "、".join(it["item_name"] for it in inv["items"])
            print(f"  {inv['purchase_date']} {inv['invoice_number']} {inv['store_name']}：{names}")
        if len(invoices) > 10:
            print(f"  ……其餘 {len(invoices) - 10} 張")
        return

    base = args.base.rstrip("/")
    phone = args.phone or input("網站登入手機：").strip()
    password = args.password or getpass.getpass("網站登入密碼：")
    status, res = api(base, "/api/login", "POST", {"phone": phone, "password": password})
    if status != 200:
        sys.exit(f"登入失敗（{status}）：{res.get('detail') or res}。請先在網站註冊這支手機")
    token = res["token"]

    ok = dup = fail = 0
    total_kg = 0.0
    for n, inv in enumerate(invoices, 1):
        if not inv["purchase_date"] or not inv["items"]:
            fail += 1
            print(f"  {inv['invoice_number']} 缺少日期或品項，略過")
            continue
        status, res = api(base, "/api/invoices", "POST", inv, token)
        if status == 200:
            ok += 1
            total_kg += float(res.get("data", {}).get("carbon_kg") or 0)
        elif status == 409:
            dup += 1
        else:
            fail += 1
            print(f"  {inv['invoice_number']} 失敗（{status}）：{res.get('detail') or res}")
        if n % 10 == 0:
            print(f"  進度 {n}/{len(invoices)}")

    print("\n完成！")
    print(f"  新匯入 {ok} 張、已存在略過 {dup} 張、失敗 {fail} 張")
    print(f"  新匯入發票的碳排合計約 {total_kg:.2f} kg CO2e")


if __name__ == "__main__":
    main()
