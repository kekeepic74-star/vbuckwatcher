"""Fortnite V-Bucks price watcher. Read-only: it only checks prices and alerts.
Setup: pip install curl_cffi requests
Run:   python vbucks_watcher.py          (add --once for a single check)
Optional: set DISCORD_WEBHOOK to get alerts in Discord."""
import json, os, random, re, statistics, sys, time
from pathlib import Path
import requests
from curl_cffi import requests as browser  # looks like a real browser to Cloudflare

COUNTRIES = ("AE AR AT AU BE BG BR CA CH CL CN CO CR CY CZ DE DK EE EG ES FI FR GB GR HK HR "
             "HU ID IE IL IN IS IT JP KR KZ LT LU LV MT MX MY NL NO NZ PE PH PL PT RO RS SA "
             "SE SG SI SK TH TR TW UA US UY VN ZA").split()
INTERVAL = 300          # seconds between rounds
VS_WORLD = 0.50         # alert if under 50% of the median of all countries
VS_BEFORE = 0.60        # alert if under 60% of the last seen price there
STATE = Path("vbucks_state.json")
# If the search misses a pack, add it here as (namespace, offer_id)
EXTRA_OFFERS = []
# Store pages to watch too: the part of the link after /p/
SLUGS = ["fortnite--2700-v-bucks"]

FIELDS = """title id namespace price(country:$country){totalPrice{
 discountPrice currencyCode currencyInfo{decimals}}}"""
SEARCH = """query s($country:String!,$keywords:String){Catalog{searchStore(
 country:$country,keywords:$keywords,count:100){elements{%s}}}}""" % FIELDS
ONE = """query o($ns:String!,$id:String!,$country:String!){Catalog{
 catalogOffer(namespace:$ns,id:$id){%s}}}""" % FIELDS

MAPPING = """query m($slug:String!){StorePageMapping{mapping(pageSlug:$slug){
 sandboxId mappings{offerId}}}}"""

def gql(query, variables, root="Catalog"):
    r = browser.post("https://store.epicgames.com/graphql", impersonate="chrome",
                     json={"query": query, "variables": variables}, timeout=30)
    r.raise_for_status()
    return r.json()["data"][root]

# Microsoft Store product IDs (the last part of an xbox.com store link)
XBOX_IDS = ["9N16XHX3MB1R", "9NKV4GWZZ2SS", "9NLXT9WNM79M", "9NT5L55WHW80",  # V-Bucks
            "9NTG2JFPT2DC", "9PN1SD8ZPW42", "BXGW0P1KRVPS", "9PMKNG2G4390"]  # packs

def fetch_xbox(country):
    r = requests.get("https://displaycatalog.mp.microsoft.com/v7.0/products", timeout=30,
                     params={"bigIds": ",".join(XBOX_IDS), "market": country, "languages": "en-us"})
    r.raise_for_status()
    out = {}
    for product in r.json()["Products"]:
        title = "XBOX " + product["LocalizedProperties"][0]["ProductTitle"]
        for sku in product["DisplaySkuAvailabilities"]:
            for a in sku["Availabilities"]:
                price = a.get("OrderManagementData", {}).get("Price", {})
                if "Purchase" in a.get("Actions", []) and price.get("ListPrice", 0) > 0:
                    out.setdefault("xbox:" + product["ProductId"],
                                   (title, price["ListPrice"], price["CurrencyCode"]))
    return out

def resolve_slugs():
    for slug in list(SLUGS):
        try:
            m = gql(MAPPING, {"slug": slug}, "StorePageMapping")["mapping"]
            EXTRA_OFFERS.append((m["sandboxId"], m["mappings"]["offerId"]))
            SLUGS.remove(slug)
            print(f"{slug}: offer found")
        except Exception as e:
            print(f"{slug}: could not get offer ID ({e!r})")

