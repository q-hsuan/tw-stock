"""
台股盤後監視沙盤：抓資料 + 計算所有指標，輸出 site/data/<日期>.json 給網站顯示。

資料來源：證交所(TWSE)、櫃買中心(TPEx)、期交所(TAIFEX)、Yahoo Finance(美股/匯率/權值股還原價)。
過去日期的資料存在 cache/ 內不再重抓，所以第一次較慢(約 2 分鐘)，之後每次更新只抓新的一兩天。
"""
import csv
import io
import json
import re
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

BASE = Path(__file__).resolve().parent
CACHE = BASE / "cache"
CONFIG_PATH = BASE / "config.json"
DATA_DIR = BASE / "site" / "data"
TPE = timezone(timedelta(hours=8))  # 台灣時間（雲端主機是 UTC）

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
# 證交所約 5 秒 3 次以上會封 IP，保守一點
MIN_GAP = {"twse": 1.3, "tpex": 0.6, "taifex": 0.6}
_last_hit = {}


def _log(progress, msg):
    if progress:
        progress(msg)


# ---------------------------------------------------------------- 抓取 + 快取

def _get(host_key, url, *, method="get", data=None, as_text=False, encoding=None):
    gap = MIN_GAP.get(host_key, 0)
    wait = _last_hit.get(host_key, 0) + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    for attempt in range(3):
        try:
            if method == "post":
                r = requests.post(url, data=data, headers=HEADERS, timeout=30)
            else:
                r = requests.get(url, headers=HEADERS, timeout=30)
            _last_hit[host_key] = time.time()
            r.raise_for_status()
            if encoding:
                r.encoding = encoding
            return r.text if as_text else r.json()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def _cached(name, key, fetch, permanent, refresh=False):
    """permanent=True 時存檔；fetch 回傳 None 表示當天沒資料(不存)。refresh=True 時重抓(證交所晚上會修正數字)。"""
    CACHE.mkdir(exist_ok=True)
    path = CACHE / f"{name}_{key}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    val = fetch()
    if val is not None and permanent:
        path.write_text(json.dumps(val, ensure_ascii=False), encoding="utf-8")
    return val


def _num(s):
    if s is None:
        return None
    s = re.sub(r"<[^>]+>", "", str(s)).replace(",", "").strip()
    m = re.match(r"^[+-]?\d+(\.\d+)?", s)
    return float(m.group(0)) if m else None


def _roc_to_date(s):
    y, m, d = s.split("/")
    return date(int(y) + 1911, int(m), int(d))


def _months_back(d, n):
    out, y, m = [], d.year, d.month
    for _ in range(n):
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def twse_index_month(y, m, today):
    """加權指數 + 成交值，一次一個月。"""
    def fetch():
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={y}{m:02d}01&response=json")
        if j.get("stat") != "OK":
            return []
        return [[_roc_to_date(r[0]).isoformat(), _num(r[4]), _num(r[2])] for r in j["data"]]
    past = (y, m) < (today.year, today.month)
    return _cached("twse_idx", f"{y}{m:02d}", fetch, past)


def tpex_index_month(y, m, today):
    def fetch():
        j = _get("tpex", f"https://www.tpex.org.tw/www/zh-tw/indexInfo/inx?date={y}/{m:02d}/01&response=json")
        rows = (j.get("tables") or [{}])[0].get("data") or []
        return [[r[0].replace("/", "-"), _num(r[4])] for r in rows]
    past = (y, m) < (today.year, today.month)
    return _cached("tpex_idx", f"{y}{m:02d}", fetch, past)


def twse_institutional(d, refresh=False):
    """三大法人買賣金額(元)：外資、投信。"""
    def fetch():
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?dayDate={d:%Y%m%d}&type=day&response=json")
        if j.get("stat") != "OK":
            return None
        out = {"foreign": 0.0, "trust": 0.0}
        for r in j["data"]:
            if r[0].startswith("外資"):
                out["foreign"] += _num(r[3])
            elif r[0] == "投信":
                out["trust"] = _num(r[3])
        return out
    return _cached("twse_inst", f"{d:%Y%m%d}", fetch, True, refresh)


def twse_margin(d):
    """融資金額(元)：今日餘額、前日餘額。"""
    def fetch():
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={d:%Y%m%d}&selectType=MS&response=json")
        if j.get("stat") != "OK":
            return None
        for r in j["tables"][0]["data"]:
            if r[0].startswith("融資金額"):
                return {"bal": _num(r[5]) * 1000, "prev": _num(r[4]) * 1000}
        return None
    return _cached("twse_margin", f"{d:%Y%m%d}", fetch, True)


