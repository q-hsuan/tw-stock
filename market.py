"""
個股、主動式 ETF、法人買賣排行：輸出 site/data/market.json（只保留最新一天）。

資料來源：
- 證交所／櫃買中心 每日收盤行情（全部股票與 ETF 的收盤、漲跌）
- 證交所／櫃買中心 三大法人個股買賣超（外資、投信）
- 證交所 ETF 即時資訊 mis.twse.com.tw（受益權單位數、淨值 → 規模與今日申贖）
- 證交所／櫃買中心 除權除息結果（近一年配息）
- Yahoo Finance（ETF 還原價，算報酬）
"""
import json
import re
from datetime import date, datetime, timedelta

import pandas as pd
import yfinance as yf

from engine import (DATA_DIR, TPE, _cached, _get, _months_back, _num, twse_index_month)

ACTIVE = re.compile(r"^00\d{3}A$")             # 主動式 ETF 代號：00981A
CODE = re.compile(r"^(\d{4}|00\d{2,3}[A-Z]?)$")  # 一般股票與 ETF（排除權證、債券等）


def _roc(s):
    """'115年01月19日' 或 '115/06/17' → date"""
    y, m, d = (int(x) for x in re.findall(r"\d+", s)[:3])
    return date(y + 1911, m, d)


def quotes(d):
    """上市 + 上櫃 收盤行情 {代號: [名稱, 收盤, 漲跌, 市場]}。"""
    def fetch():
        out = {}
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d:%Y%m%d}&type=ALLBUT0999&response=json",
                 encoding="utf-8")
        for t in j.get("tables") or []:
            if "每日收盤行情" in (t.get("title") or ""):
                for r in t["data"]:
                    c = _num(r[8])
                    if CODE.match(r[0]) and c:
                        sign = -1 if "-" in r[9] else 1
                        out[r[0]] = [r[1].strip(), c, sign * (_num(r[10]) or 0), "上市"]
        if not out:
            return None
        k = _get("tpex", f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={d:%Y/%m/%d}&response=json",
                 encoding="utf-8")
        for t in k.get("tables") or []:
            for r in t.get("data") or []:
                c = _num(r[2])
                if CODE.match(r[0]) and c:
                    out[r[0]] = [r[1].strip(), c, _num(r[3]) or 0, "上櫃"]
        return out
    return _cached("quotes", f"{d:%Y%m%d}", fetch, True)


def institutional(d, refresh=False):
    """上市 + 上櫃 個股 外資、投信 買賣超（股）{代號: [外資, 投信]}。"""
    def fetch():
        out = {}
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/fund/T86?date={d:%Y%m%d}&selectType=ALLBUT0999&response=json",
                 encoding="utf-8")
        if j.get("stat") != "OK":
            return None
        for r in j["data"]:
            out[r[0].strip()] = [(_num(r[4]) or 0) + (_num(r[7]) or 0), _num(r[10]) or 0]
        k = _get("tpex", f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={d:%Y/%m/%d}&response=json",
                 encoding="utf-8")
        rows = (k.get("tables") or [{}])[0].get("data") or []
        if not rows:
            return None
        for r in rows:
            out[r[0].strip()] = [_num(r[10]) or 0, _num(r[13]) or 0]
        return out
    return _cached("inst", f"{d:%Y%m%d}", fetch, True, refresh)


def etf_nav():
    """所有 ETF 的受益權單位數、單位數變動、淨值（盤後為當天最後一筆）。"""
    j = _get("twse", "https://mis.twse.com.tw/stock/data/all_etf.txt", encoding="utf-8")
    out = {}
    for blk in j.get("a1") or []:
        for r in blk.get("msgArray") or []:
            out[r["a"]] = {"units": _num(r.get("c")), "units_chg": _num(r.get("d")), "nav": _num(r.get("f")),
                           "prev_nav": _num(r.get("h")), "date": r.get("i")}
    return out


