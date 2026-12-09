"""
美股總經風險：輸出 site/data/macro.json（只保留最新一天＋近 30 天壓力分數走勢）。

資料來源：
- 美國財政部：2 年殖利率、10 年實質利率
- FRED（美國聖路易聯準銀行公開資料）：高收益債利差、初領失業金（雲端連不上時沿用上次資料）
- Yahoo Finance：10 年殖利率、3 個月國庫券、美元指數、MOVE、VIX、VXN、VIX3M、原油、汽油、熱燃油、銅、金、
  標普 500、那斯達克 100、費半、RSP、SPY、台幣

壓力分數（由 2026-12-09 的 PDF 反推）：
  每個指標算 1 年 z 值（壓力方向為正）；面向子分數 = 50 + 10 × 該面向 z 平均（夾在 0～100）；
  總分 = 各面向依權重加權平均（缺的面向不計，權重重新分配）。
"""
import io
import json
import math
from datetime import date, datetime, timedelta

import pandas as pd
import requests
import yfinance as yf

from engine import CACHE, DATA_DIR, HEADERS, TPE

# 代號, 名稱, 來源, 序列 id, 壓力方向, 小數位, 單位
GROUPS = [
    ("rates", "利率與信用", 0.30, [
        ("y10", "10 年殖利率", "yf", "^TNX", 1, 2, "%"),
        ("y2", "2 年殖利率", "ust", "daily_treasury_yield_curve|2 Yr", 1, 2, "%"),
        ("b3m", "3 個月國庫券", "yf", "^IRX", 1, 2, "%"),
        ("real10", "10 年實質利率", "ust", "daily_treasury_real_yield_curve|10 YR", 1, 2, "%"),
        ("hy", "高收益債利差", "fred", "BAMLH0A0HYM2", 1, 2, "%"),
        ("dxy", "美元指數", "yf", "DX-Y.NYB", 1, 2, ""),
        ("move", "MOVE", "yf", "^MOVE", 1, 2, ""),
    ]),
    ("vol", "波動與情緒", 0.25, [
        ("vix", "VIX", "yf", "^VIX", 1, 2, ""),
        ("vxn", "VXN", "yf", "^VXN", 1, 2, ""),
        ("vixr", "VIX ÷ VIX3M", "calc", None, 1, 3, ""),
    ]),
    ("energy", "能源與商品", 0.20, [
        ("wti", "WTI 近月", "yf", "CL=F", 1, 2, ""),
        ("brent", "Brent 近月", "yf", "BZ=F", 1, 2, ""),
        ("wtib", "WTI 減 Brent", "calc", None, 1, 2, ""),
        ("wti12", "WTI 近月減次月", "calc", None, 1, 2, ""),
        ("crack", "3-2-1 裂解價差", "calc", None, 1, 2, ""),
        ("cugold", "銅金比（×1000）", "calc", None, -1, 3, ""),
    ]),
    ("macro", "景氣", 0.15, [
        ("icsa", "初領失業金", "fred", "ICSA", 1, 1, "萬"),
    ]),
]
EXTRA = [("twd", "美元台幣", "yf", "TWD=X", 1, 3, "")]   # 只看異常，不計分
WEIGHT_NOTE = "運價（BDI）10% 沒有公開資料，不計分；其餘面向權重依比例放大"

YF = ["^TNX", "^IRX", "DX-Y.NYB", "^MOVE", "^VIX", "^VXN", "^VIX3M", "CL=F", "BZ=F", "RB=F", "HO=F", "HG=F", "GC=F",
      "^GSPC", "^NDX", "^SOX", "RSP", "SPY", "TWD=X"]
MONTHS = "FGHJKMNQUVXZ"


def fred(sid, warnings):
    """FRED 只抓近 3 年（檔案小、比較不會逾時）；成功就存一份，失敗時沿用上次的（雲端主機偶爾連不上 FRED）。"""
    path = CACHE / f"fred_{sid}.csv"
    start = (date.today() - timedelta(days=3 * 366)).isoformat()
    txt = None
    for t in (40, 90):
        try:
            r = requests.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}",
                             headers=HEADERS, timeout=t)
            r.raise_for_status()
            txt = r.text
            break
        except Exception as e:
            err = e
    if txt and "," in txt:
        CACHE.mkdir(exist_ok=True)
        path.write_text(txt, encoding="utf-8")
    elif path.exists():
        txt = path.read_text(encoding="utf-8")
        warnings.append(f"FRED {sid} 連不上（{type(err).__name__}），沿用上次抓到的資料")
    else:
        raise err
    df = pd.read_csv(io.StringIO(txt))
    s = pd.to_numeric(df.iloc[:, 1], errors="coerce")
    s.index = pd.to_datetime(df.iloc[:, 0])
    return s.dropna()


