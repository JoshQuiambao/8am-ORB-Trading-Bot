"""
Key Levels Publisher: Rithmic futures data -> toptickgorilla.com dashboard.

Pulls 5-minute bars for the front-month ES, NQ, GC and CL contracts from Rithmic,
computes the dashboard's key levels, and uploads levels.json to the website repo's
"data" branch whenever a level changes. The dashboard re-reads that file every 5 minutes.

All times are New York (ET). A futures trading day runs 6:00 PM ET (previous calendar
day) to 5:00 PM ET; Friday evening and the weekend count toward Monday.
  Prev Day High / Low / Close  the last completed trading day (full Globex session)
  Prev Day POC                 price with the most volume in that session (from 5-minute bars)
  Overnight High / Low         the current trading day from 6:00 PM to 9:30 AM ET
  Prev Week High / Low         the last completed Monday-Friday trading week
  Week Open                    first price of the current trading week (Sunday 6:00 PM ET)

Two ways to run it:

  1. On its own (opens its own Rithmic session):
         python3 key_levels_publisher.py            # publish every 15 minutes
         python3 key_levels_publisher.py --once     # publish once and exit (for cron)
     If your Rithmic login only allows one session at a time, don't run this while
     orb_strategy.py is connected. Use option 2 instead.

  2. Inside the ORB bot, reusing its connected client:
         from key_levels_publisher import publish_loop
         asyncio.create_task(publish_loop(client))      # after `await client.connect()`

Environment variables (put them in .env, which is already git-ignored):
  RITHMIC_USER, RITHMIC_PASSWORD, RITHMIC_SYSTEM, RITHMIC_URL    standalone mode only
  LEVELS_GITHUB_TOKEN   fine-grained GitHub token: repository JoshQuiambao/toptickgorilla.com,
                        permission "Contents: Read and write", nothing else
"""
import argparse
import asyncio
import base64
import datetime as dt
import json
import os
import urllib.error
import urllib.request
from collections import defaultdict
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
RTH_OPEN = dt.time(9, 30)
BAR_MINUTES = 5
LOOKBACK_DAYS = 17          # enough to always include the full previous week
PUBLISH_EVERY = 15 * 60     # seconds

# symbol: (Rithmic exchange, tick size, volume-profile bin size)
INSTRUMENTS = {
    "ES": ("CME", 0.25, 1.0),
    "NQ": ("CME", 0.25, 5.0),
    "GC": ("COMEX", 0.10, 1.0),
    "CL": ("NYMEX", 0.01, 0.05),
}

SITE_REPO = "JoshQuiambao/toptickgorilla.com"
DATA_BRANCH = "data"
DATA_PATH = "levels.json"


# ---------------------------------------------------------------- level math (pure functions)

def trading_date(t):
    """CME trading day a bar belongs to (sessions start at 6 PM ET the day before)."""
    d = t.date()
    if t.hour >= 18:
        d += dt.timedelta(days=1)
    return d


def current_trading_date(now):
    d = trading_date(now)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def week_key(d):
    return d.isocalendar()[:2]


def snap(x, tick):
    return None if x is None else round(round(x / tick) * tick, 2)


def volume_poc(bars, bin_size, tick):
    """Point of control: spread each bar's volume evenly across its high-low range."""
    profile = defaultdict(float)
    for b in bars:
        if not b["v"]:
            continue
        lo, hi = int(b["l"] // bin_size), int(b["h"] // bin_size)
        share = b["v"] / (hi - lo + 1)
        for k in range(lo, hi + 1):
            profile[k] += share
    if not profile:
        return None
    return snap((max(profile, key=profile.get) + 0.5) * bin_size, tick)


def compute_levels(bars, tick, bin_size, now):
    """bars: list of {"t": bar start (aware ET datetime), "o","h","l","c","v"}, oldest first."""
    by_day = defaultdict(list)
    for b in bars:
        by_day[trading_date(b["t"])].append(b)

    cur = current_trading_date(now)
    prev_days = sorted(d for d in by_day if d < cur)
    if not prev_days:
        raise ValueError("no completed session in the data")
    prev = prev_days[-1]
    pd_bars = by_day[prev]

    on_bars = [b for b in by_day.get(cur, [])
               if not (b["t"].date() == cur and b["t"].time() >= RTH_OPEN)]

    cur_week = week_key(cur)
    prev_weeks = sorted({week_key(d) for d in by_day if week_key(d) < cur_week})
    pw_bars = [b for d, bs in by_day.items() if prev_weeks and week_key(d) == prev_weeks[-1] for b in bs]
    cw_bars = sorted((b for d, bs in by_day.items() if week_key(d) == cur_week for b in bs),
                     key=lambda b: b["t"])

    return {
        "pdh": snap(max(b["h"] for b in pd_bars), tick),
        "pdl": snap(min(b["l"] for b in pd_bars), tick),
        "prev_close": snap(pd_bars[-1]["c"], tick),
        "poc": volume_poc(pd_bars, bin_size, tick),
        "onh": snap(max(b["h"] for b in on_bars), tick) if on_bars else None,
        "onl": snap(min(b["l"] for b in on_bars), tick) if on_bars else None,
        "pwh": snap(max(b["h"] for b in pw_bars), tick) if pw_bars else None,
        "pwl": snap(min(b["l"] for b in pw_bars), tick) if pw_bars else None,
        "week_open": snap(cw_bars[0]["o"], tick) if cw_bars else None,
        "prev_session": prev.isoformat(),
    }


# ---------------------------------------------------------------- Rithmic

def _bar_from_rithmic(row):
    # "marker" is the bar's end time in epoch seconds (UTC). async_rithmic's own
    # "bar_end_datetime" is in the computer's local time zone, so it isn't used here.
    end = dt.datetime.fromtimestamp(int(row["marker"]), UTC).astimezone(ET)
    return {
        "t": end - dt.timedelta(minutes=BAR_MINUTES),
        "o": float(row["open_price"]), "h": float(row["high_price"]),
        "l": float(row["low_price"]), "c": float(row["close_price"]),
        "v": float(row.get("volume") or 0),
    }


async def fetch_bars(client, root, exchange, now):
    from async_rithmic import TimeBarType
    contract = await client.get_front_month_contract(root, exchange)
    rows = await client.get_historical_time_bars(
        contract, exchange,
        (now - dt.timedelta(days=LOOKBACK_DAYS)).astimezone(UTC), now.astimezone(UTC),
        TimeBarType.MINUTE_BAR, BAR_MINUTES,
    )
    bars = sorted((_bar_from_rithmic(r) for r in rows or [] if r.get("marker")), key=lambda b: b["t"])
    return contract, bars


async def build_payload(client, now=None):
    now = now or dt.datetime.now(ET)
    instruments, contracts = {}, {}
    for root, (exchange, tick, bin_size) in INSTRUMENTS.items():
        try:
            contract, bars = await fetch_bars(client, root, exchange, now)
            instruments[root] = compute_levels(bars, tick, bin_size, now)
            contracts[root] = contract
        except Exception as exc:
            print(f"⚠️  {root}: could not compute levels ({exc})")
    cur = current_trading_date(now)
    return {
        "session": cur.isoformat(),
        "overnight_complete": now >= dt.datetime.combine(cur, RTH_OPEN, ET),
        "contracts": contracts,
        "instruments": instruments,
    }


# ---------------------------------------------------------------- GitHub upload

def _github(method, url, token, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "key-levels-publisher",
    })
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)


