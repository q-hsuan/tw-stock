# 投資晴雨表（網頁版）

手機好讀、可以往回看歷史的台股盤後監視沙盤（投資晴雨表）。
網址：https://q-hsuan.github.io/tw-stock/

資料自動從證交所、櫃買中心、期交所、FRED、Yahoo Finance 抓取並計算。

## 檔案

| 檔案 | 用途 |
|---|---|
| `engine.py` | 抓資料＋算指標，輸出 `site/data/<日期>.json` |
| `market.py` | 個股、主動式 ETF、法人排行，輸出 `site/data/market.json`（只留最新一天） |
| `macro.py` | 美股總經風險（FRED＋Yahoo）：儀表板、壓力分數、AI 監測，輸出 `site/data/macro.json` |
| `holdings.py` | 主動式 ETF 每日持股（目前支援統一、復華、群益），算加碼／減碼與持股排名 |
| `config.json` | 門檻與參數（費半前低、櫃買箱底、類比價位、權值股名單…） |
| `backfill.py` | 補算歷史日期：`python backfill.py 2026-10-07` |
| `site/` | 網站本體（`index.html` + 資料） |
| `cache/` | 已抓過的歷史原始資料，避免重抓 |
| `.github/workflows/update.yml` | GitHub 每天自動更新並發布網站 |

## 自動更新時間（台灣時間）

- 平日 17:00：收盤、三大法人、期貨先更新（融資還沒公布，先留空）
- 平日 21:30：融資約 21:00 公布，補齊當天資料
- 隔天 07:15：重算前一個交易日，補上美股收盤
- 以上由 cron-job.org 準時觸發；GitHub 自己的排程（17:03、21:33、22:40、07:07、08:17）當備援

改 `config.json`、`engine.py` 或 `market.py` 並推上去時，也會立刻重跑一次。

## 改門檻

改 `config.json` 後 push，或在 GitHub 網頁上直接編輯 `config.json`，下一次排程就會套用。
歷史日期要用新門檻重算的話，在電腦上執行 `python backfill.py <起始日>` 再 push。

## 本機預覽

```
python -m http.server 8765 --directory site
```
然後開 http://localhost:8765

門檻是自訂觀察線，不是回測過的訊號，不構成投資建議。