def fetch(country):
    def search(words):
        return gql(SEARCH, {"country": country, "keywords": words})["searchStore"]["elements"]
    offers = search("V-Bucks")
    try:  # paid bundles/packs: everything in Fortnite's own catalogue ("fn")
        offers += [o for o in search("Fortnite") if o.get("namespace") == "fn"]
    except Exception as e:
        print(f"{country}: bundle search failed ({e})")
    linked = {oid for _, oid in EXTRA_OFFERS}
    for ns, oid in EXTRA_OFFERS:
        try:
            offer = gql(ONE, {"ns": ns, "id": oid, "country": country})["catalogOffer"]
            if offer:
                offers.append(offer)
        except Exception as e:
            print(f"{country}: extra offer {oid} failed ({e})")
    out = {}
    for o in offers:
        wanted = o.get("namespace") == "fn" or o["id"] in linked or re.search(r"v-?bucks", o["title"], re.I)
        if not wanted or not o.get("price"):
            continue
        p = o["price"]["totalPrice"]
        amount = p["discountPrice"] / 10 ** p["currencyInfo"]["decimals"]
        if amount > 0:
            out[o["id"]] = (o["title"], amount, p["currencyCode"])
    return out

def find_errors(prices, rates, last):
    """prices: {offer_id: {country: (title, amount, currency)}}"""
    alerts = []
    for oid, by_country in prices.items():
        usd = {c: v[1] / rates[v[2]] for c, v in by_country.items() if v[2] in rates}
        if not usd:
            continue
        median = statistics.median(usd.values())
        for c, value in usd.items():
            title, amount, cur = by_country[c]
            old = last.get(f"{oid}:{c}")
            why = []
            if len(usd) >= 4 and value < median * VS_WORLD:
                why.append(f"world median is {median * rates['HUF']:,.0f} Ft")
            if old and old[1] == cur and amount < old[0] * VS_BEFORE:
                why.append(f"was {old[0]:g} {cur}")
            if why:
                alerts.append((f"{oid}:{c}:{amount}",
                    f"PRICE ERROR? {title} [{c}] {amount:g} {cur} (~{value * rates['HUF']:,.0f} Ft), " + ", ".join(why)))
    return alerts

def notify(text, ping=False):
    print(text, flush=True)
    if ping:
        text = os.getenv("DISCORD_PING", "@everyone") + " " + text
    hook = os.getenv("DISCORD_WEBHOOK")
    if hook:
        requests.post(hook, json={"content": text, "allowed_mentions": {"parse": ["everyone", "roles"]}}, timeout=15).raise_for_status()

def report(prices, rates):
    """One message per pack: every country, cheapest first (Discord caps at 2000 chars)."""
    messages = []
    for by_c in sorted(prices.values(), key=lambda b: next(iter(b.values()))[0]):
        rows = []
        for c, (title, amount, cur) in by_c.items():
            usd = amount / rates[cur] if cur in rates else None
            rows.append((usd if usd is not None else float("inf"), c, amount, cur, usd))
        lines = [f"{c}  {amount:>12,.2f} {cur}  = " + (f"{usd * rates['HUF']:,.0f} Ft" if usd is not None else "?")
                 for _, c, amount, cur, usd in sorted(rows)]
        title = next(iter(by_c.values()))[0]
        messages.append(f"**{title}**\n```\n" + "\n".join(lines) + "\n```")
    return messages

def board(state, prices, rates):
    """One Discord message that gets edited in place."""
    hook = os.getenv("DISCORD_WEBHOOK")
    if not hook:
        return
    ft = lambda v: v[1] / rates[v[2]] * rates["HUF"]
    lines = []
    for by_c in sorted(prices.values(), key=lambda b: next(iter(b.values()))[0]):
        known = {c: v for c, v in by_c.items() if v[2] in rates}
        if known:
            c = min(known, key=lambda k: ft(known[k]))
            hu = f"{ft(known['HU']):,.0f}" if "HU" in known else "-"
            title = next(iter(known.values()))[0].replace("Fortnite - ", "")
            lines.append(f"{title[:30]:<30} {c} {ft(known[c]):>8,.0f} | HU {hu}")
    body = {"content": f"**Cheapest now (Ft)**, updated <t:{int(time.time())}:R>\n```\n"
                       + "\n".join(lines)[:1850] + "\n```" + os.getenv("SITE_URL", "")}
    if state.get("board"):
        r = requests.patch(f"{hook}/messages/{state['board']}", json=body, timeout=15)
        if r.status_code != 404:
            r.raise_for_status()
            return
    r = requests.post(hook + "?wait=true", json=body, timeout=15)
    r.raise_for_status()
    state["board"] = r.json()["id"]

def health(state, counts):
    best, down = state.setdefault("best", {}), state.setdefault("down", [])
    for source, n in counts.items():
        best[source] = max(best.get(source, 0), n)
        bad = n == 0 or n < best[source] * 0.5
        if bad and source not in down:
            notify(f"HEALTH: {source} only answered for {n}/{len(COUNTRIES)} countries", ping=True)
            down.append(source)
        elif not bad and source in down:
            notify(f"HEALTH: {source} is working again")
            down.remove(source)

