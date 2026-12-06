#!/usr/bin/env python3
"""auto-heijn server: match shopping-list items to Albert Heijn products and fill the basket.

The Mac bridge posts open reminders to /api/sync. New item names are matched with AH's
product search and an LLM. Matched items go into the AH basket through the app API, the
server posts what it added to Slack, and it answers with the reminder ids to tick.
"""
import base64
import datetime
import hashlib
import hmac
import html
import http.cookies
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENV = os.environ.get
DATABASE_URL = ENV("DATABASE_URL", "auto-heijn.db")
WRITE = ENV("AH_WRITE", "false").lower() == "true"
PUBLIC_URL = ENV("PUBLIC_URL", "").rstrip("/")
LLM_URL = ENV("LLM_URL", "http://litellm:4000").rstrip("/")
LLM_MODEL = ENV("LLM_MODEL", "agent-light")
SLACK_CHANNEL = ENV("SLACK_CHANNEL", "")

API = "https://api.ah.nl"
CLIENT = "appie-ios"
LOGIN_URL = f"https://login.ah.nl/login?client_id={CLIENT}&response_type=code&redirect_uri=appie://login-exit"
BASKET = "basket { itemsInList { id quantity product { id } } itemsInOrder { id } summary { shoppingType deliveryDate } }"
# The search API answers 500 without x-application.
HEADERS = {"User-Agent": "auto-heijn (personal shopping-list sync)", "x-application": "AHWEBSHOP"}
SCHEMA = [
    "create table if not exists kv (k text primary key, v text)",
    "create table if not exists products (name text primary key, id bigint, label text, sure integer,"
    " source text, told integer default 0, ts double precision)",
    "create table if not exists added (reminder text primary key, name text, id bigint, qty integer,"
    " ts double precision)",
    "create table if not exists specials (id bigint, week text, ts text, label text, added integer default 0,"
    " primary key (id, week))",
    "create table if not exists recipes (id text primary key, name text, servings integer, ingredients text,"
    " steps text, source text, used text, ts double precision)",
    "create table if not exists passkeys (id text primary key, email text, public_key text, sign_count bigint,"
    " ts double precision)",
    "create table if not exists sessions (hash text primary key, email text, expires double precision,"
    " used double precision)",
    "create table if not exists weights (person text, at double precision, kg double precision, fat double precision,"
    " source text, ts double precision, primary key (person, at))",
    "create table if not exists health_tokens (hash text primary key, person text, created double precision)",
    "create table if not exists health (person text, at double precision, kind text, value double precision,"
    " primary key (person, at, kind))",
    "create table if not exists challenges (id text primary key, challenge text, email text,"
    " expires double precision)",
]
SESSION = "__Host-ah_session"
YEAR = 365 * 86400
QUANTITY = [re.compile(p, re.I) for p in (
    r"(?P<n>\d+)\s*[x×]\s+(?P<name>.+)",
    r"(?P<name>.+?)\s+[x×]\s*(?P<n>\d+)",
    r"(?P<name>.+?)\s+(?P<n>\d+)\s*[x×]",
)]
MATCH = """You match one entry from a Dutch household shopping list to a product at Albert Heijn.
You get the entry, the household's preferences, and numbered candidates from AH's product search with
their price, bonus, Nutri-Score and nutrition per 100 g or ml where AH has them.
Pick the product the household most likely means, using these rules in order:
1. It must be the thing on the list. Keep any brand, variety, flavour, fat level or size the entry names.
2. Follow the household's preferences, even when another product is cheaper or healthier.
3. Price: pick the lowest price per kg, litre or piece, counting bonus prices. A bigger pack or a
   multipack is fine when it is cheaper per unit.
4. Health: among products at about the same price per unit, prefer a better Nutri-Score (A best, E worst).
   With equal scores, prefer more protein, then fat over carbohydrates, then fewer kcal.
5. Then prefer a product bought before.
Answer with JSON only: {"pick": <candidate number or null>, "sure": <true or false>, "search": "<Dutch search words>", "why": "<a few words>"}
pick is null when no candidate is the thing on the list; then give search words that would find it.
sure is false when the entry is ambiguous or no candidate clearly fits."""
PLAN = """You plan a week of meals for a household that shops at Albert Heijn in the Netherlands.
You get the household (who eats, their goals, how much they want to cook), its standing preferences,
what each person should eat a day, its saved recipes, a note for this week, and AH's bonus deals for that week.
Plan breakfast, lunch, dinner and snacks for each day from Monday to Sunday.
- Cook each meal for everyone who eats it, and give its ingredients in grams for all of them together,
  weighed as sold (raw meat, dry rice and pasta), oil included. Rough amounts are fine: they are counted
  from AH's labels and scaled to what everyone should eat afterwards, so don't add them up.
- Meet each person's goal. Weight loss means plenty of protein and vegetables and smaller carb portions.
  Children never diet. Young children eat the family meals with less salt, a small meat portion and nothing
  raw (such as filet americain or raw fish) or that they could choke on.
- Food only one person eats, such as a child's own snacks, is a meal of its own with "for" set to that person.
- Leftovers are cooked in the meal that makes them, so a meal of leftovers lists no ingredients.
- Spend as little as you can: build the meals around the bonus deals, use each ingredient in several
  meals so little is thrown away, prefer AH's own brand for basics, and get protein from cheap sources
  such as chicken, eggs, kwark, beans and mince rather than premium cuts.
- Cook as much as the household says it wants to, and keep it simple when it says nothing.
- Saved recipes come first: use them for the meals they suit, in the order given, each at most once,
  then plan the rest of the week as usual. Scale a saved recipe to the people eating it and give its number
  as "saved".
- Name each dish in English, in one short line. Only ingredients are in Dutch: search words that find them at AH,
  such as "kipfilet" or "magere kwark". Staples the household likely has (oil, salt, pepper, dried herbs and
  spices) still go in the meals, and also under pantry.
- Only things the preferences name to buy every week that no meal uses, such as nappies, go under also.
  Leave it empty when the preferences name none.
Answer with JSON only:
{"days": [{"day": "Monday", "meals": [{"meal": "breakfast", "dish": "...", "for": null, "saved": null,
           "ingredients": [{"item": "<Dutch search words>", "grams": <number>}]}]}],
 "pantry": ["<staple to check>"], "also": [{"item": "<Dutch search words>", "amount": "<for the week>"}]}"""
PEOPLE = """You read a household's description and list everyone in it. Use the numbers it gives, even rough
ones, and leave out what it doesn't say. Answer with JSON only:
{"people": [{"name": "...", "sex": "male" or "female", "born": "YYYY-MM-DD", "age": <years, if born isn't given>,
             "height_cm": <number>, "weight_kg": <number>, "lose_kg_week": <0 unless losing weight>,
             "diet_from": "<YYYY-MM-DD they start losing weight, if they haven't yet>",
             "breastfeeding": <share of a baby's milk this person gives from the breast, 0 to 1>}]}"""
ESTIMATE = """You get numbered foods as Dutch search words. Give each one's typical energy and protein per 100 g
as sold. Answer with JSON only: {"per100": [[<kcal>, <protein g>], ...]}, one pair per line in order."""
PACKS = """You get a week's shopping list. Each numbered line has the amount the week needs and the Albert Heijn
product picked for it, with its pack size. Say how many packs to buy: enough for the amount, rounding up,
and no more. Answer with JSON only: {"packs": [<whole number for line 1>, <for line 2>, ...]}"""
STALE = 7 * 86400  # prices and bonuses change weekly, so a pick older than this is made again
TICKS = {"shopping_trolley", "white_check_mark", "heavy_check_mark", "+1"}
NUTRIENTS = {"ENER-": "energy", "PRO-": "protein", "FAT": "fat", "CHOAVL": "carbs", "SUGAR-": "sugar"}
LOCK = threading.Lock()


class LoggedOut(Exception):
    pass


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def parse_item(title):
    """'2x melk', 'melk x2' and 'melk 2x' all mean ('melk', 2)."""
    text = " ".join(title.split())
    for pattern in QUANTITY:
        m = pattern.fullmatch(text)
        if m and int(m["n"]) > 0:
            return m["name"], int(m["n"])
    return text, 1


def connect():
    if DATABASE_URL.startswith("postgres"):
        import psycopg
        return closing(psycopg.connect(DATABASE_URL))
    return closing(sqlite3.connect(DATABASE_URL, timeout=30))  # tests and local runs


def sql(con, query, args=()):
    if isinstance(con, sqlite3.Connection):
        query = query.replace("%s", "?")
    return con.execute(query, args)


