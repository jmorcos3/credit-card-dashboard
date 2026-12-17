#!/usr/bin/env python3
"""Estimate the points earned on card charges since the last balance entered
in portfolio.js, from the cards linked through SimpleFIN Bridge.

  python sync_points.py            # the weekly job: writes points_feed.json
  python sync_points.py connect    # one time, on your own computer

SimpleFIN carries dollar balances and transactions, not point balances. So
this reads the charges on each card since the last snapshot in portfolio.js,
multiplies each by that card's earn rate, and writes the totals. The page
shows them next to the entered balances as an estimate; portfolio.js is never
edited here, and the next balance you enter starts the estimate again.

Only the cards in CARDS are read. The job first asks SimpleFIN for the list
of account names, then asks for charges on those cards alone, so no other
account's activity (a bank account, a corporate card) is ever downloaded.

This repo and its site are public. Only point totals are written to
points_feed.json: no dollar amounts, merchants, dates of purchases or account
names. The job's log is public too, so it prints card names from the list
below and nothing from the feed.

The key. SIMPLEFIN_ACCESS_URL works like a read-only password to every
account linked in SimpleFIN. It lives only in this repo's GitHub Actions
secrets and is never printed. To cut access, delete the token in SimpleFIN.
"""
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
PORTFOLIO = ROOT / "portfolio.js"
FEED = ROOT / "points_feed.json"
SECRET = "SIMPLEFIN_ACCESS_URL"
HOSTS = {"beta-bridge.simplefin.org", "bridge.simplefin.org"}
CREATE_URL = "https://beta-bridge.simplefin.org/simplefin/create"
AGENT = "personal-finance-script/1.0"  # the bridge's firewall rejects Python's default
MAX_BYTES = 20_000_000
WINDOW_DAYS = 40   # the bridge warns above 45 days a request
MAX_DAYS = 200     # older than this, enter a newer balance instead

# Earn rates, points per dollar. Keep in step with "Which Card to Swipe" in
# index.html. `org` and `match` find the account in the feed by its bank and
# its name. Yearly caps (Gold: $50K dining, $25K groceries) are not applied.
CARDS = [
    {"id": "gold", "name": "Amex Gold", "currency": "mr",
     "org": "american express", "match": r"\bgold\b",
     "rates": {"dining": 4, "groceries": 4, "flights": 3}, "base": 1},
    {"id": "bevy", "name": "Marriott Bevy", "currency": "marriott",
     "org": "american express", "match": r"bevy|bonvoy|marriott",
     "rates": {"marriott": 6, "dining": 4, "groceries": 4}, "base": 2},
    {"id": "cfu", "name": "Chase Freedom Unlimited", "currency": "ur",
     "org": "chase", "match": r"freedom",
     "rates": {"dining": 3, "drugstore": 3}, "base": 1.5},
]

# What a charge is, from the merchant text; first match wins.
CATEGORIES = [
    ("marriott", re.compile(r"marriott|courtyard|renaissance|westin|sheraton|ritz.?carlton|st\.? regis|"
                            r"bonvoy|residence inn|fairfield inn|springhill|\bw hotel|le meridien|"
                            r"autograph collection|moxy", re.I)),
    ("dining", re.compile(r"restaurant|uber\s*eats|\bcafe\b|coffee|\bbar\b|grill|pizza|sushi|burger|"
                          r"taco|chipotle|starbucks|dunkin|chopt|sweetgreen|grubhub|doordash|seamless|"
                          r"\bresy\b|steakhouse|bistro|tavern|\bdeli\b|bakery|ramen|\bpub\b|kitchen|"
                          r"\bdiner\b|brewery|cantina|trattoria|shake shack|mcdonald|\bcava\b|"
                          r"buffalo wild|\bwonder\b|bagel", re.I)),
    ("groceries", re.compile(r"grocer|supermarket|whole foods|trader joe|wegmans|safeway|kroger|publix|"
                             r"\baldi\b|key food|fairway|gristedes|h mart|stop & shop|food emporium|"
                             r"morton williams|westside market", re.I)),
    ("flights", re.compile(r"airline|air lines|airways|\bunited\b|\bdelta\b|american air|southwest|"
                           r"jetblue|alaska air|lufthansa|air france|\bklm\b|\bemirates\b", re.I)),
    ("drugstore", re.compile(r"\bcvs\b|walgreens|duane reade|rite aid|pharmacy", re.I)),
]
# The card network's own merchant code, where the feed has one, beats the text.
MCC = {"5811": "dining", "5812": "dining", "5813": "dining", "5814": "dining",
       "5411": "groceries", "4511": "flights", "5912": "drugstore"}
