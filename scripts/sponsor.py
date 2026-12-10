"""Sponsor banners at the top of the profile README.

Runs from .github/workflows/sponsor.yml.

How it works:
1. A sponsor opens a "Sponsor banner" issue: chain, slot, number of days,
   name, link and a 1200x200 PNG. Nothing is paid yet.
2. The bot checks the form and the PNG, then answers with an amount made
   only for this request, for example 5.0317 USDT for 5 days. The last four
   digits are a code: only the person who opened the issue knows it, so a
   payment of exactly that amount proves it is theirs.
3. The sponsor pays exactly that amount and comments the transaction hash.
4. The bot checks the payment on chain and asks the owner, who comments
   /approve (or /reject).
5. Approved banners go into the queue of their slot (four slots, stacked)
   and show one after another. When a banner's days are over it is removed
   and its issue is closed.

Everything an issue contains is untrusted: it is only parsed here, never
passed to a shell, and only a checked https link and a checked PNG reach
the README.
"""
import datetime as dt
import hashlib
import json
import os
import random
import re
import struct
import sys
import urllib.error
import urllib.request

OWNER = "jakalijey"
REPO = os.environ.get("GITHUB_REPOSITORY", "jakalijey/jakalijey")
ADDRESS = "0x425490412f1F6e4c6DB58DE0134548dF4Ec22c70"
USD_PER_DAY = 1
SLOTS = 4
MAX_DAYS = 365
QUOTE_HOURS = 48
WIDTH, HEIGHT = 1200, 200
MAX_PNG_BYTES = 1_000_000
LABEL = "sponsor"
README = "README.md"
STATE = "sponsor/state.json"
START = "<!-- SPONSOR:BASLA -->"
END = "<!-- SPONSOR:BITIR -->"

RETRY = "I'll look again within the hour."
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

# USDT contracts and decimals, checked on chain (symbol() and decimals()).
CHAINS = {
    "Polygon": {"rpc": ["https://polygon-bor-rpc.publicnode.com", "https://polygon.drpc.org"],
                "usdt": "0xc2132d05d31c914a87c6611c10748aeb04b58e8f", "dec": 6, "conf": 64},
    "Ethereum": {"rpc": ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org"],
                 "usdt": "0xdac17f958d2ee523a2206206994597c13d831ec7", "dec": 6, "conf": 12},
    "BNB Chain": {"rpc": ["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.bnbchain.org"],
                  "usdt": "0x55d398326f99059ff775485246999027b3197955", "dec": 18, "conf": 15},
    "Arbitrum": {"rpc": ["https://arbitrum-one-rpc.publicnode.com", "https://arb1.arbitrum.io/rpc"],
                 "usdt": "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9", "dec": 6, "conf": 20},
    "Optimism": {"rpc": ["https://optimism-rpc.publicnode.com", "https://mainnet.optimism.io"],
                 "usdt": "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58", "dec": 6, "conf": 20},
}

TOKEN = os.environ.get("GITHUB_TOKEN", "")
NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


# ---------- small helpers ----------

