#!/usr/bin/env python3
"""Aulani Ka Wa'a Lū'au 開放預訂監控（2027/07/08 夏威夷行程）.

目標：7/8 (四) 晚上的 Ka Wa'a Lū'au（Preferred 座位），7/9、7/10 當備案。
訂票頁：https://disneyaulani.activiter.com/detail/1658

Lū'au 不是固定某天一次開放，而是「從今天往後滾動一段天數」開放。
2026/12/06（夏威夷時間）實測最遠只能訂到 2027/04/30，約 145 天。
所以這支程式每次執行：
  1. 用 Playwright 打開訂票頁，切到月曆並往後翻到 7 月，
     讀取頁面本身載入的場次資料（每天的剩餘名額）。
  2. 記錄「目前最遠可訂到哪一天」，推算開放天數與 7/8 預估開放日。
  3. 目標日期一出現在可訂清單 → 立刻發 LINE。
  4. 每天（台灣時間 09:00 之後的第一輪）發一則狀態摘要。

狀態存在 docs/data/aulani_luau_state.json，同一件事不會重複通知。

用法：
  python aulani_luau.py                 # 正常監控
  python aulani_luau.py --force-notify  # 不管狀態，強制發一則摘要（測試 LINE 用）
  python aulani_luau.py --dry-run       # 只印結果，不發 LINE、不寫狀態檔
"""
import argparse
import datetime
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request

# === Config ===
ACTIVITY_ID = 1658  # Ka Wa'a Luau - Preferred
ACTIVITY_NAME = "Ka Wa'a Lū'au（Preferred 座位）"
DETAIL_URL = f"https://disneyaulani.activiter.com/detail/{ACTIVITY_ID}"

# 第一個是主要目標，其餘是備案
TARGET_DATES = [
    datetime.date(2027, 7, 8),
    datetime.date(2027, 7, 9),
    datetime.date(2027, 7, 10),
]
PARTY_SIZE = 3  # 2 大 1 小（8 歲）

# 剩餘名額低於這個數字時，在摘要裡標示「快滿」
LOW_SEATS = 30

# 每天在台灣時間這個鐘點之後的第一輪發摘要
DIGEST_HOUR_TW = 9

# 最後一個目標日之後就不用再監控
STOP_AFTER = max(TARGET_DATES)

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "docs", "data", "aulani_luau_state.json")

HST = datetime.timezone(datetime.timedelta(hours=-10))
TW = datetime.timezone(datetime.timedelta(hours=8))
WEEKDAY_TW = ["一", "二", "三", "四", "五", "六", "日"]

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
PAGE_TIMEOUT_MS = 60000
MAX_MONTH_CLICKS = 12

LINE_CLIENT_ID = os.environ.get("LINE_CLIENT_ID")
LINE_CLIENT_SECRET = os.environ.get("LINE_CLIENT_SECRET")

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE


# === LINE Messaging（與本專案其他監控相同） ===

def get_line_token():
    if not LINE_CLIENT_ID or not LINE_CLIENT_SECRET:
        print("Missing LINE credentials in environment variables.")
        return None
    url = "https://api.line.me/v2/oauth/accessToken"
    payload = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": LINE_CLIENT_ID,
        "client_secret": LINE_CLIENT_SECRET,
    }).encode("utf-8")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        req = urllib.request.Request(url, data=payload, headers=headers)
        with urllib.request.urlopen(req, context=ctx) as response:
            return json.loads(response.read().decode("utf-8")).get("access_token")
    except Exception as e:
        print(f"Failed to get LINE token: {e}")
        return None


