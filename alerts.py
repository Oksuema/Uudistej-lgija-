"""Poll news, dedupe, ask Claude which items matter, push to Telegram (+ short SMS via Twilio if configured).
Run with SEND=1 to really send; otherwise prints only (dry run). First run only seeds seen.json."""
import json, os, urllib.error, urllib.parse, urllib.request, xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Tallinn")
DRY = os.environ.get("SEND") != "1"
# shortcut: static large-cap list, edit tickers.txt (or swap for an index feed) when coverage matters
WATCH = {l.strip().upper() for l in open("tickers.txt") if l.strip()}

S = dict(polls=0, new=0, kept=0, sent=0, err=0, last="none")

PROMPT = """You triage U.S. stock/macro news. Input: JSON list of items (id, tickers, headline, summary).
1. Group duplicate/same-story items. 2. Keep only groups that are plausibly market-moving (earnings, guidance, M&A, regulation/legal, major product/management news, Fed/CPI/jobs-type macro). Be inclusive for large-cap company news with a clear business or stock impact: earnings, guidance, analyst rating changes, M&A, lawsuits/regulation, product or contract news, executive changes, large moves. Drop only clearly routine items (listicles, generic opinion, repeats). A handful of alerts per day is expected.
Return ONLY a JSON array; one object per kept group:
{"ids":[all ids in group],"ticker":"AAPL or MACRO","company":"name","facts":"2 factual sentences from the item only","take":"worth researching for a buy now | better to wait | not attractive on this news | n/a (macro)","horizon":"short-term reaction | longer-term impact","confidence":"low|medium|high","short_view":"does this news make a SHORT worth researching (for MACRO news: bearish/bullish for the broad market, i.e. index shorts) | not a short candidate | unclear, one sentence why, mention short-selling risk if relevant","hold":"if someone did act on this: likely best holding window (e.g. intraday, days, weeks, months) and why, one sentence","bull":"...","bear":"...","wrong_if":"..."}
Never state prices. Facts must not include opinion. Return [] if nothing qualifies."""


def get(url, headers=None, data=None):
    h = {"User-Agent": "news-alerts/1.0", **(headers or {})}  # federalreserve.gov 403s without a UA
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=30) as r:
        return r.read()


def hdr():
    return {"APCA-API-KEY-ID": os.environ["ALPACA_KEY"], "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET"]}


def utc(t):  # drops the fraction: Alpaca trade times carry nanoseconds
    return datetime.fromisoformat(t[:19]).replace(tzinfo=timezone.utc)