# Never read, whatever else its name matches: the employer's card is not yours.
NOT_MINE = re.compile(r"corporate", re.I)
PAYMENT = re.compile(r"payment|thank you|autopay|auto pay|online pmt", re.I)
NO_POINTS = re.compile(r"interest charge|late fee|annual fee|membership fee|foreign transaction fee|"
                       r"finance charge", re.I)
STATEMENT_CREDIT = re.compile(r"credit|reward|cash\s*back|points", re.I)


class SyncError(Exception):
    """A message that is safe to show: never contains the key."""


# ---- Talking to SimpleFIN ---------------------------------------------------
def _check_url(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or u.hostname not in HOSTS or u.port not in (None, 443):
        raise SyncError("that address is not SimpleFIN's, so nothing was sent")
    return u


class _SameHost(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same SimpleFIN host, so the key can
    never be forwarded anywhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _check_url(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            raise SyncError("SimpleFIN redirected to another site; stopped")
        return urllib.request.Request(newurl, data=req.data, headers=dict(req.header_items()),
                                      method=req.get_method())


def _open(req, timeout):
    req.add_header("User-Agent", AGENT)
    try:
        with urllib.request.build_opener(_SameHost()).open(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if b"error code:" in (exc.read(200) or b""):
            raise SyncError("SimpleFIN's firewall blocked the request") from None
        raise SyncError(f"SimpleFIN answered HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise SyncError(f"could not reach SimpleFIN ({type(exc).__name__})") from None
    if len(body) > MAX_BYTES:
        raise SyncError("SimpleFIN's reply was unexpectedly large")
    return body


def claim(token):
    """Exchange a one-time setup token for the access URL."""
    try:
        url = base64.b64decode("".join(token.split()), validate=True).decode("ascii")
    except ValueError:
        raise SyncError("that is not a SimpleFIN setup token") from None
    _check_url(url)
    try:
        access = _open(urllib.request.Request(url, data=b"", method="POST"), 60)
    except SyncError as exc:
        if "403" in str(exc):
            raise SyncError("SimpleFIN refused the token: it was already used or has expired. "
                            "Create a new one") from None
        raise
    access = access.decode("utf-8", "replace").strip()
    u = _check_url(access)
    if not u.username or not u.password:
        raise SyncError("SimpleFIN's reply had no key in it")
    return access


def _get(access, start, end, only=None):
    """One request. With `only` (account ids), the charges on those accounts
    and no others; without it, the list of accounts with no charges at all."""
    try:
        u = _check_url(access)
    except SyncError:
        raise SyncError(f"the {SECRET} secret is not a SimpleFIN access URL") from None
    if not u.username or not u.password:
        raise SyncError(f"the {SECRET} secret has no key in it")
    query = urllib.parse.urlencode(
        {"version": "2", "start-date": start, "end-date": end,
         **({"account": list(only)} if only else {"balances-only": "1"})}, doseq=True)
    cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password)}"
    req = urllib.request.Request(
        f"https://{u.hostname}{u.path.rstrip('/')}/accounts?{query}",
        headers={"Authorization": "Basic " + base64.b64encode(cred.encode()).decode(),
                 "Accept": "application/json"})
    try:
        data = json.loads(_open(req, 180))
    except SyncError as exc:
        if "403" in str(exc):
            raise SyncError("SimpleFIN says access is turned off; run "
                            "`python sync_points.py connect` again") from None
        raise
    except ValueError:
        raise SyncError("SimpleFIN's reply was not readable") from None
    if not isinstance(data, dict):
        raise SyncError("SimpleFIN's reply was not readable")
    return data


def _named(data):
    """Each account in a reply, with the bank it belongs to."""
    conns = {c.get("conn_id"): c for c in data.get("connections") or [] if isinstance(c, dict)}
    for a in data.get("accounts") or []:
        if isinstance(a, dict):
            conn = conns.get(a.get("conn_id")) or {}
            org = a.get("org") if isinstance(a.get("org"), dict) else {}
            yield a, {"name": str(a.get("name") or ""),
                      "org": str(conn.get("org_name") or conn.get("name") or org.get("name") or "")}


def fetch(access, since, now=None):
    """Charges posted after `since` (a date) on the cards in CARDS, asked for
    in windows the bridge accepts and merged into one reply. No other
    account's charges are requested, or kept if the bridge sends them anyway."""
    now = int(now or time.time())
    listing = _get(access, now, now + 86400)
    problems = len(listing.get("errlist") or [])
    merged = {a.get("id"): {**who, "transactions": {}}
              for a, who in _named(listing) if a.get("id") and card_for(who)}
    start = int(datetime(since.year, since.month, since.day, tzinfo=timezone.utc).timestamp()) + 86400
    while merged:
        end = min(start + WINDOW_DAYS * 86400, now + 86400)
        data = _get(access, start, end, only=sorted(merged))
        problems = max(problems, len(data.get("errlist") or []))
        for a, _ in _named(data):
            if a.get("id") in merged:
                for t in a.get("transactions") or []:
                    if isinstance(t, dict):
                        merged[a["id"]]["transactions"][t.get("id")] = t
        if end > now:
            break
        start = end
    return [{**a, "transactions": list(a["transactions"].values())} for a in merged.values()], problems


# ---- From charges to points -------------------------------------------------
def last_snapshot(text):
    """The date of the last balance entered in portfolio.js."""
    dates = re.findall(r"date:\s*['\"](\d{4}-\d{2}-\d{2})['\"]", text)
    if not dates:
        raise SyncError("portfolio.js has no dated snapshot")
    return date.fromisoformat(dates[-1])


def _num(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if n == n and abs(n) != float("inf") else None


def category(txn):
    code = MCC.get(str(txn.get("mcc") or ""))
    text = " ".join(str(txn.get(k) or "") for k in ("description", "payee", "memo"))
    if code and not CATEGORIES[0][1].search(text):
        return code
    for name, pattern in CATEGORIES:
        if pattern.search(text):
            return name
    return "other"


def card_for(account):
    if NOT_MINE.search(account["name"]):
        return None
    for card in CARDS:
        if card["org"] in account["org"].lower() and re.search(card["match"], account["name"], re.I):
            return card
    return None


def points(card, txns, since):
    """Points earned on this card's charges dated after `since`."""
    total = 0.0
    for t in txns:
        amount = _num(t.get("amount"))
        stamp = _num(t.get("transacted_at")) or _num(t.get("posted"))
        if t.get("pending") or not amount or not stamp:
            continue
        if datetime.fromtimestamp(stamp, timezone.utc).date() <= since:
            continue
        text = " ".join(str(t.get(k) or "") for k in ("description", "payee", "memo"))
        if NO_POINTS.search(text):
            continue
        rate = card["rates"].get(category(t), card["base"])
        if amount < 0:
            total += -amount * rate          # a charge
        elif not PAYMENT.search(text) and not STATEMENT_CREDIT.search(text):
            total -= amount * rate           # a refund takes its points back
    return max(0, round(total))


def estimate(accounts, since, today=None):
    cards = []
    for card in CARDS:
        mine = [a for a in accounts if card_for(a) is card]
        cards.append({"id": card["id"], "name": card["name"], "currency": card["currency"],
                      "linked": bool(mine),
                      "points": sum(points(card, a["transactions"], since) for a in mine)})
    totals = {}
    for c in cards:
        totals[c["currency"]] = totals.get(c["currency"], 0) + c["points"]
    return {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "since": since.isoformat(), "through": (today or date.today()).isoformat(),
            "estimated": totals, "cards": cards}


def sync():
    access = os.environ.get(SECRET, "").strip()
    if not access:
        print(f"SimpleFIN is not connected (no {SECRET} secret); no estimate written.")
        return 0
    try:
        since = last_snapshot(PORTFOLIO.read_text())
        if since > date.today():
            raise SyncError("the last balance in portfolio.js is dated in the future")
        if (date.today() - since).days > MAX_DAYS:
            raise SyncError(f"the last balance in portfolio.js is more than {MAX_DAYS} days old; "
                            "enter a newer one")
        accounts, problems = fetch(access, since)
    except SyncError as exc:
        print(f"::warning title=Points estimate not updated::{exc}.")
        return 1
    feed = estimate(accounts, since)
    FEED.write_text(json.dumps(feed, indent=2) + "\n")
    found = [c["name"] for c in feed["cards"] if c["linked"]]
    missing = [c["name"] for c in feed["cards"] if not c["linked"]]
    print(f"Points estimate written for charges since {since}: {', '.join(found) or 'no cards'}.")
    if missing:
        print(f"::warning title=Card not found in SimpleFIN::{', '.join(missing)}. "
              "Check that it is linked, and that its name matches CARDS in sync_points.py.")
    if problems:
        print(f"::warning title=SimpleFIN::{problems} connection problem(s) reported; "
              "see your SimpleFIN account page.")
    return 0


# ---- One-time connection (run on your own computer) -------------------------
def _clipboard(text=None):
    """Read the clipboard, or set it when text is given. The key goes in
    through stdin so it never appears in a command line."""
    if text is None:
        cmd = ["powershell", "-NoProfile", "-Command", "Get-Clipboard"] if os.name == "nt" else ["pbpaste"]
    else:
        cmd = ["clip"] if os.name == "nt" else ["pbcopy"]
    try:
        return subprocess.run(cmd, input=text, capture_output=True, text=True,
                              timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def connect():
    import webbrowser
    print("Connect the points dashboard to SimpleFIN (one time)\n")
    print("1. A SimpleFIN page is opening. Sign in and create a NEW setup token there")
    print("   (name it Points Dashboard, so it can be turned off on its own).")
    print(f"   If no page opens: {CREATE_URL}")
    print("2. Copy the token. Do not paste it into any chat.")
    webbrowser.open(CREATE_URL)
    input("3. With the token copied, come back here and press Enter. ")
    try:
        access = claim(_clipboard())
    except SyncError as exc:
        print(f"\nNot connected: {exc}.")
        return 1
    _clipboard(" ")
    try:
        saved = subprocess.run(["gh", "secret", "set", SECRET], input=access, text=True,
                               capture_output=True, cwd=ROOT, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        saved = False
    if saved:
        print(f"\nConnected. The key is saved as the GitHub secret {SECRET} and nowhere else.")
        return 0
    _clipboard(access)
    print("\nThe key is on your clipboard. Save it as a GitHub secret now:")
    print("  GitHub > the credit-card-dashboard repo > Settings > Secrets and variables > Actions")
    print(f"  > New repository secret. Name: {SECRET}   Secret: paste")
    input("Press Enter once it is saved; the clipboard is cleared then. ")
    _clipboard(" ")
    print("Done. If the secret was not saved, delete the token in SimpleFIN and start again.")
    return 0


if __name__ == "__main__":
    sys.exit(connect() if sys.argv[1:] == ["connect"] else sync())