def send_line_broadcast(token, text):
    url = "https://api.line.me/v2/bot/message/broadcast"
    payload = json.dumps({"messages": [{"type": "text", "text": text[:4900]}]}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    try:
        req = urllib.request.Request(url, data=payload, headers=headers)
        with urllib.request.urlopen(req, context=ctx):
            print("LINE broadcast sent successfully.")
    except Exception as e:
        print(f"Failed to send LINE message: {e}")


def notify(text, dry_run):
    print("----- LINE message -----")
    print(text)
    print("------------------------")
    if dry_run:
        return
    token = get_line_token()
    if token:
        send_line_broadcast(token, text)
    else:
        print("Skipping LINE broadcast as tokens are not configured.")


# === 讀取場次 ===

def fetch_timeslots():
    """打開訂票頁、切到月曆、往後翻到最後一個目標月份，收集頁面載入的場次資料。

    回傳 {date: {"left": int, "disabled": bool, "adult": float|None, "child": float|None}}，
    讀取失敗回傳 None。
    """
    from playwright.sync_api import sync_playwright

    responses = []
    target_month = (STOP_AFTER.year, STOP_AFTER.month)

    def on_response(resp):
        if f"/activities/{ACTIVITY_ID}/timeslots" not in resp.url:
            return
        try:
            data = resp.json()
        except Exception:
            return
        responses.append((resp.url, data.get("timeslots") or []))

    try:
        with sync_playwright() as p:
            # PW_CHROMIUM：本機測試時可指定既有的 Chromium 路徑，GitHub Actions 上不用設
            browser = p.chromium.launch(headless=True, executable_path=os.environ.get("PW_CHROMIUM") or None)
            page = browser.new_page(user_agent=BROWSER_UA, viewport={"width": 1400, "height": 1000})
            page.on("response", on_response)
            page.goto(DETAIL_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            page.get_by_role("button", name="Month").click(timeout=PAGE_TIMEOUT_MS)
            page.wait_for_timeout(2000)
            for _ in range(MAX_MONTH_CLICKS):
                fetched_months = set()
                for url, _slots in responses:
                    m = re.search(r"fromDate=(\d{4})-(\d{2})", url)
                    if m:
                        fetched_months.add((int(m.group(1)), int(m.group(2))))
                if target_month in fetched_months:
                    break
                page.get_by_role("button", name=re.compile("next month", re.I)).first.click()
                page.wait_for_timeout(2500)
            browser.close()
    except Exception as e:
        print(f"Page load error: {e}")
        return None

    if not responses:
        print("No timeslot data captured.")
        return None

    slots = {}
    for _url, items in responses:
        for t in items:
            try:
                day = datetime.date.fromisoformat(t["start_time"][:10])
            except Exception:
                continue
            info = slots.setdefault(day, {"left": None, "disabled": False, "prices": {}})
            sold = t.get("seats_sold") or 0
            cap = t.get("seats_available") or 0
            info["left"] = max(cap - sold, 0)
            info["disabled"] = info["disabled"] or bool(t.get("disabled"))
            retail = t.get("retail_price") or 0
            if retail > 0:
                info["prices"][retail] = t.get("final_price") or retail
    # 票種用零售價分辨：最貴的是大人，最便宜（大於 0）的是小孩，0 元是嬰兒
    for info in slots.values():
        prices = info.pop("prices")
        info["adult"] = prices[max(prices)] if prices else None
        info["child"] = prices[min(prices)] if len(prices) > 1 else None
    return slots


# === 狀態 ===

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"history": {}, "alerted_open": [], "alerted_full": [], "last_digest": ""}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


# === 文字 ===

def fmt_date(d):
    return f"{d.month}/{d.day}（{WEEKDAY_TW[d.weekday()]}）"


def target_line(d, slots, last_date):
    info = slots.get(d)
    if info is None:
        if last_date and last_date >= d:
            return f"• {fmt_date(d)}：❌ 沒有場次（或已下架）"
        return f"• {fmt_date(d)}：⏳ 尚未開放"
    if info["disabled"] or info["left"] < PARTY_SIZE:
        return f"• {fmt_date(d)}：🈵 客滿（剩 {info['left']} 位）"
    tag = "⚠️ 快滿" if info["left"] < LOW_SEATS else "✅ 可訂"
    return f"• {fmt_date(d)}：{tag}，剩 {info['left']} 位"


def price_line(slots):
    for d in TARGET_DATES + sorted(slots):
        info = slots.get(d)
        if info and info["adult"]:
            adult, child = info["adult"], info["child"] or 0
            total = adult * 2 + child
            return f"💲 含稅約：大人 ${adult:.2f}、小孩 ${child:.2f}，2 大 1 小 ≈ ${total:.0f}"
    return ""


def build_digest(slots, last_date, window, prev_last, now_hst):
    lines = [f"🌺 Aulani Lū'au 監控｜{ACTIVITY_NAME}",
             f"📅 {now_hst.strftime('%Y-%m-%d %H:%M')} 夏威夷時間",
             "━━━━━━━━━━━━━━"]
    if slots is None:
        lines.append("⚠️ 今天讀不到訂票頁，請手動確認。")
    else:
        delta = ""
        if prev_last:
            diff = (last_date - datetime.date.fromisoformat(prev_last)).days
            delta = f"（比上次 {'+' if diff >= 0 else ''}{diff} 天）"
        lines.append(f"📆 目前最遠可訂：{last_date.year}/{fmt_date(last_date)}{delta}")
        lines.append(f"↔️ 開放範圍：今天往後約 {window} 天")
        main = TARGET_DATES[0]
        if last_date < main:
            est = main - datetime.timedelta(days=window)
            lines.append(f"🔮 7/8 預估開放日：{est.year}/{est.month}/{est.day}（夏威夷時間，照目前天數推算）")
        lines.append("")
        lines.append("🎯 目標日期：")
        for d in TARGET_DATES:
            lines.append(target_line(d, slots, last_date))
        pl = price_line(slots)
        if pl:
            lines.append("")
            lines.append(pl)
    lines.append("")
    lines.append(f"🔗 {DETAIL_URL}")
    return "\n".join(lines)


# === Main ===

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force-notify", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now_hst = datetime.datetime.now(HST)
    now_tw = datetime.datetime.now(TW)
    today_hst = now_hst.date()

    if today_hst > STOP_AFTER:
        print("行程已過，不再監控。請停用 workflow。")
        return

    state = load_state()
    slots = fetch_timeslots()

    last_date = max(slots) if slots else None
    window = (last_date - today_hst).days if last_date else None
    history = state.setdefault("history", {})
    prev_keys = sorted(k for k in history if k < today_hst.isoformat())
    prev_last = history[prev_keys[-1]] if prev_keys else None

    if slots is not None:
        print(f"Captured {len(slots)} dates; last bookable = {last_date}, window = {window} days")
        history[today_hst.isoformat()] = last_date.isoformat()

    messages = []

    # 目標日期剛開放 → 立刻通知
    if slots:
        alerted_open = set(state.setdefault("alerted_open", []))
        alerted_full = set(state.setdefault("alerted_full", []))
        newly_open = [d for d in TARGET_DATES
                      if d in slots and d.isoformat() not in alerted_open]
        if newly_open:
            body = [f"🎉🎉 Aulani Lū'au 開放預訂了！快去訂！",
                    f"{ACTIVITY_NAME}", ""]
            for d in TARGET_DATES:
                body.append(target_line(d, slots, last_date))
            pl = price_line(slots)
            if pl:
                body += ["", pl]
            body += ["", "要訂：2 大 1 小（小孩 8 歲）", f"🔗 {DETAIL_URL}"]
            messages.append("\n".join(body))
            alerted_open.update(d.isoformat() for d in newly_open)

        # 主要目標日 7/8 確定沒有場次 → 通知一次
        main = TARGET_DATES[0]
        if last_date >= main and main not in slots and "nosession-" + main.isoformat() not in alerted_open:
            messages.append(
                f"⚠️ Aulani Lū'au：{fmt_date(main)} 沒有場次。\n"
                + "\n".join(target_line(d, slots, last_date) for d in TARGET_DATES)
                + f"\n🔗 {DETAIL_URL}")
            alerted_open.add("nosession-" + main.isoformat())

        # 目標日期變客滿 → 通知一次
        for d in TARGET_DATES:
            info = slots.get(d)
            if info and (info["disabled"] or info["left"] < PARTY_SIZE) and d.isoformat() not in alerted_full:
                messages.append(f"🈵 Aulani Lū'au：{fmt_date(d)} 已客滿。\n🔗 {DETAIL_URL}")
                alerted_full.add(d.isoformat())

        state["alerted_open"] = sorted(alerted_open)
        state["alerted_full"] = sorted(alerted_full)

    # 每日摘要：台灣時間 DIGEST_HOUR_TW 之後的第一輪
    today_tw = now_tw.date().isoformat()
    if args.force_notify or (now_tw.hour >= DIGEST_HOUR_TW and state.get("last_digest") != today_tw):
        messages.append(build_digest(slots, last_date, window, prev_last, now_hst))
        state["last_digest"] = today_tw

    for m in messages:
        notify(m, args.dry_run)
    if not messages:
        print("No notification this round.")

    if not args.dry_run:
        save_state(state)


if __name__ == "__main__":
    sys.exit(main())