def get(con, key):
    row = sql(con, "select v from kv where k = %s", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def put(con, key, value):
    if value is None:
        sql(con, "delete from kv where k = %s", (key,))
    else:
        sql(con, "insert into kv values (%s, %s) on conflict (k) do update set v = excluded.v",
            (key, json.dumps(value)))
    con.commit()


def http_json(url, body=None, headers=(), method=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else None


def ah(path, body=None, token=None, method=None):
    headers = dict(HEADERS, **({"Authorization": "Bearer " + token} if token else {}))
    return http_json(API + path, body, headers, method)


_anon = {"token": "", "until": 0.0}


def anon_token():
    if time.time() > _anon["until"]:
        tok = ah("/mobile-auth/v1/auth/token/anonymous", {"clientId": CLIENT})
        _anon.update(token=tok["access_token"], until=time.time() + tok.get("expires_in", 3600) - 60)
    return _anon["token"]


def save_tokens(con, tok, old_refresh=None):
    put(con, "ah_tokens", {"access": tok["access_token"],
                           "refresh": tok.get("refresh_token") or old_refresh,
                           "expires": time.time() + tok.get("expires_in", 3600) - 60})


def login(con, code):
    save_tokens(con, ah("/mobile-auth/v1/auth/token", {"clientId": CLIENT, "code": code}))


def code_from(pasted):
    """The login code from a pasted appie:// address, a pasted ingelogd.json response, or the bare code."""
    found = re.search(r"code=([^&\s\"'\\]+)", pasted) or re.fullmatch(r"\s*(\S+)\s*", pasted)
    return urllib.parse.unquote(found[1]) if found else ""


def installation_id(con):
    """AH's app sends a fraud-detection installation id with its login; keep one per server."""
    fdii = get(con, "fdii")
    if not fdii:
        fdii = str(uuid.uuid4()).upper()
        put(con, "fdii", fdii)
    return fdii


def user_token(con):
    saved = get(con, "ah_tokens")
    if not saved:
        raise LoggedOut("not logged in")
    if time.time() < saved["expires"]:
        return saved["access"]
    try:
        tok = ah("/mobile-auth/v1/auth/token/refresh", {"clientId": CLIENT, "refreshToken": saved["refresh"]})
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):  # the refresh token is dead; a 403 is more likely Akamai, so keep it
            put(con, "ah_tokens", None)
            raise LoggedOut(f"AH refused the saved login (HTTP {e.code})") from e
        raise
    save_tokens(con, tok, saved["refresh"])
    return tok["access_token"]


def graphql(token, query, variables=None):
    out = ah("/graphql", {"query": query, "variables": variables or {}}, token)
    if out.get("errors") or not out.get("data"):
        raise ValueError("AH said: " + ((out.get("errors") or [{}])[0].get("message") or "no data"))
    return out["data"]


def label(p):
    return f'{p["title"]} ({p.get("salesUnitSize", "?")})'


def search(query, token=None, size=20):
    """Orderable hits; with a user token AH also marks what the household bought before."""
    q = urllib.parse.urlencode({"query": query, "page": 0, "size": size, "sortOn": "RELEVANCE"})
    hits = ah("/mobile-services/product/search/v2?" + q, token=token or anon_token()).get("products", [])
    return [hit(p) for p in hits if p.get("isOrderable")]


def hit(p):
    deal = bool(p.get("isBonus") and p.get("currentPrice"))  # currentPrice is 0 off bonus
    return {"id": p["webshopId"], "label": label(p), "bought": p.get("isPreviouslyBought") is True,
            "price": p["currentPrice"] if deal else p.get("priceBeforeBonus"),
            "bonus": p.get("bonusMechanism") if deal else None, "until": p.get("bonusEndDate") if deal else None,
            "nutriscore": p.get("nutriscore")}


def products_by_id(ids):
    out = []
    for i in range(0, len(ids), 50):
        q = urllib.parse.urlencode([("ids", pid) for pid in ids[i:i + 50]] + [("sortOn", "INPUT_PRODUCT_IDS")])
        out += [hit(p) for p in ah("/mobile-services/product/search/v2/products?" + q, token=anon_token()) or []]
    return out


def lookup(pid):
    return next((h["label"] for h in products_by_id([pid]) if h["id"] == pid), f"product {pid}")


def nutrition(ids):
    """{product id: {"protein": "4.3 g", ...}} per 100 g or ml, in one batched GraphQL query."""
    if not ids:
        return {}
    fields = "tradeItem { nutritions { nutrients { type value } } }"
    query = "query Nutrition { " + " ".join(f"p{int(i)}: product(id: {int(i)}) {{ {fields} }}" for i in ids) + " }"
    data = (ah("/graphql", {"query": query}, anon_token()) or {}).get("data") or {}
    out = {}
    for key, p in data.items():
        tables = ((p or {}).get("tradeItem") or {}).get("nutritions") or []
        if tables:  # the first table is per 100 g or ml, later ones per portion
            out[int(key[1:])] = {NUTRIENTS[n["type"]]: n["value"] for n in tables[0].get("nutrients") or []
                                 if n.get("type") in NUTRIENTS}
    return out


def candidates(hits, facts):
    rows = []
    for n, h in enumerate(hits, 1):
        parts = [f'{n}. {h["label"]}']
        if h.get("price") is not None:
            parts.append(f'€{h["price"]:.2f}' + (f' on bonus ({h["bonus"]})' if h.get("bonus") else ""))
        if h.get("nutriscore"):
            parts.append(f'Nutri-Score {h["nutriscore"]}')
        if facts.get(h["id"]):
            parts.append(", ".join(f"{k} {v}" for k, v in facts[h["id"]].items()))
        if h.get("bought"):
            parts.append("bought before")
        rows.append(" | ".join(parts))
    return "\n".join(rows) or "(none)"


def basket(token):
    """The basket and its product lines as {product id: quantity}."""
    raw = graphql(token, "query Basket { " + BASKET + " }")["basket"]
    if not isinstance(raw, dict):
        raise ValueError("AH sent no basket")
    return raw, {(i.get("product") or {}).get("id") or i["id"]: i["quantity"] for i in raw.get("itemsInList") or []}


def booked(token, raw):
    """Why adding now could change a placed or half-booked order, or '' when there is none.

    Any one sign of an order is enough: with a slot booked, AH puts new items in that order.
    """
    summary = raw.get("summary") or {}
    if raw.get("itemsInOrder") is not None or summary.get("shoppingType") or summary.get("deliveryDate"):
        return f'an order is open for {summary.get("deliveryDate") or "a chosen slot"}'
    try:
        order = ah("/mobile-services/order/v1/summaries/active?sortBy=DEFAULT", token=token)
    except urllib.error.HTTPError as e:
        if e.code != 404:  # anything but "no order" stops the write
            raise
        order = None
    if order and order.get("id"):
        return f'order {order["id"]} is {order.get("state") or "open"}'
    placed = graphql(token, "query Placed { orderFulfillments(status: OPEN) { result { orderId"
                            " delivery { slot { date } } } } }")["orderFulfillments"]
    for f in (placed or {}).get("result") or []:
        return f'a delivery is booked for {((f.get("delivery") or {}).get("slot") or {}).get("date", "a slot")}'
    return ""


def add_items(token, quantities):
    """Add these quantities to the basket lines (basketItemsAdd adds, it doesn't set)."""
    out = graphql(token, "mutation Add($items: [BasketMutation!]!) { basketItemsAdd(items: $items)"
                         " { status errorMessage } }",
                  {"items": [{"id": pid, "quantity": qty} for pid, qty in quantities.items()]})["basketItemsAdd"]
    if (out or {}).get("status") not in (None, "", "SUCCESS"):
        raise ValueError(f'AH refused the items: {out.get("errorMessage") or out["status"]}')


def llm(system, prompt, tokens=4096, timeout=90, think=True):
    body = {"model": LLM_MODEL, "max_tokens": tokens, "messages": [
        {"role": "system", "content": system}, {"role": "user", "content": prompt}]}
    if not think:  # a long prompt can otherwise spend every token on reasoning and answer nothing
        body["reasoning_effort"] = "none"
    out = http_json(LLM_URL + "/v1/chat/completions", body, {"Authorization": "Bearer " + ENV("LLM_API_KEY", "")},
                    timeout=timeout)
    text = out["choices"][0]["message"].get("content") or ""
    found = re.search(r"\{.*\}", text, re.S)
    return json.loads(found.group()) if found else {}


def match(name, token=None, prefs=()):
    """Best AH product for a list entry, as {id, label, sure, why}; id None when nothing fits."""
    query = name
    wants = "\n".join(f"- {p}" for p in prefs) or "(none)"
    for _ in range(2):
        hits = search(query, token)
        try:
            facts = nutrition([h["id"] for h in hits])
        except (OSError, ValueError, KeyError) as e:
            log(f"no nutrition for {query!r}: {e}")
            facts = {}
        answer = llm(MATCH, f'Entry: "{name}"\nHousehold preferences:\n{wants}\nCandidates:\n'
                     + candidates(hits, facts))
        pick = answer.get("pick")
        if isinstance(pick, int) and 1 <= pick <= len(hits):
            return dict(hits[pick - 1], sure=answer.get("sure") is True, why=str(answer.get("why") or ""))
        query = str(answer.get("search") or "").strip()
        if not query or query.casefold() == name.casefold():
            break
    return {"id": None, "label": "no match", "sure": False}


def product(con, name, token=None):
    key = name.casefold()
    row = sql(con, "select id, label, sure, source, told, ts from products where name = %s", (key,)).fetchone()
    if row and (row[3] == "manual" or time.time() - row[5] < STALE):
        return dict(zip(("id", "label", "sure", "source", "told"), row))
    found = match(name, token, preferences(con))
    save_product(con, key, found["id"], found["label"], found["sure"], "llm")
    log(f"matched {name!r}: {found['label']}{'' if found['sure'] else ' (not sure)'} {found.get('why', '')}")
    return dict(found, source="llm", told=0)


def preferences(con, add=None, remove=None):
    """The household's standing preferences, which beat price and health when matching."""
    prefs = get(con, "preferences") or []
    if add is None and remove is None:
        return prefs
    if add:
        prefs.append(" ".join(str(add).split()))
    if remove is not None:
        if not 1 <= int(remove) <= len(prefs):
            raise ValueError(f"there is no preference {remove}")
        prefs.pop(int(remove) - 1)
    put(con, "preferences", prefs)
    sql(con, "update products set ts = 0 where source = 'llm'")  # pick again with the new preferences
    con.commit()
    return prefs


def save_product(con, key, pid, label, sure, source):
    sql(con, "insert into products values (%s, %s, %s, %s, %s, 0, %s) on conflict (name) do update set"
             " id = excluded.id, label = excluded.label, sure = excluded.sure, source = excluded.source,"
             " told = 0, ts = excluded.ts", (key, pid, label, int(sure), source, time.time()))
    con.commit()


def set_mapping(con, name, pid):
    text = "not from AH" if pid is None else lookup(pid)
    save_product(con, name.casefold(), pid, text, True, "manual")
    return text


def slack_call(method, body=None, query=None):
    """Call a Slack Web API method for the channel; None when Slack is off or says no."""
    token = ENV("SLACK_BOT_TOKEN")
    if not (token and SLACK_CHANNEL):
        log(f"slack not set up: {method} {body or query}")
        return None
    url = "https://slack.com/api/" + method
    if query is not None:  # read methods take form parameters, not JSON
        url += "?" + urllib.parse.urlencode(dict(query, channel=SLACK_CHANNEL))
    try:
        out = http_json(url, None if query is not None else dict(body or {}, channel=SLACK_CHANNEL),
                        {"Authorization": "Bearer " + token})
    except OSError as e:
        log(f"slack {method} failed: {e}")
        return None
    if not out.get("ok"):
        log(f"slack {method} refused: {out.get('error')}")
        return None
    return out


def slack(text, thread=None):
    """Post to the channel, or into a thread, and return the message's ts."""
    body = {"text": text, "unfurl_links": False, **({"thread_ts": thread} if thread else {})}
    return (slack_call("chat.postMessage", body) or {}).get("ts")


_bot = {}


def bot_user():
    if not _bot.get("id"):
        _bot["id"] = (slack_call("auth.test") or {}).get("user_id")
    return _bot["id"]


def week():
    return time.strftime("%G-W%V")  # AH's bonus week runs Monday to Sunday, like the ISO week


def offer_specials(con):
    """Once a bonus week, post the household's usual products that are on bonus, each with a 🛒 to tap."""
    if get(con, "specials:week") == week():
        return
    ids = [row[0] for row in sql(con, "select distinct id from products where id is not null and sure = 1")]
    soon = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 14 * 86400))
    deals = [h for h in products_by_id(ids) if h["bonus"] and (h["until"] or "9") <= soon]  # skips standing deals
    if deals:
        thread = slack("On bonus this week, from things that were on your list. "
                       "Tap 🛒 on one and I'll add it to the AH basket.")
        if not thread:
            return  # try again next run
        for h in deals:
            ts = slack(f'{h["label"]}: {h["bonus"]}, €{h["price"]:.2f}, until {h["until"]}', thread)
            if ts:
                slack_call("reactions.add", {"name": "shopping_trolley", "timestamp": ts})
                sql(con, "insert into specials values (%s, %s, %s, %s, 0) on conflict do nothing",
                    (h["id"], week(), ts, h["label"]))
        put(con, "specials:thread", thread)
    put(con, "specials:week", week())


