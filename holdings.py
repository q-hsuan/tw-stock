"""
主動式 ETF 每日持股（各投信官網公開的持股明細），算出加碼／減碼與跨 ETF 持股排名。

目前支援：統一（ezmoney.com.tw）、復華（fhtrust.com.tw）、群益（capitalfund.com.tw）。
每家格式不同，任何一家改版時只會影響那一家，其他照常。
持股存在 cache/hold_<代號>_<日期>.json，用來和前一個交易日比較。
"""
import html
import json
import re
import time

import requests

from engine import CACHE

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
ACTIVE = re.compile(r"^00\d{3}A$")


def _f(x):
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace(",", "").replace("%", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _get(url, **kw):
    for attempt in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=40, **kw)
            r.raise_for_status()
            time.sleep(0.5)
            return r
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def _post(url, payload):
    for attempt in range(3):
        try:
            r = requests.post(url, headers={**UA, "Content-Type": "application/json"}, data=json.dumps(payload), timeout=40)
            r.raise_for_status()
            time.sleep(0.5)
            return r.json()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


# 每個投信回傳 {代號: 抓取函式(日期或 None) → (持股日期 'YYYY-MM-DD', {股票代號: [名稱, 股數, 市值(元)]})}

# ---------------------------------------------------------------- 統一（只能抓最新一天）
def _ezmoney_page(fund_code):
    s = requests.Session()
    s.headers.update(UA)
    r = s.get(f"https://www.ezmoney.com.tw/ETF/Fund/Info?fundCode={fund_code}", timeout=40)
    r.raise_for_status()
    time.sleep(0.5)
    return r.text


def _ezmoney_div(page, div_id):
    m = re.search(rf'<div id="{div_id}" data-content="([^"]*)"', page)
    if not m:
        return None
    txt = m.group(1)
    for _ in range(3):  # 有些區塊被轉義兩次
        txt = html.unescape(txt)
        try:
            return json.loads(txt)
        except ValueError:
            continue
    return None


def ezmoney_funds():
    page = _ezmoney_page("49YTW")
    out = {}
    for f in _ezmoney_div(page, "DataFundList") or []:
        code = (f.get("sFundShortName") or "").split(" ")[0]
        if ACTIVE.match(code):
            out[code] = lambda day, fc=f["sFundCode"]: _ezmoney_hold(fc, day)
    return out


def _ezmoney_hold(fund_code, day):
    if day is not None:
        return None  # 統一官網只提供最新一天
    page = _ezmoney_page(fund_code)
    groups = _ezmoney_div(page, "DataAsset") or []
    nav = next((_f(g.get("Value")) for g in groups if g.get("AssetCode") == "NAV"), None)
    items, hday = {}, None
    for grp in groups:
        for d in grp.get("Details") or []:
            code, sh = (d.get("DetailCode") or "").strip(), _f(d.get("Share"))
            if not code or not sh or d.get("AssetCode") in ("GD", "FU", "CA"):  # 期貨、現金不算
                continue
            # 台股直接用台幣市值；海外股票的 Amount 是當地貨幣，改用權重 × 基金淨資產換成台幣
            amt = _f(d.get("Amount")) if d.get("MoneyType") in ("NTD", "TWD", None) else None
            if amt is None and nav and _f(d.get("NavRate")) is not None:
                amt = _f(d.get("NavRate")) / 100 * nav
            items[code] = [(d.get("DetailName") or "").strip(), sh, amt]
            hday = (d.get("TranDate") or "")[:10] or hday
    return (hday, items) if items else None


# ---------------------------------------------------------------- 復華（可抓指定日期）
def fhtrust_funds():
    fl = _get("https://www.fhtrust.com.tw/api/fundList?ec001=3").json()["result"]
    return {f["etf002"]: (lambda day, fid=f["fundID"]: _fhtrust_hold(fid, day))
            for f in fl if ACTIVE.match(f.get("etf002") or "")}


def _fhtrust_hold(fund_id, day):
    from datetime import date, datetime, timedelta, timezone
    if day:
        tries = [day]
    else:  # 最新：從今天往回找（海外持股的基金晚一天公布）
        t = datetime.now(timezone(timedelta(hours=8))).date()
        tries = [(t - timedelta(days=k)).isoformat() for k in range(5)]
    res = None
    for q in tries:
        j = _get(f"https://www.fhtrust.com.tw/api/assets?fundID={fund_id}&qDate={q.replace('-', '/')}").json()
        res = (j.get("result") or [None])[0]
        if res and res.get("detail"):
            break
    if not res or not res.get("detail"):
        return None
    items = {}
    for d in res["detail"]:
        code, sh = (d.get("stockid") or "").strip(), _f(d.get("qshare"))
        if d.get("ftype") == "股票" and code and sh:
            items[code] = [(d.get("stockname") or "").strip(), sh, _f(d.get("mvalue"))]
    return (res["dDate"].replace("/", "-"), items) if items else None


# ---------------------------------------------------------------- 群益（date 參數是「申購買回日」＝持股日的下一個交易日）
def capital_funds():
    j = _post("https://www.capitalfund.com.tw/CFWeb/api/etf/items", {})
    return {f["stockNo"]: (lambda day, fid=f["fundNo"]: _capital_hold(fid, day))
            for f in j.get("data") or [] if ACTIVE.match(f.get("stockNo") or "")}


