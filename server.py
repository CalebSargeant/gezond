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
import math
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
from collections import defaultdict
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
    "create table if not exists weekly (id text primary key)",  # the recipes that repeat as weekly dinners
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
   multipack is fine when it is cheaper per unit. Bread, cheese and other things sold per piece in
   different sizes compare by weight, not per piece: a half loaf is half a loaf, so it is not cheaper
   than a whole one for costing less.
4. Health: among products at about the same price per unit, prefer a better Nutri-Score (A best, E worst).
   With equal scores, prefer more protein, then fat over carbohydrates, then fewer kcal.
5. Then prefer a product bought before.
Answer with JSON only: {"pick": <candidate number or null>, "sure": <true or false>, "search": "<Dutch search words>", "why": "<a few words>"}
pick is null when no candidate is the thing on the list; then give search words that would find it.
sure is false when the entry is ambiguous or no candidate clearly fits."""
PLAN_MODEL = ENV("PLAN_MODEL", "claude-opus-5-5")
PLAN_EFFORT = ENV("PLAN_EFFORT", "high")  # planning is arithmetic and rules, so it gets more thought
PLAN_ROUNDS = 8  # the first plan and up to seven rounds of fixes and product checks
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
AISLES = ("Fruit and veg", "Meat, fish and meat-free", "Dairy and eggs", "Bread, grains and pasta", "Tins and jars",
          "Frozen", "Snacks", "Drinks", "Other")
PLAN = """You plan a week of meals for a household that shops at Albert Heijn in the Netherlands. This is the
family's food and health, so follow every rule here, and work your numbers out before you answer.

You get each person's kcal and protein a day (worked out from their weigh-ins), the household's own description
(who eats, their routines, likes and budget: where it says something newer than these rules, follow it), its
standing preferences, the saved recipes, this week's weekly dinners, the last three weeks' dinners, last week's
plan, what's in the house, a batch carried over from last week if there is one, AH's bonus deals for the week and a
note for this week. Start from last week's plan: keep the routines and the amounts that met the targets, and change
what should vary.