def accepted_specials(con):
    """This week's specials someone ticked in Slack that aren't in the basket yet, as (id, ts, label)."""
    rows = sql(con, "select id, ts, label from specials where week = %s and added = 0", (week(),)).fetchall()
    thread = get(con, "specials:thread")
    me = bot_user() if rows and thread else None
    if not me:  # without the bot's own id its 🛒 would count as a yes
        return []
    replies = (slack_call("conversations.replies", query={"ts": thread}) or {}).get("messages", [])
    ticked = {m["ts"] for m in replies for r in m.get("reactions", [])
              if r.get("name") in TICKS and set(r.get("users", [])) - {me}}
    return [row for row in rows if row[1] in ticked]


RECIPE = ("id", "name", "servings", "ingredients", "steps", "source", "used")


def recipes(con, rid=None):
    """The saved recipes, least recently planned first (never planned is ""), or the one with id rid."""
    rows = sql(con, f"select {', '.join(RECIPE)} from recipes" + (" where id = %s" if rid else "")
               + " order by used, ts", (rid,) if rid else ()).fetchall()
    return [dict(zip(RECIPE, row), ingredients=json.loads(row[3])) for row in rows]


def recipe_lines(saved, budget=8000):
    """Every saved recipe for the plan prompt: in full while they fit the budget, then by name, main ingredients
    and last planned week, so a long book shrinks instead of losing recipes."""
    lines, size = [], 0
    for n, r in enumerate(saved, 1):
        head = f'{n}. {r["name"]} (serves {r["servings"]}, last planned {r["used"] or "never"}): '
        line = head + ", ".join(f'{i["amount"]} {i["item"]}'.strip() for i in r["ingredients"])
        if size + len(line) > budget or (lines and lines[-1].endswith(" …")):
            line = head + ", ".join(i["item"] for i in r["ingredients"][:5]) + " …"
        lines.append(line)
        size += len(line)
    return "\n".join(lines) or "(none)"


def clean_recipe(data, old=None):
    """A recipe from the web app, checked field by field. Its id and last use come from the one it replaces."""
    if not isinstance(data, dict):
        raise ValueError("a recipe is a JSON object")
    try:
        servings = int(data.get("servings"))
    except (TypeError, ValueError):
        servings = 0
    ingredients = [{"item": " ".join(str(i.get("item") or "").split())[:100],
                    "amount": " ".join(str(i.get("amount") or "").split())[:40]}
                   for i in data.get("ingredients") or [] if isinstance(i, dict)]
    recipe = {"id": (old or {}).get("id") or uuid.uuid4().hex[:12],
              "name": " ".join(str(data.get("name") or "").split())[:120], "servings": servings,
              "ingredients": [i for i in ingredients if i["item"]][:60],
              "steps": str(data.get("steps") or "").strip()[:8000],
              "source": str(data.get("source") or "").strip()[:500], "used": (old or {}).get("used", "")}
    if not (recipe["name"] and 1 <= servings <= 20 and recipe["ingredients"]):
        raise ValueError("a recipe needs a name, 1 to 20 servings and at least one ingredient")
    if recipe["source"] and not re.fullmatch(r"https?://\S+", recipe["source"]):
        raise ValueError("the source must be a web address")
    if not (recipe["steps"] or recipe["source"]):
        raise ValueError("a recipe needs steps or a source link")
    return recipe


def plan_week(today=None):
    """The Monday a new meal plan is for: next week's from Friday on, when AH shows next week's bonus."""
    today = today or datetime.date.today()
    days = 7 - today.weekday() if today.weekday() >= 4 else -today.weekday()
    return (today + datetime.timedelta(days=days)).isoformat()


def plan_due(con, now=None):
    """A meal plan goes out once a weekend, from Saturday 09:00, unless kv plan:auto is "off"."""
    now = now or datetime.datetime.now()
    return (now.weekday() >= 5 and now.hour >= 9 and get(con, "plan:tried") != plan_week(now.date())
            and get(con, "plan:auto") != "off")


def deals(monday):
    """AH's bonus deals for the week of monday, one line each, from the bonus pages the AH app shows."""
    periods = ah("/mobile-services/bonuspage/v3/metadata", token=anon_token())["periods"]
    period = next((p for p in periods if p["bonusStartDate"] <= monday <= p["bonusEndDate"]), periods[-1])
    sections = {u["url"]: u["description"] for tab in period["tabs"] for u in tab["urlMetadataList"]
                if u.get("bonusType") in ("NATIONAL", "AHONLINE")}  # not the Gall & Gall or Etos deals
    out = []
    for url, category in sections.items():
        try:
            entries = ah("/mobile-services/" + url, token=anon_token()).get("bonusGroupOrProducts") or []
        except (OSError, ValueError) as e:
            log(f"no bonus deals for {category}: {e}")
            continue
        for entry in entries:
            p, group = entry.get("product") or {}, entry.get("bonusGroup") or {}
            name = p.get("title") or group.get("segmentDescription")
            deal = p.get("bonusMechanism") or group.get("discountDescription")
            price = f' (€{p["currentPrice"]:.2f})' if p.get("currentPrice") else ""
            if name and deal:
                out.append(f"{category}: {name}: {deal}{price}")
    return out


def cost(lines):
    return sum(line["price"] * line["qty"] for line in lines if line.get("price"))