WARRANT = re.compile(r"(?!00)(0[3-9]\d{4}[A-Z]?|\d{5}[A-Z]?|7\d{5}[A-Z]?)")  # 權證、牛熊證；00 開頭是 ETF


def securities(d):
    """上市 + 上櫃全部證券(股票、ETF、特別股、TDR、ETN，不含權證)。
    {代號: [市場 L/O, 收盤, 成交金額(元), 漲跌 1/-1/0]}；沒成交的收盤是 None。"""
    def fetch():
        out = {}
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d:%Y%m%d}&type=ALL&response=json")
        for t in j.get("tables") or []:
            if "每日收盤行情" in (t.get("title") or ""):
                for r in t["data"]:
                    c = r[0].strip()
                    if WARRANT.fullmatch(c):
                        continue
                    sign = re.sub(r"<[^>]+>", "", r[9])
                    out[c] = ["L", _num(r[8]), _num(r[4]), 1 if "+" in sign else -1 if "-" in sign else 0]
        if not out:
            return None
        k = _get("tpex", f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={d:%Y/%m/%d}&response=json")
        n = 0
        for t in k.get("tables") or []:
            for r in t.get("data") or []:
                c = r[0].strip()
                if WARRANT.fullmatch(c):
                    continue
                v = _num(r[3])
                out[c] = ["O", _num(r[2]), _num(r[9]), 1 if v and v > 0 else -1 if v and v < 0 else 0]
                n += 1
        return out if n else None
    return _cached("secs", f"{d:%Y%m%d}", fetch, True)


def breadth(d):
    """漲跌家數：上市 + 上櫃全部證券(不含權證)，和 PDF 相同；沒成交的不算(PDF 把櫃買沒成交的算成下跌)。"""
    s = securities(d)
    if not s:
        return None
    return {"up": sum(1 for v in s.values() if v[3] > 0), "down": sum(1 for v in s.values() if v[3] < 0)}


def twse_foreign_by_stock(d):
    """個股外資買賣超(股)。"""
    def fetch():
        j = _get("twse", f"https://www.twse.com.tw/rwd/zh/fund/T86?date={d:%Y%m%d}&selectType=ALLBUT0999&response=json")
        if j.get("stat") != "OK":
            return None
        return {r[0].strip(): (_num(r[4]) or 0) + (_num(r[7]) or 0) for r in j["data"]}
    return _cached("t86", f"{d:%Y%m%d}", fetch, True)


def taifex_foreign_oi(start, end):
    """外資台指期(TX)多空未平倉淨口數，{日期: 淨口數}。"""
    txt = _get("taifex", "https://www.taifex.com.tw/cht/3/futContractsDateDown", method="post",
               data={"queryStartDate": f"{start:%Y/%m/%d}", "queryEndDate": f"{end:%Y/%m/%d}", "commodityId": "TXF"},
               as_text=True, encoding="big5")
    out = {}
    for r in csv.reader(io.StringIO(txt)):
        if len(r) > 13 and r[2].strip() == "外資及陸資":
            out[r[0].strip().replace("/", "-")] = _num(r[13])
    return out


def taifex_usdtwd(start, end):
    """期交所每日美元／新台幣參考匯率，{日期: 匯率}。"""
    txt = _get("taifex", "https://www.taifex.com.tw/cht/3/dailyFXRateDown", method="post",
               data={"queryStartDate": f"{start:%Y/%m/%d}", "queryEndDate": f"{end:%Y/%m/%d}"},
               as_text=True, encoding="big5")
    out = {}
    for r in list(csv.reader(io.StringIO(txt)))[1:]:
        if len(r) > 1 and _num(r[1]):
            out[r[0].strip().replace("/", "-")] = _num(r[1])
    return out


# ---------------------------------------------------------------- 小工具

def pct(a, b):
    return (a / b - 1) * 100 if a is not None and b else None


def f_pct(x, d=1, sign=True):
    if x is None:
        return "—"
    return f"{x:+.{d}f}%" if sign else f"{x:.{d}f}%"


def f_num(x, d=0, sign=False):
    if x is None:
        return "—"
    return f"{x:+,.{d}f}" if sign else f"{x:,.{d}f}"


def yi(x):
    """元 → 億"""
    return None if x is None else x / 1e8


def md(iso):
    return f"{int(iso[5:7]):02d}/{int(iso[8:10]):02d}"


def ma(series, n):
    return series.iloc[-n:].mean() if len(series) >= n else None


SLOPE_DAYS = 5      # 均線斜率＝均線和 5 個交易日前比的漲跌幅
SLOPE_FLAT = 0.2    # 5 日變化在 ±0.2% 內算走平


def slope(series, n, k=SLOPE_DAYS):
    """均線斜率(%)：今天的 MAn 對 k 個交易日前的 MAn。"""
    if series is None or len(series) < n + k:
        return None
    return pct(series.iloc[-n:].mean(), series.iloc[-n - k:-k].mean())


def sl(series, n):
    """均線旁的趨勢標記：↗ +0.8%／→ +0.1%／↘ -1.8%"""
    x = slope(series, n)
    if x is None:
        return ""
    arrow = "↗" if x >= SLOPE_FLAT else "↘" if x <= -SLOPE_FLAT else "→"
    return f" {arrow} {f_pct(x)}"


def ma_d(series, n, d=0):
    """（均線和前一日比）文字，例如（+23）；d＝小數位。"""
    if series is None or len(series) < n + 1:
        return ""
    return f"（{f_num(ma(series, n) - ma(series.iloc[:-1], n), d, sign=True)}）"


def streak(values, positive):
    n = 0
    for v in reversed(values):
        if v is None or (v > 0) != positive or v == 0:
            break
        n += 1
    return n


# ---------------------------------------------------------------- 主流程

def build(progress=None, as_of=None):
    """as_of='YYYY-MM-DD' 可回放某一天的沙盤(測試/對照用)。"""
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    th = cfg["thresholds"]
    today = datetime.now(TPE).date()
    warnings = []

    def safe(label, fn, default=None):
        try:
            return fn()
        except Exception as e:  # 單一來源失敗不影響整張表
            warnings.append(f"{label} 抓取失敗：{type(e).__name__} {e}")
            return default

    # ---- 加權指數(主日曆) ----
    _log(progress, "加權指數與成交值…")
    july_peak = date.fromisoformat(cfg["july"]["peak_date"])
    base_date = date.fromisoformat(cfg["margin_index_base_date"])
    months = _months_back(today, 13)
    idx_rows = []
    for y, m in months:
        idx_rows += twse_index_month(y, m, today)
    idx = pd.DataFrame(idx_rows, columns=["d", "close", "value"]).drop_duplicates("d").set_index("d").sort_index()
    if as_of:
        idx = idx[idx.index <= as_of]
    days = list(idx.index)
    close = idx["close"]
    tw = days[-1]
    tw_d = date.fromisoformat(tw)
    t = len(days) - 1

    look = cfg["peak_lookback_days"]
    win = close.iloc[-look:]
    peak_day = win.idxmax()
    peak_i = days.index(peak_day)
    peak = close[peak_day]
    n_after = t - peak_i
    last = close.iloc[-1]
    chg = pct(last, close.iloc[-2])
    dd = pct(last, peak)

    trigger_day = None
    for i in range(peak_i + 1, min(peak_i + cfg["trigger_window_days"], t) + 1):
        if close.iloc[i] <= peak * (1 - cfg["trigger_drop_pct"] / 100):
            trigger_day = days[i]
            break

    ma20, ma60, ma100, ma200 = (ma(close, n) for n in (20, 60, 100, 200))
    # 前一個交易日的均線，用來顯示均線往上或往下彎
    ma_prev = {n: ma(close.iloc[:-1], n) for n in (20, 60, 100, 200)}

    def ma_txt(n, v):
        d = v - ma_prev[n] if v is not None and ma_prev[n] is not None else None
        return f"MA{n} {f_num(v)}（{f_num(d, sign=True)}）{sl(close, n)}"
    turnover = idx["value"].iloc[-1]
    turnover_avg20 = idx["value"].iloc[-21:-1].mean()

    # 七月波段同天數
    jp = min(range(len(days)), key=lambda i: abs((date.fromisoformat(days[i]) - july_peak).days))
    july_peak_day = days[jp]
    july_peak_close = close.iloc[jp]
    j_same = min(jp + n_after, t)
    july_same_day = days[j_same]
    july_dd = pct(close.iloc[j_same], july_peak_close)

    path_cur = [[k, round(pct(close.iloc[peak_i + k], peak), 2)] for k in range(0, n_after + 1)]
    july_len = min(max(n_after + 20, 40), peak_i - jp - 1)
    path_july = [[k, round(pct(close.iloc[jp + k], july_peak_close), 2)] for k in range(0, max(july_len, 0) + 1)]

    # ---- 櫃買 ----
    _log(progress, "櫃買指數…")
    otc = safe("櫃買指數", lambda: pd.Series(
        dict(r for y, m in months for r in tpex_index_month(y, m, today))).sort_index())
    otc_last = otc_chg = otc_ma100 = otc_ma200 = None
    if otc is not None and len(otc) > 1:
        otc = otc[otc.index <= tw]
        otc_last, otc_chg = otc.iloc[-1], pct(otc.iloc[-1], otc.iloc[-2])
        otc_ma100, otc_ma200 = ma(otc, 100), ma(otc, 200)

    # ---- 三大法人 ----
    _log(progress, "三大法人買賣超…")
    inst_days = days[max(0, min(peak_i + 1, t - 14)):]
    # 最近 3 個交易日每次重抓：證交所當天稍晚會修正外資、投信金額
    inst = {d: safe(f"三大法人 {d}", lambda d=d: twse_institutional(date.fromisoformat(d), refresh=d in days[-3:]))
            for d in inst_days}
    foreign = [(inst[d] or {}).get("foreign") for d in inst_days]
    f_today = foreign[-1]
    f_3d = sum(x for x in foreign[-3:] if x is not None)
    f_buy_streak = streak(foreign, True)
    f_sell_streak = streak(foreign, False)
    since_peak = days[peak_i + 1:]
    f_cum = sum((inst.get(d) or {}).get("foreign") or 0 for d in since_peak)
    trust_cum = sum((inst.get(d) or {}).get("trust") or 0 for d in since_peak)

    july_days = days[jp + 1: j_same + 1]
    _log(progress, "七月對照(第一次會比較久)…")
    july_f_cum = sum((safe(f"三大法人 {d}", lambda d=d: twse_institutional(date.fromisoformat(d))) or {}).get("foreign") or 0
                     for d in july_days)

    # ---- 融資 ----
    _log(progress, "融資餘額…")
    mdays = days[min(peak_i, t - 3):]
    marg = {d: safe(f"融資 {d}", lambda d=d: twse_margin(date.fromisoformat(d))) for d in mdays}
    m_today = marg[tw]["bal"] if marg.get(tw) else None
    m_chg1 = marg[tw]["bal"] - marg[tw]["prev"] if marg.get(tw) else None
    m_chg3 = (sum(marg[d]["bal"] - marg[d]["prev"] for d in days[-3:] if marg.get(d))
              if marg.get(tw) else None)  # 融資約 21:00 才公布；下午那次先留空
    m_peak = (marg.get(peak_day) or {}).get("bal")
    m_since_peak = pct(m_today, m_peak)

    def margin_at(d):
        return (safe(f"融資 {d}", lambda: twse_margin(date.fromisoformat(d))) or {}).get("bal")

    jm_peak, jm_same = margin_at(july_peak_day), margin_at(july_same_day)
    july_m_since = pct(jm_same, jm_peak)

    base_day = min(days, key=lambda d: abs((date.fromisoformat(d) - base_date).days))
    mb = margin_at(base_day)
    margin_idx_ratio = (m_today / last) / (mb / close[base_day]) * 100 if m_today and mb else None

    seed = cfg["margin_year_high_seed"]
    yr_high, yr_high_day = seed["value_yi"] * 1e8, seed["date"]
    for f in CACHE.glob(f"twse_margin_{tw_d.year}*.json"):
        v = json.loads(f.read_text(encoding="utf-8"))
        k = f.stem.split("_")[-1]
        if v and v["bal"] > yr_high and k <= tw.replace("-", ""):
            yr_high, yr_high_day = v["bal"], f"{k[:4]}-{k[4:6]}-{k[6:]}"

    # ---- 漲跌家數 ----
    _log(progress, "漲跌家數…")
    br = [safe(f"漲跌家數 {d}", lambda d=d: breadth(date.fromisoformat(d))) for d in days[-5:]]
    br_down_pct = [b["down"] / (b["up"] + b["down"]) * 100 if b else None for b in br]
    heavy_days = sum(1 for x in br_down_pct if x is not None and x >= th["A_breadth_down_pct"])
    br_today = br[-1]

    # ---- 個股自高點中位數 ----
    _log(progress, "全市場個股自高點報酬…")
    # 和 PDF 相同：全部證券(含 ETF，不含權證)的中位數；前 100 大＝高點日上市成交值前 100 名，其餘＝其他全部
    c_peak = safe("個股收盤(高點日)", lambda: securities(date.fromisoformat(peak_day)))
    c_now = safe("個股收盤(今日)", lambda: securities(tw_d))
    med_all = med_top = med_rest = None
    if c_peak and c_now:
        rets = {c: pct(c_now[c][1], v[1]) for c, v in c_peak.items() if v[1] and c in c_now and c_now[c][1]}
        top = sorted((c for c in rets if c_peak[c][0] == "L"), key=lambda c: -(c_peak[c][2] or 0))[:100]
        top_set = set(top)
        med_all = statistics.median(rets.values())
        med_top = statistics.median(rets[c] for c in top)
        med_rest = statistics.median(r for c, r in rets.items() if c not in top_set)

    # ---- 台指期外資未平倉 ----
    _log(progress, "台指期外資未平倉…")
    oi = safe("台指期法人", lambda: taifex_foreign_oi(date.fromisoformat(days[max(peak_i - 1, t - 25)]), tw_d)) or {}
    oi_today = oi.get(tw)
    oi_prev = oi.get(days[-2])
    oi_since = {d: v for d, v in oi.items() if d >= peak_day}
    oi_min_day = min(oi_since, key=oi_since.get) if oi_since else None

    # ---- 美股、匯率、權值股(Yahoo) ----
    _log(progress, "美股、匯率、權值股…")
    us_tk = ["^SOX", "^NDX", "^GSPC", "NVDA", "^VIX", "^TNX", "HYG", "DX-Y.NYB", "BZ=F", "TSM"]
    w_tk = [f"{c}.TW" for c, _ in cfg["weights"]]
    raw = safe("Yahoo 美股", lambda: yf.download(us_tk + ["2330.TW"], period="2y", auto_adjust=False,
                                                 progress=False, threads=True)["Close"])
    adj = safe("Yahoo 權值股", lambda: yf.download(w_tk, period="1y", auto_adjust=True,
                                                 progress=False, threads=True)["Close"])

    def us(tk):
        """美股取到台股收盤日（含）為止最新一個交易日；隔天早上重跑就會拿到當晚美股收盤。"""
        s = raw[tk].dropna()
        s.index = s.index.strftime("%Y-%m-%d")
        return s[s.index <= tw]

    def tws(df, tk):
        s = df[tk].dropna()
        s.index = s.index.strftime("%Y-%m-%d")
        return s[s.index.isin(days)]

    U = {}
    if raw is not None:
        for tk in us_tk:
            U[tk] = safe(tk, lambda tk=tk: us(tk))
    sox = U.get("^SOX")
    us_day = sox.index[-1] if sox is not None and len(sox) else None

    def last_of(s):
        return s.iloc[-1] if s is not None and len(s) else None

    def d1(s):
        return pct(s.iloc[-1], s.iloc[-2]) if s is not None and len(s) > 1 else None

    def from_high(s, n=252):
        return pct(s.iloc[-1], s.iloc[-n:].max()) if s is not None and len(s) else None

    sox_last = last_of(sox)
    sox_ma50, sox_ma200 = (ma(sox, 50), ma(sox, 200)) if sox is not None else (None, None)
    sox_down = streak(list(sox.diff().iloc[-30:]), False) if sox is not None else 0
    ndx = U.get("^NDX")
    ndx_last = last_of(ndx)
    ndx_ma50, ndx_ma100 = (ma(ndx, 50), ma(ndx, 100)) if ndx is not None else (None, None)
    vix, tnx = U.get("^VIX"), U.get("^TNX")
    hyg = U.get("HYG")

    fx = safe("美元台幣", lambda: taifex_usdtwd(date.fromisoformat(peak_day) - timedelta(days=7), tw_d)) or {}
    fx_last = fx.get(tw)
    fx_peak = fx.get(peak_day)
    twd_since = (fx_peak / fx_last - 1) * 100 if fx_last and fx_peak else None

    tsmc = safe("台積電", lambda: tws(raw, "2330.TW")) if raw is not None else None
    tsmc_last = (c_now or {}).get("2330", [None, None])[1] or last_of(tsmc)
    tsmc_ma100 = ma(tsmc, 100) if tsmc is not None else None
    tsm_adr = last_of(U.get("TSM"))
    adr_prem = pct(tsm_adr * fx_last / 5, tsmc_last) if tsm_adr and fx_last and tsmc_last else None

    weights = []
    if adj is not None:
        for code, name in cfg["weights"]:
            s = safe(name, lambda code=code: tws(adj, f"{code}.TW"))
            if s is None or len(s) < 2 or tw not in s.index:
                warnings.append(f"{name} 還原價缺 {tw} 資料")
                continue
            s = s[s.index <= tw]
            f5 = [(safe(f"外資個股 {d}", lambda d=d: twse_foreign_by_stock(date.fromisoformat(d))) or {}).get(code)
                  for d in days[-5:]]
            weights.append({
                "name": name, "code": code,
                "today": d1(s),
                "from_peak": pct(s.iloc[-1], s[peak_day]) if peak_day in s.index else None,
                "vs_ma100": pct(s.iloc[-1], ma(s, 100)),
                "foreign5": sum(x for x in f5 if x is not None) / 1000,
            })
        weights.sort(key=lambda w: (w["from_peak"] is None, w["from_peak"]))

    # ---------------------------------------------------------- 情境判斷
    def row(name, threshold, current, lit):
        return {"name": name, "threshold": threshold, "current": current, "lit": bool(lit) if lit is not None else None}

    sox_low = cfg["sox_prior_low"]
    sox_extra = []
    for lv in cfg.get("sox_other_lows", []):
        state = "已破" if sox_last is not None and sox_last < lv["value"] else "守住"
        sox_extra.append(f"{state} {lv['label']} {lv['value']:,}")
    if sox_ma200 is not None:
        sox_extra.append(f"200 日線 {f_num(sox_ma200)}")
    A = [
        row("費半跌破前低", f"收盤 < {sox_low:,}（{cfg['sox_prior_low_label']}）" + "".join("；" + x for x in sox_extra),
            f"{f_num(sox_last)}（{f_pct(pct(sox_last, sox_low))}）", sox_last is not None and sox_last < sox_low),
        row("那指跌破百日線", "收盤 < MA100", f"{f_num(ndx_last)} vs {f_num(ndx_ma100)}",
            ndx_last is not None and ndx_ma100 is not None and ndx_last < ndx_ma100),
        row("台積電跌破百日線", "收盤 < MA100（原始價）", f"{f_num(tsmc_last)} vs {f_num(tsmc_ma100)}",
            tsmc_last is not None and tsmc_ma100 is not None and tsmc_last < tsmc_ma100),
        row("融資開始被迫減少", f"單日 ≤ {th['A_margin_day_yi']} 或三日 ≤ {th['A_margin_3day_yi']} 億",
            f"單日 {f_num(yi(m_chg1), sign=True)} 億／三日 {f_num(yi(m_chg3), sign=True)} 億",
            m_chg1 is not None and (yi(m_chg1) <= th["A_margin_day_yi"] or yi(m_chg3) <= th["A_margin_3day_yi"])),
        row("跌家數全面擴散", f"跌家數 ≥ {th['A_breadth_down_pct']}% 的天數 ≥ {th['A_breadth_days']}",
            f"近 5 日 {heavy_days} 天", heavy_days >= th["A_breadth_days"]),
        row("加權跌破百日線", "收盤 < MA100", f"{f_num(last)} vs {f_num(ma100)}", ma100 is not None and last < ma100),
    ]
    B = [
        row("費半守住前低", f"收盤 ≥ {sox_low:,}", f_num(sox_last), sox_last is not None and sox_last >= sox_low),
        row("外資賣壓收斂", f"單日 > {th['B_foreign_day_yi']} 億", f"{f_num(yi(f_today), sign=True)} 億",
            f_today is not None and yi(f_today) > th["B_foreign_day_yi"]),
        row("ADR 溢價穩住", f"≥ {th['B_adr_premium_pct']}%",
            f"{f_pct(adr_prem, sign=False)}（TSM {md(us_day) if us_day else '—'}）",
            adr_prem is not None and adr_prem >= th["B_adr_premium_pct"]),
        row("台積電守百日線", "收盤 ≥ MA100", f_pct(pct(tsmc_last, tsmc_ma100)),
            tsmc_last is not None and tsmc_ma100 is not None and tsmc_last >= tsmc_ma100),
    ]
    C = [
        row("外資期貨空單回補", f"淨未平倉 > {th['C_futures_net_oi']:,}", f"{f_num(oi_today)} 口",
            oi_today is not None and oi_today > th["C_futures_net_oi"]),
        row("外資現貨連續買超", f"≥ {th['C_foreign_buy_streak']} 天", f"連買 {f_buy_streak} 天",
            f_buy_streak >= th["C_foreign_buy_streak"]),
        row("費半站回 50 日線", "收盤 > MA50", f_pct(pct(sox_last, sox_ma50)),
            sox_last is not None and sox_ma50 is not None and sox_last > sox_ma50),
        row("加權站回月線", "收盤 > MA20", f_pct(pct(last, ma20)), ma20 is not None and last > ma20),
    ]
    nA, nB, nC = (sum(1 for r in g if r["lit"]) for g in (A, B, C))
    if nA >= 4:
        key, title = "A", "去槓桿延伸啟動"
    elif nC >= 3:
        key, title = "C", "快速收復"
    elif nB >= 3:
        key, title = "B", "高檔震盪、類股輪動"
    else:
        key, title = "?", "未明確，條件分歧"
    alert = "A 警戒（亮 ≥2）" if 2 <= nA < 4 else None

    summary = (f"加權 {f_num(last, 2)}（{f_pct(chg, 2)}），距 {md(peak_day)} 高點 {f_pct(dd, 2)}，峰後第 {n_after} 日"
               + (f"；{md(trigger_day)} 觸發「峰後 {cfg['trigger_window_days']} 日內跌 {cfg['trigger_drop_pct']}%」" if trigger_day else "")
               + f"。七月同天數（{md(july_same_day)}）{f_pct(july_dd)}。")

    # ---------------------------------------------------------- 其他區塊
    levels = []
    for lv in cfg["analog_levels"]:
        if lv["from"] == "trigger":
            if not trigger_day:
                continue
            ref = close[trigger_day]
        else:
            ref = peak
        levels.append([lv["label"], f_num(ref * (1 + lv["pct"] / 100))])

    july_rows = [
        ["指數距高點", f"本波 {f_pct(dd)}｜七月 {f_pct(july_dd)}"],
        ["融資變化（自高點日）", f"本波 {f_pct(m_since_peak)}｜七月 {f_pct(july_m_since)}"],
        ["外資累計（自高點）", f"本波 {f_num(yi(f_cum), sign=True)} 億｜七月 {f_num(yi(july_f_cum), sign=True)} 億"],
        ["個股中位報酬（自高點）", f"{f_pct(med_all)}（七月全段 {f_pct(cfg['july']['full_wave_stock_median_pct'])}）"],
    ]

    chips = [
        ["外資現貨", f"今日 {f_num(yi(f_today), sign=True)} 億｜三日 {f_num(yi(f_3d), sign=True)}｜連賣 {f_sell_streak} 天"],
        ["投信（自高點）", f"{f_num(yi(trust_cum), sign=True)} 億"],
        ["融資餘額", f"{f_num(yi(m_today))} 億（今日 {f_num(yi(m_chg1), sign=True)}、三日 {f_num(yi(m_chg3), sign=True)}）｜今年高 {f_num(yi(yr_high))}（{md(yr_high_day)}）"],
        ["融資／指數", f"{f_num(margin_idx_ratio, 1)}（{md(base_day)}＝100）"],
        ["外資台指期淨 OI", f"{f_num(oi_today)} 口（今日 {f_num(oi_today - oi_prev if oi_today is not None and oi_prev is not None else None, sign=True)}）"
         + (f"｜最空 {f_num(oi_since[oi_min_day])}（{md(oi_min_day)}）" if oi_min_day else "")],
        ["美元台幣", f"{f_num(fx_last, 3)}｜台幣自高點 {f_pct(twd_since, 2)}"],
    ]
    breadth_txt = (f"{f_num(br_today['up'])} 漲／{f_num(br_today['down'])} 跌（跌 {f_pct(br_down_pct[-1], 0, sign=False)}）"
                   if br_today else "—")
    box = cfg["otc_box_bottom"]
    if otc_last is not None and otc_ma200 is not None and otc_last < box and otc_last < otc_ma200:
        otc_levels_txt = f"已破箱底 {box} 與 MA200 {f_num(otc_ma200, 1)}{ma_d(otc, 200, 1)}{sl(otc, 200)}"
    else:
        otc_levels_txt = (f"{'已破' if otc_last is not None and otc_last < box else '守住'}箱底 {box}｜"
                          f"MA200 {f_num(otc_ma200, 1)}{ma_d(otc, 200, 1)}{sl(otc, 200)}")
    nxt = [lv for lv in cfg.get("otc_next_supports", []) if otc_last is None or otc_last >= lv["value"]]
    brk = [lv for lv in cfg.get("otc_next_supports", []) if otc_last is not None and otc_last < lv["value"]]
    if brk:
        otc_levels_txt += "；也已破 " + "、".join(f"{lv['label']} {lv['value']}" for lv in brk)
    if nxt:
        otc_levels_txt += f"；下一道 {nxt[0]['label']} {nxt[0]['value']}"
    tech = [
        ["加權均線", "｜".join(ma_txt(n, v) for n, v in ((20, ma20), (60, ma60), (100, ma100), (200, ma200)))],
        ["成交值", f"{f_num(yi(turnover))} 億（前 20 日均 {f_num(yi(turnover_avg20))}）"],
        ["櫃買", f"{f_num(otc_last, 2)}（{f_pct(otc_chg, 2)}）｜MA100 {f_num(otc_ma100, 1)}{ma_d(otc, 100, 1)}{sl(otc, 100)}｜" + otc_levels_txt],
        ["今日漲跌家數", breadth_txt],
        ["自高點個股", f"中位 {f_pct(med_all)}｜前 100 大 {f_pct(med_top)}｜其餘 {f_pct(med_rest)}"],
        ["台積電", f"{f_num(tsmc_last)}｜MA100 {f_num(tsmc_ma100)}{ma_d(tsmc, 100)}{sl(tsmc, 100)}｜ADR 溢價 {f_pct(adr_prem, sign=False)}"],
    ]
    vix5 = vix.iloc[-1] - vix.iloc[-6] if vix is not None and len(vix) > 5 else None
    tnx5 = (tnx.iloc[-1] - tnx.iloc[-6]) * 100 if tnx is not None and len(tnx) > 5 else None
    hyg20 = pct(hyg.iloc[-1], hyg.iloc[-21]) if hyg is not None and len(hyg) > 20 else None
    usrows = [
        ["費半", f"{f_num(sox_last)}（{f_pct(d1(sox), 2)}）｜連跌 {sox_down}｜距高 {f_pct(from_high(sox))}｜MA50 {f_num(sox_ma50)}{ma_d(sox, 50)}{sl(sox, 50)}｜MA200 {f_num(sox_ma200)}{ma_d(sox, 200)}{sl(sox, 200)}"],
        ["那指 100", f"{f_num(ndx_last)}（{f_pct(d1(ndx), 2)}）｜MA50 {f_num(ndx_ma50)}{ma_d(ndx, 50)}{sl(ndx, 50)}｜MA100 {f_num(ndx_ma100)}{ma_d(ndx, 100)}{sl(ndx, 100)}"],
        ["標普／輝達", f"標普距高 {f_pct(from_high(U.get('^GSPC')))}｜輝達距高 {f_pct(from_high(U.get('NVDA')))}"],
        ["VIX／10 年債", f"{f_num(last_of(vix), 1)}（5 日 {f_num(vix5, 1, sign=True)}）｜{f_num(last_of(tnx), 2)}%（5 日 {f_num(tnx5, 0, sign=True)}bp）"],
        ["HYG 20 日／美元／布蘭特", f"{f_pct(hyg20, 2)}｜{f_num(last_of(U.get('DX-Y.NYB')), 2)}｜{f_num(last_of(U.get('BZ=F')), 1)}"],
    ]

    out = {
        "generated_at": datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),  # 台灣時間
        "tw_date": tw,
        "us_date": us_day,
        "data_dates": "｜".join([
            f"加權∕櫃買 {md(tw)}",
            f"三大法人 {md(tw) if f_today is not None else '未公布'}",
            f"融資 {md(tw) if m_today is not None else '未公布（約 21:00）'}",
            f"台指期法人 {md(tw) if oi_today is not None else '未公布'}",
            f"匯率 {md(tw) if fx_last is not None else '未公布'}",
            f"美股 {md(us_day) + ' 收盤' if us_day else '—'}"]),
        "headline": {"key": key, "title": title, "counts": {"A": [nA, len(A)], "B": [nB, len(B)], "C": [nC, len(C)]},
                     "alert": alert, "summary": summary},
        "scenarios": [
            {"key": "A", "title": "去槓桿延伸（像七月）", "rows": A},
            {"key": "B", "title": "高檔震盪、類股輪動", "rows": B},
            {"key": "C", "title": "快速收復", "rows": C},
        ],
        "july": {"day": n_after, "rows": july_rows, "levels": levels},
        "path": {"current": path_cur, "july": path_july, "peak_day": peak_day, "july_peak_day": july_peak_day},
        "chips": chips, "tech": tech, "us": usrows,
        "weights": weights,
        "warnings": warnings,
        "metrics": {  # 給網站畫趨勢用的原始數字
            "taiex": last, "dd": dd, "otc": otc_last, "margin_yi": yi(m_today), "foreign_yi": yi(f_today),
            "futures_oi": oi_today, "sox": sox_last, "tsmc": tsmc_last, "breadth_down_pct": br_down_pct[-1],
        },
    }
    save(out)
    _log(progress, "完成")
    return out


