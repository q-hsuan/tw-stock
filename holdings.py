"""
主動式 ETF 每日持股（各投信官網公開的持股明細），算出加碼／減碼與跨 ETF 持股排名。

目前支援：統一、復華、群益、野村、元大、國泰、富邦、凱基、安聯（各家官網公開的持股明細）。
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


def _get(url, headers=None, **kw):
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers or UA, timeout=40, **kw)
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


def ezmoney_funds(ctx):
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
def fhtrust_funds(ctx):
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
def capital_funds(ctx):
    j = _post("https://www.capitalfund.com.tw/CFWeb/api/etf/items", {})
    return {f["stockNo"]: (lambda day, fid=f["fundNo"]: _capital_hold(fid, day))
            for f in j.get("data") or [] if ACTIVE.match(f.get("stockNo") or "")}


def _capital_hold(fund_no, day):
    if day:  # 群益的 date 是「申購買回日」，持股日的下一個交易日；往後試幾天
        for k in range(1, 6):
            r = _capital_hold_q(fund_no, _plus(day, k))
            if r and r[0] == day:
                return r
            if r and r[0] > day:
                return None
        return None
    return _capital_hold_q(fund_no, None)


def _capital_hold_q(fund_no, q):
    j = _post("https://www.capitalfund.com.tw/CFWeb/api/etf/buyback",
              {"fundId": fund_no, "date": q.replace("-", "/") if q else None})
    d = j.get("data") or {}
    pcf, stocks = d.get("pcf") or {}, d.get("stocks") or []
    nav = _f(pcf.get("nav"))
    items = {}
    for s in stocks:
        code, sh, w = (s.get("stocNo") or "").strip(), _f(s.get("share")), _f(s.get("weight"))
        if code and sh:
            items[code] = [(s.get("stocName") or "").strip(), sh, w * nav / 100 if w is not None and nav else None]
    return ((pcf.get("date2") or "")[:10], items) if items and pcf.get("date2") else None


def _plus(day, k):
    from datetime import date, timedelta
    return (date.fromisoformat(day) + timedelta(days=k)).isoformat()


def _by_name(ctx, word):
    """用 ETF 名稱找出某投信的主動式 ETF（名稱都是「主動＋投信名」開頭）。"""
    return sorted(c for c, n in ctx["names"].items() if ACTIVE.match(c) and word in n)


# ---------------------------------------------------------------- 野村（FundID 就是代號，可抓指定日期）
def nomura_funds(ctx):
    return {c: (lambda day, c=c: _nomura_hold(c, day)) for c in _by_name(ctx, "野村")}


def _nomura_hold(code, day):
    tries = [day] if day else [_plus(_today(), -k) for k in range(5)]
    for q in tries:
        j = _post("https://www.nomurafunds.com.tw/API/ETFAPI/api/Fund/GetFundAssets", {"FundID": code, "SearchDate": q})
        r = _table_assets(j)
        if r:
            return r if not day or r[0] == day else None
    return None


def _table_assets(j):
    """野村、安聯同一套網站：Entries.Data.FundAsset + Table（股票表：代號、名稱、股數、權重）。"""
    d = ((j or {}).get("Entries") or {}).get("Data") or {}
    fa = d.get("FundAsset") or {}
    aum = _f(fa.get("Aum"))
    items = {}
    for t in d.get("Table") or []:
        if not (t.get("TableTitle") or "").startswith("股票"):
            continue
        for row in t.get("Rows") or []:
            row = [str(x).strip() for x in row]
            if len(row) >= 5 and row[0].isdigit() and not re.match(r"^\d{4,6}[A-Z]?$|^[A-Z0-9.]+ [A-Z]{2}$", row[0]):
                row = row[1:]  # 安聯第一欄是排名
            code, name, sh, w = row[0], row[1], _f(row[2]), _f(row[3])
            if code and sh:
                items[code] = [name, sh, w * aum / 100 if w is not None and aum else None]
    day = (fa.get("NavDate") or "").replace("/", "-")
    return (day, items) if items and day else None


def _today():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


# ---------------------------------------------------------------- 安聯（只能抓最新一天；內部編號用基金規模對應代號）
def allianz_funds(ctx):
    s = requests.Session()
    s.headers.update({**UA, "Content-Type": "application/json", "Origin": "https://etf.allianzgi.com.tw",
                      "Referer": "https://etf.allianzgi.com.tw/"})
    base = "https://etf.allianzgi.com.tw/webapi/api/"
    s.headers["X-XSRF-TOKEN"] = s.get(base + "AntiForgery/GetAntiForgeryToken", timeout=40).json()["token"]
    want = {c: ctx["sizes"].get(c) for c in _by_name(ctx, "安聯")}
    out, misses = {}, 0
    for i in range(1, 40):
        fid = f"E{i:04d}"
        j = s.post(base + "Fund/GetFundAssets", data=json.dumps({"FundID": fid}), timeout=40).json()
        time.sleep(0.3)
        r = _table_assets(j)
        if not r:
            misses += 1
            if misses >= 3:
                break
            continue
        misses = 0
        aum = _f((((j.get("Entries") or {}).get("Data") or {}).get("FundAsset") or {}).get("Aum")) / 1e8
        best = min((c for c in want if want[c] and c not in out), key=lambda c: abs(want[c] - aum), default=None)
        if best and abs(want[best] - aum) / want[best] < 0.06:
            out[best] = (lambda day, r=r: r if day is None else None)
    return out


# ---------------------------------------------------------------- 元大（date 參數是申購買回日；往後試幾天找到對的持股日）
def yuanta_funds(ctx):
    return {c: (lambda day, c=c: _yuanta_hold(c, day)) for c in _by_name(ctx, "元大")}


def _yuanta_q(code, q):
    p = {"APIType": "ETFAPI", "CompanyName": "YUANTAFUNDS", "PageName": f"/product/detail/{code}/ratio", "DeviceId": "null",
         "FuncId": "PCF/Daily", "AppName": "ETF", "Device": "3", "Platform": "ETF", "ticker": code}
    if q:
        p["date"] = q.replace("-", "")
    j = _get("https://etfapi.yuantaetfs.com/ectranslation/api/bridge", params=p).json()
    pcf, fw = j.get("PCF") or {}, j.get("FundWeights") or {}
    size = _f((fw.get("Summary") or {}).get("fundsize")) or _f(pcf.get("totalav"))
    items = {}
    for w in fw.get("StockWeights") or []:
        code_, sh, wt = (w.get("code") or "").strip(), _f(w.get("qty")), _f(w.get("weights"))
        if code_ and sh:
            items[code_] = [(w.get("name") or "").strip(), sh, wt * size / 100 if wt is not None and size else None]
    t = pcf.get("trandate") or ""
    return (f"{t[:4]}-{t[4:6]}-{t[6:8]}", items) if items and len(t) == 8 else None


def _yuanta_hold(code, day):
    if not day:
        return _yuanta_q(code, None)
    for k in range(1, 6):
        r = _yuanta_q(code, _plus(day, k))
        if r and r[0] == day:
            return r
        if r and r[0] > day:
            return None
    return None


# ---------------------------------------------------------------- 國泰（可抓指定日期）
def cathay_funds(ctx):
    h = {**UA, "Origin": "https://www.cathaysite.com.tw", "Referer": "https://www.cathaysite.com.tw/"}
    j = _get("https://cwapi.cathaysite.com.tw/api/ETF/GetETFList?FundType=&PerPageCount=9999&status=1", headers=h).json()
    return {f["stockCode"]: (lambda day, fc=f["fundCode"]: _cathay_hold(fc, day))
            for f in j.get("result") or [] if ACTIVE.match(f.get("stockCode") or "")}


def _cathay_hold(fund_code, day):
    h = {**UA, "Origin": "https://www.cathaysite.com.tw", "Referer": "https://www.cathaysite.com.tw/"}
    base = "https://cwapi.cathaysite.com.tw/api/ETF/"
    for q in ([day] if day else [_plus(_today(), -k) for k in range(5)]):
        a = (_get(f"{base}GetETFAssets?FundCode={fund_code}&SearchDate={q}&status=1", headers=h).json().get("result") or {})
        hday = (a.get("preDate") or "").replace("/", "-")
        if hday != q:
            continue
        nav = _f(a.get("fundNav"))
        rows = _get(f"{base}GetETFDetailStockList?FundCode={fund_code}&SearchDate={q}&status=1", headers=h).json().get("result") or []
        items = {}
        for r in rows:
            code, sh, w = (r.get("stockCode") or "").strip(), _f(r.get("volumn")), _f(r.get("weights"))
            if code and sh:
                items[code] = [(r.get("stockName") or "").replace(" ", ""), sh, w * nav / 100 if w is not None and nav else None]
        return (hday, items) if items else None
    return None


# ---------------------------------------------------------------- 富邦（網頁表格，可抓指定日期）
def fubon_funds(ctx):
    return {c: (lambda day, c=c: _fubon_hold(c, day)) for c in _by_name(ctx, "富邦")}


def _fubon_hold(code, day):
    for q in ([day] if day else [_plus(_today(), -k) for k in range(5)]):
        h = _get(f"https://websys.fsit.com.tw/FubonETF/Trade/Assets.aspx?stkId={code}&ddate={q.replace('-', '/')}&lan=TW").text
        t = html.unescape(re.sub(r"<[^>]+>", "|", h))
        t = re.sub(r"\s*\|[\s|]*", "|", t)
        m = re.search(r"資料日期：(\d{4}/\d\d/\d\d)", t)
        if not m or m.group(1).replace("/", "-") != q:
            continue
        seg = t[m.end():]
        seg = seg[seg.find("權重(%)") + 6:] if "權重(%)" in seg else seg
        end = re.search(r"\|(期貨|債券|基金|現金|其他)\|", seg)
        seg = seg[:end.start()] if end else seg   # 只取股票表
        items = {}
        for code_, name, sh, amt, w in re.findall(r"\|([0-9A-Z][0-9A-Z .]{1,14}?)\|([^|]+)\|([\d,]+)\|([\d,.]+)\|([\d.]+)(?=\|)", seg):
            items.setdefault(code_.strip(), [name.strip(), _f(sh), _f(amt)])
        return (q, items) if items else None
    return None


# ---------------------------------------------------------------- 凱基（基金頁的持股表，只能抓最新一天）
KGI_IDS = {"00407A": "J024"}  # 凱基官網的基金編號；新的主動式 ETF 要補在這裡


def kgi_funds(ctx):
    return {c: (lambda day, fid=KGI_IDS[c]: _kgi_hold(fid) if day is None else None)
            for c in _by_name(ctx, "凱基") if c in KGI_IDS}


def _kgi_hold(fund_id):
    h = _get(f"https://www.kgifund.com.tw/Fund/Detail?fundID={fund_id}").text
    i = h.find("FundDetail-06")
    seg = h[i:i + 120000] if i >= 0 else ""
    day = re.search(r"\((\d{4}/\d\d/\d\d)\)", seg)
    nav = re.search(r"基金淨值資產價值[\s\S]{0,300}?TWD\$([\d,]+)", html.unescape(seg))
    nav = _f(nav.group(1)) if nav else None
    items = {}
    for code, name, sh, w in re.findall(r"<td[^>]*>\s*([0-9A-Z][^<]{0,14}?)\s*</td>\s*<td[^>]*>\s*([^<]+?)\s*</td>\s*"
                                        r"<td[^>]*>\s*([\d,]+)\s*</td>\s*<td[^>]*>\s*([\d.]+)\s*</td>", seg):
        items.setdefault(code.strip(), [html.unescape(name).strip(), _f(sh), _f(w) * nav / 100 if nav else None])
    return (day.group(1).replace("/", "-"), items) if items and day else None


# 投信名稱、取得基金清單的函式、能不能抓過去日期
ISSUERS = [("統一", ezmoney_funds, False), ("復華", fhtrust_funds, True), ("群益", capital_funds, True),
           ("野村", nomura_funds, True), ("元大", yuanta_funds, True), ("國泰", cathay_funds, True),
           ("富邦", fubon_funds, True), ("凱基", kgi_funds, False), ("安聯", allianz_funds, False)]


# ---------------------------------------------------------------- 快取與計算
def _changes(today, prev, names):
    """兩天持股相比：[[代號, 名稱, 張數變化, 金額變化(億), new/out/'']]，依金額大小排序。"""
    out = []
    for sc in set(today) | set(prev):
        t, p = today.get(sc), prev.get(sc)
        price = (t[2] / t[1]) if t and t[2] and t[1] else (p[2] / p[1]) if p and p[2] and p[1] else None
        dsh = (t[1] if t else 0) - (p[1] if p else 0)
        if abs(dsh) < 1 or price is None:
            continue
        out.append([sc, names.get(sc, (t or p)[0]), round(dsh / 1000), round(dsh * price / 1e8, 2),
                    "new" if not p else "out" if not t else ""])
    return sorted(out, key=lambda x: -abs(x[3]))


def _cache_path(code, day):
    return CACHE / f"hold_{code}_{day.replace('-', '')}.json"


def _load(code, day):
    p = _cache_path(code, day)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _save(code, day, items):
    CACHE.mkdir(exist_ok=True)
    _cache_path(code, day).write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def build(tw, days, active_codes, names, safe, progress=print, sizes=None):
    """tw＝最新交易日；days＝交易日清單；回傳 market.json 的 hold 區塊。"""
    warn_stale = []
    etf, covered, issuers = {}, [], []
    for issuer, lister, history in ISSUERS:
        funds = safe(f"{issuer}投信 基金清單", lambda lister=lister: lister({"names": names, "sizes": sizes or {}}), {}) or {}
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
                r = safe(f"{code} 前日持股", lambda fn=fn: fn(pday))
                if r and r[0] == pday:
                    _save(code, pday, r[1])
                    prev = r[1]
            # 今天沒有異動時，往回找最近一次異動（最多 5 個交易日；只限能查過去日期的投信）
            last = None
            if prev is not None and not _changes(today, prev, names) and history:
                i, newer = days.index(pday), prev
                for _ in range(5):
                    if i < 1:
                        break
                    d0 = days[i - 1]
                    older = _load(code, d0)
                    if older is None:
                        r = safe(f"{code} {d0} 持股", lambda fn=fn, d0=d0: fn(d0))
                        if not (r and r[0] == d0):
                            break
                        older = r[1]
                        _save(code, d0, older)
                    ch = _changes(newer, older, names)
                    if ch:
                        last = {"date": days[i], "changes": ch}
                        break
                    i, newer = i - 1, older
            covered.append(code)
            etf[code] = {"today": today, "prev": prev, "date": hday, "prev_date": pday, "last": last}

    # 跨 ETF 彙整（只算今天的異動）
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
            "last": d["last"],
            "top": sorted([[sc, names.get(sc, v[0]), round((v[2] or 0) / 1e8, 2)] for sc, v in today.items()], key=lambda x: -x[2])[:10],
        }
    out_stocks = {sc: [s["name"], round(s["amt"] / 1e8, 2), round(s["sh"] / 1000), s["n"], round(s["d"] / 1e8, 2), s["buy"], s["sell"],
                       sorted(s["etfs"], key=lambda x: -x[1])]
                  for sc, s in stocks.items()}
    return {"date": tw, "issuers": issuers, "covered": sorted(covered), "stale": warn_stale,
            "etf": per_etf, "stocks": out_stocks}