def plan_blocks(plan):
    """The plan's Slack post: every product as a ticked box, and the buttons."""
    lines = plan["lines"]
    guesses = " Products marked ? are best guesses." if any(line.get("guess") for line in lines) else ""
    head = (f'*Meal plan for the week of {plan["monday"]}*: {len(lines)} products, about €{cost(lines):.2f} at '
            "today's prices. Untick what you already have, then add the rest to the AH basket. "
            f"The meals are in the thread.{guesses}")
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": head}}]
    options = []
    for n, line in enumerate(lines):
        price = f' €{line["price"] * line["qty"]:.2f}' if line.get("price") else ""
        end = ("?" if line.get("guess") else "") + price
        text = f'{line["qty"]}× {line["label"]}'[:75 - len(end)] + end  # Slack allows 75 characters
        options.append({"text": {"type": "plain_text", "text": text}, "value": str(n)})
    for n in range(0, len(options), 10):  # at most 10 boxes in a group
        group = options[n:n + 10]
        blocks.append({"type": "actions", "block_id": f"plan-items-{n // 10}", "elements": [
            {"type": "checkboxes", "action_id": "plan_items", "options": group, "initial_options": group}]})
    notes = ([f'From your saved recipes: {", ".join(plan["recipes"])}'] if plan.get("recipes") else []) + (
        [f'Check you have: {", ".join(plan["pantry"])}'] if plan["pantry"] else []) + (
        [f'No AH product found, so left out: {", ".join(plan["missing"])}'] if plan["missing"] else [])
    if notes:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(notes)[:3000]}]})
    blocks.append({"type": "actions", "block_id": "plan-buttons", "elements": [
        {"type": "button", "action_id": "plan_add", "style": "primary",
         "text": {"type": "plain_text", "text": "Add to AH basket"}},
        {"type": "button", "action_id": "plan_again", "text": {"type": "plain_text", "text": "Make a new plan"}}]})
    return blocks


def meal_line(m):
    cook = ", ".join(f'{i["item"]} {i["grams"]:.0f} g' for i in m["ingredients"])
    return (f'{m["meal"].title()}' + (f' ({m["for"]})' if m["for"] else "") + f': {m["dish"]}'
            + (" (saved recipe)" if m["saved"] else "") + (f" · {cook}" if cook else ""))


def meals(days):
    return "\n\n".join(f'*{d["day"]}*\n' + "\n".join(meal_line(m) for m in d["meals"]) for d in days)


def positive(value):
    """A plausible amount (above 0, below 100,000) from the model's JSON, or None."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if 0 < n < 100_000 else None


def tidy_meal(m, saved):
    n = str(m.get("saved"))
    return {"meal": str(m.get("meal") or "").lower(), "dish": " ".join(str(m.get("dish") or "").split()),
            "for": " ".join(str(m["for"]).split()) if m.get("for") else None,
            "saved": int(n) if n.isdigit() and 1 <= int(n) <= saved else None,
            "ingredients": [{"item": " ".join(str(i["item"]).lower().split()), "grams": positive(i.get("grams"))}
                            for i in m.get("ingredients") or []
                            if isinstance(i, dict) and i.get("item") and positive(i.get("grams"))]}


CHILD_KCAL = ((1, None), (4, 1000), (9, 1400), (14, 1800))  # (under this age, kcal a day); None is milk only


def years(person, today):
    try:
        born = datetime.date.fromisoformat(str(person.get("born")))
    except ValueError:
        return positive(person.get("age"))
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def need(person, today):
    """(kcal, protein g) a day, protein None for a child, or None for a baby on milk only.

    Mifflin-St Jeor times 1.2 (training and steps are never eaten back), plus milk made, less the weight to lose. A breastfeeding mother loses at
    most 0.5 kg a week and eats at least 1,800 kcal, nobody goes under 1,500 (men) or 1,200 (women) kcal,
    and children never diet. Protein is 1.8 g per kg up to the weight at BMI 25.
    """
    age = years(person, today)
    age = 35 if age is None else age
    for under, kcal in CHILD_KCAL:
        if age < under:
            return (kcal, None) if kcal else None
    male = person.get("sex") == "male"
    kg = positive(person.get("weight_kg")) or (85 if male else 70)
    cm = positive(person.get("height_cm")) or (178 if male else 165)
    milk = min(positive(person.get("breastfeeding")) or 0, 1)
    burn = (10 * kg + 6.25 * cm - 5 * age + (5 if male else -161)) * 1.2 + 500 * milk
    try:
        waiting = datetime.date.fromisoformat(str(person.get("diet_from"))) > today
    except ValueError:
        waiting = False
    pace = 0 if waiting else min(positive(person.get("lose_kg_week")) or 0, 0.5 if milk else 1)
    kcal = max(burn - pace * 1100, 1800 if milk else 1500 if male else 1200) if pace else burn
    return round(kcal, -1), round(1.8 * min(kg, 25 * (cm / 100) ** 2) + (20 if milk else 0))


def planned_targets(con):
    """{name: (kcal, protein)} from the newest week the planner stored, which counts weigh-ins, goals and diet dates."""
    row = sql(con, "select v from kv where k like %s order by k desc limit 1", ("week:%",)).fetchone()
    return {str(p["name"]).strip().lower(): (p["kcal"], p.get("protein"))
            for p in (json.loads(row[0]) if row else {}).get("people") or []}


def household_people(con):
    """Everyone in the household text, as the LLM reads it, kept until the text changes."""
    text = get(con, "household") or ""
    known = get(con, "people") or {}
    if text and known.get("from") != text:
        try:
            found = llm(PEOPLE, text).get("people")
        except (OSError, ValueError, KeyError) as e:
            log(f"reading the household failed: {e}")
            return []
        known = {"from": text, "people": [p for p in found if isinstance(p, dict) and p.get("name")]
                 if isinstance(found, list) else []}
        put(con, "people", known)
    return known.get("people") or [] if text else []


def amount(text, unit):
    found = re.search(r"([\d.]+)\s*" + unit + r"\b", text or "")
    return float(found[1]) if found else None


def food_values(items, picks):
    """{item: (kcal, protein g) per 100 g}: AH's own label where it has one, else the LLM's estimate."""
    try:
        facts = nutrition(sorted({p["id"] for p in picks.values()}))
    except (OSError, ValueError, KeyError) as e:
        log(f"no nutrition from AH: {e}")
        facts = {}
    out = {}
    for item in items:
        label = facts.get((picks.get(item) or {}).get("id")) or {}
        kcal = amount(label.get("energy"), "kcal")
        if kcal is None and amount(label.get("energy"), "kJ") is not None:
            kcal = amount(label.get("energy"), "kJ") / 4.184
        if kcal is not None:
            out[item] = (kcal, amount(label.get("protein"), "g") or 0)
    rest = [item for item in items if item not in out]
    guess = llm(ESTIMATE, "\n".join(f"{n}. {item}" for n, item in enumerate(rest, 1))).get("per100") if rest else []
    for n, item in enumerate(rest):
        try:
            out[item] = tuple(float(x) for x in guess[n][:2])
        except (IndexError, KeyError, TypeError, ValueError):
            out[item] = (0, 0)
            log(f"no energy for {item!r}, so it counts as nothing")
    return out


def size(days, eaters, per100):
    """Scale the shared meals so the week feeds everyone what they need; {name: share, kcal and protein a day}.

    A meal "for" one person counts for them alone. Everyone gets the share of each shared meal that makes up
    the rest of what they need.
    """
    def count(meals):
        kcal = protein = 0.0
        for m in meals:
            for i in m["ingredients"]:
                k, p = per100.get(i["item"], (0, 0))
                kcal, protein = kcal + i["grams"] * k / 100, protein + i["grams"] * p / 100
        return kcal, protein

    every = [m for d in days for m in d["meals"]]
    shared = [m for m in every if not m["for"]]
    own = {n: count([m for m in every if (m["for"] or "").lower() == n.lower()]) for n, _, _ in eaters}
    pan = {n: max(k * 7 - own[n][0], 0) for n, k, _ in eaters}
    kcal, protein = count(shared)
    total = sum(pan.values())
    if not (kcal and total):
        return {}
    scale = min(max(total / kcal, 0.6), 1.5)  # beyond this the plan itself is off, not its amounts
    if abs(scale - 1) > 0.03:
        for m in shared:
            for i in m["ingredients"]:
                g = i["grams"] * scale
                i["grams"] = max(1, round(g / 5) * 5 if g >= 50 else round(g))
        kcal, protein = count(shared)
    return {n: {"share": pan[n] / total, "kcal": (kcal * pan[n] / total + own[n][0]) / 7,
                "protein": (protein * pan[n] / total + own[n][1]) / 7 if p else None} for n, _, p in eaters}


def sized_text(sized):
    day = "; ".join(f'{n} {v["kcal"]:,.0f} kcal' + (f' and about {v["protein"]:.0f} g protein' if v["protein"] else "")
                    for n, v in sized.items())
    split = ", ".join(f'{n} {v["share"]:.0%}' for n, v in sized.items())
    return f"A day this week: {day}. Split every shared meal: {split}.\n\n" if sized else ""


def make_plan(con, note=""):
    """Plan the week's meals around AH's bonus deals and post them to Slack with the products to add."""
    monday = plan_week()
    put(con, "plan:tried", monday)
    with LOCK:  # AH rotates the refresh token, so refresh one at a time
        try:
            token = user_token(con)
        except (LoggedOut, OSError, ValueError, KeyError):
            token = None
    try:
        offers = deals(monday)
    except (OSError, ValueError, KeyError, IndexError) as e:
        log(f"no bonus deals: {e}")
        offers = []
    prefs = "\n".join(f"- {p}" for p in preferences(con)) or "(none)"
    saved = recipes(con)
    today = datetime.date.fromisoformat(monday)
    planned = planned_targets(con)
    eaters = [(p["name"], *n) for p in household_people(con)
              if (n := planned.get(str(p["name"]).strip().lower()) or need(p, today))]
    daily = "\n".join(f"- {name}: about {kcal:,.0f} kcal" + (f" and {protein} g protein" if protein else ", a child")
                      for name, kcal, protein in eaters) or "(not known)"
    answer = llm(PLAN, f'Household: {get(con, "household") or "(not given)"}\nPreferences:\n{prefs}\n'
                       f'What each person should eat a day:\n{daily}\n'
                       f'Saved recipes, least recently planned first:\n{recipe_lines(saved)}\n'
                       f'Note for this week: {note or "(none)"}\nBonus deals that week:\n'
                 + ("\n".join(offers) or "(none)"), tokens=16000, timeout=300, think=False)
    days = [{"day": str(d.get("day") or ""), "meals": [tidy_meal(m, len(saved)) for m in d.get("meals") or []
                                                      if isinstance(m, dict)]}
            for d in answer.get("days") or [] if isinstance(d, dict)]
    if not any(m["ingredients"] for d in days for m in d["meals"]):
        raise ValueError("the LLM sent no plan")
    picked = [saved[n - 1] for n in sorted({m["saved"] for d in days for m in d["meals"] if m["saved"]})]
    pantry = [" ".join(str(p).lower().split()) for p in answer.get("pantry") or []]
    items = list(dict.fromkeys(i["item"] for d in days for m in d["meals"] for i in m["ingredients"]))
    def match(item):
        try:
            return product(con, item, token)
        except (OSError, ValueError, KeyError) as e:
            log(f"matching {item!r} for the meal plan failed: {e}")
            return {"id": None}

    picks, missing = {}, []
    for item in items:
        if item in pantry:
            continue
        pick = match(item)
        if pick["id"]:  # an unsure pick stays in as a marked guess, since someone ticks every box first
            picks[item] = pick
        else:
            missing.append(item)
    sized = size(days, eaters, food_values(items, picks)) if eaters else {}
    week = {}
    for i in (i for d in days for m in d["meals"] for i in m["ingredients"] if i["item"] in picks):
        week[i["item"]] = week.get(i["item"], 0) + i["grams"]
    found = [(item, f"{grams:.0f} g", picks[item]) for item, grams in week.items()]
    for extra in answer.get("also") or []:
        extra = extra if isinstance(extra, dict) else {"item": extra}
        item = " ".join(str(extra.get("item") or "").lower().split())
        pick = match(item) if item else {"id": None}
        if pick["id"]:
            found.append((item, str(extra.get("amount") or "1"), pick))
        elif item:
            missing.append(item)
    current = {h["id"]: h for h in products_by_id([pick["id"] for _, _, pick in found])}
    packs = llm(PACKS, "\n".join(f'{n}. {amount} {item}: {(current.get(pick["id"]) or pick)["label"]}'
                                 for n, (item, amount, pick) in enumerate(found, 1))).get("packs") if found else []
    lines = {}
    for n, (_, _, pick) in enumerate(found):
        try:
            qty = max(1, int(packs[n]))
        except (IndexError, KeyError, TypeError, ValueError):
            qty = 1
        now = current.get(pick["id"]) or {}
        line = lines.setdefault(pick["id"], {"id": pick["id"], "label": now.get("label") or pick["label"],
                                             "price": now.get("price"), "qty": 0, "guess": True})
        line["qty"] += qty
        line["guess"] = line["guess"] and not pick.get("sure")
    plan = {"monday": monday, "days": days, "lines": list(lines.values()), "missing": missing,
            "pantry": pantry, "recipes": [r["name"] for r in picked], "sized": sized}
    posted = slack_call("chat.postMessage", {"text": f"Meal plan for the week of {monday}",
                                             "blocks": plan_blocks(plan), "unfurl_links": False})
    if not posted:
        raise ValueError("Slack didn't take the plan")
    slack(sized_text(sized) + meals(days), posted["ts"])
    with LOCK:
        put(con, "plan", dict(plan, ts=posted["ts"]))
    for r in picked:
        sql(con, "update recipes set used = %s where id = %s", (monday, r["id"]))
    con.commit()


_planning = threading.Lock()


def start_plan(note=""):
    """Make a meal plan in the background, since matching its products takes minutes.

    False when one is already on its way.
    """
    if not _planning.acquire(blocking=False):
        return False

    def run():
        try:
            with connect() as con:
                make_plan(con, note)
        except Exception as e:  # nobody else would hear of it
            log(f"meal plan failed: {e!r}")
            slack(f"Making the meal plan failed ({e}). Post `plan` to try again.")
        finally:
            _planning.release()

    threading.Thread(target=run, daemon=True).start()
    return True


def replace(ts, text):
    """Swap a plan post's boxes and buttons for a line of text."""
    slack_call("chat.update", {"ts": ts, "text": text, "blocks": [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}}]})