def price_line(sym, when):
    """shortcut: IEX-only last trades (a small slice of volume, often none pre/post-market); upgrade to a SIP/paid feed for full-market prices."""
    try:
        base = f"https://data.alpaca.markets/v2/stocks/{urllib.parse.quote(sym)}"
        start = utc(when)
        q = urllib.parse.urlencode({"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 1, "feed": "iex",
                                    "end": (start + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        t = (json.loads(get(f"{base}/trades?{q}", hdr())).get("trades") or [None])[0]
        l = json.loads(get(f"{base}/trades/latest?feed=iex", hdr()))["trade"]
        f = lambda x: f"${x['p']} at {utc(x['t']).astimezone(TZ):%m-%d %H:%M} Tallinn"
        return (f"Price (IEX last trade, thin data): at news {f(t) if t else 'no IEX trade within 30 min'}; "
                f"latest {f(l)}")
    except Exception:
        return "Price: unavailable (could not verify)"


def alpaca():
    h = hdr()
    news = json.loads(get("https://data.alpaca.markets/v1beta1/news?limit=50&sort=desc", h))["news"]
    return [{"id": f"a{n['id']}", "tickers": [s for s in n["symbols"] if s in WATCH], "headline": n["headline"],
             "summary": n.get("summary", ""), "url": n["url"], "time": n["created_at"]}
            for n in news if WATCH & set(n["symbols"])]


def fed():
    root = ET.fromstring(get("https://www.federalreserve.gov/feeds/press_all.xml"))
    return [{"id": "f" + (i.findtext("guid") or i.findtext("link")), "tickers": [], "headline": i.findtext("title"),
             "summary": i.findtext("description") or "", "url": i.findtext("link"),
             "time": parsedate_to_datetime(i.findtext("pubDate")).isoformat()} for i in root.iter("item")][:20]


def assess(items):
    text = PROMPT + "\n\n" + json.dumps([{k: v for k, v in i.items() if k in ("id", "tickers", "headline", "summary")} for i in items])
    body = json.dumps({"contents": [{"parts": [{"text": text}]}],
                       "generationConfig": {"responseMimeType": "application/json"}}).encode()
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")  # free-tier model names change; override via env
    r = json.loads(get(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                       {"x-goog-api-key": os.environ["GEMINI_API_KEY"], "content-type": "application/json"}, body))
    t = r["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(t[t.index("["):t.rindex("]") + 1])


def post(url, fields, auth=None):
    h = {"Authorization": auth} if auth else {}
    get(url, h, urllib.parse.urlencode(fields).encode())


def send(a, src):
    when = datetime.fromisoformat(src["time"].replace("Z", "+00:00")).astimezone(TZ).strftime("%Y-%m-%d %H:%M Tallinn")
    full = (f"{a['ticker']} - {a['company']}\n{src['headline']}\n{src['url']}\nPublished: {when}\n\n"
            f"FACTS: {a['facts']}\n\nMY TAKE (opinion, not certain, not advice): {a['take']}\n"
            f"Horizon: {a['horizon']} | Confidence: {a['confidence']}\n"
            f"Short view: {a.get('short_view', 'n/a')}\nIf you go in, hold: {a.get('hold', 'n/a')}\nBull: {a['bull']}\nBear: {a['bear']}\n"
            f"Wrong if: {a['wrong_if']}\n"
            + (price_line(a["ticker"], src["time"]) if a["ticker"] in WATCH else "Price: n/a (macro news)"))
    short = f"{a['ticker']}: {src['headline'][:90]} | {a['take']} ({a['confidence']}) {src['url']}"
    if DRY:  # no printing when sending: Actions logs are public in a public repo
        print(full, "\n---")
        return
    push(full, short, a["ticker"], src["url"])
    S["sent"] += 1


def push(full, short, title, click):
    e = os.environ
    if e.get("TELEGRAM_TOKEN"):
        post(f"https://api.telegram.org/bot{e['TELEGRAM_TOKEN']}/sendMessage",
             {"chat_id": e["TELEGRAM_CHAT"], "text": full, "disable_web_page_preview": "true"})
    if e.get("NTFY_TOPIC"):  # anyone who knows the topic can read it: keep it long and random
        get(f"https://ntfy.sh/{e['NTFY_TOPIC']}", {"Title": title, "Click": click}, full.encode())
    if e.get("TWILIO_SID"):
        import base64
        tok = base64.b64encode(f"{e['TWILIO_SID']}:{e['TWILIO_TOKEN']}".encode()).decode()
        post(f"https://api.twilio.com/2010-04-01/Accounts/{e['TWILIO_SID']}/Messages.json",
             {"From": e["TWILIO_FROM"], "To": e["SMS_TO"], "Body": short}, f"Basic {tok}")


def test():
    """Manual check: one labeled message to Telegram/ntfy, plus a Gemini call on a fake story."""
    try:
        n = len(assess([{"id": "t", "tickers": ["AAPL"], "headline": "TEST ONLY: fake headline", "summary": "Not real news."}]))
        g = f"Gemini OK (returned {n} item(s))"
    except Exception as ex:
        detail = f" {ex.code} {ex.read()[:300].decode(errors='replace')}" if isinstance(ex, urllib.error.HTTPError) else ""
        g = f"Gemini FAILED: {type(ex).__name__}{detail}"
    p = price_line("AAPL", (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    push(f"TEST MESSAGE - news alert system is connected.\n{g}\nAAPL test: {p}\nNo action needed.", "TEST: alerts connected", "TEST", "https://github.com")
    print(g)


def main():
    if os.environ.get("TEST") == "1":
        return test()
    first = not os.path.exists("seen.json")
    seen = [] if first else json.load(open("seen.json"))
    items = [i for i in alpaca() + fed() if i["id"] not in seen]
    S["new"] += len(items)
    if items and not first:
        by_id = {i["id"]: i for i in items}
        kept = assess(items)
        S["kept"] += len(kept)
        for a in kept:
            src = next((by_id[x] for x in a["ids"] if x in by_id), None)
            if src:
                send(a, src)
    json.dump(([i["id"] for i in items] + seen)[:2000], open("seen.json", "w"))


def loop(minutes):
    """GitHub's cron fires far less often than scheduled, so one job polls every 2 min itself and re-dispatches at the end."""
    import subprocess, time
    end = time.time() + minutes * 60
    beat = time.time() + 10 * 60  # status message after 10 min, then every 3 h; shows whether stories are found and filtered
    while time.time() < end:
        if time.time() >= beat:
            msg = (f"STATUS (not an alert): {S['polls']} polls, {S['new']} new watchlist/Fed stories, "
                   f"{S['kept']} kept by Gemini, {S['sent']} alerts sent, {S['err']} errors. Last error: {S['last']}")
            try:
                push(msg, msg, "status", "https://github.com")
            except Exception as ex:  # a failed status message must not stop polling
                print("status failed:", type(ex).__name__)
            S.update(polls=0, new=0, kept=0, sent=0, err=0)
            beat = time.time() + 3 * 3600
        S["polls"] += 1
        try:
            main()
            if subprocess.run(["git", "status", "--porcelain", "seen.json"], capture_output=True, text=True).stdout.strip():
                subprocess.run(["git", "add", "seen.json"])
                subprocess.run(["git", "commit", "-qm", "seen"])
                subprocess.run(["git", "push", "-q"])
        except Exception as ex:  # keep polling; seen.json is saved only after a full success, so failed items are retried
            S["err"] += 1
            S["last"] = f"{type(ex).__name__} {getattr(ex, 'code', '')}".strip()
            print("poll failed:", S["last"])
        time.sleep(120)


if __name__ == "__main__":
    mins = int(os.environ.get("LOOP_MIN") or 0)
    if mins and os.environ.get("TEST") != "1":
        loop(mins)
    else:
        main()