def dividends(end):
    """近一年除息紀錄 {代號: [[除息日, 每單位配息], ...]}。"""
    start = end - timedelta(days=365)

    def fetch():
        out = {}
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={start:%Y%m%d}&endDate={end:%Y%m%d}&response=json",
                 encoding="utf-8")
        for r in j.get("data") or []:
            if "息" in r[6] and _num(r[5]):
                out.setdefault(r[1].strip(), []).append([_roc(r[0]).isoformat(), _num(r[5])])
        k = _get("tpex", f"https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate={start:%Y/%m/%d}&endDate={end:%Y/%m/%d}&response=json",
                 encoding="utf-8")
        for r in (k.get("tables") or [{}])[0].get("data") or []:
            if _num(r[13]):
                out.setdefault(r[1].strip(), []).append([_roc(r[0]).isoformat(), _num(r[13])])
        return out
    return _cached("divs", f"{end:%Y%m%d}", fetch, True)


def returns(codes, markets, tw):
    """ETF 還原價報酬：近 1 月、3 月、今年以來、上市以來（一年內）。"""
    tks = [f"{c}.{'TW' if markets[c] == '上市' else 'TWO'}" for c in codes]
    df = yf.download(tks, period="13mo", auto_adjust=True, progress=False, threads=False)["Close"]
    out = {}
    for c, tk in zip(codes, tks):
        if tk not in df:
            continue
        s = df[tk].dropna()
        s.index = s.index.strftime("%Y-%m-%d")
        s = s[s.index <= tw]
        if len(s) < 2:
            continue
        last = s.iloc[-1]

        def since(d0):
            p = s[s.index <= d0]
            return round((last / p.iloc[-1] - 1) * 100, 2) if len(p) else None
        twd = date.fromisoformat(tw)
        out[c] = {
            "m1": since((twd - timedelta(days=30)).isoformat()),
            "m3": since((twd - timedelta(days=91)).isoformat()),
            "ytd": since(f"{twd.year - 1}-12-31"),
            "y1": since((twd - timedelta(days=365)).isoformat()),
            "first": s.index[0],
            "since": round((last / s.iloc[0] - 1) * 100, 2),
        }
    return out