def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def gh(method, path, body=None):
    req = urllib.request.Request(
        "https://api.github.com" + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + TOKEN,
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def comment(num, text):
    gh("POST", f"/repos/{REPO}/issues/{num}/comments", {"body": text})


def add_label(num, label):
    gh("POST", f"/repos/{REPO}/issues/{num}/labels", {"labels": [label]})


def close(num):
    gh("PATCH", f"/repos/{REPO}/issues/{num}", {"state": "closed"})


def rpc(chain, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for url in CHAINS[chain]["rpc"]:
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "profile-sponsor-bot"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.load(r)
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        if "error" in res:
            last = RuntimeError("RPC error")
            continue
        return res["result"]
    raise RuntimeError(f"{chain} RPC unreachable: {last}")


def load_state():
    st = {}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
    for k in ("used_tx", "quotes", "pending"):
        st.setdefault(k, {})
    st.setdefault("queue", [])
    return st


def save_state(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def known(state, num):
    return num in state["quotes"] or num in state["pending"] or any(q["issue"] == num for q in state["queue"])


# ---------- reading an issue ----------

def field(body, title):
    """Value under '### <title>' in an issue form body."""
    m = re.search(r"^###\s*" + re.escape(title) + r"\s*$(.*?)(?=^###\s|\Z)",
                  body or "", re.M | re.S)
    if not m:
        return ""
    v = m.group(1).strip()
    return "" if v == "_No response_" else v


SAFE_URL = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*)?$")


def read_issue(issue):
    owner = (issue.get("user") or {}).get("login") == OWNER
    body = issue.get("body") or ""
    chain = field(body, "Chain")
    link = field(body, "Link")
    name = field(body, "Name")
    banner = field(body, "Banner")
    m = re.match(r"\s*(\d)", field(body, "Slot"))
    slot = int(m.group(1)) if m and 1 <= int(m.group(1)) <= SLOTS else 0  # 0 = earliest free
    days_txt = field(body, "Days")
    errors = []
    if chain not in CHAINS:
        errors.append("Pick one of the listed chains.")
    days = int(days_txt) if re.fullmatch(r"\s*\d{1,3}\s*", days_txt) else 0
    if not 1 <= days <= MAX_DAYS:
        errors.append(f"Days must be a whole number from 1 to {MAX_DAYS}.")
    if len(link) > 200 or not SAFE_URL.match(link):
        errors.append("The link must be a plain https:// address (up to 200 characters).")
    name = re.sub(r"[^\w .,&'-]", "", name, flags=re.U)[:40].strip()
    if not name:
        errors.append("Give a name (letters and numbers, up to 40 characters).")
    m = re.search(r"https://(?:github\.com/user-attachments/assets/[0-9a-f-]+"
                  r"|user-images\.githubusercontent\.com/[^\s)\"']+)", banner)
    if not m and owner:  # the owner may also point at a PNG kept in this repository
        m = re.search(r"https://raw\.githubusercontent\.com/" + re.escape(REPO) + r"/main/sponsor/house/[\w.-]+\.png", banner)
    if not m:
        errors.append("Drag your PNG into the Banner box so GitHub uploads it.")
    img = m.group(0) if m else ""
    return {"chain": chain, "days": days, "link": link, "name": name, "img": img, "slot": slot}, errors


# ---------- slots ----------

def free_at(state, slot):
    """When a slot is free again: the end of the last banner queued in it."""
    return max([parse_iso(q["end"]) for q in state["queue"] if q.get("slot", 1) == slot] + [NOW])


def place(state, want):
    """(slot, start) for a request: the chosen slot, or the one free soonest."""
    if want:
        return want, free_at(state, want)
    return min(((s, free_at(state, s)) for s in range(1, SLOTS + 1)), key=lambda x: (x[1], x[0]))


def when_text(start):
    return "right after approval" if start <= NOW else f"from {start:%Y-%m-%d %H:%M} UTC"


# ---------- the amount made for one request ----------

def new_code(state):
    taken = {q["code"] for q in state["quotes"].values()}
    taken |= {p.get("code") for p in state["pending"].values()}
    free = [c for c in range(1, 10000) if c not in taken]
    return random.SystemRandom().choice(free)


def amount_text(days, code):
    return f"{days * USD_PER_DAY}.{code:04d}"


def amount_units(chain, days, code):
    dec = CHAINS[chain]["dec"]
    return days * USD_PER_DAY * 10 ** dec + code * 10 ** (dec - 4)


# ---------- checking the payment ----------

def check_payment(chain, tx, expected, not_before):
    c = CHAINS[chain]
    rec = rpc(chain, "eth_getTransactionReceipt", [tx])
    if not rec:
        return None, "I can't find this transaction on " + chain + " yet. " + RETRY
    if rec.get("status") != "0x1":
        return None, "This transaction failed on chain."
    latest = int(rpc(chain, "eth_blockNumber", []), 16)
    if latest - int(rec["blockNumber"], 16) < c["conf"]:
        return None, "The transaction needs a few more confirmations. " + RETRY
    block = rpc(chain, "eth_getBlockByNumber", [rec["blockNumber"], False])
    when = dt.datetime.fromtimestamp(int(block["timestamp"], 16), dt.timezone.utc)
    if when < not_before:
        return None, "This payment was made before the amount was given here, so it can't be this request's payment."
    to_topic = "0x" + "0" * 24 + ADDRESS[2:].lower()
    total, sender = 0, ""
    for log in rec.get("logs", []):
        t = [x.lower() for x in log.get("topics", [])]
        if (log.get("address", "").lower() == c["usdt"] and len(t) == 3
                and t[0] == TRANSFER and t[2] == to_topic):
            total += int(log["data"], 16)
            sender = "0x" + t[1][-40:]
    if total == 0:
        return None, f"I see no USDT sent to `{ADDRESS}` on {chain} in this transaction."
    if total != expected:
        got = total / 10 ** c["dec"]
        return None, (f"This transaction sent {got} USDT, not the exact amount asked for. "
                      f"The owner will look at it and get back to you.")
    return {"usd": round(total / 10 ** c["dec"], 4), "from": sender, "paid_at": iso(when)}, None


# ---------- checking the banner ----------

def fetch_png(url):
    req = urllib.request.Request(url, headers={"User-Agent": "profile-sponsor-bot"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(MAX_PNG_BYTES + 1)
    except urllib.error.HTTPError:
        if not url.startswith("https://github.com/"):
            raise
        # Uploads can need a token; it is never sent on to the redirect target.
        req = urllib.request.Request(url, headers={"User-Agent": "profile-sponsor-bot"})
        req.add_unredirected_header("Authorization", "Bearer " + TOKEN)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(MAX_PNG_BYTES + 1)
    if len(data) > MAX_PNG_BYTES:
        raise ValueError("The PNG is larger than 1 MB.")
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("The banner must be a PNG file.")
    w, h = struct.unpack(">II", data[16:24])
    if (w, h) != (WIDTH, HEIGHT):
        raise ValueError(f"The banner is {w}x{h}; it must be exactly {WIDTH}x{HEIGHT} pixels.")
    return data


# ---------- events ----------

def on_issue(issue, state):
    """A new or edited request: check it and give the amount to pay."""
    num = str(issue["number"])
    if issue.get("state") != "open" or not any(l["name"] == LABEL for l in issue.get("labels", [])):
        return
    if num in state["pending"] or any(q["issue"] == num for q in state["queue"]):
        return  # already paid: edits no longer change anything
    info, errors = read_issue(issue)
    if errors:
        comment(num, "I couldn't read this request yet. Edit the issue to fix it:\n\n- " + "\n- ".join(errors))
        return
    try:
        png = fetch_png(info["img"])
    except Exception as e:  # noqa: BLE001
        comment(num, f"The banner isn't right: {e} Edit the issue with a new PNG. Don't pay yet.")
        return
    old = state["quotes"].get(num)
    sha = hashlib.sha256(png).hexdigest()
    if issue["user"]["login"] == OWNER:
        # The owner's own banner: no payment and no approval step.
        state["quotes"].pop(num, None)
        state["pending"][num] = dict(info, sha256=sha, usd=0, chain="-", status="waiting")
        on_owner_comment(issue, {"user": {"login": OWNER}, "body": "/approve"}, state)
        return
    if old and old["chain"] == info["chain"] and old["days"] == info["days"]:
        old.update(name=info["name"], link=info["link"], img=info["img"], slot=info["slot"], sha256=sha)
        comment(num, f"Updated. The amount stays the same: **{amount_text(old['days'], old['code'])} USDT** on {old['chain']}.")
        return
    code = old["code"] if old else new_code(state)
    q = dict(info, code=code, sha256=sha, author=issue["user"]["login"],
             given=iso(NOW), expires=iso(NOW + dt.timedelta(hours=QUOTE_HOURS)))
    state["quotes"][num] = q
    slot, start = place(state, info["slot"])
    comment(num, (
        f"Everything looks right. To pay, send **exactly {amount_text(info['days'], code)} USDT** "
        f"on **{info['chain']}** to\n\n`{ADDRESS}`\n\n"
        f"The last four digits ({code:04d}) are this request's code: they show the payment is yours, "
        f"so please send the amount exactly, no more and no less. "
        f"This amount is valid for {QUOTE_HOURS} hours.\n\n"
        f"Then comment the transaction hash (0x...) here. "
        f"If approved now, the banner goes in slot {slot}, {when_text(start)}, for {info['days']} day(s)."))


def on_tx_comment(issue, cmt, state):
    """The sponsor commented a transaction hash: check it against their amount."""
    num = str(issue["number"])
    q = state["quotes"].get(num)
    if not q or cmt["user"]["login"] not in (q["author"], OWNER):
        return
    m = re.search(r"0x[0-9a-fA-F]{64}", cmt.get("body") or "")
    if not m:
        return
    pay_for(num, q, m.group(0).lower(), state)


def pay_for(num, q, tx, state):
    if tx in state["used_tx"]:
        comment(num, "This transaction was already used for another banner.")
        return
    q["tx"] = tx
    try:
        pay, err = check_payment(q["chain"], tx, amount_units(q["chain"], q["days"], q["code"]),
                                 parse_iso(q["given"]) - dt.timedelta(minutes=5))
    except Exception:  # noqa: BLE001
        pay, err = None, "I couldn't reach " + q["chain"] + " just now. " + RETRY
    if err:
        q["retry"] = RETRY in err
        comment(num, err)
        return
    state["used_tx"][tx] = num
    del state["quotes"][num]
    state["pending"][num] = dict(q, **pay, status="waiting")
    state["pending"][num].pop("retry", None)
    add_label(num, "paid")
    slot, start = place(state, q["slot"])
    comment(num, (f"Payment found: **{pay['usd']} USDT** on {q['chain']} from `{pay['from']}`, "
                  f"with this request's code. If approved now it goes in slot {slot}, {when_text(start)}, "
                  f"for {q['days']} day(s). Waiting for @{OWNER} to approve."))


def on_owner_comment(issue, cmt, state):
    num = str(issue["number"])
    if cmt["user"]["login"] != OWNER:
        return
    word = (cmt.get("body") or "").strip().split()[:1]
    word = word[0].lower() if word else ""
    p = state["pending"].get(num)
    if word == "/reject" and (p or num in state["quotes"]):
        state["pending"].pop(num, None)
        state["quotes"].pop(num, None)
        comment(num, "This banner was not approved. If you paid, the owner will contact you about a refund.")
        close(num)
        return
    if word != "/approve" or not p or p["status"] != "waiting":
        return
    # The banner may have been edited after the check: it must still be the same file.
    try:
        png = fetch_png(p["img"])
    except Exception as e:  # noqa: BLE001
        comment(num, f"I can't load the banner any more: {e}")
        return
    if hashlib.sha256(png).hexdigest() != p["sha256"]:
        comment(num, "The banner file changed after it was checked, so I can't approve it. "
                     f"@{OWNER} the sponsor needs to put the original PNG back.")
        return
    os.makedirs("sponsor", exist_ok=True)
    with open(f"sponsor/{num}.png", "wb") as f:
        f.write(png)
    slot, start = place(state, p.get("slot", 0))
    end = start + dt.timedelta(days=p["days"])
    state["queue"].append({"issue": num, "name": p["name"], "link": p["link"], "slot": slot,
                           "days": p["days"], "usd": p["usd"], "chain": p["chain"],
                           "start": iso(start), "end": iso(end)})
    del state["pending"][num]
    add_label(num, "approved")
    when = "now" if start <= NOW else f"on {start:%Y-%m-%d %H:%M} UTC"
    comment(num, f"Approved. Your banner shows in slot {slot} {when} and stays until {end:%Y-%m-%d %H:%M} UTC. Thank you!")


def scheduled(state):
    # Amounts nobody paid in time.
    for num, q in list(state["quotes"].items()):
        if parse_iso(q["expires"]) <= NOW and not q.get("tx"):
            del state["quotes"][num]
            comment(num, "No payment came within the time, so this amount has expired. "
                         "Don't send it now; edit the issue to get a new amount.")
    # Payments that weren't confirmed yet, or a chain that couldn't be reached.
    for num, q in list(state["quotes"].items()):
        if q.get("retry") and q.get("tx"):
            pay_for(num, q, q["tx"], state)
    # Requests the bot hasn't answered yet (for example the first run after a pause).
    issues = gh("GET", f"/repos/{REPO}/issues?labels={LABEL}&state=open&per_page=50") or []
    for issue in issues:
        if not known(state, str(issue["number"])) and issue.get("comments", 0) == 0:
            on_issue(issue, state)


def expire(state):
    keep = []
    for q in state["queue"]:
        if parse_iso(q["end"]) <= NOW:
            comment(q["issue"], "Your banner's days are over and it has been taken down. Thank you for the support!")
            close(q["issue"])
            path = f"sponsor/{q['issue']}.png"
            if os.path.exists(path):
                os.remove(path)
        else:
            keep.append(q)
    state["queue"] = keep


def render(state):
    new_issue = f"https://github.com/{REPO}/issues/new?template=sponsor.yml"
    rows, status = [], []
    for s in range(1, SLOTS + 1):
        live = [q for q in state["queue"]
                if q.get("slot", 1) == s and parse_iso(q["start"]) <= NOW < parse_iso(q["end"])]
        if live:
            q = live[0]
            rows.append(f'  <a href="{q["link"]}"><img src="sponsor/{q["issue"]}.png" width="100%" '
                        f'alt="Sponsor: {q["name"]}"></a><br>')
        free = free_at(state, s)
        if free <= NOW:
            status.append(f"slot {s}: free now")
        else:
            days = -(-(free - NOW).total_seconds() // 86400)
            status.append(f"slot {s}: free {free:%d %b} ({int(days)} day{'s' if days != 1 else ''})")
    block = ('<p align="center">\n' + "\n".join(rows) + ("\n" if rows else "")
             + f'  <sub><a href="{new_issue}">Sponsor this profile</a>: {WIDTH}x{HEIGHT} banner, '
             + f'{USD_PER_DAY} USDT a day · ' + " · ".join(status) + '</sub>\n</p>')
    with open(README, encoding="utf-8") as f:
        text = f.read()
    new = re.sub(re.escape(START) + r".*?" + re.escape(END),
                 lambda m: START + "\n" + block + "\n" + END, text, flags=re.S)
    if new != text:
        with open(README, "w", encoding="utf-8") as f:
            f.write(new)


def main():
    state = load_state()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event = {}
    if os.environ.get("GITHUB_EVENT_PATH") and os.path.exists(os.environ["GITHUB_EVENT_PATH"]):
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            event = json.load(f)
    issue = event.get("issue", {})

    if event_name == "issues" and "pull_request" not in issue:
        on_issue(issue, state)
    elif event_name == "issue_comment" and "pull_request" not in issue:
        if any(l["name"] == LABEL for l in issue.get("labels", [])):
            on_owner_comment(issue, event["comment"], state)
            on_tx_comment(issue, event["comment"], state)
    else:
        scheduled(state)

    expire(state)
    save_state(state)
    render(state)


if __name__ == "__main__":
    sys.exit(main())