def save(out):
    """寫入 site/data/<日期>.json、latest.json，並更新 index.json(日期清單 + 趨勢數字)。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    def clean(v):  # numpy 數字轉 float，NaN 轉 null（瀏覽器讀不了 NaN）
        if isinstance(v, dict):
            return {k: clean(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [clean(x) for x in v]
        if hasattr(v, "item"):
            v = v.item()
        if isinstance(v, float) and v != v:
            return None
        return v

    out = clean(out)
    txt = json.dumps(out, ensure_ascii=False, indent=1)
    (DATA_DIR / f"{out['tw_date']}.json").write_text(txt, encoding="utf-8")
    idx_path = DATA_DIR / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else []
    idx = [e for e in idx if e["date"] != out["tw_date"]]
    h = out["headline"]
    idx.append({"date": out["tw_date"], "key": h["key"], "counts": h["counts"], "metrics": out["metrics"]})
    idx.sort(key=lambda e: e["date"])
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    if out["tw_date"] == idx[-1]["date"]:
        (DATA_DIR / "latest.json").write_text(txt, encoding="utf-8")


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    res = build(progress=lambda m: print("…", m, flush=True), as_of=sys.argv[1] if len(sys.argv) > 1 else None)
    print(json.dumps({k: res[k] for k in ("headline", "data_dates", "warnings")}, ensure_ascii=False, indent=1))