def build(progress=print):
    today = datetime.now(TPE).date()
    rows = []
    for y, m in _months_back(today, 13):
        rows += twse_index_month(y, m, today)
    days = sorted({r[0] for r in rows})
    tw = days[-1]
    tw_d = date.fromisoformat(tw)
    warnings = []

    def safe(label, fn, default=None):
        try:
            return fn()
        except Exception as e:
            warnings.append(f"{label} 抓取失敗：{type(e).__name__} {e}")
            return default

    progress(f"… 行情 {tw}")
    q = quotes(tw_d)
    if not q:
        raise SystemExit(f"{tw} 收盤行情還沒公布")
    # 一年前就有交易的代號 → 判斷 ETF 是否「未滿一年」
    year_ago = [d for d in days if d <= (tw_d - timedelta(days=365)).isoformat()]
    old = set(safe("一年前行情", lambda: quotes(date.fromisoformat(year_ago[-1])), {}) or {}) if year_ago else set()

    progress("… 法人買賣超（近 5 日）")
    inst = {}
    for d in days[-5:]:
        v = safe(f"法人買賣超 {d}", lambda d=d: institutional(date.fromisoformat(d), refresh=d == tw))  # 最新一天晚上會修正，重抓
        if v:
            inst[d] = v
    inst_today = inst.get(tw, {})
    inst_days = sorted(inst)[-5:]

    def sum5(code, i):
        return sum(inst[d].get(code, [0, 0])[i] for d in inst_days)

    def streak(code, i):
        n = 0
        for d in reversed(inst_days):
            v = inst[d].get(code, [0, 0])[i]
            if v > 0:
                n += 1
            else:
                break
        return n

    # 個股清單：[代號, 名稱, 收盤, 漲跌, 市場, 外資今日(張), 外資5日(張), 投信今日(張), 投信5日(張)]
    stocks = []
    for c, (name, close, chg, mkt) in sorted(q.items()):
        f0, t0 = inst_today.get(c, [0, 0])
        stocks.append([c, name, close, chg, mkt,
                       round(f0 / 1000), round(sum5(c, 0) / 1000), round(t0 / 1000), round(sum5(c, 1) / 1000)])

    # 法人排行（金額 = 張數 × 今日收盤，億元）
    def rank(i, five, sell, n=30):
        lst = []
        for c, (name, close, chg, mkt) in q.items():
            if c not in inst_today and not five:
                continue
            sh = sum5(c, i) if five else inst_today[c][i]
            amt = sh * close / 1e8
            if (amt < 0) if sell else (amt > 0):
                lst.append([c, name, round(amt, 2), round(sh / 1000), close, round(chg / (close - chg) * 100, 2) if close != chg else 0,
                            streak(c, i)])
        lst.sort(key=lambda x: x[2], reverse=not sell)
        return lst[:n]

    def streak_rank(i, n=30):
        lst = []
        for c, (name, close, chg, mkt) in q.items():
            s = streak(c, i)
            if s >= 2:
                sh = sum(inst[d].get(c, [0, 0])[i] for d in inst_days[-s:])
                lst.append([c, name, round(sh * close / 1e8, 2), round(sh / 1000), close,
                            round(chg / (close - chg) * 100, 2) if close != chg else 0, s])
        lst.sort(key=lambda x: (x[6], x[2]), reverse=True)
        return lst[:n]

    ranks = {who: {"buy": rank(i, False, False), "sell": rank(i, False, True),
                   "buy5": rank(i, True, False), "sell5": rank(i, True, True), "streak": streak_rank(i)}
             for who, i in (("foreign", 0), ("trust", 1))}

    # 主動式 ETF
    progress("… 主動式 ETF")
    act = sorted(c for c in q if ACTIVE.match(c))
    nav = safe("ETF 淨值（證交所即時資訊）", etf_nav, {}) or {}
    divs = safe("除息資料", lambda: dividends(tw_d), {}) or {}
    rets = safe("ETF 報酬（Yahoo）", lambda: returns(act, {c: q[c][3] for c in act}, tw), {}) or {}
    etfs = []
    for c in act:
        name, close, chg, mkt = q[c]
        n = nav.get(c, {})
        size = n["units"] * n["nav"] / 1e8 if n.get("units") and n.get("nav") else None
        flow = n["units_chg"] * n["nav"] / 1e8 if n.get("units_chg") is not None and n.get("nav") else None
        dv = sorted(divs.get(c, []))
        d12 = sum(x[1] for x in dv)
        etfs.append({
            "code": c, "name": name, "market": mkt, "close": close, "chg": chg,
            "pct": round(chg / (close - chg) * 100, 2) if close != chg else 0,
            "nav": n.get("nav"), "nav_date": n.get("date"),
            "premium": round((close / n["nav"] - 1) * 100, 2) if n.get("nav") else None,
            "size": round(size, 1) if size is not None else None,
            "flow": round(flow, 2) if flow is not None else None,
            "div12": round(d12, 3) if dv else 0, "div_n": len(dv), "divs": dv,
            "yield": round(d12 / close * 100, 2) if dv else 0,
            "young": c not in old,
            "ret": rets.get(c),
            "foreign": round(inst_today.get(c, [0, 0])[0] / 1000),
        })

    progress("… 主動式 ETF 持股")
    import holdings
    hold = safe("ETF 持股", lambda: holdings.build(tw, days, set(act), {c: v[0] for c, v in q.items()}, safe, progress,
                                                    sizes={e["code"]: e["size"] for e in etfs}))

    out = {
        "tw_date": tw,
        "generated_at": datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
        "inst_days": inst_days,
        "stocks": stocks,
        "ranks": ranks,
        "etfs": etfs,
        "hold": hold,
        "warnings": warnings,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "market.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    progress(f"完成：{len(stocks)} 檔個股、{len(etfs)} 檔主動式 ETF、警告 {len(warnings)}")
    for w in warnings:
        progress("  ! " + w)
    return out


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    build()