def treasury(spec):
    """美國財政部每日殖利率（FRED 的 DGS2、DFII10 也是來自這裡，而且財政部當天就公布）。去年的檔案存起來不重抓。"""
    typ, col = spec.split("|")
    frames = []
    for yr in (date.today().year - 1, date.today().year):
        path = CACHE / f"ust_{typ}_{yr}.csv"
        if yr < date.today().year and path.exists():
            txt = path.read_text(encoding="utf-8")
        else:
            r = requests.get("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
                             f"{yr}/all?type={typ}&field_tdr_date_value={yr}&page&_format=csv", headers=HEADERS, timeout=60)
            r.raise_for_status()
            txt = r.text
            if yr < date.today().year:
                CACHE.mkdir(exist_ok=True)
                path.write_text(txt, encoding="utf-8")
        df = pd.read_csv(io.StringIO(txt))
        frames.append(pd.Series(pd.to_numeric(df[col], errors="coerce").values, index=pd.to_datetime(df["Date"], format="%m/%d/%Y")))
    return pd.concat(frames).sort_index().dropna()


def wti_contracts(today):
    """WTI 近月、次月合約代號（CLF27.NYM 這種）。Yahoo 過期合約很快消失，所以只抓目前掛牌的。"""
    out = []
    for k in range(0, 5):
        y, m = today.year + (today.month - 1 + k) // 12, (today.month - 1 + k) % 12 + 1
        out.append(f"CL{MONTHS[m - 1]}{y % 100:02d}.NYM")
    return out


