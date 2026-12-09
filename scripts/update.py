"""每日生成 data/stocks.json：财务、财报日、揭示板情绪，合并 data/ai.json（Claude 定时任务写的摘要/利好利空/事件）。"""
import json, re, time, datetime as dt, pathlib, sys
import requests
import yfinance as yf

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from symbols import US, JP, ETF

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "stocks.json"
AI = ROOT / "data" / "ai.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def pct(v, digits=0):
    if v is None:
        return None
    try:
        v = float(v) * 100
    except (TypeError, ValueError):
        return None
    s = f"{v:+.{digits}f}%" if digits else f"{v:+.0f}%"
    return s


def plain_pct(v, digits=1):
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return None


def mult(v):
    try:
        v = float(v)
        return f"{v:.1f}x" if v > 0 else None
    except (TypeError, ValueError):
        return None


def money(v, cur):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if cur == "JPY":
        if v >= 1e12:
            return f"¥{v / 1e12:.2f}兆"
        return f"¥{v / 1e8:,.0f}亿"
    if v >= 1e12:
        return f"${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    return f"${v / 1e6:.0f}M"


def financials(sym, etf):
    t = yf.Ticker(sym)
    info = t.info or {}
    cur = info.get("currency") or info.get("financialCurrency") or ("JPY" if sym.endswith(".T") else "USD")
    fin = []

    def add(k, v):
        if v:
            fin.append({"k": k, "v": v})

    if etf:
        add("规模", money(info.get("totalAssets"), cur))
        add("费用率", plain_pct(info.get("netExpenseRatio", 0) / 100 if info.get("netExpenseRatio") else None, 2))
        ytd = info.get("ytdReturn")
        if ytd is not None:
            ytd = float(ytd)
            add("年初至今", f"{ytd:+.1f}%" if abs(ytd) > 1.5 else f"{ytd * 100:+.1f}%")
        return fin, None
    add("市值", money(info.get("marketCap"), cur))
    add("营收增速", pct(info.get("revenueGrowth")))
    add("毛利率", plain_pct(info.get("grossMargins"), 0))
    add("营业利润率", plain_pct(info.get("operatingMargins"), 0))
    fcf, rev = info.get("freeCashflow"), info.get("totalRevenue")
    if fcf and rev:
        add("FCF 利润率", plain_pct(fcf / rev, 0))
    add("ROE", plain_pct(info.get("returnOnEquity"), 0))
    add("PER", mult(info.get("trailingPE")))
    add("Fwd PER", mult(info.get("forwardPE")))
    add("PSR", mult(info.get("priceToSalesTrailing12Months")))
    add("PBR", mult(info.get("priceToBook")))
    dy = info.get("dividendYield")
    if dy:
        # yfinance 新版本返回百分数（1.4），旧版本返回小数（0.014）
        dy = float(dy)
        add("股息率", f"{dy:.2f}%" if dy > 0.3 else f"{dy * 100:.2f}%")

    earnings = None
    try:
        cal = t.calendar
        ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if ed:
            d = ed[0] if isinstance(ed, (list, tuple)) else ed
            earnings = str(d)[:10]
    except Exception:
        pass
    return fin[:12], earnings


def stocktwits(sym):
    r = requests.get(f"https://api.stocktwits.com/api/2/streams/symbol/{sym}.json", headers=UA, timeout=20)
    r.raise_for_status()
    msgs = r.json().get("messages", [])
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
    bull = bear = n = 0
    for m in msgs:
        try:
            ts = dt.datetime.strptime(m["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except Exception:
            continue
        if ts < cutoff:
            continue
        n += 1
        s = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
        if s == "Bullish":
            bull += 1
        elif s == "Bearish":
            bear += 1
    return {"bull": bull, "bear": bear, "n": n, "source": "Stocktwits"}


JP_BULL = ["強く買いたい", "買いたい"]
JP_BEAR = ["強く売りたい", "売りたい"]


def yahoo_jp_board(sym):
    r = requests.get(f"https://finance.yahoo.co.jp/quote/{sym}/bbs", headers=UA, timeout=20)
    r.raise_for_status()
    html = r.text
    # 投稿に付く感情ラベルを数える（「強く買いたい」は「買いたい」も含むので先に数えて引く）
    sb = html.count("強く買いたい")
    b = html.count("買いたい") - sb
    ss = html.count("強く売りたい")
    s = html.count("売りたい") - ss
    n = len(re.findall(r"返信|replyCount|commentId", html)) or (sb + b + ss + s)
    return {"bull": sb + b, "bear": ss + s, "n": sb + b + ss + s, "source": "Yahoo!ファイナンス掲示板"}


def main():
    ai = {}
    if AI.exists():
        ai = json.loads(AI.read_text(encoding="utf-8"))
    ai_stocks = ai.get("stocks", {})

    prev = {}
    if OUT.exists():
        try:
            prev = json.loads(OUT.read_text(encoding="utf-8")).get("stocks", {})
        except Exception:
            prev = {}

    stocks = {}
    for sym, name in US + JP:
        etf = sym in ETF
        entry = {}
        try:
            fin, earn = financials(sym, etf)
            entry["fin"] = fin
            entry["finNote"] = "最近 12 个月"
            entry["earningsDate"] = earn
        except Exception as e:
            print("fin fail", sym, e)
            for k in ("fin", "finNote", "earningsDate"):
                if k in prev.get(sym, {}):
                    entry[k] = prev[sym][k]
        sent = None
        if not etf:
            try:
                sent = stocktwits(sym) if not sym.endswith(".T") else yahoo_jp_board(sym)
            except Exception as e:
                print("sentiment fail", sym, e)
                sent = (prev.get(sym) or {}).get("sentiment")
        a = ai_stocks.get(sym, {})
        if sent is not None or a.get("summary"):
            sent = dict(sent or {"bull": 0, "bear": 0, "n": 0, "source": ""})
            sent["summary"] = a.get("summary", "")
            entry["sentiment"] = sent
        entry["pros"] = a.get("pros", [])
        entry["cons"] = a.get("cons", [])
        stocks[sym] = entry
        time.sleep(0.6)

    out = {
        "generatedAt": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST"),
        "stocks": stocks,
        "events": ai.get("events", []),
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("wrote", OUT, len(stocks))


if __name__ == "__main__":
    main()