def ticked(plan, state):
    """The plan's lines still ticked. A group Slack sends no state for counts as untouched, so all ticked."""
    values, picked = (state or {}).get("values") or {}, set()
    for n in range(0, len(plan["lines"]), 10):
        group = values.get(f"plan-items-{n // 10}")
        picked |= set(range(n, n + 10)) if group is None else {
            int(o["value"]) for o in (group.get("plan_items") or {}).get("selected_options") or []}
    return [line for n, line in enumerate(plan["lines"]) if n in picked]


def clicked(payload):
    """A button on a meal plan post: put the ticked products in the basket, or make a new plan."""
    action = ((payload.get("actions") or [{}])[0]).get("action_id")
    ts = (payload.get("container") or {}).get("message_ts")
    if action not in ("plan_add", "plan_again"):
        return  # ticking a box needs no answer
    with LOCK, connect() as con:
        plan = get(con, "plan") or {}
        if plan.get("ts") != ts:
            return replace(ts, "This plan was replaced by a newer one.")
        if action == "plan_add":
            if "todo" in plan:
                return  # a second click before Slack swapped the buttons out
            chosen = ticked(plan, payload.get("state"))
            plan["todo"] = [{"id": line["id"], "qty": line["qty"], "label": line["label"]} for line in chosen]
            put(con, "plan", plan)
            replace(ts, f'Approved by <@{(payload.get("user") or {}).get("id")}>: {len(chosen)} of '
                        f'{len(plan["lines"])} products, about €{cost(chosen):.2f}, go to the AH basket.')
    if action == "plan_again":
        replace(ts, "Making a new plan, give me a few minutes.")
        start_plan()
    else:
        sync([])


def signed(headers, body):
    """Whether a request carries Slack's v0 signature for this app, made in the last five minutes."""
    secret, stamp = ENV("SLACK_SIGNING_SECRET", ""), headers.get("X-Slack-Request-Timestamp", "")
    if not (secret and stamp.isdigit() and abs(time.time() - int(stamp)) < 300):
        return False
    mine = hmac.new(secret.encode(), b"v0:" + stamp.encode() + b":" + body, "sha256").hexdigest()
    return hmac.compare_digest("v0=" + mine, headers.get("X-Slack-Signature", ""))


def on_click(payload):
    try:
        clicked(payload)
    except Exception as e:  # a background thread has nobody else to tell
        log(f"slack button failed: {e!r}")


HELP = """Post one of these here:
search pindakaas: AH products with their ids
map pindakaas 220739: always use that product (map shampoo none: not from AH)
prefer Hellmann's for mayonnaise: a preference that beats price and health
preferences: list the preferences
unprefer 2: remove preference 2
plan: a meal plan for the week, now (plan more fish: with a note)
household two adults losing weight, a toddler: who the meal plans are for"""
COMMAND = re.compile(r"(search|map|prefer|preferences|unprefer|plan|household|help)\b\s*(.*)", re.I | re.S)


def command(con, text, token=None):
    """The answer to one message in the channel, or None when it isn't a command."""
    found = COMMAND.fullmatch(text)
    if not found:
        return None
    verb, rest = found[1].lower(), found[2].strip()
    mapping = re.fullmatch(r"(.+?)\s+(\d+|none)", rest, re.I)
    if verb == "search" and rest:
        return "\n".join(f'{h["id"]} {h["label"]}' for h in search(rest, token)[:10]) or "Nothing found."
    if verb == "map" and mapping:
        pid = None if mapping[2].lower() == "none" else int(mapping[2])
        return f"{mapping[1]}: {set_mapping(con, mapping[1], pid)}"
    if verb == "plan":
        return "Making a meal plan, give me a few minutes." if start_plan(rest) else "A meal plan is on its way."
    if verb == "household":
        if rest:
            put(con, "household", " ".join(rest.split()))
        return get(con, "household") or "Not set. Post: household <who eats, their goals, how much they cook>"
    if verb == "prefer" and rest:
        prefs = preferences(con, add=rest)
    elif verb == "unprefer" and rest.isdigit():
        prefs = preferences(con, remove=int(rest))
    elif verb == "preferences" and not rest:
        prefs = preferences(con)
    else:
        return HELP
    return "\n".join(f"{n}. {p}" for n, p in enumerate(prefs, 1)) or "No preferences yet."


def commands(con, token=None):
    """Answer what people posted in the channel since the last run, each in its own thread."""
    seen = get(con, "slack:seen")
    if not seen:
        put(con, "slack:seen", f"{time.time():.6f}")  # start now rather than answer old messages
        return
    # shortcut: reads at most 100 new messages per run, plenty for one household's channel
    out = slack_call("conversations.history", query={"oldest": seen, "limit": 100}) or {}
    for m in sorted(out.get("messages", []), key=lambda m: float(m["ts"])):
        if not (m.get("bot_id") or m.get("subtype")):
            try:
                answer = command(con, html.unescape(m.get("text", "")).strip(), token)
            except (OSError, ValueError, KeyError) as e:
                answer = f"That didn't work: {e}"
            if answer:
                slack(answer, m["ts"])
        put(con, "slack:seen", m["ts"])


