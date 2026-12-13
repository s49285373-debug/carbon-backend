"""產生展示用的測試資料（發票 + 餐點），透過後端 API 寫入，碳排由後端自動計算。

用法（在 carbon-backend 資料夾執行，只用 Python 內建套件，不用另外安裝）：
    python generate_demo_data.py
    python generate_demo_data.py --count 100 --meals 20 --phone 0911111111 --password demo1234

預設會：
  1. 註冊（或登入）測試帳號 0911111111 / demo1234（暱稱「展示帳號」）
  2. 建立 100 張最近 60 天內的發票（台灣常見通路與商品、合理價格）
  3. 建立 20 筆餐點紀錄
重複執行會再新增一批（發票號碼隨機，不會重複）。
"""
import argparse
import json
import random
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta

DEFAULT_BASE = "https://carbon-backend-production-fcf9bbe5.up.railway.app"

# 通路：(店名, 類別, 字軌常見前綴)
STORES = [
    ("統一超商", "便利商店", ["FG", "FT", "GX"]),
    ("全家便利商店", "便利商店", ["FC", "HV", "KJ"]),
    ("萊爾富", "便利商店", ["EM", "JN"]),
    ("全聯福利中心", "量販超市", ["MZ", "PQ"]),
    ("家樂福", "量販超市", ["QA", "RB"]),
]

# 商品：(品名, 單價範圍, 數量範圍, 適用通路類別)
CONVENIENCE_ITEMS = [
    ("茶裏王日式無糖綠茶 600ml", (25, 29), (1, 2)),
    ("茉莉茶園-蘋果紅茶TR600", (25, 25), (1, 2)),
    ("麥香紅茶 300ml", (10, 12), (1, 3)),
    ("麥香奶茶 300ml", (10, 12), (1, 3)),
    ("可口可樂 600ml", (29, 35), (1, 2)),
    ("悅氏礦泉水 600ml", (20, 22), (1, 2)),
    ("瓶裝水 1500ml", (25, 30), (1, 1)),
    ("林鳳營鮮乳 936ml", (88, 95), (1, 1)),
    ("光泉鮮乳 290ml", (32, 35), (1, 2)),
    ("統一豆漿 450ml", (25, 28), (1, 2)),
    ("City Cafe 美式咖啡", (45, 55), (1, 1)),
    ("御飯糰-鮪魚", (30, 35), (1, 2)),
    ("御飯糰-肉鬆", (30, 35), (1, 2)),
    ("雞胸肉沙拉", (59, 69), (1, 1)),
    ("排骨便當", (79, 89), (1, 1)),
    ("滷雞腿便當", (85, 95), (1, 1)),
    ("牛肉燴飯", (89, 99), (1, 1)),
    ("茶葉蛋", (10, 13), (1, 2)),
    ("來一客杯麵鮮蝦魚板風味", (25, 25), (1, 2)),
    ("統一肉燥麵", (12, 15), (1, 3)),
    ("優酪乳 200ml", (25, 30), (1, 2)),
    ("抽取式衛生紙 110抽", (15, 20), (1, 2)),
]

MARKET_ITEMS = [
    ("國產豬肉片 300g", (110, 140), (1, 2)),
    ("豬五花肉 500g", (180, 220), (1, 1)),
    ("台灣雞胸肉 600g", (120, 150), (1, 1)),
    ("白肉雞腿 500g", (110, 135), (1, 1)),
    ("美國牛排 300g", (199, 299), (1, 1)),
    ("台灣鮮蛋 10顆", (65, 75), (1, 1)),
    ("板豆腐 300g", (25, 32), (1, 2)),
    ("高麗菜 1顆", (39, 69), (1, 1)),
    ("青江菜 300g", (29, 39), (1, 1)),
    ("香蕉 1kg", (49, 69), (1, 1)),
    ("林鳳營鮮乳 1857ml", (155, 175), (1, 1)),
    ("無糖豆漿 1857ml", (75, 89), (1, 1)),
    ("台梗9號白米 3kg", (219, 289), (1, 1)),
    ("陽春麵條 600g", (39, 55), (1, 1)),
    ("大豆沙拉油 2L", (169, 199), (1, 1)),
    ("醬油 500ml", (69, 89), (1, 1)),
    ("原味優格 400g", (69, 85), (1, 1)),
    ("瓶裝水 2000ml", (25, 35), (1, 4)),
    ("大捲筒衛生紙 12捲", (199, 259), (1, 1)),
    ("抽取式衛生紙 110抽x10包", (159, 199), (1, 1)),
    ("洗碗精 1000ml", (69, 99), (1, 1)),
    ("洗髮精 1000ml", (199, 299), (1, 1)),
    ("沐浴乳 1000ml", (149, 229), (1, 1)),
    ("洗衣粉 1.9kg", (189, 239), (1, 1)),
]