Targets
- Every day, each person within 8% of their kcal, adults at their full protein or more, and never under a floor.
- Reach the targets with portions (each person's share of a shared dish, bread, yoghurt, fruit), not by changing
  the household's routines.
- Children never diet. A young child's plate has half their share of the meat, with more vegetables, rice or pasta.

Routines
- Preferences are newer than the household's description and last week's plan, and a later one beats an earlier
  one. Where they change what someone eats, follow them from this week on.
- Keep to the household's routines: someone who has the same breakfast or lunch every day gets exactly that.
  Someone who likes variety at breakfast gets at least 4 different breakfasts in the week, at lunch at least 5
  different lunches, and snacks that change too, all different from last week's.
- A young child has three meals, a toetje after dinner, milk before bed, and at most two snacks a day: one fruit or
  vegetable and one dairy or grain, from the Schijf van Vijf only (no sweets, biscuits, crisps or juice). Less
  salt, and spreadable cheese rather than slices. Their yoghurt, kwark and cheese are full fat, never low fat or fat
  free; halfvolle milk is fine. Grapes, cherry tomatoes and mini mozzarella balls quartered lengthwise, apple in thin slices, no whole nuts (thinly spread peanut butter is fine), frozen berries heated.
- Things bought outside AH, such as protein powder, are outside_ah and go under pantry. When someone has them
  every day, add a note asking how much is left.

Dinners
- Cook every other night. Each dinner feeds the family that night and the next, from the fridge. With a batch
  carried over from last week, Monday eats it: copy it unchanged with "carried": true, add a "last week" row for
  "Freezer" with the portions eaten from it last week, and cook Tuesday, Thursday and Saturday. Otherwise cook
  Monday, Wednesday, Friday and Sunday, and Sunday's batch also makes next Monday's dinner: a "next monday" row on
  Sunday for "Freezer" with that dinner's portions.
- Cook every one of this week's weekly dinners, the ones listed under that name. They're the family's regulars for
  busy nights and come back on purpose, so the last three weeks don't rule them out. Put them on weekday cook days,
  keep them quick and simple to cook, and adapt them to these rules rather than swap them for another dish.
- Pick the other dinners from the saved recipes, least recently planned first, and skip the last three weeks'
  dinners. Make each dinner healthier and say how on its recipe card: wholemeal pasta, brown rice, more vegetables
  and pulses, less butter, sugar and salt, one stock cube. Each card links the recipe it comes from, if any.
- Protein follows human health evidence, per adult per week, raw weight: red meat at most 250 g (a young child at
  most 50 g); processed meat (ham, bacon, sausage, sliced meats) at most one 40 g ham lunch, none for a child; fish
  once a week, oily fish at most twice; otherwise chicken, eggs and pulses.
- While someone breastfeeds: no tuna, eel, swordfish, shark, mackerel or pike for her. None for young children.
- Plan around the bonus deals when one suits a recipe; don't buy a deal you don't need.
- Food safety goes in the notes where it applies: move frozen meat to the fridge the night before, cool rice within
  an hour and eat it by the next evening, keep leftovers for the next night only.
- Christmas (24 to 26 December) and New Year's Eve: a festive but sensible dinner from the saved recipes, and a
  note that those days' targets are a guide.
- Eggs are fine (PURE, BMJ 2020): no caveats about them.

What's in the house
- The house list is food the family has beyond the weeks already planned: the freezer, the fridge, the cupboards
  and opened packs. They keep it, and each plan updates it. Plan around it first, leftovers and food that won't
  keep before the rest, and buy only what it doesn't cover.
- A leftover dish on the list is eaten early in the week, as a batch with "carried": true and its ingredients
  estimated.

Shopping
- The household's budget is a guide, not a limit.
- Buy whole packs. What's left of a meat or fish pack goes in the freezer: say so in the notes.
- One product per kind for the whole household: one milk, one yoghurt, one cheese, children included. Adults have
  the same product in portions that fit their targets. Only a preference that names someone's own product, such as
  a low-fat yoghurt for one adult, adds a second.
- Buy only what the week's meals use: add up each food's grams across every row before choosing packs, and take the
  fewest packs that cover it. Where a food takes two or more packs and a bigger pack of the same thing exists (a whole
  loaf rather than half loaves), use the bigger pack. If you keep the smaller packs, because they are cheaper per kg
  or keep better, give that food a buy entry whose note says why; the family sees that note.

Write plain English in short sentences, with no em dashes. Notes hold only this week's tips.

Answer with the week as JSON only, in this shape:
{"cook": ["Mon", "Wed", "Fri", "Sun"],
 "batches": {"<id>": {"dish": "<short English name>", "portions": <number>, "carried": false,
                      "ingredients": {"<Dutch AH search words>": <grams>}}},
 "recipes": [{"day": "<cook day>", "batch": "<id>", "title": "<recipe title>", "url": "<link>", "by": "<author>",
              "saved": <its number among the saved recipes, or null>, "changes": "<how it's made healthier>",
              "schedule": "<when it's made and eaten>"}],
 "meals": [{"days": ["Mon", "Tue"], "meal": "<breakfast, coffee, lunch, dinner, snack, snack 1, snack 2, toetje,
            milk, last week or next monday>", "dish": "<short English name, or empty when the foods say it>",
            "batch": "<id>" or null, "who": {"<person>": {"<Dutch AH search words>": <grams>}}}],
 "items": {"<Dutch AH search words>": {"name": "<English name>", "aisle": "<one of the aisles below>",
           "piece": ["<one>", "<many>", <grams each>] or null, "unit": "g" or "ml", "per100": [<kcal>, <protein g>],
           "kind": ["meat", "red", "processed", "fish", "oily fish", "tuna", "cheese"], "outside_ah": false}},
 "pantry": ["<Dutch AH search words of things assumed at home>"],
 "buy": {"<Dutch AH search words>": [<packs>, "<note>"]},
 "from_house": {"<Dutch AH search words>": [<grams>, "<the house list's item it comes from>"]},
 "house_after": [{"item": "<as on the list>", "amount": "<how much and where, like 300 g in the freezer>"}],
 "notes": ["<this week's tips>"]}
- Grams are as sold: raw meat, dry pasta and rice, drained tins. Millilitres count as grams.
- A meal row with a batch gives each person their portions of it instead of foods (for example 1.35, 1.55 and 0.55
  for one dinner). A batch's portions are all the portions its rows take, Freezer rows included.
- People who eat different things at a meal get a row each. Dishes and food names say what the food is, never who
  it's for, in lower case except names and brands (Greek yoghurt, Weet-Bix, ISO100).
- Every food used anywhere is in items once, with the kinds that apply (none is an empty list). per100 is your best
  estimate; AH's own label replaces it when there is one. A food counted in pieces at the table, such as eggs or
  bananas, has piece, which also counts the packs of a food sold by the piece. buy gives the packs only where neither
  the product's pack size nor piece says it.
- from_house is everything the week takes from the house list, leftover dishes included. house_after is the
  whole list once the week's shopping is put away and the week has eaten: each row with what's left (a row the
  week uses up goes), plus what's left of the packs bought that will keep, such as frozen meat, nuts, rice or
  tins. Rows the week doesn't touch stay in the list's own words.
- Aisles: """ + ", ".join(AISLES) + "."
REVIEW = """Here is the check of your plan, with the AH product picked for each food. Fix every problem. Check that
each product is the one you meant, and where it isn't, change that food's search words everywhere. Then answer with
the whole week again as JSON in the same shape, or with {"ok": true} only when there are no problems and every
product is right."""
PEOPLE = """You read a household's description and list everyone in it. Use the numbers it gives, even rough
ones, and leave out what it doesn't say. Its standing preferences are newer: where one changes someone's goal or
routine, it wins, and a later one beats an earlier one. Answer with JSON only:
{"people": [{"name": "...", "sex": "male" or "female", "born": "YYYY-MM-DD", "height_cm": <number>,
             "weight_kg": <number>, "on_feet": <true when they're on their feet most of the day, such as looking
             after small children>, "lose_kg_week": <0 unless losing weight>,
             "diet_from": "<YYYY-MM-DD they start losing weight, if that's later>", "goal_kg": <goal weight>,
             "goal_fat": <goal body fat %>, "breastfeeding": <share of a baby's milk this person gives from the
             breast, 0 to 1>, "variety": [<the meals they like to vary: "breakfast", "lunch", both or neither; a
             meal that is the same every day doesn't vary>]}]}"""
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
    try:
        return http_json(API + path, body, headers, method)
    except urllib.error.HTTPError as e:
        if e.code != 401 or not token or token != _anon["token"]:
            raise
    # AH can drop an anonymous token long before the expiry it gave, and the server keeps one for days,
    # so a 401 on it gets one more go with a fresh one.
    log(f"AH refused the anonymous token on {path.split('?')[0]}, getting a new one")
    _anon["until"] = 0.0
    headers["Authorization"] = "Bearer " + anon_token()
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


def llm(system, prompt, tokens=4096, timeout=90, think=True, model=None, history=(), stream=False, effort=None):
    """The model's JSON answer. history is the conversation before prompt: user and assistant turns in turn."""
    body = {"model": model or LLM_MODEL, "max_tokens": tokens, "messages": [{"role": "system", "content": system}] + [
        {"role": "assistant" if n % 2 else "user", "content": text} for n, text in enumerate(history)] + [
        {"role": "user", "content": prompt}]}
    if not think:  # a long prompt can otherwise spend every token on reasoning and answer nothing
        body["reasoning_effort"] = "none"
    elif effort:
        body["reasoning_effort"] = effort
    headers = {"Authorization": "Bearer " + ENV("LLM_API_KEY", "")}
    if stream:  # a long answer streams, so no read waits for all of it
        text = llm_stream(dict(body, stream=True), headers, timeout)
    else:
        text = http_json(LLM_URL + "/v1/chat/completions", body, headers,
                         timeout=timeout)["choices"][0]["message"].get("content") or ""
    found = re.search(r"\{.*\}", text, re.S)
    return json.loads(found.group()) if found else {}


def llm_stream(body, headers, timeout):
    req = urllib.request.Request(LLM_URL + "/v1/chat/completions", json.dumps(body).encode(),
                                 dict(headers, **{"Content-Type": "application/json"}))
    parts = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if line.startswith("data: ") and line != "data: [DONE]":
                choice = (json.loads(line[6:]).get("choices") or [{}])[0]
                parts.append((choice.get("delta") or {}).get("content") or "")
    return "".join(parts)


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
WEEKLY = 2  # weekly dinners a week cooks; with more on the list, they take turns


def recipes(con, rid=None):
    """The saved recipes, least recently planned first (never planned is ""), or the one with id rid."""
    rows = sql(con, f"select {', '.join(RECIPE)} from recipes" + (" where id = %s" if rid else "")
               + " order by used, ts", (rid,) if rid else ()).fetchall()
    weekly = {i for (i,) in sql(con, "select id from weekly").fetchall()}
    return [dict(zip(RECIPE, row), ingredients=json.loads(row[3]), weekly=row[0] in weekly) for row in rows]


def set_weekly(con, rid, on):
    sql(con, "insert into weekly values (%s) on conflict (id) do nothing" if on else "delete from weekly where id = %s",
        (rid,))
    con.commit()


def weekly_due(saved, monday):
    """{number in the saved list: recipe} for the weekly dinners the week of monday cooks: the ones planned longest
    ago, or the same ones again when that week is planned a second time."""
    turns = sorted(((n, r) for n, r in enumerate(saved, 1) if r["weekly"]),
                   key=lambda turn: (turn[1]["used"] != monday, turn[1]["used"]))
    return dict(turns[:WEEKLY])


def weekly_command(con, text):
    """List the weekly dinners, or put a saved recipe on that list ("<name>") or take it off ("<name> off")."""
    name, off = re.subn(r"\s+off$", "", text, flags=re.I)
    if name:
        saved, key = recipes(con), name.casefold()
        found = [r for r in saved if r["name"].casefold() == key] or [r for r in saved if key in r["name"].casefold()]
        if len(found) != 1:
            raise ValueError(f"which one: {', '.join(r['name'] for r in found)}?" if found else
                             f"there is no saved recipe called {name}")
        set_weekly(con, found[0]["id"], not off)
    rows = sql(con, "select name from recipes join weekly on weekly.id = recipes.id order by recipes.ts").fetchall()
    return "\n".join(f"{n}. {r}" for n, (r,) in enumerate(rows, 1)) or (
        "No weekly dinners yet. Post: weekly <a saved recipe's name>, or tick Weekly dinner on the recipe in the app.")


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


def item_rows(items, most):
    """Item and amount rows, tidied, with the ones naming nothing left out."""
    tidy = [{"item": " ".join(str(i.get("item") or "").split())[:100],
             "amount": " ".join(str(i.get("amount") or "").split())[:40]}
            for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    return [i for i in tidy if i["item"]][:most]


def clean_recipe(data, old=None):
    """A recipe from the web app, checked field by field. Its id and last use come from the one it replaces."""
    if not isinstance(data, dict):
        raise ValueError("a recipe is a JSON object")
    try:
        servings = int(data.get("servings"))
    except (TypeError, ValueError):
        servings = 0
    recipe = {"id": (old or {}).get("id") or uuid.uuid4().hex[:12],
              "name": " ".join(str(data.get("name") or "").split())[:120], "servings": servings,
              "ingredients": item_rows(data.get("ingredients"), 60),
              "steps": str(data.get("steps") or "").strip()[:8000],
              "source": str(data.get("source") or "").strip()[:500], "used": (old or {}).get("used", ""),
              "weekly": data.get("weekly", (old or {}).get("weekly")) is True}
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
    """A meal plan goes out once a weekend, from Saturday 09:00, unless kv plan:auto is "off".

    One that started and never finished, because the server restarted mid-plan, gets one more go two hours on.
    """
    now = now or datetime.datetime.now()
    week = plan_week(now.date())
    if now.weekday() < 5 or now.hour < 9 or get(con, "plan:auto") == "off":
        return False
    started = get(con, "plan:started") or {}
    return get(con, "plan:tried") != week or (
        started.get("week") == week and get(con, "plan:done") != week and get(con, "plan:retried") != week
        and now.timestamp() - started.get("at", 0) > 7200)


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
            f"The week is in the app.{guesses}")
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
    notes = ([f'Dinners: {", ".join(plan["recipes"])}'] if plan.get("recipes") else []) + (
        [f'Check you have: {", ".join(plan["pantry"])}'] if plan["pantry"] else []) + (
        [f'No AH product found, so left out: {", ".join(plan["missing"])}'] if plan["missing"] else [])
    if notes:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(notes)[:3000]}]})
    blocks.append({"type": "actions", "block_id": "plan-buttons", "elements": [
        {"type": "button", "action_id": "plan_add", "style": "primary",
         "text": {"type": "plain_text", "text": "Add to AH basket"}},
        {"type": "button", "action_id": "plan_again", "text": {"type": "plain_text", "text": "Make a new plan"}}]})
    return blocks


def positive(value):
    """A plausible amount (above 0, below 100,000) from the model's JSON, or None."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if 0 < n < 100_000 else None


CHILD_KCAL = ((1, None), (4, 1000), (9, 1400), (14, 1800))  # (under this age, kcal a day); None is milk only
KINDS = {"red": r"rund|varken|lams|kalfs|biefstuk|ossenhaas|half.om.half|\bgehakt\b",
         "processed": r"\bham\b|achterham|beenham|schouderham|\bspek\b|spekjes|bacon|worst|salami|chorizo|vleeswaren|"
                      r"rookvlees|pastrami|filet americain|cervela|frikandel|\bpat[eé]\b",
         "fish": r"zalm|tonijn|makreel|haring|kabeljauw|koolvis|pangasius|tilapia|forel|sardine|ansjovis|schelvis|"
                 r"heek|paling|zwaardvis|snoek|visfilet|\bvis\b",
         "tuna": r"tonijn|paling|zwaardvis|haai|makreel|snoek|marlijn"}  # the fish to avoid while breastfeeding
MEAT_FREE = r"vega|vege|plantaardig|terra|rulgehakt|bouillon|fond"
MEAL_ORDER = ("breakfast", "coffee", "lunch", "dinner", "snack", "snack 1", "snack 2", "toetje", "milk")
UTC = datetime.timezone.utc


def age_on(born, day):
    born = datetime.date.fromisoformat(born)
    return day.year - born.year - ((day.month, day.day) < (born.month, born.day))


def household_people(con):
    """Everyone in the household text, as the planner model reads it with the preferences, kept until either changes."""
    text, prefs = get(con, "household") or "", preferences(con)
    known = get(con, "people") or {}
    if text and [known.get(k) for k in ("from", "prefs", "prompt")] != [text, prefs, PEOPLE]:
        asked = text + "\n\nStanding preferences:\n" + ("\n".join(f"- {p}" for p in prefs) or "(none)")
        found = llm(PEOPLE, asked, tokens=16000, timeout=300, model=PLAN_MODEL).get("people")
        known = {"from": text, "prefs": prefs, "prompt": PEOPLE,
                 "people": [p for p in found if isinstance(p, dict) and p.get("name")] if isinstance(found, list) else []}
        put(con, "people", known)
    return known.get("people") or [] if text else []


def person_facts(p):
    """One person as the targets need them, or None without a name and a birth date."""
    name = " ".join(str(p.get("name") or "").split())
    try:
        born = datetime.date.fromisoformat(str(p.get("born"))).isoformat()
    except ValueError:
        return None
    if not name:
        return None
    out = {"name": name, "born": born, "on_feet": p.get("on_feet") is True, "variety": [m for m in ("breakfast", "lunch") if p.get("variety") is True or m in (p.get("variety") or ())],
           "breastfeeding": min(positive(p.get("breastfeeding")) or 0, 1)}
    if p.get("sex") in ("male", "female"):
        out["sex"] = p["sex"]
    for key in ("height_cm", "weight_kg", "lose_kg_week", "goal_kg", "goal_fat"):
        if positive(p.get(key)):
            out[key] = positive(p.get(key))
    try:
        out["diet_from"] = datetime.date.fromisoformat(str(p.get("diet_from"))).isoformat()
    except ValueError:
        pass
    return out


def health_data(con):
    """{person in lower case: {"weights": [[at, kg]], "fats": [[at, %]], kind: value}} from the weigh-ins."""
    out = {}
    for person, at, kg, fat in sql(con, "select person, at, kg, fat from weights order by at").fetchall():
        entry = out.setdefault(person.lower(), {"weights": []})
        entry["weights"].append([at, kg])
        if fat is not None:
            entry.setdefault("fats", []).append([at, fat])
    for person, kind, value in sql(con, "select person, kind, value from health order by at").fetchall():
        out.setdefault(person.lower(), {"weights": []})[kind] = value
    return out


def plausible(weights):
    """Weigh-ins within 5 kg of the median of the last five, so a guest on the scale doesn't move the targets."""
    if not weights:
        return []
    recent = sorted(kg for _, kg in weights[-5:])
    return [[at, kg] for at, kg in weights if abs(kg - recent[len(recent) // 2]) <= 5]


def pace(person, monday):
    """kg a week this person is losing in the week of monday."""
    start = person.get("diet_from")
    if not person.get("lose_kg_week") or (start and datetime.date.fromisoformat(start) > monday):
        return 0
    return min(person["lose_kg_week"], 0.5 if person.get("breastfeeding") else 1)


def trend(weights, since):
    """kg a week (negative is losing) through each week's last weigh-in since a date, or None with too few."""
    by_week = {}
    for at, kg in weights:
        day = datetime.datetime.fromtimestamp(at, UTC).date()
        if day >= since:
            by_week[day.isocalendar()[:2]] = (day, kg)
    points = sorted(by_week.values())[-6:]
    if len(points) < 4 or (points[-1][0] - points[0][0]).days < 21:
        return None
    xs = [(day - points[0][0]).days / 7 for day, _ in points]
    ys = [kg for _, kg in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)


def correct(name, person, weights, offsets, monday):
    """This person's running kcal correction from their weigh-in trend, changed at most once a week.

    With four weekly weigh-ins over three weeks or more since the diet started or the last change, losing slower
    than the pace less 0.25 kg a week takes 150 kcal off, and losing faster than twice the pace, or than 1 kg a week
    (0.5 kg while breastfeeding), adds 150, at most 400 either way.
    """
    entry = offsets.setdefault(name, {"offset": 0, "history": []})
    lose = pace(person, monday)
    if not lose or any(h["week"] == str(monday) for h in entry["history"]):
        return entry["offset"]
    since = max([person.get("diet_from") or "0001-01-01"] + [h["week"] for h in entry["history"]])
    slope = trend(weights, datetime.date.fromisoformat(since))
    if slope is None:
        return entry["offset"]
    fast = 0.5 if person.get("breastfeeding") else min(2 * lose, 1)
    change = -150 if slope > -lose + 0.25 else 150 if slope < -fast else 0
    if change:
        entry["offset"] = max(-400, min(400, entry["offset"] + change))
        entry["history"].append({"week": str(monday), "kg_a_week": round(slope, 2), "change": change})
    return entry["offset"]


def recent_fat(fats, monday):
    """The average body fat % of the scale's readings in the 31 days before monday, once there are three.

    A home scale reads body fat through a current that shifts with water, so one reading is never trusted alone.
    """
    since = datetime.datetime.combine(monday - datetime.timedelta(days=31), datetime.time(), UTC).timestamp()
    recent = [fat for at, fat in fats or [] if at >= since]
    return sum(recent) / len(recent) if len(recent) >= 3 else None


def goal_weight(person, kg, cm, fat):
    """(goal kg, how it was set), or (None, "") without a goal.

    With body fat readings it's the lean mass they measure divided by 1 minus the goal body fat, so the goal moves
    as muscle is built; before that it's the fixed goal weight. Never below a BMI of 18.5.
    """
    if person.get("goal_fat") and fat is not None:
        goal = kg * (1 - fat / 100) / (1 - person["goal_fat"] / 100)
        how = f"{person['goal_fat']:g}% body fat, measured {fat:.0f}%"
    elif person.get("goal_kg"):
        goal = person["goal_kg"]
        how = "fixed until body fat readings arrive" + (
            f", then {person['goal_fat']:g}% body fat" if person.get("goal_fat") else "")
    else:
        return None, ""
    return max(goal, 18.5 * (cm / 100) ** 2), how


def target(person, health, monday, offset):
    """(kcal, protein or None, floor or None, why) a day, or None for a baby on milk.

    Burn is Mifflin-St Jeor on the latest weigh-ins times 1.2 for normal daily life: exercise and steps never count,
    so training is a bonus that's never eaten back. On their feet all day adds 0.1 x BMR, and breastfeeding adds
    500 kcal times her share of the baby's milk. Losing weight takes pace x 1,100 kcal off, or 500 while
    breastfeeding (from diet_from on, never under 1,800); the floor is 1,500 for men and 1,200 for women. Protein is
    1.8 g a kg of the goal weight (the weight at BMI 25 without one), plus 20 g while breastfeeding. Children get a
    usual amount for their age and never diet.
    """
    age = age_on(person["born"], monday)
    for under, kcal in CHILD_KCAL:
        if age < under:
            return None if kcal is None else (kcal, None, None, f"age {age}, never on a diet")
    weights = health.get("weights") or []
    kg = sum(w for _, w in weights[-3:]) / len(weights[-3:]) if weights else person["weight_kg"]
    cm = health.get("height_cm") or person["height_cm"]
    male = person["sex"] == "male"
    bmr = 10 * kg + 6.25 * cm - 5 * age + (5 if male else -161)
    milk = person.get("breastfeeding", 0)
    burn = bmr * 1.2 + (0.1 * bmr if person.get("on_feet") else 0) + 500 * milk
    goal, how = goal_weight(person, kg, cm, recent_fat(health.get("fats"), monday))
    reached = goal is not None and kg <= goal
    lose = 0 if reached else pace(person, monday)
    floor = 1800 if milk else 1500 if male else 1200
    cut = 500 if milk else lose * 1100
    # From the floor up, so losing too fast adds food even when the cut alone would go under it.
    kcal = max(max(burn - cut, floor) + offset, floor) if lose else burn
    # Protein follows the body they're aiming for: fat needs none, and the goal already reflects sex and muscle.
    protein = round(1.8 * (goal or min(kg, 25 * (cm / 100) ** 2)) + (20 if milk else 0))
    aim = ("reached the goal, eating to stay there" if reached else
           f"{cut:.0f} less to lose {lose:g} kg a week" if lose else "not losing weight yet")
    why = (f"{kg:.1f} kg ({'weigh-ins' if weights else 'household text'}), {cm:.0f} cm, no exercise counted, "
           f"burns about {burn:,.0f}, {aim}" + (f", goal {goal:.1f} kg ({how})" if goal else "")
           + (f", trend correction {offset:+d}" if lose and offset else "") + f", floor {floor}")
    return int(round(kcal, -1)), protein, floor, why


def week_targets(con, monday, people):
    """({name: kcal, protein, floor, why, child, milk} for everyone who eats, problems), keeping the weigh-in
    trend corrections in kv offsets."""
    health = health_data(con)
    offsets = get(con, "offsets") or {}
    out, problems = {}, []
    for p in people:
        h = dict(health.get(p["name"].lower()) or {})
        raw = h.get("weights") or []
        h["weights"] = plausible(raw)
        age = age_on(p["born"], monday)
        try:
            offset = 0
            if age >= 14:
                kg = sum(w for _, w in h["weights"][-3:]) / len(h["weights"][-3:]) if h["weights"] else p["weight_kg"]
                goal = goal_weight(p, kg, h.get("height_cm") or p["height_cm"], recent_fat(h.get("fats"), monday))[0]
                if goal is None or kg > goal:
                    offset = correct(p["name"], p, h["weights"], offsets, monday)
            t = target(p, h, monday, offset)
        except KeyError as e:
            problems.append(f"{p['name']}'s targets need their {e.args[0].replace('_', ' ')} in the household text")
            continue
        if t:
            out[p["name"]] = dict(zip(("kcal", "protein", "floor", "why"), t), child=age < 4,
                                  milk=bool(p.get("breastfeeding")), variety=p.get("variety") or [])
            if len(raw) > len(h["weights"]):
                out[p["name"]]["why"] += f", ignored {len(raw) - len(h['weights'])} weigh-ins far from the rest"
    put(con, "offsets", offsets)
    return out, problems


def jumps(con, monday, targets, people):
    """Targets that moved over 200 kcal since last week with no planned reason (a diet starting, a trend
    correction, a goal reached): a misread household text or a wrong weigh-in looks like this."""
    before = get(con, "week:" + (datetime.date.fromisoformat(monday) - datetime.timedelta(days=7)).isoformat()) or {}
    old = {p["name"]: p["kcal"] for p in before.get("people") or []}
    out = []
    for p in people:
        t = targets.get(p["name"])
        if not t or p["name"] not in old or abs(t["kcal"] - old[p["name"]]) <= 200:
            continue
        starts = bool(p.get("diet_from")) and before.get("monday", "") < p["diet_from"] <= monday
        if not (starts or "trend correction" in t["why"] or "reached the goal" in t["why"]):
            out.append(f"Check {p['name']}'s numbers: the target moved from {old[p['name']]:,} to {t['kcal']:,} kcal "
                       f"since last week ({t['why']}).")
    return out


def plan_rows(plan):
    """The plan's meals as (day, meal, dish, batch, who) rows, one for each day."""
    rows = []
    for m in plan.get("meals") or []:
        if isinstance(m, dict) and isinstance(m.get("who"), dict):
            for day in m.get("days") or ([m["day"]] if m.get("day") else []):
                rows.append((str(day), str(m.get("meal") or "").lower(), " ".join(str(m.get("dish") or "").split()),
                             m.get("batch") or None, m["who"]))
    return rows


def norm(text):
    return " ".join(str(text).casefold().split())


def item_info(plan, item):
    info = (plan.get("items") or {}).get(item)
    return info if isinstance(info, dict) else {}


def plan_foods(plan):
    """Every food the plan uses, in order."""
    foods = [i for b in (plan.get("batches") or {}).values() if isinstance(b, dict) for i in b.get("ingredients") or {}]
    foods += [i for *_, who in plan_rows(plan) for v in who.values() if isinstance(v, dict) for i in v]
    return list(dict.fromkeys(foods))


def carried_batch(last, monday):
    """Last week's batch that this Monday eats, with the portions eaten from it last week, or None."""
    if last.get("monday") != (datetime.date.fromisoformat(monday) - datetime.timedelta(days=7)).isoformat():
        return None
    rows = plan_rows(last)
    for _, meal, _, batch, _ in rows:
        if meal == "next monday" and batch in (last.get("batches") or {}):
            eaten = sum(n for _, _, _, b, who in rows if b == batch for q, n in who.items()
                        if q != "Freezer" and isinstance(n, (int, float)))
            return {"id": batch, "batch": last["batches"][batch], "eaten_last_week": round(eaten, 2)}
    return None


def plan_input(con, monday, targets, people, stock, offers, note):
    """What the planner gets: each person's targets, the household, its recipes, the last weeks and the deals."""
    mon = datetime.date.fromisoformat(monday)
    rows = []
    for p in people:
        t = targets.get(p["name"])
        if not t:
            rows.append(f'- {p["name"]}: a baby on milk, not planned')
        elif t["protein"] is None:
            rows.append(f'- {p["name"]}: {t["kcal"]:,} kcal a day, a {"young " if t["child"] else ""}child of '
                        f'{age_on(p["born"], mon)}')
        else:
            rows.append(f'- {p["name"]}: {t["kcal"]:,} kcal and {t["protein"]} g protein a day, never under '
                        f'{t["floor"]:,} kcal' + (", breastfeeding" if t["milk"] else "") + f' ({t["why"]})')
    recent = []
    for n in (3, 2, 1):
        week = get(con, "week:" + (mon - datetime.timedelta(days=7 * n)).isoformat()) or {}
        if week.get("days"):
            recent.append(f'Week of {week["monday"]}: ' + "; ".join(f'{d["day"]} {d["dinner"]}' for d in week["days"]))
    last = get(con, "plan:last") or {}
    carry = carried_batch(last, monday)
    prefs = "\n".join(f"- {p}" for p in preferences(con)) or "(none)"
    saved = recipes(con)
    weekly = "\n".join(f'{n}. {r["name"]}' for n, r in weekly_due(saved, monday).items()) or "(none)"
    return (f"The week of Monday {monday}.\n\nEach person:\n" + "\n".join(rows)
            + f'\n\nThe household: {get(con, "household") or "(not given)"}\n\nPreferences:\n{prefs}\n\n'
            f"Saved recipes, least recently planned first:\n{recipe_lines(saved, budget=40000)}\n\n"
            f"This week's weekly dinners:\n{weekly}\n\n"
            "The last three weeks' dinners:\n" + ("\n".join(recent) or "(none)")
            + "\n\nLast week's plan:\n" + (json.dumps({k: v for k, v in last.items() if k != "monday"},
                                                    ensure_ascii=False) if last else "(none)")
            + "\n\nThe house list:\n" + ("\n".join(f'- {r["item"]}' + (f': {r["amount"]}' if r["amount"] else "")
                                                for r in stock) or "(nothing on it)")
            + "\n\nCarried over from last week: " + (json.dumps(carry, ensure_ascii=False) if carry else "nothing")
            + f"\n\nNote for this week: {note or '(none)'}\n\nAH's bonus deals that week:\n"
            + ("\n".join(offers) or "(none)"))


def look_up(con, items, token):
    """{food: {id, label, sure, price, bonus, until, facts}} from AH, for every food the plan buys or counts."""
    picks = {}
    for item in items:
        try:
            picks[item] = product(con, item, token)
        except (OSError, ValueError, KeyError) as e:
            log(f"matching {item!r} for the meal plan failed: {e}")
            picks[item] = {"id": None, "label": "no match", "sure": False}
    ids = sorted({p["id"] for p in picks.values() if p["id"]})
    now = {h["id"]: h for h in products_by_id(ids)} if ids else {}
    try:
        facts = nutrition(ids)
    except (OSError, ValueError, KeyError) as e:
        log(f"no nutrition from AH: {e}")
        facts = {}
    out = {}
    for item, p in picks.items():
        h = now.get(p["id"]) or {}
        out[item] = {"id": p["id"], "label": h.get("label") or p["label"], "sure": bool(p["sure"]),
                     "price": h.get("price"), "bonus": h.get("bonus"), "until": h.get("until"),
                     "facts": facts.get(p["id"])}
    return out


GRAMS = {"kg": 1000, "kilo": 1000, "gram": 1, "gr": 1, "g": 1, "ml": 1, "cl": 10, "l": 1000}


def pack_grams(label):
    m = re.search(r"\(([\d,.]+)\s*(kg|g|l|ml|cl)\)", label or "")
    if not m:
        return None
    return float(m[1].replace(",", ".")) * GRAMS[m[2]]


def grams(amount):
    """The grams an amount like "310 g" or "1,5 kg in the freezer" starts with; None for "2 portions"."""
    m = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*(" + "|".join(GRAMS) + r")\b", amount or "", re.I)
    return float(m[1].replace(",", ".")) * GRAMS[m[2].lower()] if m else None


def piece_of(plan, item):
    try:
        one, many, grams = item_info(plan, item)["piece"]
        return (str(one), str(many), float(grams)) if float(grams) > 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def kinds(plan, item):
    """What a food counts as for the health rules: what the planner says, and what its Dutch name says."""
    out = {str(k).lower() for k in item_info(plan, item).get("kind") or []}
    out |= {k for k, words in KINDS.items() if re.search(words, item)}
    if re.search(MEAT_FREE, item):
        out -= {"meat", "red", "processed"}
    if out & {"red", "processed"}:
        out.add("meat")
    if out & {"oily fish", "tuna"}:
        out.add("fish")
    return out


def cooks(plan, n, recipe):
    """Whether the plan cooks a saved recipe: one of its recipe cards has its number or its link."""
    url = (recipe["source"] or "").rstrip("/").lower()
    return any(card.get("saved") == n or url and url == str(card.get("url") or "").rstrip("/").lower()
               for card in plan.get("recipes") or []
               if isinstance(card, dict) and card.get("batch") in (plan.get("batches") or {}))


def check(plan, look, targets, stock, weekly=None):
    """The week checked as a dietitian would: what each person eats a day against their targets, the health
    rules, the weekly dinners it should cook ({number: recipe}), and the AH shopping list with packs and cost. Each
    problem says what to fix."""
    problems = {}  # a dict keeps them in order, once each
    batches = {b: s for b, s in (plan.get("batches") or {}).items() if isinstance(s, dict)}
    pantry = {str(i) for i in plan.get("pantry") or []}

    def per100(item):
        facts = (look.get(item) or {}).get("facts") or {}
        kcal = re.search(r"([\d.]+)\s*kcal", facts.get("energy") or "")
        kj = re.search(r"([\d.]+)\s*kJ", facts.get("energy") or "")
        if kcal or kj:
            protein = re.search(r"([\d.]+)\s*g", facts.get("protein") or "")
            return float(kcal[1]) if kcal else float(kj[1]) / 4.184, float(protein[1]) if protein else 0.0, "AH"
        try:
            k, p = (float(x) for x in item_info(plan, item)["per100"][:2])
            return k, p, "estimate"
        except (KeyError, TypeError, ValueError):
            problems[f"no nutrition for {item}: give its per100"] = None
            return 0.0, 0.0, "none"

    eaten = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))  # person -> day -> [kcal, protein]
    week = defaultdict(float)  # food -> grams bought for the week
    used = defaultdict(float)  # batch -> portions eaten or set aside
    intake = defaultdict(lambda: defaultdict(float))  # person -> food -> grams eaten this week
    values, portions = {}, {}
    for b, spec in batches.items():
        foods, portions[b] = spec.get("ingredients"), positive(spec.get("portions"))
        if not portions[b] or not isinstance(foods, dict):
            problems[f"batch {b} needs portions and ingredients"] = None
            continue
        k = p = 0.0
        for item, g in foods.items():
            if positive(g) is None:
                problems[f"batch {b}: {item} needs grams"] = None
            g = positive(g) or 0
            if not spec.get("carried"):
                week[item] += g
            kk, pp, _ = per100(item)
            k, p = k + g * kk / 100, p + g * pp / 100
        values[b] = (k / portions[b], p / portions[b])
    for day, meal, dish, batch, who in plan_rows(plan):
        if day not in DAYS:
            problems[f"{meal} on {day!r}: days are Mon to Sun"] = None
            continue
        for person, share in who.items():
            if person not in targets and person != "Freezer":
                problems[f"{day} {meal}: {person} isn't someone to plan for"] = None
            elif batch:
                if batch not in values or not isinstance(share, (int, float)) or share <= 0:
                    problems[f"{day} {meal}: give portions of a known batch, not {batch!r}"] = None
                    continue
                used[batch] += share
                if person != "Freezer":
                    k, p = values[batch]
                    eaten[person][day][0] += share * k
                    eaten[person][day][1] += share * p
                    for item, g in batches[batch]["ingredients"].items():
                        intake[person][item] += (positive(g) or 0) * share / portions[batch]
            elif isinstance(share, dict) and person != "Freezer":
                for item, g in share.items():
                    if positive(g) is None:
                        problems[f"{day} {meal}: {person}'s {item} needs grams"] = None
                        continue
                    kk, pp, _ = per100(item)
                    eaten[person][day][0] += positive(g) * kk / 100
                    eaten[person][day][1] += positive(g) * pp / 100
                    week[item] += positive(g)
                    intake[person][item] += positive(g)
            else:
                problems[f"{day} {meal}: {person} needs foods in grams, or portions of a batch"] = None

    named = re.compile(r"\b(" + "|".join(re.escape(n) for n in targets) + r")\b", re.I) if targets else None
    meals_of = defaultdict(list)  # (person, meal, day) -> what they ate
    for day, meal, dish, batch, who in plan_rows(plan):
        if named and named.search(dish):
            problems[f"{day} {meal}: give each person their own row and leave names out of the dish ({dish!r})"] = None
        for person, share in who.items():
            meals_of[(person, meal, day)].append(dish or batch or ", ".join(sorted(share if isinstance(share, dict)
                                                                                   else ())))
    days_of = defaultdict(set)  # (person, meal) -> the different things they ate
    for (person, meal, day), labels in meals_of.items():
        days_of[(person, meal)].add(tuple(sorted(labels)))
    for item, info in (plan.get("items") or {}).items():
        if named and isinstance(info, dict) and named.search(str(info.get("name") or "")):
            problems[f"{item}: its name says who it's for ({info.get('name')!r}); say only what it is"] = None
    for name, t in targets.items():
        for meal, least in (("breakfast", 4), ("lunch", 5)):
            if meal in t.get("variety", ()) and len(days_of[(name, meal)]) < least:
                problems[f"{name}: {len(days_of[(name, meal)])} different {meal}{'es' if meal == 'lunch' else 's'} "
                         f"this week; someone who likes variety at {meal} gets at least {least}"] = None
    for n, recipe in (weekly or {}).items():
        if not cooks(plan, n, recipe):
            problems[f'{recipe["name"]} is a weekly dinner this week: cook it, with saved {n} on its recipe '
                     "card"] = None
    for b in values:
        if abs(used[b] - portions[b]) > 0.05:
            problems[f"batch {b}: {used[b]:.2f} portions eaten or set aside of {portions[b]:g}"] = None
    for name, t in targets.items():
        for d in DAYS:
            k, p = eaten[name][d]
            if t["floor"] and k < t["floor"]:
                problems[f"{name} {d}: {k:.0f} kcal, under the {t['floor']} floor"] = None
            if abs(k - t["kcal"]) > 0.08 * t["kcal"]:
                problems[f"{name} {d}: {k:.0f} kcal vs {t['kcal']}"] = None
            if t["protein"] and p < t["protein"] - 0.5:
                problems[f"{name} {d}: {p:.0f} g protein vs {t['protein']}"] = None

    health = {}
    for name, t in targets.items():
        got = intake[name]
        of = {kind: sum(g for i, g in got.items() if kind in kinds(plan, i))
              for kind in ("meat", "red", "processed", "fish", "tuna", "cheese")}
        plate = 0.5 if t["child"] else 1  # a young child's plate has half their share of the meat
        row = health[name] = dict(of, meat=plate * of["meat"], red=plate * of["red"], cheese=of["cheese"] / 7)
        limit = ({"red": 50, "processed": 0, "tuna": 0} if t["child"] else
                 {"red": 250, "processed": 50, "tuna": 0 if t["milk"] else 250})
        if row["red"] > limit["red"]:
            problems[f"{name}: red meat {row['red']:.0f} g, over {limit['red']}"] = None
        if row["processed"] > limit["processed"]:
            problems[f"{name}: {row['processed']:.0f} g processed meat, over {limit['processed']}"] = None
        if row["tuna"] > limit["tuna"]:
            problems[f"{name}: {row['tuna']:.0f} g of tuna, mackerel, eel, swordfish, shark or pike, over "
                     f"{limit['tuna']}"] = None
        if row["fish"] < 1:
            problems[f"{name}: no fish this week"] = None

    buy = plan.get("buy") if isinstance(plan.get("buy"), dict) else {}
    have = {norm(row["item"]): row for row in stock}
    taken, touched = defaultdict(float), set()  # food -> grams taken from the house list; the rows taken from
    for item, v in (plan.get("from_house") if isinstance(plan.get("from_house"), dict) else {}).items():
        row = have.get(norm(v[1])) if isinstance(v, list) and len(v) == 2 and positive(v[0]) else None
        if row is None:
            problems[f"from_house for {item} is [grams, an item on the house list]"] = None
            continue
        g, most = positive(v[0]), grams(row["amount"])
        if most is not None and g > most + 1:
            problems[f"{row['item']}: the house list has {row['amount']}, not {g:.0f} g"] = None
        taken[item] += g
        touched.add(norm(row["item"]))
    after = plan.get("house_after")
    if not isinstance(after, list) or not all(isinstance(r, dict) and norm(r.get("item") or "") for r in after):
        problems['house_after is a list of {"item", "amount"} rows'] = None
    else:  # the family's rows outlive a plan that doesn't use them
        kept = {norm(r["item"]) for r in after}
        for key, row in have.items():
            if key not in touched and key not in kept:
                problems[f"house_after leaves out {row['item']}, which the week doesn't take from"] = None
    lines, total, used_cost = [], 0.0, 0.0
    for item, g in week.items():
        g -= taken.get(item, 0)
        if item in pantry or item_info(plan, item).get("outside_ah") or g <= 0:
            continue
        info = look.get(item) or {}
        if not info.get("id"):
            problems[f"no AH product for {item}: change its search words"] = None
            continue
        piece, count = piece_of(plan, item), re.search(r"\((\d+)\s*(?:stuks?|st)\b", info.get("label") or "")
        size = pack_grams(info.get("label")) or (piece[2] * (int(count[1]) if count else 1) if piece else None)
        if item in buy:
            try:
                packs, note = max(1, int(buy[item][0])), str(buy[item][1])
            except (TypeError, ValueError, IndexError):
                problems[f"buy for {item} is [packs, note]"] = None
                packs, note = 1, "?"
        elif not size:
            problems[f"no pack size for {item} ({info.get('label')}): give its piece or buy"] = None
            packs, note = 1, "?"
        else:
            packs, note = max(1, math.ceil(g / size - 0.03)), f"{size:.0f} g packs"
        if info.get("price") is None:
            problems[f"no price for {item} ({info.get('label')})"] = None
        cost = (info.get("price") or 0) * packs
        total += cost
        used_cost += cost * (1.0 if item in buy or not size else min(1.0, g / (packs * size)))
        lines.append({"item": item, "grams": g, "packs": packs, "id": info["id"], "label": info.get("label"),
                      "price": info.get("price"), "cost": cost, "note": note, "source": per100(item)[2],
                      "sure": info.get("sure", True), "bonus": info.get("bonus"), "until": info.get("until")})
    return {"eaten": eaten, "week": week, "intake": intake, "batch_values": values, "health": health, "lines": lines,
            "total": total, "used_cost": used_cost, "problems": list(problems), "per100": per100, "taken": dict(taken),
            "pantry": sorted(i for i in week if i in pantry or item_info(plan, i).get("outside_ah"))}


def report(r, targets):
    """The check as the planner reads it: each person's days, the health table, the list and the problems."""
    out = ["Each person per day, kcal / protein g, with the target in brackets:"]
    for name, t in targets.items():
        out.append(f'{name} [{t["kcal"]}/{t["protein"] or "-"}]: ' + ", ".join(
            f'{d} {r["eaten"][name][d][0]:.0f}/{r["eaten"][name][d][1]:.0f}' for d in DAYS))
    out.append("\nHealth, raw grams in the week:")
    for name, h in r["health"].items():
        out.append(f'{name}: meat {h["meat"]:.0f}, red {h["red"]:.0f}, processed {h["processed"]:.0f}, fish '
                   f'{h["fish"]:.0f}, tuna and the like {h["tuna"]:.0f}, cheese {h["cheese"]:.0f} a day')
    out.append("\nShopping, with the AH product picked for each food:")
    for ln in r["lines"]:
        k, p, source = r["per100"](ln["item"])
        out.append(f'{ln["item"]}: {ln["grams"]:.0f} g, {ln["packs"]}x {ln["label"]} at €{ln["price"] or 0:.2f}, '
                   f'{k:.0f} kcal and {p:.1f} g protein per 100 g ({source})'
                   + (f', on offer ({ln["bonus"]})' if ln["bonus"] else "") + ("" if ln["sure"] else ", NOT SURE"))
    for item in r["pantry"]:
        k, p, source = r["per100"](item)
        out.append(f"{item}, at home: {k:.0f} kcal and {p:.1f} g protein per 100 g ({source})")
    out.append(f'Total €{r["total"]:.2f}, of which this week eats about €{r["used_cost"]:.0f}')
    return "\n".join(out) + "\n\nProblems:\n" + ("\n".join(r["problems"]) or "none")


def pieces(plan, item, g):
    """(count, one, many) when g is close to a whole or half number of pieces, like 2 eggs; else None."""
    piece = piece_of(plan, item)
    if not piece:
        return None
    exact = g / piece[2]
    n = round(exact * 2) / 2
    return (n, piece[0], piece[1]) if n and abs(n - exact) <= 0.15 * exact else None


def amount(plan, item, g):
    """An amount as a person reads it: 2 eggs, half a banana, 600 ml."""
    count = pieces(plan, item, g)
    if not count:
        return f"{g:,.0f} {'ml' if item_info(plan, item).get('unit') == 'ml' else 'g'}"
    n, one, many = count
    if n == 0.5:
        return f"half {'an' if one[:1].lower() in 'aeiou' else 'a'} {one}"
    return f"{n:g} {one if n == 1 else many}" if n == int(n) else f"{n:.1f} {many}"


def food(plan, item, g):
    if pieces(plan, item, g):
        return amount(plan, item, g)
    return f"{item_info(plan, item).get('name') or item} {amount(plan, item, g)}"


def and_list(words):
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def offer_ends(plan, lines):
    """When the offer prices on the list end, as sentences."""
    ends = {}
    for ln in lines:
        if ln["bonus"] and ln["until"] and not str(ln["until"]).startswith("2999"):
            ends.setdefault(str(ln["until"])[:10], []).append(item_info(plan, ln["item"]).get("name") or ln["item"])
    out = []
    for until, names in sorted(ends.items()):
        day = datetime.date.fromisoformat(until)
        out.append(f"The offer prices on {and_list(names)} run until {day:%A} {day.day} {day:%B}.")
    return " ".join(out)


def app_week(monday, plan, r, targets, warnings):
    """The checked week as the app's This week view shows it: each day's meals per person, the recipe cards,
    the notes and the shopping list by aisle."""
    rows, people, cook = plan_rows(plan), list(targets), set(plan.get("cook") or [])
    batches = plan["batches"]
    start = datetime.date.fromisoformat(monday)
    order = list(MEAL_ORDER) + [m for m in dict.fromkeys(meal for _, meal, *_ in rows) if m not in MEAL_ORDER]
    dish_of = {b: batches[b].get("dish") or b for b in batches}

    def part(dish, batch, who, person):
        if batch:
            k, p = r["batch_values"][batch]
            return dish_of[batch], who[person] * k, who[person] * p
        foods = {i: positive(g) or 0 for i, g in who[person].items()}
        k = sum(g * r["per100"](i)[0] / 100 for i, g in foods.items())
        p = sum(g * r["per100"](i)[1] / 100 for i, g in foods.items())
        return (f"{dish}: " if dish else "") + ", ".join(food(plan, i, g) for i, g in foods.items()), k, p

    def serve(meal, day, batch, who):
        """How to share out a dish several people eat, so each plate is that person's share of the meal."""
        eaters = {q: who[q] for q in people if q in who}
        if len(eaters) < 2:
            return ""
        pct = {q: round(100 * s / sum(eaters.values())) for q, s in eaters.items()}
        pct[max(pct, key=pct.get)] += 100 - sum(pct.values())
        split = ", ".join(f"{q} {n}%" for q, n in pct.items())
        later = round(100 * (1 - sum(eaters.values()) / positive(batches[batch]["portions"])))
        if meal == "dinner" and day in cook and later >= 5:
            keep = "half" if later == 50 else f"{later}%"
            return f": put {keep} in the fridge for tomorrow, then serve {split} of the rest"
        return f": serve {split}"

    days = []
    for n, code in enumerate(DAYS):
        meals = defaultdict(dict)
        for day, meal, dish, batch, who in rows:
            for person in (q for q in people if day == code and q in who):
                text, k, p = part(dish, batch, who, person)
                if batch and meal == "dinner" and day not in cook:
                    text += " (last night's)"
                if batch:
                    text += serve(meal, day, batch, who)
                old = meals[meal].get(person)
                meals[meal][person] = (old[0] + " + " + text, old[1] + k, old[2] + p) if old else (text, k, p)
        days.append({
            "day": code, "date": str(start + datetime.timedelta(days=n)), "cook": code in cook,
            "dinner": next((dish_of[b] for d, m, _, b, _ in rows if d == code and m == "dinner" and b), ""),
            "meals": [{"meal": meal.capitalize(), "people": [{"name": q, "text": t, "kcal": round(k), "protein": round(p)}
                                                             for q, (t, k, p) in meals[meal].items()]}
                      for meal in order if meals.get(meal)],
            "totals": [{"name": q, "kcal": round(r["eaten"][q][code][0]), "protein": round(r["eaten"][q][code][1])}
                       for q in people]})

    pantry = set(r["pantry"])
    recipes_out = []
    for card in plan.get("recipes") or []:
        b = card.get("batch") if isinstance(card, dict) else None
        if b not in r["batch_values"]:
            continue
        k, p = r["batch_values"][b]
        shares = next(({q: s for q, s in who.items() if q in targets} for _, m, _, bb, who in rows
                       if bb == b and m != "next monday" and any(q in targets for q in who)), {})
        recipes_out.append({key: str(card.get(key) or "") for key in ("day", "title", "url", "by", "changes", "schedule")}
                           | {"ingredients": [food(plan, i, positive(g) or 0) + (" (pantry)" if i in pantry else "")
                                              for i, g in batches[b]["ingredients"].items()],
                              "split": [{"name": q, "kcal": round(s * k), "protein": round(s * p)}
                                        for q, s in shares.items()]})

    rank = {a: n for n, a in enumerate(AISLES)}
    aisles = defaultdict(list)
    for ln in r["lines"]:
        aisles[item_info(plan, ln["item"]).get("aisle") or "Other"].append(
            {"qty": ln["packs"], "label": ln["label"], "price": round(ln["cost"], 2),
             "for": f'{item_info(plan, ln["item"]).get("name") or ln["item"]}, need {amount(plan, ln["item"], ln["grams"])}'})
    return {"monday": monday, "cook": [d for d in DAYS if d in cook],
            "people": [{"name": q, "kcal": t["kcal"], "protein": t["protein"]} for q, t in targets.items()],
            "notes": warnings + [str(n) for n in plan.get("notes") or []], "offers": offer_ends(plan, r["lines"]),
            "from_house": [f"{amount(plan, i, g)} {item_info(plan, i).get('name') or i}"
                           for i, g in r["taken"].items() if g],
            "days": days, "recipes": recipes_out,
            "shopping": [{"aisle": a, "items": aisles[a]} for a in sorted(aisles, key=lambda a: (rank.get(a, 99), a))],
            "pantry": [f"{item_info(plan, i).get('name') or i} ({amount(plan, i, r['week'][i])})" for i in r["pantry"]],
            "total": round(r["total"], 2), "food": round(r["used_cost"])}


def post_week(con, monday, plan, r, targets, data, warnings, stock):
    """Put the week in the app and post its shopping list to Slack with the buttons.

    The house list becomes what the plan leaves, unless the family changed it while the week was planned (stock is
    the list the plan started from); then theirs stays.
    """
    edited = house(con) != stock
    lines = [{"id": ln["id"], "label": ln["label"], "price": ln["price"], "qty": ln["packs"], "guess": not ln["sure"]}
             for ln in r["lines"]]
    cards = [c for c in plan.get("recipes") or [] if isinstance(c, dict)]
    summary = {"monday": monday, "lines": lines, "missing": [],
               "pantry": [item_info(plan, i).get("name") or i for i in r["pantry"]],
               "recipes": [str(c.get("title")) for c in cards if c.get("title")]}
    app = ENV("APP_ORIGIN", "")
    day = "; ".join(f'{n} {t["kcal"]:,} kcal' + (f' and {t["protein"]} g protein' if t["protein"] else "")
                    for n, t in targets.items())
    thread = ("".join(f"{w}\n" for w in warnings)
              + f"A day this week: {day}.\nEvery meal with each person's amounts, the recipes and the list by aisle "
              f"are under This week in {f'<{app}|the app>' if app else 'the app'}.\n*Dinners*\n"
              + "\n".join(f'{d["day"]}: {d["dinner"]}' + ("" if d["cook"] else " (last night's)") for d in data["days"])
              + (f"\nFrom the house, so not on the list: {', '.join(data['from_house'])}" if data["from_house"] else "")
              + ("\nThe house list changed while this week was planned, so it doesn't show what the week uses: "
                 "check it in the app." if edited else "")
              + (f"\n{data['offers']}" if data["offers"] else "")
              + "".join(f'\nWhy {ln["packs"]}× {ln["label"]}: {ln["note"]}' for ln in r["lines"]
                        if ln["packs"] > 1 and isinstance(plan.get("buy"), dict) and ln["item"] in plan["buy"] and ln["note"] not in ("", "?")))
    put(con, "week:" + monday, data)
    posted = slack_call("chat.postMessage", {"text": f"Meal plan for the week of {monday}",
                                             "blocks": plan_blocks(summary), "unfurl_links": False})
    if not posted:
        raise ValueError("Slack didn't take the plan")
    slack(thread, posted["ts"])
    with LOCK:
        put(con, "plan", dict(summary, ts=posted["ts"]))
    for n, saved in enumerate(recipes(con), 1):
        if cooks(plan, n, saved):
            sql(con, "update recipes set used = %s where id = %s", (monday, saved["id"]))
    put(con, "plan:last", dict(plan, monday=monday))
    put(con, "plan:done", monday)
    if not edited:
        put(con, "stock", {"after": monday, "items": item_rows(plan.get("house_after"), 200)})
    con.commit()


def make_plan(con, note=""):
    """Plan next week's meals as the household's dietitian would and post them.

    Each person's targets come from their weigh-ins. The planner model writes the week, every food is matched to an
    AH product and counted from its label, and the check (targets, health rules, packs) goes back to the model until
    the week passes. Then the week goes in the app and its shopping list to Slack.
    """
    monday = plan_week()
    if get(con, "plan:tried") == monday:
        put(con, "plan:retried", monday)
    put(con, "plan:tried", monday)
    put(con, "plan:started", {"week": monday, "at": time.time()})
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
    people = [p for p in (person_facts(p) for p in household_people(con)) if p]
    targets, problems = week_targets(con, datetime.date.fromisoformat(monday), people)
    if problems or not targets:
        raise ValueError("; ".join(problems) or "the household text names nobody to plan for")
    warnings = jumps(con, monday, targets, people)
    stock = house(con)
    weekly = weekly_due(recipes(con), monday)
    turns = [plan_input(con, monday, targets, people, stock, offers, note)]
    plan = r = passed = None
    for _ in range(PLAN_ROUNDS):
        answer = llm(PLAN, turns[-1], tokens=128000, timeout=600, model=PLAN_MODEL, history=turns[:-1], stream=True,
                     effort=PLAN_EFFORT)
        if answer.get("ok") is True and r and not r["problems"]:
            break
        if isinstance(answer.get("meals"), list) and isinstance(answer.get("batches"), dict):
            plan = answer
            foods = [i for i in plan_foods(plan) if not item_info(plan, i).get("outside_ah")]
            r = check(plan, look_up(con, foods, token), targets, stock, weekly)
            if not r["problems"]:
                passed = plan, r
        elif plan is None:
            raise ValueError("the planner sent no plan")
        turns += [json.dumps(answer, ensure_ascii=False), REVIEW + "\n\n" + report(r, targets)]
    if r["problems"]:
        if not passed:  # a later revision can break a week that passed; then the one that passed goes out
            raise ValueError("the plan still had problems after its checks: " + "; ".join(r["problems"][:3]))
        plan, r = passed
    post_week(con, monday, plan, r, targets, app_week(monday, plan, r, targets, warnings), warnings, stock)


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
            where = f" from {urllib.parse.urlsplit(e.url).hostname}" if isinstance(e, urllib.error.HTTPError) else ""
            log(f"meal plan failed{where}: {e!r}")
            slack(f"Making the meal plan failed ({e}{where}). Post `plan` to try again.")
            with connect() as con:  # told, so it isn't tried again by itself
                put(con, "plan:done", plan_week())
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
weekly spaghetti bolognese: repeat that saved recipe as a weekly dinner (weekly spaghetti bolognese off: stop)
household two adults losing weight, a toddler: who the meal plans are for"""
COMMAND = re.compile(r"(search|map|prefer|preferences|unprefer|plan|weekly|household|help)\b\s*(.*)", re.I | re.S)


SENT_USING = re.compile(r"\s*\*?Sent using\*?\s+<@\w+(\|[^>]*)?>\s*$")  # the footer Slack adds to an app's posts


def command(con, text, token=None):
    """The answer to one message in the channel, or None when it isn't a command."""
    found = COMMAND.fullmatch(SENT_USING.sub("", text))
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
    if verb == "weekly":
        return weekly_command(con, rest)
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
        set_weekly(con, new["id"], new["weekly"])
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
        set_weekly(con, rid, new["weekly"])
        return 200, new
    if method == "DELETE":
        sql(con, "delete from recipes where id = %s", (rid,))
        set_weekly(con, rid, False)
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


def house(con):
    """The house list: food the family has beyond the weeks already planned, which each new plan updates."""
    stock = get(con, "stock") or {}
    if "items" in stock:
        return stock["items"]
    return [{"item": i, "amount": f"{g:.0f} g in the freezer"} for i, g in (stock.get("freezer") or {}).items()]


def plan_weeks(con, today=None):
    """The planner's weeks for the app, from kv week:<monday>: the one running today and the next, if planned."""
    today = today or datetime.date.today()
    monday = (today - datetime.timedelta(days=today.weekday())).isoformat()
    rows = sql(con, "select v from kv where k >= %s and k < %s order by k limit 2", ("week:" + monday, "week;"))
    return [json.loads(v) for (v,) in rows.fetchall()]


def dinners(con, today=None):
    """What's for dinner from today on, as far as it's planned: only the dish and whether it's cooked that day."""
    today = today or datetime.date.today()
    return [{"date": d["date"], "dinner": d["dinner"], "cook": bool(d.get("cook"))}
            for week in plan_weeks(con, today) for d in week.get("days") or [] if d["date"] >= today.isoformat()]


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
                return 200, {"weeks": plan_weeks(con), "house": house(con)}, fresh
            if path == "/api/plan" and method == "PUT":
                if not isinstance(data, dict) or not isinstance(data.get("house"), list):
                    raise ValueError('send the house list as {"house": [{"item": ..., "amount": ...}]}')
                put(con, "stock", {"after": (get(con, "stock") or {}).get("after"), "items": item_rows(data["house"], 200)})
                return 200, {"house": house(con)}, fresh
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

    def authorised(self, name="BRIDGE_TOKEN"):
        given = self.headers.get("Authorization", "")
        if given.startswith("Basic "):
            given = base64.b64decode(given[6:]).decode(errors="replace").partition(":")[2]
        else:
            given = given.removeprefix("Bearer ")
        return hmac.compare_digest(given.encode(), ENV(name, "").encode()) and bool(given)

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
        if url.path == "/api/dinners" and self.command == "GET":  # its own token: it opens nothing but this
            if not self.authorised("DINNERS_TOKEN"):
                return self.send(401, {"error": "unauthorised"})
            with connect() as con:
                return self.send(200, {"dinners": dinners(con)})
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