def load_spread_hist():
    p = CACHE / "macro_wti12.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_spread_hist(h):
    CACHE.mkdir(exist_ok=True)
    (CACHE / "macro_wti12.json").write_text(json.dumps(h, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def stats(s, d=None, window=365):
    """截至 d 的最新值、前一筆變動、1 年百分位、z 值（z 用 1 年平均與標準差）。"""
    s = s.dropna()
    if d is not None:
        s = s[s.index <= d]
    if len(s) < 2:
        return None
    w = s[s.index > s.index[-1] - pd.Timedelta(days=window)]
    last = float(s.iloc[-1])
    sd = float(w.std())
    return {"v": last, "chg": last - float(s.iloc[-2]), "date": s.index[-1].strftime("%Y-%m-%d"),
            "pct": float((w <= last).mean() * 100) if len(w) >= 20 else None,
            "z": (last - float(w.mean())) / sd if len(w) >= 20 and sd > 0 else None}


def score_at(series, d=None):
    groups, total, wsum = [], 0.0, 0.0
    for key, name, weight, items in GROUPS:
        zs = []
        for k, _, _, _, sign, _, _ in items:
            st = stats(series[k], d) if k in series else None
            if st and st["z"] is not None:
                zs.append(sign * st["z"])
        sub = min(100.0, max(0.0, 50 + 10 * sum(zs) / len(zs))) if zs else None
        groups.append({"key": key, "name": name, "weight": weight, "score": sub, "n": len(zs), "of": len(items)})
        if sub is not None:
            total += sub * weight
            wsum += weight
    return (total / wsum if wsum else None), groups


def band(x):
    if x is None:
        return "—"
    return "低壓" if x < 40 else "中性" if x < 60 else "偏高" if x < 75 else "高壓"


def pct_of(s, x):
    s = s.dropna()
    return float((s <= x).mean() * 100) if len(s) else None


def build(progress=print):
    today = datetime.now(TPE).date()
    warnings = []

    def safe(label, fn, default=None):
        try:
            return fn()
        except Exception as e:
            warnings.append(f"{label} 抓取失敗：{type(e).__name__} {e}")
            return default

    progress("美股總經：Yahoo…")
    cl = wti_contracts(today)
    raw = yf.download(YF + cl, period="3y", auto_adjust=False, progress=False, threads=True)["Close"]
    raw.index = pd.to_datetime(raw.index).tz_localize(None)
    # 以標普最後一個收盤日為準，期貨、匯率盤中（台灣白天）的數字不算
    us_day = raw["^GSPC"].dropna().index[-1]
    raw = raw[raw.index <= us_day]

    def y(tk):
        return raw[tk].dropna() if tk in raw else pd.Series(dtype=float)

    S = {}
    for _, _, _, items in GROUPS:
        for k, _, src, sid, *_ in items:
            if src == "yf":
                S[k] = y(sid)
            elif src == "ust":
                progress(f"美股總經：財政部 {sid}…")
                v = safe(f"財政部 {sid}", lambda sid=sid: treasury(sid))
                if v is not None:
                    S[k] = v[v.index <= us_day]
            elif src == "fred":
                progress(f"美股總經：FRED {sid}…")
                v = safe(f"FRED {sid}", lambda sid=sid: fred(sid, warnings))
                if v is not None:
                    v = v[v.index <= us_day]
                    S[k] = v / 1e4 if sid == "ICSA" else v
    S["twd"] = y("TWD=X")
    vix, vix3m = y("^VIX"), y("^VIX3M")
    S["vixr"] = (vix / vix3m).dropna()
    S["wtib"] = (y("CL=F") - y("BZ=F")).dropna()
    S["crack"] = ((2 * y("RB=F") * 42 + y("HO=F") * 42 - 3 * y("CL=F")) / 3).dropna()
    S["cugold"] = (y("HG=F") / y("GC=F") * 1000).dropna()

    # WTI 近月減次月：掛牌中最近的兩個合約；歷史自己累積（Yahoo 不保留過期合約）
    hist = load_spread_hist()
    live = [c for c in cl if c in raw and raw[c].notna().any()]
    if len(live) >= 2:
        last_d = max(raw[c].dropna().index[-1] for c in live)   # 已到期的合約最後日期較早，排除
        live = [c for c in live if raw[c].dropna().index[-1] == last_d]
    if len(live) >= 2:
        both = pd.concat([raw[live[0]], raw[live[1]]], axis=1).dropna()
        both = both[both.index > both.index[-1] - pd.Timedelta(days=20)]
        for d, r in both.iterrows():
            hist.setdefault(d.strftime("%Y-%m-%d"), round(float(r.iloc[0] - r.iloc[1]), 4))
        hist[both.index[-1].strftime("%Y-%m-%d")] = round(float(both.iloc[-1, 0] - both.iloc[-1, 1]), 4)
        save_spread_hist(hist)
        S["wti12_label"] = f"{live[0][2]}／{live[1][2]}"
    if hist:
        s = pd.Series(hist)
        s.index = pd.to_datetime(s.index)
        S["wti12"] = s.sort_index()

    # 只有 60 筆以上才算 z（其餘指標都有 1 年以上資料）
    if "wti12" in S and len(S["wti12"]) < 60:
        S["wti12_short"] = S.pop("wti12")

    total, groups = score_at(S)

    # ---- 儀表板 ----
    rows = []
    month_name = {c: f"{i + 1} 月" for i, c in enumerate(MONTHS)}
    for key, gname, _, items in GROUPS + [("extra", "其他（不計分）", 0, EXTRA)]:
        for k, name, src, sid, sign, dec, unit in items:
            ser = S.get(k)
            if ser is None and k == "wti12":
                ser = S.get("wti12_short")
            st = stats(ser) if ser is not None else None
            if not st:
                rows.append({"g": gname, "k": k, "name": name, "v": None})
                continue
            if k == "wti12" and "wti12_label" in S:
                a, b = S["wti12_label"].split("／")
                name = f"WTI {month_name[a]}減{month_name[b]}"
            rows.append({"g": gname, "k": k, "name": name, "v": st["v"], "chg": st["chg"], "pct": st["pct"], "z": st["z"],
                         "date": st["date"], "dec": dec, "unit": unit, "sign": sign,
                         "lag": st["date"] < us_day.strftime("%Y-%m-%d")})

    # ---- 近 30 個交易日壓力分數 ----
    trend = []
    for d in y("^GSPC").index[-30:]:
        t, g = score_at(S, d)
        trend.append({"d": d.strftime("%Y-%m-%d"), "total": t, **{x["key"]: x["score"] for x in g}})

    # ---- 異常訊號 ----
    abn = [{"name": r["name"], "v": r["v"], "z": r["z"], "dec": r["dec"], "unit": r["unit"], "date": r["date"]}
           for r in rows if r.get("z") is not None and abs(r["z"]) > 2]
    near = [{"name": r["name"], "z": r["z"]} for r in rows if r.get("z") is not None and 1.7 <= abs(r["z"]) <= 2]

    # ---- AI 資本支出風險監測 ----
    ai = []
    hy = S.get("hy")
    if hy is not None and len(hy) > 6:
        st = stats(hy)
        d5 = float(hy.iloc[-1] - hy.iloc[-6])
        lv = 2 if d5 >= 0.5 else 1 if d5 >= 0.15 or (st["pct"] or 0) >= 95 else 0
        ai.append({"name": "高收益債利差", "date": st["date"], "lv": lv,
                   "now": f"{st['v']:.2f}%，日 {st['chg']:+.2f}，5 日 {d5:+.2f}，1 年 {st['pct']:.0f}% 百分位",
                   "rule": "5 日擴大 0.15 以上或百分位達 95% 為注意；5 日擴大 0.5 以上為警戒"})
    vxn = S.get("vxn")
    if vxn is not None:
        sp = (vxn - vix).dropna()
        st, st1 = stats(sp), stats(sp.iloc[:-1])
        lv = 2 if (st["z"] or 0) > 2 and (st1["z"] or 0) > 2 else 1 if (st["pct"] or 0) >= 90 else 0
        ai.append({"name": "VXN 減 VIX", "date": st["date"], "lv": lv,
                   "now": f"{st['v']:.2f}，日 {st['chg']:+.2f}，1 年 {st['pct']:.0f}% 百分位，z {st['z']:.2f}",
                   "rule": "百分位達 90% 為注意；z 值大於 2 連續 2 日為警戒"})
    rsp, spy = y("RSP"), y("SPY")
    if len(rsp) > 260 and len(spy) > 260:
        both = pd.concat([rsp, spy], axis=1).dropna()
        ratio = both.iloc[:, 0] / both.iloc[:, 1]
        ch20 = ratio.pct_change(20) * 100
        r5, s5 = float(both.iloc[-1, 0] / both.iloc[-6, 0] - 1) * 100, float(both.iloc[-1, 1] / both.iloc[-6, 1] - 1) * 100
        s20 = float(both.iloc[-1, 1] / both.iloc[-21, 1] - 1) * 100
        c = float(ch20.iloc[-1])
        p = pct_of(ch20[ch20.index > ch20.index[-1] - pd.Timedelta(days=365)], c)
        if r5 < -3 and s5 < -3:
            lv, tag = 2, "撤離"
        elif c < 0 and s20 > 0:
            lv, tag = 1, "集中"
        else:
            lv, tag = 0, "輪動" if c > 0 else "同步"
        ai.append({"name": "等權重 ÷ 市值權重", "date": both.index[-1].strftime("%Y-%m-%d"), "lv": lv, "tag": tag,
                   "now": f"20 日 {c:+.2f}%，{p:.0f}% 百分位；RSP 5 日 {r5:+.2f}%、SPY 5 日 {s5:+.2f}%",
                   "rule": "比值上升為輪動；比值下降且 SPY 上漲為集中；RSP 與 SPY 5 日皆跌逾 3% 為撤離（警戒）"})
    sox, spx = y("^SOX"), y("^GSPC")
    if len(sox) > 260:
        both = pd.concat([sox, spx], axis=1).dropna()
        ratio = both.iloc[:, 0] / both.iloc[:, 1]
        ch = lambda n: float(ratio.iloc[-1] / ratio.iloc[-1 - n] - 1) * 100
        ch20 = (ratio.pct_change(20) * 100).dropna()
        ch20 = ch20[ch20.index > ch20.index[-1] - pd.Timedelta(days=365)]
        p10, p5 = float(ch20.quantile(0.10)), float(ch20.quantile(0.05))
        vs200 = float(ratio.iloc[-1] / ratio.iloc[-200:].mean() - 1) * 100
        c20 = ch(20)
        lv = 2 if c20 < p5 and vs200 < 0 else 1 if c20 < p10 or vs200 < 0 else 0
        ai.append({"name": "費半 ÷ 標普 500", "date": both.index[-1].strftime("%Y-%m-%d"), "lv": lv,
                   "now": f"單日 {ch(1):+.2f}%，5 日 {ch(5):+.2f}%，20 日 {c20:+.2f}%；比值{'低' if vs200 < 0 else '高'}於自身 200 日均線 {abs(vs200):.1f}%",
                   "rule": f"20 日變化跌破 1 年第 10 百分位（約 {p10:.1f}%）或比值跌破 200 日均線為注意；"
                           f"跌破第 5 百分位（約 {p5:.1f}%）且低於 200 日均線為警戒"})
    n_warn, n_note = sum(a["lv"] == 2 for a in ai), sum(a["lv"] == 1 for a in ai)
    ai_verdict = ("疑慮擴散" if n_warn or n_note >= 2 else "留意" if n_note == 1 else "估值修正")

    # ---- 股市位置與防守點位 ----
    pos = []
    for tk, name in [("^GSPC", "標普 500"), ("^NDX", "那斯達克 100"), ("^SOX", "費半")]:
        s = y(tk)
        if len(s) < 250:
            continue
        last = float(s.iloc[-1])
        ma200, ma50 = float(s.iloc[-200:].mean()), float(s.iloc[-50:].mean())
        hi = float(s[s.index > s.index[-1] - pd.Timedelta(days=365)].max())
        pos.append({"name": name, "v": last, "chg": float(s.iloc[-1] / s.iloc[-2] - 1) * 100,
                    "vs200": (last / ma200 - 1) * 100, "vs50": (last / ma50 - 1) * 100, "dd": (last / hi - 1) * 100})
    lines = []
    if len(spx) >= 200:
        last = float(spx.iloc[-1])
        lo20 = spx.iloc[-20:]
        for name, v, note in [("近 20 日收盤低點", float(lo20.min()), lo20.idxmin().strftime("%m/%d")),
                              ("50 日均線", float(spx.iloc[-50:].mean()), ""),
                              ("200 日均線", float(spx.iloc[-200:].mean()), "")]:
            lines.append({"name": name, "v": v, "note": note, "gap": (last / v - 1) * 100})

    # ---- 觸發條件（客觀比對，不含部位建議） ----
    vr = S["vixr"]
    tnx = S["y10"]
    mv = S["move"]
    checks = [
        {"name": "VIX ÷ VIX3M 連 2 日大於 1", "hit": bool(len(vr) > 1 and vr.iloc[-1] > 1 and vr.iloc[-2] > 1),
         "now": f"{vr.iloc[-1]:.3f}（前一日 {vr.iloc[-2]:.3f}）"},
        {"name": "MOVE 升破 120", "hit": bool(mv.iloc[-1] > 120), "now": f"{mv.iloc[-1]:.1f}"},
        {"name": "10 年殖利率單日變動超過 0.15 個百分點", "hit": bool(abs(tnx.iloc[-1] - tnx.iloc[-2]) > 0.15),
         "now": f"{tnx.iloc[-1] - tnx.iloc[-2]:+.2f}"},
    ]
    if lines:
        ma200 = next(l for l in lines if l["name"] == "200 日均線")
        checks.append({"name": "標普 500 收盤低於 200 日均線", "hit": ma200["gap"] < 0, "now": f"{ma200['gap']:+.1f}%"})

    out = {
        "generated_at": datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
        "us_date": us_day.strftime("%Y-%m-%d"),
        "score": {"total": total, "band": band(total), "groups": groups, "note": WEIGHT_NOTE,
                  "prev": trend[-2]["total"] if len(trend) > 1 else None},
        "trend": trend, "rows": rows, "abnormal": abn, "near": near,
        "ai": ai, "ai_verdict": ai_verdict, "ai_count": [n_warn, n_note, len(ai) - n_warn - n_note],
        "pos": pos, "lines": lines, "checks": checks, "warnings": warnings,
    }
    return out


def _clean(o):
    if isinstance(o, float):
        return None if math.isnan(o) or math.isinf(o) else round(o, 4)
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    return o


if __name__ == "__main__":
    res = _clean(build())
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "macro.json").write_text(json.dumps(res, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(json.dumps({k: res[k] for k in ("us_date", "score", "warnings")}, ensure_ascii=False, indent=1))