MEALS = [
    ("蒜泥白肉便當", [("國產豬肉", 120, "公克 (g)"), ("白飯", 200, "公克 (g)"), ("青菜", 100, "公克 (g)")]),
    ("雞胸肉沙拉", [("雞胸肉", 150, "公克 (g)"), ("青菜", 120, "公克 (g)"), ("雞蛋", 1, "份")]),
    ("番茄炒蛋飯", [("雞蛋", 2, "份"), ("番茄", 150, "公克 (g)"), ("白飯", 200, "公克 (g)")]),
    ("麻婆豆腐飯", [("豆腐", 200, "公克 (g)"), ("豬絞肉", 60, "公克 (g)"), ("白飯", 200, "公克 (g)")]),
    ("牛肉麵", [("牛肉", 150, "公克 (g)"), ("麵條", 200, "公克 (g)"), ("青菜", 50, "公克 (g)")]),
    ("滷肉飯", [("豬肉", 80, "公克 (g)"), ("白飯", 200, "公克 (g)"), ("滷蛋", 1, "份")]),
    ("烤雞腿便當", [("雞腿", 200, "公克 (g)"), ("白飯", 200, "公克 (g)"), ("青菜", 100, "公克 (g)")]),
    ("豆漿蛋餅早餐", [("豆漿", 450, "毫升 (ml)"), ("雞蛋", 1, "份"), ("麵粉", 60, "公克 (g)")]),
    ("鮮奶燕麥早餐", [("鮮乳", 290, "毫升 (ml)"), ("燕麥", 50, "公克 (g)"), ("香蕉", 120, "公克 (g)")]),
    ("清炒時蔬豆腐", [("豆腐", 150, "公克 (g)"), ("青菜", 200, "公克 (g)"), ("白飯", 150, "公克 (g)")]),
]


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
            payload = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            payload = {}
        return e.code, payload


def login_or_register(base, phone, password, nickname):
    status, res = api(base, "/api/login", "POST", {"phone": phone, "password": password})
    if status == 200:
        return res["token"], res.get("role")
    status, res = api(base, "/api/register", "POST", {"phone": phone, "password": password, "nickname": nickname})
    if status not in (200, 201):
        sys.exit(f"註冊失敗（{status}）：{res.get('detail') or res}")
    status, res = api(base, "/api/login", "POST", {"phone": phone, "password": password})
    if status != 200:
        sys.exit(f"登入失敗（{status}）：{res.get('detail') or res}")
    return res["token"], res.get("role")


def make_invoice(day, used_numbers):
    store, category, prefixes = random.choice(STORES)
    pool = CONVENIENCE_ITEMS if category == "便利商店" else MARKET_ITEMS
    n_items = random.randint(1, 4) if category == "便利商店" else random.randint(2, 6)
    picks = random.sample(pool, n_items)
    items = []
    for name, (pmin, pmax), (qmin, qmax) in picks:
        qty = random.randint(qmin, qmax)
        price = random.randint(pmin, pmax)
        items.append({"item_name": name, "quantity": qty, "unit_price": price, "amount": qty * price})
    while True:
        number = f"{random.choice(prefixes)}{random.randint(0, 99999999):08d}"
        if number not in used_numbers:
            used_numbers.add(number)
            break
    return {
        "invoice_number": number,
        "purchase_date": day.isoformat(),
        "store_name": store,
        "category_name": category,
        "total_amount": sum(i["amount"] for i in items),
        "source_type": "electronic",
        "items": items,
    }


def main():
    ap = argparse.ArgumentParser(description="產生展示用的發票與餐點資料")
    ap.add_argument("--base", default=DEFAULT_BASE, help="後端網址")
    ap.add_argument("--phone", default="0911111111", help="測試帳號手機")
    ap.add_argument("--password", default="demo1234", help="測試帳號密碼")
    ap.add_argument("--nickname", default="展示帳號")
    ap.add_argument("--count", type=int, default=100, help="發票張數")
    ap.add_argument("--meals", type=int, default=20, help="餐點筆數")
    ap.add_argument("--days", type=int, default=60, help="資料分布在最近幾天")
    ap.add_argument("--seed", type=int, default=None, help="亂數種子（相同種子產生相同資料）")
    args = ap.parse_args()

    random.seed(args.seed)
    base = args.base.rstrip("/")
    print(f"後端：{base}")
    status, health = api(base, "/api/health")
    if status != 200 or health.get("database") != "connected":
        sys.exit(f"後端或資料庫未就緒：{status} {health}")

    token, role = login_or_register(base, args.phone, args.password, args.nickname)
    print(f"已登入 {args.phone}（{role}）")

    today = date.today()
    days = sorted(today - timedelta(days=random.randint(0, args.days - 1)) for _ in range(args.count))
    used = set()
    ok = fail = 0
    total_kg = 0.0
    for i, day in enumerate(days, 1):
        body = make_invoice(day, used)
        status, res = api(base, "/api/invoices", "POST", body, token)
        if status == 200:
            ok += 1
            total_kg += float(res.get("data", {}).get("carbon_kg") or 0)
        elif status == 409:
            continue
        else:
            fail += 1
            print(f"  第 {i} 張失敗（{status}）：{res.get('detail') or res}")
        if i % 10 == 0:
            print(f"  發票進度 {i}/{args.count}")

    meal_ok = 0
    for _ in range(args.meals):
        name, ings = random.choice(MEALS)
        day = today - timedelta(days=random.randint(0, args.days - 1))
        body = {
            "meal_name": name,
            "meal_date": day.isoformat(),
            "amount": random.choice([65, 80, 95, 110, 120, 135]),
            "items": [{"ingredient_name": n, "quantity": q, "unit": u} for n, q, u in ings],
        }
        status, res = api(base, "/api/meals", "POST", body, token)
        if status == 200:
            meal_ok += 1
        else:
            print(f"  餐點失敗（{status}）：{res.get('detail') or res}")

    print("\n完成！")
    print(f"  發票：成功 {ok} 張，失敗 {fail} 張，合計碳排約 {total_kg:.2f} kg CO2e")
    print(f"  餐點：成功 {meal_ok} 筆")
    print(f"  請用 {args.phone} / {args.password} 登入網站查看")


if __name__ == "__main__":
    main()