def save_site(state, prices, rates):
    Path("docs").mkdir(exist_ok=True)
    hist_file, data_file = Path("docs/history.json"), Path("docs/data.json")
    history = json.loads(hist_file.read_text()) if hist_file.exists() else {}
    changed = not data_file.exists()
    for oid, by_c in prices.items():
        for c, (title, amount, cur) in by_c.items():
            rows = history.setdefault(f"{oid}:{c}", [])
            if not rows or rows[-1][1:] != [amount, cur]:
                rows.append([time.strftime("%Y-%m-%d %H:%M"), amount, cur])
                changed = True
    if changed:
        offers = {o: {"title": next(iter(b.values()))[0],
                      "prices": {c: [v[1], v[2]] for c, v in b.items()}} for o, b in prices.items()}
        data_file.write_text(json.dumps({"updated": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                                         "rates": rates, "offers": offers}))
        hist_file.write_text(json.dumps(history))

LOCALES = dict(x.split("-")[::-1] for x in (
    "es-AR de-AT en-AU pt-BR en-CA de-CH es-CL es-CO cs-CZ de-DE da-DK es-ES fi-FI fr-FR en-GB "
    "el-GR en-HK hu-HU en-IE he-IL en-IN it-IT ja-JP ko-KR es-MX nl-NL nb-NO en-NZ pl-PL pt-PT "
    "ro-RO ar-SA sv-SE en-SG sk-SK tr-TR zh-TW uk-UA en-US en-ZA").split())

def store_link(parts):
    """parts is ['xbox', id, country, amount] or [offer_id, country, amount]."""
    if parts[0] == "xbox":   # xbox.com shows the price of the country in the address
        locale = f"{LOCALES.get(parts[2], 'en')}-{parts[2]}"
        return f"<https://www.xbox.com/{locale}/games/store/x/{parts[1]}>"
    return (f"<https://store.epicgames.com/browse?q=V-Bucks>\n"
            f"(Epic has no country links: the page shows your own region's price, not {parts[1]}'s)")

def check(state):
    rates = requests.get("https://open.er-api.com/v6/latest/USD", timeout=30).json()["rates"]
    prices = {}
    resolve_slugs()
    counts = {"Epic": 0, "Xbox": 0}
    for c in COUNTRIES:
        try:
            found = fetch(c)
            counts["Epic"] += bool(found)
            for oid, v in found.items():
                prices.setdefault(oid, {})[c] = v
        except Exception as e:
            print(f"{c}: failed ({e})")
        try:
            found = fetch_xbox(c)
            counts["Xbox"] += bool(found)
            if not found:
                print(f"{c}: Xbox returned no prices")
            for oid, v in found.items():
                prices.setdefault(oid, {})[c] = v
        except Exception as e:
            print(f"{c}: Xbox failed ({e})")
        time.sleep(random.uniform(1, 3))   # be gentle, avoid getting blocked
    health(state, counts)
    if not prices:
        print("WARNING: no V-Bucks offers found, the bot is NOT watching anything.")
        STATE.write_text(json.dumps(state))
        return
    for oid, by_c in sorted(prices.items()):
        usd = {c: v[1] / rates[v[2]] for c, v in by_c.items() if v[2] in rates}
        if usd:
            best = min(usd, key=usd.get)
            print(f"{by_c[best][0]}: cheapest {best} {usd[best] * rates['HUF']:,.0f} Ft ({len(usd)} countries)")
    for key, text in find_errors(prices, rates, state["last"]):
        if key not in state["sent"]:
            oid = key.split(":")
            link = store_link(oid)
            notify(text + "\n" + link, ping=True)
            state["sent"].append(key)
    for oid, by_c in prices.items():
        for c, v in by_c.items():
            state["last"][f"{oid}:{c}"] = [v[1], v[2]]
    save_site(state, prices, rates)
    board(state, prices, rates)
    STATE.write_text(json.dumps(state))

if __name__ == "__main__":
    state = json.loads(STATE.read_text()) if STATE.exists() else {"last": {}, "sent": []}
    while True:
        try:
            check(state)
        except Exception as e:
            print(f"Round failed: {e}")
        if "--once" in sys.argv:
            break
        time.sleep(INTERVAL)