def alert(con, kind, text):
    """Post text once, and again only when it changes."""
    if get(con, "alert:" + kind) != text:
        slack(text)
        put(con, "alert:" + kind, text)


def describe(line):
    titles = " + ".join(i["title"] for i in line["items"]) or line.get("why", "on bonus")
    return f'• {titles}: {line["label"]}' + (f' ×{line["qty"]}' if line["qty"] > 1 else "")


def sync(items, dry_run=False):
    """Returns (reminder ids now in the basket, log lines for the bridge)."""
    notes = []
    with LOCK, connect() as con:
        added = {row[0] for row in sql(con, "select reminder from added").fetchall()}
        complete = [i["id"] for i in items if i["id"] in added]
        try:
            token, offline = user_token(con), ""
        except LoggedOut as e:
            token, offline = None, f"auto-heijn can't reach your AH account ({e}). Log in at {PUBLIC_URL}/login."
        except (OSError, ValueError, KeyError) as e:
            token, offline = None, f"AH didn't answer ({e})."
        if not dry_run:
            try:
                commands(con, token)
            except (OSError, ValueError, KeyError) as e:
                notes.append(f"slack commands failed: {e}")
            if plan_due(con):
                start_plan()
        lines, unsure = {}, []
        for item in items:
            if item["id"] in added:
                continue
            name, qty = parse_item(item["title"])
            try:
                found = product(con, name, token)
            except (OSError, ValueError, KeyError) as e:
                notes.append(f"matching {name!r} failed, trying again next run: {e}")
                continue
            if found["id"] is None and found["source"] == "manual":
                continue  # marked as not from AH
            if found["id"] is None or not found["sure"]:
                unsure.append((name, found))
                continue
            line = lines.setdefault(found["id"], {"label": found["label"], "qty": 0, "items": []})
            line["qty"] += qty
            line["items"].append(dict(item, name=name, qty=qty))

        new_unsure = [(n, f) for n, f in unsure if not f["told"]]
        if new_unsure and not dry_run:
            slack("Not sure about these, so they stay on the list:\n" + "\n".join(
                f'• {n}: ' + (f'best guess {f["label"]} ({f["id"]})' if f["id"] else "no match")
                for n, f in new_unsure) + "\nFix one by posting: map NAME ID")
            for n, _ in new_unsure:
                sql(con, "update products set told = 1 where name = %s", (n.casefold(),))
            con.commit()
        meal = None
        if not dry_run:
            meal = get(con, "plan")
            for entry in (meal or {}).get("todo") or []:
                line = lines.setdefault(entry["id"], {"label": entry["label"], "qty": 0, "items": []})
                line["qty"] += entry["qty"]
                line.setdefault("why", "meal plan")
            try:
                offer_specials(con)
                for pid, ts, text in accepted_specials(con):
                    line = lines.setdefault(pid, {"label": text, "qty": 0, "items": []})
                    line["qty"] += 1
                    line.setdefault("specials", []).append(ts)
            except (OSError, ValueError, KeyError) as e:
                notes.append(f"specials failed: {e}")
        if not lines:
            return complete, notes

        plan = "\n".join(describe(line) for line in lines.values())
        if dry_run:
            return complete, notes + ["would add:\n" + plan]
        if offline:
            alert(con, "write", offline + " The items stay on the list.")
            return complete, notes + [offline]
        try:
            raw, before = basket(token)
            why = booked(token, raw)
            if why:
                alert(con, "write", f"Not adding to the AH basket: {why}. The items stay on the list.")
                return complete, notes + [why]
            if not WRITE:
                alert(con, "read-only", f"Read-only mode. Your AH basket has {len(before)} products. "
                                        "I would add:\n" + plan)
                return complete, notes + ["read-only, would add:\n" + plan]
            add_items(token, {pid: line["qty"] for pid, line in lines.items()})
            _, after = basket(token)
        except (OSError, ValueError, KeyError) as e:
            alert(con, "write", f"Adding to the AH basket failed ({e}). I'll try again.")
            return complete, notes + [f"AH write failed: {e}"]

        put(con, "alert:write", None)
        want = {pid: before.get(pid, 0) + line["qty"] for pid, line in lines.items()}
        done = [line for pid, line in lines.items() if after.get(pid, 0) >= want[pid]]
        missing = [line for pid, line in lines.items() if after.get(pid, 0) < want[pid]]
        for pid, line in lines.items():
            if line not in done:
                continue
            for i in line["items"]:
                sql(con, "insert into added values (%s, %s, %s, %s, %s) on conflict (reminder) do nothing",
                    (i["id"], i["name"], pid, i["qty"], time.time()))
            for ts in line.get("specials", []):
                sql(con, "update specials set added = 1 where ts = %s", (ts,))
                slack_call("reactions.add", {"name": "white_check_mark", "timestamp": ts})
        con.commit()
        if meal and meal.get("todo"):
            landed = {pid for pid, line in lines.items() if line in done}
            put(con, "plan", dict(meal, todo=[e for e in meal["todo"] if e["id"] not in landed]))
        text = "Added to the AH basket:\n" + "\n".join(map(describe, done)) if done else ""
        if done:
            slack(text)
        if missing:  # retried every run, so say it once
            text += "\nAH didn't take these, so they stay on the list:\n" + "\n".join(map(describe, missing))
            alert(con, "missing", text.strip())
        else:
            put(con, "alert:missing", None)
        complete += [i["id"] for line in done for i in line["items"]]
        return complete, notes + [text.strip()]


