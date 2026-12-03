"""補算歷史：把指定日期起每個交易日的沙盤都算一份，讓網站可以往回看。
用法：python backfill.py 2026-10-07
注意：歷史日期一律用「現在的」config.json 門檻來算。
"""
import json
import sys

import engine

sys.stdout.reconfigure(encoding="utf-8")
start = sys.argv[1] if len(sys.argv) > 1 else "2026-10-07"
days = sorted({r[0] for f in engine.CACHE.glob("twse_idx_*.json")
               for r in json.loads(f.read_text(encoding="utf-8"))})
cur = sorted({r[0] for y, m in engine._months_back(engine.datetime.now(engine.TPE).date(), 1)
              for r in engine.twse_index_month(y, m, engine.datetime.now(engine.TPE).date())})
days = [d for d in sorted(set(days) | set(cur)) if d >= start]
for d in days:
    try:
        out = engine.build(as_of=d)
        print(d, out["headline"]["key"], out["headline"]["counts"], len(out["warnings"]), "warnings", flush=True)
    except Exception as e:
        print(d, "失敗", type(e).__name__, e, flush=True)
