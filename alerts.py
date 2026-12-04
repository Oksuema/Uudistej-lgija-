"""Poll news, dedupe, ask Claude which items matter, push to Telegram (+ short SMS via Twilio if configured).
Run with SEND=1 to really send; otherwise prints only (dry run). First run only seeds seen.json."""
import json, os, urllib.error, urllib.parse, urllib.request, xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Tallinn")
DRY = os.environ.get("SEND") != "1"
# shortcut: static large-cap list, edit tickers.txt (or swap for an index feed) when coverage matters
WATCH = {l.strip().upper() for l in open("tickers.txt") if l.strip()}

PROMPT = """You triage U.S. stock/macro news. Input: JSON list of items (id, tickers, headline, summary).
1. Group duplicate/same-story items. 2. Keep only groups that are plausibly market-moving (earnings, guidance, M&A, regulation/legal, major product/management news, Fed/CPI/jobs-type macro). Drop routine/opinion/price-target noise.
Return ONLY a JSON array; one object per kept group:
{"ids":[all ids in group],"ticker":"AAPL or MACRO","company":"name","facts":"2 factual sentences from the item only","take":"worth researching for a buy now | better to wait | not attractive on this news | n/a (macro)","horizon":"short-term reaction | longer-term impact","confidence":"low|medium|high","bull":"...","bear":"...","wrong_if":"..."}
Never state prices. Facts must not include opinion. Return [] if nothing qualifies."""


def get(url, headers=None, data=None):
    h = {"User-Agent": "news-alerts/1.0", **(headers or {})}  # federalreserve.gov 403s without a UA
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=30) as r:
        return r.read()


def alpaca():
    h = {"APCA-API-KEY-ID": os.environ["ALPACA_KEY"], "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET"]}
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
            f"Horizon: {a['horizon']} | Confidence: {a['confidence']}\nBull: {a['bull']}\nBear: {a['bear']}\n"
            f"Wrong if: {a['wrong_if']}\nPrice: not verified")
    short = f"{a['ticker']}: {src['headline'][:90]} | {a['take']} ({a['confidence']}) {src['url']}"
    if DRY:  # no printing when sending: Actions logs are public in a public repo
        print(full, "\n---")
        return
    push(full, short, a["ticker"], src["url"])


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
    push(f"TEST MESSAGE - news alert system is connected.\n{g}\nNo action needed.", "TEST: alerts connected", "TEST", "https://github.com")
    print(g)


def main():
    if os.environ.get("TEST") == "1":
        return test()
    first = not os.path.exists("seen.json")
    seen = [] if first else json.load(open("seen.json"))
    items = [i for i in alpaca() + fed() if i["id"] not in seen]
    if items and not first:
        by_id = {i["id"]: i for i in items}
        for a in assess(items):
            src = next((by_id[x] for x in a["ids"] if x in by_id), None)
            if src:
                send(a, src)
    json.dump(([i["id"] for i in items] + seen)[:2000], open("seen.json", "w"))


def loop(minutes):
    """GitHub's cron fires far less often than scheduled, so one job polls every 2 min itself and re-dispatches at the end."""
    import subprocess, time
    end = time.time() + minutes * 60
    while time.time() < end:
        try:
            main()
            if subprocess.run(["git", "status", "--porcelain", "seen.json"], capture_output=True, text=True).stdout.strip():
                subprocess.run(["git", "add", "seen.json"])
                subprocess.run(["git", "commit", "-qm", "seen"])
                subprocess.run(["git", "push", "-q"])
        except Exception as ex:  # keep polling; seen.json is saved only after a full success, so failed items are retried
            print("poll failed:", type(ex).__name__, getattr(ex, "code", ""))
        time.sleep(120)


if __name__ == "__main__":
    mins = int(os.environ.get("LOOP_MIN") or 0)
    if mins and os.environ.get("TEST") != "1":
        loop(mins)
    else:
        main()