def recipe_book(con, method, rid, data):
    """List and add recipes at /api/recipes; read, change and delete one at /api/recipes/<id>.

    One row each, so edits to different recipes from two phones never overwrite each other.
    """
    if not rid and method == "GET":
        return 200, recipes(con)
    if not rid and method == "POST":
        new = clean_recipe(data)
        sql(con, "insert into recipes values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (*[json.dumps(new[k]) if k == "ingredients" else new[k] for k in RECIPE], time.time()))
        con.commit()
        return 201, new
    old = (recipes(con, rid) or [None])[0] if rid else None
    if not old:
        return 404, {"error": "no such recipe"}
    if method == "GET":
        return 200, old
    if method == "PUT":
        new = clean_recipe(data, old)
        sql(con, "update recipes set name = %s, servings = %s, ingredients = %s, steps = %s, source = %s"
                 " where id = %s", (new["name"], new["servings"], json.dumps(new["ingredients"]), new["steps"],
                                    new["source"], rid))
        con.commit()
        return 200, new
    if method == "DELETE":
        sql(con, "delete from recipes where id = %s", (rid,))
        con.commit()
        return 204, ""
    return 405, {"error": "method not allowed"}


def household():
    """Who may enrol a passkey for the web app and sign in with it."""
    return {e.strip().lower() for e in ENV("HOUSEHOLD_EMAILS", "").split(",") if e.strip()}


_jwks = {}


def access_claims(token, audience):
    """The claims of a Cloudflare Access JWT made for audience, or None when it doesn't check out."""
    import jwt  # only the web app needs it

    team = ENV("ACCESS_TEAM_DOMAIN", "")
    if not (token and team and audience):
        return None
    issuer = f"https://{team}"
    if issuer not in _jwks:
        _jwks[issuer] = jwt.PyJWKClient(f"{issuer}/cdn-cgi/access/certs", lifespan=300)
    try:
        key = _jwks[issuer].get_signing_key_from_jwt(token).key
        return jwt.decode(token, key, algorithms=["RS256"], audience=audience, issuer=issuer,
                          options={"require": ["exp", "aud", "iss"]})
    except jwt.PyJWTError:
        return None


def from_proxy(headers):
    """Whether a request came from the web app's Pages Function, which Access vouches for with a JWT."""
    client = ENV("ACCESS_PROXY_CLIENT_ID", "")
    claims = access_claims(headers.get("Cf-Access-Jwt-Assertion", ""), ENV("ACCESS_PROXY_AUD", ""))
    return bool(client and claims and claims.get("common_name") == client)


class Limit:
    """shortcut: a per-process fixed window, fine with one replica; keep counts in the database if that changes."""

    def __init__(self, per_minute):
        self.per_minute, self.window, self.counts = per_minute, 0, {}

    def allow(self, key):
        window = int(time.monotonic() // 60)
        if window != self.window:
            self.window, self.counts = window, {}
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] <= self.per_minute


SIGN_INS = Limit(10)
WEIGH_INS = Limit(30)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def cookie(token, age=YEAR):
    return "Set-Cookie", f"{SESSION}={token}; Max-Age={age}; Path=/; Secure; HttpOnly; SameSite=Strict"


def signed_in(con, headers):
    """Who a request's session cookie signs in, its token, and a renewed cookie at most once a day."""
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(headers.get("Cookie", ""))
    except http.cookies.CookieError:
        return None, "", []
    token, now = jar[SESSION].value if SESSION in jar else "", time.time()
    row = sql(con, "select email, expires, used from sessions where hash = %s", (digest(token),)).fetchone()
    if not (token and row) or row[1] <= now or row[0] not in household():
        return None, "", []
    if now - row[2] < 86400:
        return row[0], token, []
    sql(con, "update sessions set expires = %s, used = %s where hash = %s", (now + YEAR, now, digest(token)))
    con.commit()
    return row[0], token, [cookie(token)]


def start_session(con, email):
    token = secrets.token_urlsafe(32)
    sql(con, "insert into sessions values (%s, %s, %s, %s)", (digest(token), email, time.time() + YEAR, time.time()))
    con.commit()
    return [cookie(token)]


def save_challenge(con, challenge, email=None):
    sql(con, "delete from challenges where expires < %s", (time.time(),))
    cid = uuid.uuid4().hex
    sql(con, "insert into challenges values (%s, %s, %s, %s)",
        (cid, base64.urlsafe_b64encode(challenge).decode(), email, time.time() + 300))
    con.commit()
    return cid


def take_challenge(con, cid):
    """A challenge's bytes and the email it was made for, usable once and for five minutes."""
    rows = sql(con, "delete from challenges where id = %s returning challenge, email, expires", (str(cid),)).fetchall()
    con.commit()
    if not rows or rows[0][2] <= time.time():
        raise ValueError("challenge expired, start again")
    return base64.urlsafe_b64decode(rows[0][0]), rows[0][1]


def passkey(con, route, headers, data):
    """Passkey sign-in: enrol once behind Access, then sign in with the passkey alone."""
    import webauthn  # only the web app needs it
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json_dict
    from webauthn.helpers.exceptions import WebAuthnException
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)

    origin, required = ENV("APP_ORIGIN", ""), UserVerificationRequirement.REQUIRED
    rp_id = urllib.parse.urlsplit(origin).hostname
    credential = data.get("credential") if isinstance(data.get("credential"), dict) else {}
    if route == "enroll/options":
        claims = access_claims(headers.get("X-Viewer-Assertion", ""), ENV("ACCESS_ENROLL_AUD", ""))
        if not claims:
            return 401, {"error": "sign in to Cloudflare Access first"}, []
        email = str(claims.get("email", "")).lower()
        if email not in household():
            return 403, {"error": "not in the household"}, []
        have = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(row[0]))
                for row in sql(con, "select id from passkeys where email = %s", (email,)).fetchall()]
        options = webauthn.generate_registration_options(
            rp_id=rp_id, rp_name="auto-heijn", user_name=email, user_id=hashlib.sha256(email.encode()).digest()[:16],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=required),
            exclude_credentials=have)
        return 200, {"challenge_id": save_challenge(con, options.challenge, email),
                     "options": options_to_json_dict(options)}, []
    if route == "login/options":
        options = webauthn.generate_authentication_options(rp_id=rp_id, user_verification=required)
        return 200, {"challenge_id": save_challenge(con, options.challenge),
                     "options": options_to_json_dict(options)}, []
    if route == "register":  # outside Access: on phones the request after the ceremony never got through it
        challenge, email = take_challenge(con, data.get("challenge_id"))
        if not email or email not in household():
            return 403, {"error": "not an enrol challenge"}, []
        try:
            made = webauthn.verify_registration_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=rp_id, expected_origin=origin,
                require_user_verification=True)
        except (WebAuthnException, ValueError, KeyError, TypeError):
            return 400, {"error": "passkey not accepted"}, []
        sql(con, "insert into passkeys values (%s, %s, %s, %s, %s)",
            (bytes_to_base64url(made.credential_id), email, bytes_to_base64url(made.credential_public_key),
             made.sign_count, time.time()))
        return 200, {"email": email}, start_session(con, email)
    if route == "login/verify":
        challenge, _ = take_challenge(con, data.get("challenge_id"))
        pid = str(credential.get("rawId") or "")
        row = sql(con, "select email, public_key, sign_count from passkeys where id = %s", (pid,)).fetchone()
        if not row or row[0] not in household():
            return 401, {"error": "unknown passkey"}, []
        try:
            done = webauthn.verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=rp_id, expected_origin=origin,
                credential_public_key=base64url_to_bytes(row[1]), credential_current_sign_count=row[2],
                require_user_verification=True)
        except (WebAuthnException, ValueError, KeyError, TypeError):
            return 401, {"error": "passkey not accepted"}, []
        sql(con, "update passkeys set sign_count = %s, ts = %s where id = %s", (done.new_sign_count, time.time(), pid))
        return 200, {"email": row[0]}, start_session(con, row[0])
    return 404, {"error": "not found"}, []


def number(value, whole=False):
    """A number as JSON, or as text in the phone's own locale: 80,5 for 80.5, and for counts 52.345 for 52345."""
    if not isinstance(value, str):
        return float(value)
    text = value.strip().replace(" ", "").replace(" ", "")
    if whole and re.fullmatch(r"\d{1,3}([.,]\d{3})+", text):
        text = re.sub(r"[.,]", "", text)
    return float(text.replace(",", "."))


def measure(value, low, high, what):
    try:
        n = number(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} isn't a number: got {value!r:.40}") from None  # so a Shortcut's owner can see why
    if not low <= n <= high:
        raise ValueError(f"{what} {n:g} is out of range")
    return n


def extra(value, unit, low, high, scale, whole=False):
    """An optional reading from Health in its own unit, or None when it is missing or doesn't make sense."""
    try:
        n = number(value, whole) * scale.get(str(unit or "").strip().lower(), 1)
    except (TypeError, ValueError):
        return None
    return round(n, 1) if low <= n <= high else None


def weigh_in(headers, body):
    """A weigh-in a phone Shortcut sends from Apple Health. Bearer token, no cookie, so no origin check."""
    if not WEIGH_INS.allow(headers.get("X-Client-Ip", "")):
        return 429, {"error": "too many weigh-ins, wait a minute"}, []
    auth = headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    data = None
    try:
        data = json.loads(body or b"{}")
        if not isinstance(data, dict):
            raise ValueError("send a JSON object")
        with connect() as con:
            row = sql(con, "select person from health_tokens where hash = %s", (digest(token),)).fetchone()
            if not (token and row):
                return 401, {"error": "unknown token"}, []
            kg = measure(data.get("kg"), 1, 800, "weight")
            if str(data.get("unit") or "kg").strip().lower() in ("lb", "lbs", "pound", "pounds"):
                kg *= 0.45359237
            kg = measure(kg, 20, 350, "weight")
            try:  # Apple Health may give body fat as a fraction; a bad one never costs the weight
                fat = number(data.get("fat"))
                fat = round(fat * 100 if 0 < fat < 1 else fat, 1)
                fat = fat if 2 <= fat <= 75 else None
            except (TypeError, ValueError):
                fat = None
            when = datetime.datetime.fromisoformat(str(data.get("at") or "").strip().replace(" ", "T"))
            if when.tzinfo is None:
                raise ValueError("the time needs a time zone")
            at = when.timestamp()
            if not time.time() - 400 * 86400 <= at <= time.time() + 86400:
                raise ValueError("the time is out of range")
            sql(con, "insert into weights values (%s, %s, %s, %s, %s, %s) on conflict (person, at) do update set"
                     " kg = excluded.kg, fat = excluded.fat, ts = excluded.ts",
                (row[0], at, round(kg, 2), fat, "apple health", time.time()))
            # Optional extras: the past 7 days' steps, height and waist. A bad one is dropped, never the weight.
            # A Watch and an iPhone both count the same walks, and adding them counts those twice: take the larger.
            # shortcut: a week split between the devices is undercounted, by the smaller one's own steps.
            devices = [extra(data.get(k), None, 0, 700_000, {}, whole=True) for k in ("steps_watch_7d", "steps_phone_7d")]
            week = max((n for n in devices if n is not None), default=None)
            extras = {"steps_day": week if week is not None else extra(data.get("steps_7d"), None, 0, 700_000, {},
                                                                       whole=True),
                      "height_cm": extra(data.get("height"), data.get("height_unit"), 100, 230,
                                         {"m": 100, "in": 2.54, "ft": 30.48}),
                      "waist_cm": extra(data.get("waist"), data.get("waist_unit"), 40, 200, {"m": 100, "in": 2.54})}
            if extras["steps_day"] is not None:
                extras["steps_day"] = round(extras["steps_day"] / 7)
            daily, days = daily_steps(data.get("steps_hourly", data.get("steps_daily")),
                                      data.get("steps_hours", data.get("steps_dates")), when.date())
            if daily is not None:
                extras["steps_day"] = daily
            for kind, value in extras.items():
                if value is not None:
                    sql(con, "insert into health values (%s, %s, %s, %s) on conflict (person, at, kind) do update set"
                             " value = excluded.value", (row[0], at, kind, value))
            con.commit()
    except ValueError as e:
        answer = {"error": str(e)}
        if isinstance(data, dict):
            answer["got"] = received(data)
        return 400, answer, []
    return 200, {"saved": True, "kg": round(kg, 2), "steps_days": days, "got": received(data)}, []


def daily_steps(values, starts, before):
    """(steps a day, {day: steps}) over the 7 days before `before`, from Shortcut steps searches grouped by hour or day.

    Shortcuts writes a list into a text field one item per line, and its grouped totals add up every device that
    counted. So each device is searched on its own and its list sent after the other's: a period (an hour, or a
    day for dates without a time) that comes twice keeps the larger count, like the Health app picking one device
    where both counted. Days missing at the window's edges are left out rather than counted as zero."""
    def lines(v):
        return v if isinstance(v, list) else [s for s in str(v or "").splitlines() if s.strip()]
    values, starts = lines(values), lines(starts)
    if not values or len(values) != len(starts):
        return None, {}
    periods = {}
    try:
        for value, start in zip(values, starts):
            start, n = str(start).strip(), number(value, whole=True)
            if "T" in start:
                when = datetime.datetime.fromisoformat(start)
                day, period = when.date(), (when.date(), when.hour)
            else:
                day = datetime.date.fromisoformat(start[:10])
                period = (day, None)
            if before - datetime.timedelta(days=7) <= day < before and 0 <= n <= 100_000:
                periods[period] = max(periods.get(period, 0), n)
    except (TypeError, ValueError):
        return None, {}
    days = {}
    for (day, _), n in periods.items():
        days[day.isoformat()] = days.get(day.isoformat(), 0) + n
    return (round(sum(days.values()) / len(days)) if len(days) >= 3 else None), days