def _capital_hold(fund_no, next_day):
    j = _post("https://www.capitalfund.com.tw/CFWeb/api/etf/buyback",
              {"fundId": fund_no, "date": next_day.replace("-", "/") if next_day else None})
    d = j.get("data") or {}
    pcf, stocks = d.get("pcf") or {}, d.get("stocks") or []
    nav = _f(pcf.get("nav"))
    items = {}
    for s in stocks:
        code, sh, w = (s.get("stocNo") or "").strip(), _f(s.get("share")), _f(s.get("weight"))
        if code and sh:
            items[code] = [(s.get("stocName") or "").strip(), sh, w * nav / 100 if w is not None and nav else None]
    return ((pcf.get("date2") or "")[:10], items) if items and pcf.get("date2") else None


ISSUERS = [("統一", ezmoney_funds, False), ("復華", fhtrust_funds, True), ("群益", capital_funds, "next")]


# ---------------------------------------------------------------- 快取與計算
def _cache_path(code, day):
    return CACHE / f"hold_{code}_{day.replace('-', '')}.json"


def _load(code, day):
    p = _cache_path(code, day)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _save(code, day, items):
    CACHE.mkdir(exist_ok=True)
    _cache_path(code, day).write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def build(tw, days, active_codes, names, safe, progress=print):
    """tw＝最新交易日；days＝交易日清單；回傳 market.json 的 hold 區塊。"""
    warn_stale = []
    etf, covered, issuers = {}, [], []
    for issuer, lister, history in ISSUERS:
        funds = safe(f"{issuer}投信 基金清單", lister, {}) or {}
        funds = {c: fn for c, fn in funds.items() if c in active_codes}
        if funds:
            issuers.append(issuer)
        for code, fn in sorted(funds.items()):
            progress(f"… 持股 {issuer} {code}")
            hday, today = tw, _load(code, tw)
            if today is None:
                r = safe(f"{code} 持股", lambda fn=fn: fn(None))
                if not r:
                    continue
                hday, today = r
                # 海外持股的 ETF 常晚一天公布；超過兩個交易日沒更新就不列入
                if hday not in days[-2:]:
                    warn_stale.append(f"{code}（{hday}）")
                    continue
                _save(code, hday, today)
            pday = days[days.index(hday) - 1]
            prev = _load(code, pday)
            if prev is None and history:
                arg = pday if history is True else hday   # 群益要傳下一個交易日
                r = safe(f"{code} 前日持股", lambda fn=fn, a=arg: fn(a))
                if r and r[0] == pday:
                    _save(code, pday, r[1])
                    prev = r[1]
            covered.append(code)
            etf[code] = {"today": today, "prev": prev, "date": hday, "prev_date": pday}

    # 跨 ETF 彙整
    stocks, per_etf = {}, {}
    for code, d in etf.items():
        today, prev = d["today"], d["prev"]
        changes = []
        for sc in set(today) | set(prev or {}):
            t = today.get(sc)
            p = (prev or {}).get(sc)
            name = (t or p)[0]
            price = (t[2] / t[1]) if t and t[2] and t[1] else (p[2] / p[1]) if p and p[2] and p[1] else None
            sh_t, sh_p = (t[1] if t else 0), (p[1] if p else 0)
            if t:
                s = stocks.setdefault(sc, {"name": names.get(sc, name), "amt": 0, "sh": 0, "n": 0, "d": 0, "buy": 0, "sell": 0, "etfs": []})
                s["amt"] += t[2] or 0
                s["sh"] += sh_t
                s["n"] += 1
                s["etfs"].append([code, round((t[2] or 0) / 1e8, 2)])
            if prev is None:
                continue
            dsh = sh_t - sh_p
            if abs(dsh) < 1 or price is None:
                continue
            damt = dsh * price
            changes.append([sc, names.get(sc, name), round(dsh / 1000), round(damt / 1e8, 2), "new" if not p else "out" if not t else ""])
            s = stocks.setdefault(sc, {"name": names.get(sc, name), "amt": 0, "sh": 0, "n": 0, "d": 0, "buy": 0, "sell": 0, "etfs": []})
            s["d"] += damt
            s["buy" if dsh > 0 else "sell"] += 1
        changes.sort(key=lambda x: -abs(x[3]))
        per_etf[code] = {
            "date": d["date"], "prev_date": d["prev_date"],
            "n": len(today),
            "compare": prev is not None,
            "net": round(sum(c[3] for c in changes), 2) if prev is not None else None,
            "buy": round(sum(c[3] for c in changes if c[3] > 0), 2) if prev is not None else None,
            "sell": round(sum(c[3] for c in changes if c[3] < 0), 2) if prev is not None else None,
            "changes": changes,
            "top": sorted([[sc, names.get(sc, v[0]), round((v[2] or 0) / 1e8, 2)] for sc, v in today.items()], key=lambda x: -x[2])[:10],
        }
    out_stocks = {sc: [s["name"], round(s["amt"] / 1e8, 2), round(s["sh"] / 1000), s["n"], round(s["d"] / 1e8, 2), s["buy"], s["sell"],
                       sorted(s["etfs"], key=lambda x: -x[1])]
                  for sc, s in stocks.items()}
    return {"date": tw, "issuers": issuers, "covered": sorted(covered), "stale": warn_stale,
            "etf": per_etf, "stocks": out_stocks}