def upload_if_changed(payload, token):
    """Write levels.json to the data branch; skip when no level changed. Returns True if uploaded."""
    url = f"https://api.github.com/repos/{SITE_REPO}/contents/{DATA_PATH}"
    sha, old = None, {}
    try:
        current = _github("GET", f"{url}?ref={DATA_BRANCH}", token)
        sha = current["sha"]
        old = json.loads(base64.b64decode(current["content"]))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise

    # Keep the last good values for any instrument that failed this round.
    for root, levels in old.get("instruments", {}).items():
        payload["instruments"].setdefault(root, levels)
    for root, contract in old.get("contracts", {}).items():
        payload["contracts"].setdefault(root, contract)
    if not payload["instruments"]:
        print("⚠️  No levels computed; nothing uploaded")
        return False

    compare = ("session", "overnight_complete", "instruments")
    if all(old.get(k) == payload.get(k) for k in compare):
        print("Levels unchanged")
        return False

    payload["updated"] = dt.datetime.now(ET).isoformat(timespec="minutes")
    payload["source"] = "Rithmic front-month futures"
    body = {
        "message": f"Key levels: session {payload['session']}",
        "content": base64.b64encode((json.dumps(payload, indent=2) + "\n").encode()).decode(),
        "branch": DATA_BRANCH,
    }
    if sha:
        body["sha"] = sha
    _github("PUT", url, token, body)
    summary = " | ".join(f"{r} PDH {lv.get('pdh')} PDL {lv.get('pdl')}" for r, lv in payload["instruments"].items())
    print(f"📤 Levels published · {summary}")
    return True


async def publish_once(client, token=None):
    token = token or os.environ["LEVELS_GITHUB_TOKEN"]
    payload = await build_payload(client)
    return await asyncio.to_thread(upload_if_changed, payload, token)


async def publish_loop(client, every=PUBLISH_EVERY, token=None):
    """Run forever next to the strategy. Errors are logged, never raised."""
    while True:
        try:
            await publish_once(client, token)
        except Exception as exc:
            print(f"⚠️  Key levels publish failed: {exc}")
        await asyncio.sleep(every)


# ---------------------------------------------------------------- standalone

def _load_dotenv(path=".env"):
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


async def _main(once):
    from async_rithmic import RithmicClient, SysInfraType
    client = RithmicClient(
        user=os.environ["RITHMIC_USER"],
        password=os.environ["RITHMIC_PASSWORD"],
        system_name=os.environ["RITHMIC_SYSTEM"],
        app_name="TopTickGorillaLevels",
        app_version="1.0",
        url=os.environ["RITHMIC_URL"],
    )
    # Market data only: no order or P&L plants.
    await client.connect(plants=[SysInfraType.TICKER_PLANT, SysInfraType.HISTORY_PLANT])
    print("✅ Connected to Rithmic (ticker + history)")
    try:
        if once:
            await publish_once(client)
        else:
            await publish_loop(client)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publish key levels to toptickgorilla.com")
    parser.add_argument("--once", action="store_true", help="publish once and exit")
    args = parser.parse_args()
    _load_dotenv()
    asyncio.run(_main(args.once))