def received(data):
    """Each field as the phone sent it, cut short, so its owner can see which Shortcut step gave what."""
    return {str(k)[:20]: repr(v)[:40] for k, v in list(data.items())[:12]}


def health(con, method, route, data):
    """Personal tokens for the weigh-in Shortcut, and each person's latest weigh-in with the one before, their
    latest daily steps, height and waist."""
    if route == "" and method == "GET":
        people = {p: [] for (p,) in sql(con, "select person from health_tokens order by person").fetchall()}
        for person, at, kg, fat in sql(con, "select person, at, kg, fat from weights order by at desc").fetchall():
            if len(people.setdefault(person, [])) < 2:
                people[person].append((at, kg, fat))
        latest = {}
        for person, kind, value in sql(con, "select person, kind, value from health order by at").fetchall():
            latest.setdefault(person, {})[kind] = value
        return 200, {"people": [{
            "person": p, "last": datetime.datetime.fromtimestamp(w[0][0], datetime.timezone.utc).isoformat() if w else None,
            "kg": w[0][1] if w else None, "fat": w[0][2] if w else None,
            "previous_kg": w[1][1] if len(w) > 1 else None,
            "steps": latest.get(p, {}).get("steps_day"), "height_cm": latest.get(p, {}).get("height_cm"),
            "waist_cm": latest.get(p, {}).get("waist_cm")} for p, w in people.items()]}
    if route == "token" and method == "POST":
        person = " ".join(str(data.get("person") or "").split())[:40]
        if not person:
            raise ValueError("say whose phone this is")
        token = secrets.token_urlsafe(24)
        sql(con, "delete from health_tokens where person = %s", (person,))
        sql(con, "insert into health_tokens values (%s, %s, %s)", (digest(token), person, time.time()))
        con.commit()
        return 200, {"person": person, "token": token}
    return 404, {"error": "not found"}


def plan_weeks(con, today=None):
    """The planner's weeks for the app, from kv week:<monday>: the one running today and the next, if planned."""
    today = today or datetime.date.today()
    monday = (today - datetime.timedelta(days=today.weekday())).isoformat()
    rows = sql(con, "select v from kv where k >= %s and k < %s order by k limit 2", ("week:" + monday, "week;"))
    return [json.loads(v) for (v,) in rows.fetchall()]


def web_api(method, path, headers, body):
    """The web app's API, which only its Pages Function reaches. Answers (status, body, extra headers)."""
    if not from_proxy(headers):
        return 401, {"error": "unauthorised"}, []
    if path == "/api/health/weigh-in" and method == "POST":
        return weigh_in(headers, body)
    if method != "GET" and headers.get("Origin") != ENV("APP_ORIGIN", ""):
        return 403, {"error": "wrong origin"}, []
    route = path.removeprefix("/api/auth/")
    try:
        data = json.loads(body or b"{}") if method in ("POST", "PUT") else {}
        with connect() as con:
            if method == "POST" and route in ("enroll/options", "register", "login/options", "login/verify"):
                if not SIGN_INS.allow(headers.get("X-Client-Ip", "")):
                    return 429, {"error": "too many tries, wait a minute"}, []
                return passkey(con, route, headers, data if isinstance(data, dict) else {})
            email, token, fresh = signed_in(con, headers)
            if not email:
                return 401, {"error": "sign in first"}, []
            if route == "me" and method == "GET":
                return 200, {"email": email}, fresh
            if route == "logout" and method == "POST":
                sql(con, "delete from sessions where hash = %s", (digest(token),))
                con.commit()
                return 204, "", [cookie("", 0)]
            if path.startswith("/api/recipes"):
                code, answer = recipe_book(con, method, path.removeprefix("/api/recipes").strip("/"), data)
                return code, answer, fresh
            if path.startswith("/api/health"):
                code, answer = health(con, method, path.removeprefix("/api/health").strip("/"), data)
                return code, answer, fresh
            if path == "/api/plan" and method == "GET":
                return 200, {"weeks": plan_weeks(con)}, fresh
            return 404, {"error": "not found"}, []
    except ValueError as e:
        return 400, {"error": str(e)}, []


PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>auto-heijn</title><style>body{{font:16px system-ui;max-width:40em;margin:2em auto;padding:0 1em}}
input{{width:100%;font:inherit}}code{{word-break:break-all}}</style>
<h1>auto-heijn</h1><p>{status}</p>
<h2>Log in to AH</h2><ol>
<li>On a computer, open this page in a private window so AH asks for your login. Open the developer
tools on the Network tab and turn on Preserve log.</li>
<li>In that window, open <a href="{login}" rel="noreferrer">the AH login</a> and log in.</li>
<li>AH then says you are logged in. In the Network tab, filter on <code>ingelogd</code>, open the first
<code>ingelogd.json</code> response and copy the address in it that starts with
<code>appie://login-exit?code=</code>. If the browser shows that address itself, copy it from there.</li>
<li>Paste it here within a minute:</li></ol>
<form method="post" action="/login"><p><input name="code" autofocus></p><p><button>Log in</button></p></form>"""


def status(con):
    if not get(con, "ah_tokens"):
        return "Not logged in to AH."
    try:
        token = user_token(con)
        raw, lines = basket(token)
        why = booked(token, raw)
    except (LoggedOut, OSError, ValueError, KeyError) as e:
        return f"Logged in, but AH didn't answer: {e}"
    return (f"Logged in to AH. Basket: {len(lines)} products. "
            + (f"Booked: {why}. " if why else "No booked delivery. ")
            + ("Writes are on." if WRITE else "Read-only: nothing is added to the basket."))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    do_PUT = do_DELETE = do_POST

    def log_message(self, fmt, *args):
        if not self.path.startswith("/healthz"):
            log(f"{self.address_string()} {fmt % args}")

    def send(self, code, body, kind="application/json", headers=()):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        for key, value in [("Content-Type", kind), ("Content-Length", str(len(data))), *headers]:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def authorised(self):
        given = self.headers.get("Authorization", "")
        if given.startswith("Basic "):
            given = base64.b64decode(given[6:]).decode(errors="replace").partition(":")[2]
        else:
            given = given.removeprefix("Bearer ")
        return hmac.compare_digest(given.encode(), ENV("BRIDGE_TOKEN", "").encode()) and bool(given)

    def route(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if url.path == "/slack/interactions" and self.command == "POST":
            body = self.body()
            if not signed(self.headers, body):  # Slack's signature stands in for the bridge token
                return self.send(401, {"error": "bad signature"})
            try:
                payload = json.loads(urllib.parse.parse_qs(body.decode()).get("payload", ["{}"])[0])
            except ValueError:
                return self.send(400, {"error": "no payload"})
            threading.Thread(target=on_click, args=(payload,), daemon=True).start()  # Slack waits 3 s at most
            return self.send(200, "", "text/plain")
        if url.path.startswith(("/api/auth/", "/api/recipes", "/api/health", "/api/plan")):  # the web app and its Shortcut
            code, answer, headers = web_api(self.command, url.path, self.headers, self.body())
            return self.send(code, answer, headers=headers)
        if not self.authorised():
            if url.path.startswith("/api/"):
                return self.send(401, {"error": "unauthorised"})
            return self.send(401, "Log in with any user name and the bridge token.", "text/plain",
                             [("WWW-Authenticate", 'Basic realm="auto-heijn"')])
        try:
            if url.path == "/api/sync" and self.command == "POST":
                req = json.loads(self.body() or b"{}")
                complete, notes = sync(req.get("items", []), bool(req.get("dry_run")))
                return self.send(200, {"complete": complete, "log": notes})
            if url.path in ("/", "/login") and self.command == "GET":
                with LOCK, connect() as con:  # LOCK: AH rotates the refresh token, so refresh one at a time
                    page = PAGE.format(status=html.escape(status(con)),
                                       login=html.escape(LOGIN_URL + "&fdii=" + installation_id(con)))
                return self.send(200, page, "text/html; charset=utf-8")
            if url.path == "/login" and self.command == "POST":
                code = code_from(urllib.parse.parse_qs(self.body().decode()).get("code", [""])[0])
                if not code:
                    return self.send(400, "No login code in what you pasted.", "text/plain")
                with LOCK, connect() as con:
                    login(con, code)
                    put(con, "alert:write", None)
                return self.send(303, "", "text/plain", [("Location", "/")])
            return self.send(404, {"error": "not found"})
        except (OSError, ValueError, KeyError) as e:
            log(f"{url.path} failed: {e!r}")
            return self.send(502, {"error": str(e)})


def main():
    with connect() as con:
        for statement in SCHEMA:
            sql(con, statement)
        con.commit()
    log(f"listening, writes {'on' if WRITE else 'off'}")
    ThreadingHTTPServer(("", int(ENV("PORT", "8080"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
