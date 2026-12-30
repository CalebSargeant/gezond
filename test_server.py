import datetime
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

import server

HITS = {"melk": [{"id": 1525, "label": "AH Halfvolle melk (1 l)"}],
        "kaas": [{"id": 3, "label": "AH Jong belegen kaas (1 kg)"}]}


class Sync(unittest.TestCase):
    def setUp(self):
        self.lines, self.puts, self.posts, self.booking = {1525: 1}, [], [], ""
        patches = [
            mock.patch.object(server, "DATABASE_URL", os.path.join(tempfile.mkdtemp(), "test.db")),
            mock.patch.object(server, "WRITE", True),
            mock.patch.object(server, "search", side_effect=lambda query, token=None: HITS.get(query, [])),
            mock.patch.object(server, "llm", side_effect=lambda system, prompt: (
                {"pick": 1, "sure": True} if "\n1. " in prompt else {"pick": None, "sure": False})),
            mock.patch.object(server, "slack", side_effect=self.posts.append),
            mock.patch.object(server, "user_token", return_value="token"),
            mock.patch.object(server, "basket", side_effect=lambda token: ({}, dict(self.lines))),
            mock.patch.object(server, "add_items", side_effect=self.add_items),
            mock.patch.object(server, "booked", side_effect=lambda token, raw: self.booking),
            mock.patch.object(server, "nutrition", return_value={}),
            mock.patch.object(server, "offer_specials"),
            mock.patch.object(server, "accepted_specials", return_value=[]),
            mock.patch.object(server, "commands"),
            mock.patch.object(server, "plan_due", return_value=False),
            mock.patch.object(server, "log"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        with server.connect() as con:
            for statement in server.SCHEMA:
                server.sql(con, statement)
            con.commit()
        self.items = [{"id": "A", "title": "2x melk"}, {"id": "B", "title": "kaas"}, {"id": "C", "title": "iets raars"}]

    def add_items(self, token, quantities):
        self.puts.append(dict(quantities))
        for pid, qty in quantities.items():
            self.lines[pid] = self.lines.get(pid, 0) + qty

    def test_adds_on_top_of_the_basket_and_ticks_what_landed(self):
        complete, _ = server.sync(self.items)
        self.assertEqual(self.puts, [{1525: 2, 3: 1}])
        self.assertCountEqual(complete, ["A", "B"])
        self.assertIn("Added to the AH basket", self.posts[-1])
        self.assertTrue(any("iets raars" in p for p in self.posts))

    def test_a_second_sync_ticks_again_without_adding_again(self):
        server.sync(self.items)
        posts = len(self.posts)
        complete, _ = server.sync(self.items)
        self.assertEqual(len(self.puts), 1)
        self.assertCountEqual(complete, ["A", "B"])
        self.assertEqual(len(self.posts), posts)  # nothing new to say, unsure items were told once

    def test_items_ah_didnt_take_stay_open(self):
        with mock.patch.object(server, "add_items", side_effect=lambda token, q: self.lines.update({3: 1})):
            complete, _ = server.sync(self.items)
        self.assertEqual(complete, ["B"])
        self.assertIn("didn't take", self.posts[-1])

    def test_booked_delivery_adds_nothing_and_says_so_once(self):
        self.booking = "a delivery is booked for 12 Nov"
        for _ in range(2):
            complete, _ = server.sync(self.items)
            self.assertEqual(complete, [])
        self.assertEqual(self.puts, [])
        self.assertEqual(sum("booked" in p for p in self.posts), 1)

    def test_logged_out_asks_for_a_login_once(self):
        with mock.patch.object(server, "user_token", side_effect=server.LoggedOut("not logged in")):
            for _ in range(2):
                self.assertEqual(server.sync(self.items)[0], [])
        self.assertEqual(sum("/login" in p for p in self.posts), 1)

    def test_read_only_mode_adds_nothing(self):
        with mock.patch.object(server, "WRITE", False):
            complete, _ = server.sync(self.items)
        self.assertEqual((complete, self.puts), ([], []))
        self.assertTrue(any(p.startswith("Read-only") for p in self.posts))

    def test_dry_run_changes_nothing(self):
        complete, notes = server.sync(self.items, dry_run=True)
        self.assertEqual((complete, self.puts, self.posts), ([], [], []))
        self.assertIn("would add", notes[-1])

    def test_a_weekend_sync_starts_the_meal_plan(self):
        with mock.patch.object(server, "plan_due", return_value=True), \
                mock.patch.object(server, "start_plan") as start:
            server.sync(self.items, dry_run=True)
            start.assert_not_called()
            server.sync(self.items)
        start.assert_called_once_with()

    def test_not_from_ah_items_are_left_alone(self):
        with server.connect() as con:
            server.set_mapping(con, "iets raars", None)
        server.sync(self.items)
        self.assertFalse(any("iets raars" in p for p in self.posts))


def fresh_db(test):
    patch = mock.patch.object(server, "DATABASE_URL", os.path.join(tempfile.mkdtemp(), "test.db"))
    patch.start()
    test.addCleanup(patch.stop)
    con = server.connect().thing
    test.addCleanup(con.close)
    for statement in server.SCHEMA:
        server.sql(con, statement)
    return con


class Picks(unittest.TestCase):
    def setUp(self):
        self.con, self.prompts = fresh_db(self), []
        hits = [{"id": 1, "label": "Hellmann's Mayonaise (430 ml)", "price": 3.49, "bonus": "2e halve prijs",
                 "nutriscore": "E", "bought": True},
                {"id": 2, "label": "AH Mayonaise (500 ml)", "price": 1.99, "nutriscore": "E"}]
        for patch in (mock.patch.object(server, "search", return_value=hits),
                      mock.patch.object(server, "nutrition", return_value={2: {"protein": "1.0 g", "fat": "78.0 g"}}),
                      mock.patch.object(server, "llm", side_effect=lambda system, prompt: (
                          self.prompts.append(prompt) or {"pick": 1, "sure": True})),
                      mock.patch.object(server, "log")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_prompt_carries_preferences_price_bonus_and_nutrition(self):
        server.preferences(self.con, add="Hellmann's   for mayonnaise")
        self.assertEqual(server.product(self.con, "mayo")["id"], 1)
        for text in ("- Hellmann's for mayonnaise", "€3.49 on bonus (2e halve prijs)", "Nutri-Score E",
                     "protein 1.0 g, fat 78.0 g", "bought before"):
            self.assertIn(text, self.prompts[-1])

    def test_a_new_preference_redoes_llm_picks_but_keeps_maps(self):
        server.save_product(self.con, "ketchup", 9, "Heinz", True, "manual")
        for _ in range(2):
            server.product(self.con, "mayo")
            server.product(self.con, "ketchup")
        self.assertEqual(len(self.prompts), 1)
        server.preferences(self.con, add="Heinz for ketchup")
        server.product(self.con, "mayo")
        self.assertEqual(server.product(self.con, "ketchup")["id"], 9)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(server.preferences(self.con, remove=1), [])
        with self.assertRaises(ValueError):
            server.preferences(self.con, remove=1)


class Commands(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db(self)
        self.replies, self.history = [], []
        hits = [{"id": 220739, "label": "Calvé Pindakaas (350 g)"}]
        for patch in (mock.patch.object(server, "slack", side_effect=self.reply),
                      mock.patch.object(server, "slack_call", side_effect=self.history_since),
                      mock.patch.object(server, "search", return_value=hits),
                      mock.patch.object(server, "lookup", return_value=hits[0]["label"])):
            patch.start()
            self.addCleanup(patch.stop)

    def reply(self, text, thread=None):
        self.replies.append((text, thread))

    def history_since(self, method, body=None, query=None):
        return {"ok": True, "messages": [m for m in self.history if float(m["ts"]) > float(query["oldest"])]}

    def test_commands_in_the_channel_are_answered_in_their_thread(self):
        server.commands(self.con)  # the first run only notes where to start
        now = time.time()
        texts = ["Map pindakaas 220739", "map shampoo none", "search pindakaas", "prefer M&amp;M's for chocolate",
                 "unprefer 5", "what's for dinner?"]
        self.history = [{"ts": f"{now + n + 1:.6f}", "user": "UPERSON", "text": t} for n, t in enumerate(texts)]
        self.history.append({"ts": f"{now + 9:.6f}", "user": "UBOT", "bot_id": "B1", "text": "map melk 1"})
        server.commands(self.con)
        server.commands(self.con)  # nothing is answered twice
        self.assertEqual([thread for _, thread in self.replies], [m["ts"] for m in self.history[:5]])
        answers = [text for text, _ in self.replies]
        self.assertEqual(answers[:4], ["pindakaas: Calvé Pindakaas (350 g)", "shampoo: not from AH",
                                       "220739 Calvé Pindakaas (350 g)", "1. M&M's for chocolate"])
        self.assertIn("no preference 5", answers[4])
        self.assertEqual(server.product(self.con, "pindakaas")["id"], 220739)

    def test_household_and_plan(self):
        self.assertIn("Not set", server.command(self.con, "household"))
        self.assertEqual(server.command(self.con, "Household two adults,\n a toddler"), "two adults, a toddler")
        self.assertEqual(server.command(self.con, "household"), "two adults, a toddler")
        footer = "\n*Sent using* <@U0AEMR9CCAF|Claude>"
        self.assertEqual(server.command(self.con, "prefer full fat yoghurt" + footer), "1. full fat yoghurt")
        self.assertEqual(server.command(self.con, "unprefer 1" + footer), "No preferences yet.")
        with mock.patch.object(server, "start_plan", side_effect=[True, False]) as start:
            self.assertIn("few minutes", server.command(self.con, "plan more fish"))
            self.assertIn("on its way", server.command(self.con, "plan"))
        self.assertEqual(start.call_args_list, [mock.call("more fish"), mock.call("")])


    def test_weekly_dinners_from_the_channel(self):
        self.assertIn("No weekly dinners yet", server.command(self.con, "weekly"))
        for name in ("Spaghetti Bolognese", "Chilli Con Carne", "Spaghetti Carbonara"):
            server.recipe_book(self.con, "POST", "", {"name": name, "servings": 4, "steps": "Cook.",
                                                      "ingredients": [{"item": "ui"}]})
        self.assertEqual(server.command(self.con, "weekly bolognese"), "1. Spaghetti Bolognese")
        self.assertEqual(server.command(self.con, "weekly chilli con carne"), "1. Spaghetti Bolognese\n2. Chilli Con Carne")
        self.assertEqual(server.command(self.con, "weekly Bolognese off"), "1. Chilli Con Carne")
        with self.assertRaisesRegex(ValueError, "Spaghetti Bolognese, Spaghetti Carbonara"):
            server.command(self.con, "weekly spaghetti")
        with self.assertRaisesRegex(ValueError, "no saved recipe called lasagne"):
            server.command(self.con, "weekly lasagne")


class Specials(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db(self)
        self.posts, self.calls, self.lines, self.taps = [], [], {}, {}
        soon = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 86400))
        deals = [{"id": 7, "label": "Hellmann's (430 ml)", "price": 1.75, "bonus": "2e halve prijs", "until": soon},
                 {"id": 8, "label": "AH melk (1 l)", "price": 1.05, "bonus": "5% volume voordeel", "until": "2999-12-31"}]
        for patch in (mock.patch.object(server, "WRITE", True),
                      mock.patch.object(server, "slack", side_effect=self.post),
                      mock.patch.object(server, "slack_call", side_effect=self.slack_call),
                      mock.patch.object(server, "bot_user", return_value="UBOT"),
                      mock.patch.object(server, "products_by_id", return_value=deals),
                      mock.patch.object(server, "user_token", return_value="token"),
                      mock.patch.object(server, "basket", side_effect=lambda token: ({}, dict(self.lines))),
                      mock.patch.object(server, "booked", return_value=""),
                      mock.patch.object(server, "add_items", side_effect=lambda token, q: self.lines.update(q)),
                      mock.patch.object(server, "plan_due", return_value=False),
                      mock.patch.object(server, "log")):
            patch.start()
            self.addCleanup(patch.stop)
        server.save_product(self.con, "mayo", 7, "Hellmann's (430 ml)", True, "manual")
        server.save_product(self.con, "melk", 8, "AH melk (1 l)", True, "llm")
        server.save_product(self.con, "iets raars", 9, "AH Iets (1 st)", False, "llm")

    def post(self, text, thread=None):
        self.posts.append((text, thread))
        return f"t{len(self.posts)}"

    def slack_call(self, method, body=None, query=None):
        self.calls.append((method, body))
        replies = [{"ts": ts, "reactions": [{"name": "shopping_trolley", "users": users}]}
                   for ts, users in self.taps.items()]
        return {"ok": True, "messages": replies}

    def test_specials_go_out_once_a_week_and_a_tap_adds_one(self):
        server.sync([])
        server.sync([])
        self.assertCountEqual(server.products_by_id.call_args.args[0], [7, 8])  # not the unsure guess
        self.assertEqual([thread for _, thread in self.posts], [None, "t1"])  # one header, one deal
        self.assertIn(("reactions.add", {"name": "shopping_trolley", "timestamp": "t2"}), self.calls)
        self.taps["t2"] = ["UBOT"]
        server.sync([])
        self.assertEqual(self.lines, {})  # the bot's own 🛒 is not a yes
        self.taps["t2"] = ["UBOT", "UPERSON"]
        server.sync([])
        server.sync([])
        self.assertEqual(self.lines, {7: 1})
        self.assertIn(("reactions.add", {"name": "white_check_mark", "timestamp": "t2"}), self.calls)
        self.assertIn("on bonus: Hellmann's", self.posts[-1][0])


class Llm(unittest.TestCase):
    def test_the_plan_call_answers_without_reasoning(self):
        sent = []
        reply = {"choices": [{"message": {"content": 'Here: {"days": []}'}}]}
        with mock.patch.object(server, "http_json", side_effect=lambda url, body, headers, timeout: sent.append(body)
                               or reply):
            self.assertEqual(server.llm("system", "prompt", tokens=16000, think=False), {"days": []})
            server.llm("system", "prompt")
        self.assertEqual((sent[0]["max_tokens"], sent[0]["reasoning_effort"]), (16000, "none"))
        self.assertNotIn("reasoning_effort", sent[1])


class MealPlan(unittest.TestCase):
    MON = datetime.date(2026, 12, 7)
    SAM = {"name": "Sam", "sex": "male", "born": "1990-05-01", "height_cm": 180, "weight_kg": 110,
           "lose_kg_week": 0.5, "goal_kg": 82, "goal_fat": 15}
    ALEX = {"name": "Alex", "sex": "female", "born": "1991-06-01", "height_cm": 165, "weight_kg": 80, "on_feet": True,
            "lose_kg_week": 0.5, "diet_from": "2026-12-21", "goal_kg": 60, "goal_fat": 22, "breastfeeding": 0.67}
    PICKS = {"kipfilet": {"id": 1, "label": "AH Kipfilet (500 g)", "sure": True},
             "magere kwark": {"id": 2, "label": "AH Magere kwark (1 kg)", "sure": True},
             "zalmfilet": {"id": 3, "label": "AH Zalmfilet (250 g)", "sure": False},
             "eieren": {"id": 4, "label": "AH Scharreleieren (30 stuks)", "sure": True},
             "rundergehakt": {"id": 5, "label": "AH Rundergehakt (500 g)", "sure": True},
             "zeekraal": {"id": None, "label": "no match", "sure": False}}
    TARGETS = {"Sam": {"kcal": 2000, "protein": 150, "floor": 1500, "why": "test", "child": False, "milk": False},
               "Kim": {"kcal": 1000, "protein": None, "floor": None, "why": "age 2", "child": True, "milk": False}}

    def setUp(self):
        self.con = fresh_db(self)
        self.calls, self.posts, self.prompts, self.lines, self.puts, self.answers = [], [], [], {}, [], []
        self.facts = {1: {"energy": "538.0 kJ (128.0 kcal)", "protein": "19.0 g"},
                      2: {"energy": "50.0 kcal (209.0 kJ)", "protein": "9.0 g"}}
        now = [{"id": 1, "label": "AH Kipfilet (500 g)", "price": 4.99, "bonus": "1 EURO KORTING", "until": "2026-12-13"},
               {"id": 2, "label": "AH Magere kwark (1 kg)", "price": 2.49},
               {"id": 3, "label": "AH Zalmfilet (250 g)", "price": 5.49},
               {"id": 4, "label": "AH Scharreleieren (30 stuks)", "price": 6.99},
               {"id": 5, "label": "AH Rundergehakt (500 g)", "price": 5.99}]
        for patch in (mock.patch.object(server, "WRITE", True),
                      mock.patch.object(server, "plan_week", return_value="2026-12-07"),
                      mock.patch.object(server, "deals", return_value=["Vlees: AH Kipfilet: 1 EURO KORTING"]),
                      mock.patch.object(server, "product", side_effect=lambda con, name, token=None: self.PICKS[name]),
                      mock.patch.object(server, "products_by_id", side_effect=lambda ids: [h for h in now
                                                                                          if h["id"] in ids]),
                      mock.patch.object(server, "nutrition", side_effect=lambda ids: {i: self.facts[i] for i in ids
                                                                                     if i in self.facts}),
                      mock.patch.object(server, "llm", side_effect=self.llm),
                      mock.patch.object(server, "slack_call", side_effect=self.slack_call),
                      mock.patch.object(server, "slack", side_effect=self.post),
                      mock.patch.object(server, "user_token", return_value="token"),
                      mock.patch.object(server, "basket", side_effect=lambda token: ({}, dict(self.lines))),
                      mock.patch.object(server, "booked", return_value=""),
                      mock.patch.object(server, "add_items", side_effect=self.add_items),
                      mock.patch.object(server, "commands"),
                      mock.patch.object(server, "offer_specials"),
                      mock.patch.object(server, "accepted_specials", return_value=[]),
                      mock.patch.object(server, "plan_due", return_value=False),
                      mock.patch.object(server, "log")):
            patch.start()
            self.addCleanup(patch.stop)

    def llm(self, system, prompt, **kw):
        self.prompts.append((system, prompt, list(kw.get("history") or ())))
        if system is server.PEOPLE:
            return {"people": [self.SAM, {"name": "Kim", "born": "2024-01-01"}, {"name": "Bo", "born": "2026-10-01"}]}
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def slack_call(self, method, body=None, query=None):
        self.calls.append((method, body))
        return {"ok": True, "ts": "P1"}

    def post(self, text, thread=None):
        self.posts.append((text, thread))

    def add_items(self, token, quantities):
        self.puts.append(dict(quantities))
        for pid, qty in quantities.items():
            self.lines[pid] = self.lines.get(pid, 0) + qty

    @staticmethod
    def week(skip=None, red=0):
        """Sam and Kim: kwark every morning and a chicken stew with salmon every night."""
        stew = {"kipfilet": 13125, "zalmfilet": 50, **({"rundergehakt": red} if red else {})}
        return {"cook": ["Mon"],
                "batches": {"stew": {"dish": "Chicken stew", "portions": 11.2, "carried": False, "ingredients": stew}},
                "recipes": [{"day": "Mon", "batch": "stew", "title": "Chicken Stew", "url": "https://example.com/stew",
                             "by": "Someone", "saved": 1, "changes": "Less salt.", "schedule": "Every night."}],
                "meals": [{"days": [d for d in server.DAYS if d != skip], "meal": "breakfast", "dish": "Kwark",
                           "batch": None, "who": {"Sam": {"magere kwark": 1000}, "Kim": {"magere kwark": 200}}},
                          {"days": list(server.DAYS), "meal": "dinner", "dish": "", "batch": "stew",
                           "who": {"Sam": 1.0, "Kim": 0.6}}],
                "items": {"kipfilet": {"name": "chicken breast", "aisle": "Meat, fish and meat-free", "kind": ["meat"]},
                          "zalmfilet": {"name": "salmon", "aisle": "Meat, fish and meat-free", "per100": [200, 20],
                                        "kind": ["fish", "oily fish"]},
                          "magere kwark": {"name": "quark", "aisle": "Dairy and eggs"},
                          "rundergehakt": {"name": "beef mince", "aisle": "Meat, fish and meat-free",
                                           "per100": [250, 18], "kind": ["meat"]}},
                "pantry": [], "buy": {}, "from_house": {},
                "house_after": [{"item": "kipfilet", "amount": "375 g in the freezer"}],
                "notes": ["Freeze the chicken."]}

    def test_targets_follow_the_weigh_ins_and_never_count_exercise(self):
        mon, cut = self.MON, datetime.date(2026, 12, 21)
        self.assertEqual(server.target(self.SAM, {}, mon, 0)[:3], (1910, 148, 1500))
        self.assertEqual(server.target(self.SAM, {"weights": [[0, 105]], "steps_day": 12000}, mon, 0)[:3],
                         (1850, 148, 1500))
        self.assertEqual(server.target(self.ALEX, {}, mon, 0)[:3], (2280, 128, 1800))  # her diet hasn't started
        self.assertEqual(server.target(self.ALEX, {}, cut, 0)[:3], (1800, 128, 1800))
        self.assertEqual(server.target(self.ALEX, {}, cut, -400)[0], 1800)  # never under the floor
        self.assertEqual(server.target(self.ALEX, {}, cut, 150)[0], 1950)  # losing too fast adds to the floor
        self.assertEqual(server.target(dict(self.ALEX, breastfeeding=0), {}, cut, 0)[:3], (1390, 108, 1200))
        self.assertEqual(server.target({"born": "2024-01-01"}, {}, mon, 0)[:3], (1000, None, None))
        self.assertIsNone(server.target({"born": "2026-10-01"}, {}, mon, 0))

        def fats(*readings):  # one a week before mon, the newest first
            return [[datetime.datetime.combine(mon - datetime.timedelta(days=3 + 7 * n), datetime.time(7),
                                               server.UTC).timestamp(), fat] for n, fat in enumerate(readings)]
        sam = {"weights": [[0, 105]]}
        self.assertEqual(server.target(self.SAM, dict(sam, fats=fats(30, 30, 30)), mon, 0)[1], 156)  # 105 x 0.7 / 0.85
        self.assertEqual(server.target(self.SAM, dict(sam, fats=fats(30)), mon, 0)[1], 148)  # one reading isn't enough
        self.assertEqual(server.target(self.SAM, {"weights": [[0, 81]]}, mon, 0)[0], 2110)  # at the goal: no cut
        self.assertEqual(server.target(self.SAM, {"weights": [[0, 90]], "fats": fats(14, 14, 14)}, mon, 0)[:2],
                         (2220, 164))
        self.assertEqual(round(server.goal_weight(self.ALEX, 52, 165, 40)[0], 1), 50.4)  # never below BMI 18.5

    def test_the_weigh_in_trend_corrects_the_target_once_a_week(self):
        def weekly(start, kgs):
            return [[datetime.datetime.combine(start + datetime.timedelta(weeks=n), datetime.time(7),
                                               server.UTC).timestamp(), kg] for n, kg in enumerate(kgs)]
        slow = weekly(self.MON, [110, 109.9, 109.8, 109.7, 109.6])
        self.assertAlmostEqual(server.trend(slow, self.MON), -0.1)
        self.assertIsNone(server.trend(slow[:3], self.MON))
        offsets = {}
        for week in (datetime.date(2027, 1, 11), datetime.date(2027, 1, 11), datetime.date(2027, 1, 18)):
            self.assertEqual(server.correct("Sam", self.SAM, slow, offsets, week), -150)  # once, then new weigh-ins
        fast = weekly(datetime.date(2026, 12, 21), [80, 79.3, 78.6, 77.9])
        self.assertEqual(server.correct("Alex", self.ALEX, fast, offsets, datetime.date(2027, 1, 18)), 150)
        self.assertEqual(server.correct("Alex", self.ALEX, fast, {}, datetime.date(2026, 12, 14)), 0)  # not yet
        quick = dict(self.SAM, lose_kg_week=0.75)
        for kgs, change in (([110, 109.1, 108.2, 107.3], 0), ([110, 108.8, 107.6, 106.4], 150)):  # 0.9 and 1.2 kg
            self.assertEqual(server.correct("Sam", quick, weekly(self.MON, kgs), {}, datetime.date(2027, 1, 4)), change)
        self.assertEqual(server.plausible(slow + weekly(self.MON, [12.4])), slow)  # a toddler on the scale

    def test_week_targets_use_the_weigh_ins_and_say_what_is_missing(self):
        server.sql(self.con, "insert into weights (person, at, kg) values (%s, %s, %s)", ("sam", 0, 105))
        people = [server.person_facts(p) for p in (self.SAM, {"name": "Kim", "born": "2024-01-01"},
                                                   {"name": "Ann", "born": "1990-01-01"}, {"name": "No date"})]
        self.assertIsNone(people[3])
        targets, problems = server.week_targets(self.con, self.MON, people[:3])
        self.assertEqual({n: (t["kcal"], t["protein"], t["child"]) for n, t in targets.items()},
                         {"Sam": (1850, 148, False), "Kim": (1000, None, True)})
        self.assertEqual(problems, ["Ann's targets need their weight kg in the household text"])
        server.put(self.con, "week:2026-11-30", {"monday": "2026-11-30", "people": [
            {"name": "Sam", "kcal": 2200}, {"name": "Kim", "kcal": 1000}]})
        warnings = server.jumps(self.con, "2026-12-07", targets, people[:2])
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("Check Sam's numbers: the target moved from 2,200 to 1,850 kcal"))

    def test_foods_count_for_the_health_rules_by_their_kind_and_name(self):
        plan = {"items": {"kipgehakt": {"kind": ["meat"]}}}
        self.assertEqual(server.kinds(plan, "kipgehakt"), {"meat"})
        self.assertEqual(server.kinds(plan, "rundergehakt"), {"meat", "red"})
        self.assertEqual(server.kinds(plan, "vegetarisch gehakt"), set())
        self.assertEqual(server.kinds(plan, "hamsterchef pannenkoekjes"), set())
        self.assertEqual(server.kinds(plan, "achterham"), {"meat", "processed"})
        self.assertEqual(server.kinds(plan, "tonijn in water"), {"fish", "tuna"})

    def test_the_check_finds_what_to_fix(self):
        plan = self.week(skip="Tue", red=600)
        plan["meals"] += [{"days": ["Wed"], "meal": "lunch", "dish": "Eggs", "batch": None,
                           "who": {"Sam": {"eieren": 110}, "Bo": {"eieren": 55}}},
                          {"days": ["Thu"], "meal": "snack", "dish": "", "batch": None, "who": {"Sam": {"zeekraal": 50}}}]
        plan["items"] |= {"eieren": {"name": "eggs", "piece": ["egg", "eggs", 55], "per100": [140, 12]},
                          "zeekraal": {"name": "samphire", "per100": [20, 2]}}
        r = server.check(plan, server.look_up(self.con, server.plan_foods(plan), None), self.TARGETS, [])
        for problem in ("Sam Tue: 1643 kcal vs 2000", "Kim Mon: 1086 kcal vs 1000", "Wed lunch: Bo isn't someone",
                        "Sam: red meat 375 g, over 250", "Kim: red meat 112 g, over 50", "no AH product for zeekraal"):
            self.assertTrue(any(p.startswith(problem) for p in r["problems"]), problem)
        self.assertFalse(any(p.startswith("Kim Tue") for p in r["problems"]))  # 986 kcal is within 8%
        self.assertEqual({ln["item"]: ln["packs"] for ln in r["lines"]},
                         {"kipfilet": 27, "zalmfilet": 1, "rundergehakt": 2, "magere kwark": 8, "eieren": 1})
        self.assertEqual(r["lines"][1]["source"], "estimate")  # salmon has no AH label here
        clean = server.check(self.week(), server.look_up(self.con, server.plan_foods(self.week()), None),
                             self.TARGETS, [])
        self.assertEqual(clean["problems"], [])
        self.assertAlmostEqual(clean["eaten"]["Sam"]["Mon"][0], 500 + 16900 / 11.2)

    def test_the_check_wants_full_protein_variety_and_no_names_in_dishes(self):
        plan = self.week()
        plan["meals"][0]["dish"] = "Kwark (Kim: a smaller bowl)"
        plan["items"]["magere kwark"]["name"] = "quark for Kim"
        targets = {"Sam": dict(self.TARGETS["Sam"], protein=320, variety=["breakfast", "lunch"]),
                   "Kim": self.TARGETS["Kim"]}
        r = server.check(plan, server.look_up(self.con, server.plan_foods(plan), None), targets, [])
        for problem in ("Sam Mon: 314 g protein vs 320", "Mon breakfast: give each person their own row",
                        "magere kwark: its name says who it's for", "Sam: 1 different breakfasts this week",
                        "Sam: 0 different lunches this week"):
            self.assertTrue(any(p.startswith(problem) for p in r["problems"]), problem)
        self.assertFalse(any(p.startswith("Kim:") for p in r["problems"]))  # Kim didn't ask for variety
        targets["Sam"]["variety"] = ["lunch"]  # the same breakfast every day, lunches that change
        r = server.check(plan, server.look_up(self.con, server.plan_foods(plan), None), targets, [])
        self.assertFalse(any("different breakfasts" in p for p in r["problems"]))
        self.assertIn("Sam: 0 different lunches this week; someone who likes variety at lunch gets at least 5",
                      r["problems"])
        facts = {"name": "Ann", "born": "1990-01-01"}
        self.assertEqual([server.person_facts(dict(facts, variety=v))["variety"]
                          for v in (["lunch", "dinner"], True, False, None)],
                         [["lunch"], ["breakfast", "lunch"], [], []])

    def test_the_week_takes_what_it_can_from_the_house_list(self):
        house = [{"item": "Kipfilet", "amount": "1 kg in the freezer"}, {"item": "walnoten", "amount": "half a bag"}]
        plan = dict(self.week(), from_house={"kipfilet": [1000, "kipfilet"]},
                    house_after=[{"item": "walnoten", "amount": "half a bag"}])
        look = server.look_up(self.con, server.plan_foods(plan), None)
        r = server.check(plan, look, self.TARGETS, house)
        self.assertEqual((r["problems"], r["taken"]), ([], {"kipfilet": 1000}))
        self.assertEqual({ln["item"]: ln["packs"] for ln in r["lines"]}["kipfilet"], 25)  # 27 without the freezer's
        plan.update(from_house={"kipfilet": [1500, "kipfilet"], "zalmfilet": [50, "zalm"]}, house_after=[])
        self.assertEqual(server.check(plan, look, self.TARGETS, house)["problems"], [
            "Kipfilet: the house list has 1 kg in the freezer, not 1500 g",
            "from_house for zalmfilet is [grams, an item on the house list]",
            "house_after leaves out walnoten, which the week doesn't take from"])
        self.assertEqual([server.grams(a) for a in ("310 g", "1,5 kg in the freezer", "250gr", "half a bag", "")],
                         [310, 1500, 250, None, None])

    def test_a_week_is_planned_checked_fixed_and_posted(self):
        server.put(self.con, "household", "Sam is losing weight. Kim is two and Bo is a baby.")
        server.preferences(self.con, add="Optimel for kwark")
        server.recipe_book(self.con, "POST", "", {"name": "Chicken Stew", "servings": 4, "source":
                                                   "https://example.com/stew", "ingredients": [
                                                       {"item": "kipfilet", "amount": "500 g"}]})
        server.put(self.con, "stock", {"after": "2026-11-30", "freezer": {"rundergehakt": 200}})
        kept = [{"item": "rundergehakt", "amount": "200 g in the freezer"},
                {"item": "kipfilet", "amount": "375 g in the freezer"}]
        self.answers = [self.week(red=600), dict(self.week(), house_after=kept), {"ok": True}]
        server.make_plan(self.con, "more fish")
        plans = [p for p in self.prompts if p[0] is server.PLAN]
        self.assertEqual(len(plans), 3)
        first = plans[0][1]
        for text in ("- Sam: 1,910 kcal and 148 g protein a day, never under 1,500 kcal (110.0 kg",
                     "- Kim: 1,000 kcal a day, a young child of 2", "- Bo: a baby on milk, not planned",
                     "The household: Sam is losing weight.", "- Optimel for kwark",
                     "1. Chicken Stew (serves 4, last planned never): 500 g kipfilet",
                     "The house list:\n- rundergehakt: 200 g in the freezer", "Note for this week: more fish",
                     "Last week's plan:\n(none)",
                     "Vlees: AH Kipfilet: 1 EURO KORTING"):
            self.assertIn(text, first)
        self.assertEqual(plans[1][2], [first, json.dumps(self.week(red=600), ensure_ascii=False)])
        self.assertTrue(plans[1][1].startswith(server.REVIEW))
        self.assertIn("Sam: red meat 375 g, over 250", plans[1][1])
        self.assertIn("house_after leaves out rundergehakt, which the week doesn't take from", plans[1][1])
        self.assertIn("Problems:\nnone", plans[2][1])
        method, body = self.calls[0]
        self.assertEqual(method, "chat.postMessage")
        self.assertIn("3 products, about €162.63", body["blocks"][0]["text"]["text"])
        self.assertEqual([o["text"]["text"] for o in body["blocks"][1]["elements"][0]["options"]],
                         ["27× AH Kipfilet (500 g) €134.73", "1× AH Zalmfilet (250 g)? €5.49",
                          "9× AH Magere kwark (1 kg) €22.41"])
        self.assertEqual([e["action_id"] for e in body["blocks"][-1]["elements"]], ["plan_add", "plan_again"])
        thread = self.posts[0][0]
        self.assertTrue(thread.startswith("A day this week: Sam 1,910 kcal and 148 g protein; Kim 1,000 kcal.\n"))
        self.assertIn("*Dinners*\nMon: Chicken stew\nTue: Chicken stew (last night's)\n", thread)
        self.assertIn("The offer prices on chicken breast run until Sunday 13 December.", thread)
        self.assertNotIn("\nWhy ", thread)  # pack counts the check worked out need no reason
        week = server.get(self.con, "week:2026-12-07")
        meals = {m["meal"]: m["people"] for m in week["days"][1]["meals"]}
        self.assertEqual(meals["Breakfast"][0]["text"], "Kwark: quark 1,000 g")
        self.assertEqual(meals["Dinner"][0]["text"], "Chicken stew (last night's): serve Sam 62%, Kim 38%")
        self.assertEqual(week["days"][0]["meals"][1]["people"][1]["text"],
                         "Chicken stew: put 86% in the fridge for tomorrow, then serve Sam 62%, Kim 38% of the rest")
        self.assertEqual(week["recipes"][0]["split"], [{"name": "Sam", "kcal": 1509, "protein": 224},
                                                       {"name": "Kim", "kcal": 905, "protein": 134}])
        self.assertEqual([a["aisle"] for a in week["shopping"]], ["Meat, fish and meat-free", "Dairy and eggs"])
        self.assertEqual(week["shopping"][0]["items"][0]["for"], "chicken breast, need 13,125 g")
        self.assertEqual((week["notes"], week["people"][0]), (["Freeze the chicken."],
                                                              {"name": "Sam", "kcal": 1910, "protein": 148}))
        self.assertEqual(server.get(self.con, "plan")["ts"], "P1")
        self.assertEqual([r["used"] for r in server.recipes(self.con)], ["2026-12-07"])
        self.assertEqual(server.get(self.con, "stock"), {"after": "2026-12-07", "items": kept})
        self.assertEqual(server.get(self.con, "plan:last")["monday"], "2026-12-07")
        self.assertEqual(server.get(self.con, "people")["from"], "Sam is losing weight. Kim is two and Bo is a baby.")

    def test_an_edit_made_while_planning_keeps_the_familys_house_list(self):
        server.put(self.con, "household", "Sam and Kim")
        self.answers = [self.week(), {"ok": True}]
        soup = [{"item": "soep", "amount": "2 portions in the fridge"}]

        def edit(system, prompt, **kw):
            if system is server.PLAN and not kw.get("history"):
                server.put(self.con, "stock", {"items": soup})
            return self.llm(system, prompt, **kw)
        server.llm.side_effect = edit
        server.make_plan(self.con)
        self.assertEqual(server.house(self.con), soup)
        self.assertIn("The house list changed while this week was planned", self.posts[0][0])

    def test_a_week_that_never_passes_its_checks_is_not_posted(self):
        server.put(self.con, "household", "Sam and Kim")
        self.answers = [self.week(skip="Tue")]
        with self.assertRaisesRegex(ValueError, "still had problems.*Sam Tue"):
            server.make_plan(self.con)
        self.assertEqual(len([p for p in self.prompts if p[0] is server.PLAN]), server.PLAN_ROUNDS)
        self.assertEqual((self.calls, server.get(self.con, "week:2026-12-07")), ([], None))
        self.assertEqual(server.get(self.con, "plan:tried"), "2026-12-07")  # not tried again every minute

    def test_a_week_that_passed_goes_out_when_a_later_revision_breaks_it(self):
        server.put(self.con, "household", "Sam and Kim")
        self.answers = [self.week()] + [self.week(skip="Tue")] * server.PLAN_ROUNDS
        server.make_plan(self.con)
        week = server.get(self.con, "week:2026-12-07")
        self.assertEqual(len([m for m in week["days"][1]["meals"] if m["meal"] == "Breakfast"]), 1)  # Tuesday kept it
        self.assertEqual(self.calls[0][0], "chat.postMessage")

    def test_last_weeks_sunday_batch_is_carried_into_monday(self):
        last = self.week()
        last["batches"]["stew"]["portions"] = 12.8
        last["meals"].append({"days": ["Sun"], "meal": "next monday", "dish": "", "batch": "stew",
                              "who": {"Freezer": 1.6}})
        server.put(self.con, "plan:last", dict(last, monday="2026-11-30"))
        carry = server.carried_batch(server.get(self.con, "plan:last"), "2026-12-07")
        self.assertEqual((carry["id"], carry["eaten_last_week"], carry["batch"]["portions"]), ("stew", 11.2, 12.8))
        self.assertIsNone(server.carried_batch(server.get(self.con, "plan:last"), "2026-12-14"))

    def save(self, name, weekly=False, used="", source="https://example.com/x"):
        made = server.recipe_book(self.con, "POST", "", {
            "name": name, "servings": 4, "source": source, "weekly": weekly,
            "ingredients": [{"item": "ui", "amount": "1"}]})[1]
        server.sql(self.con, "update recipes set used = %s where id = %s", (used, made["id"]))
        return made["id"]

    def test_weekly_dinners_take_turns_two_a_week(self):
        self.save("Fish pie")
        for name, used in (("Spaghetti", "2026-11-30"), ("Chilli", "2026-11-23"), ("Curry", "2026-11-23")):
            self.save(name, weekly=True, used=used)

        def due(monday):
            return [r["name"] for r in server.weekly_due(server.recipes(self.con), monday).values()]
        self.assertEqual(due("2026-12-07"), ["Chilli", "Curry"])
        server.sql(self.con, "update recipes set used = '2026-12-07' where name in ('Chilli', 'Curry')")
        self.assertEqual(due("2026-12-07"), ["Chilli", "Curry"])  # a new plan for the same week keeps them
        self.assertEqual(due("2026-12-14"), ["Spaghetti", "Chilli"])

    def test_the_plan_is_asked_for_the_weekly_dinners_and_checked_for_them(self):
        server.put(self.con, "household", "Sam and Kim")
        self.save("Chicken Stew", weekly=True, source="https://example.com/stew")
        self.answers = [self.week(), {"ok": True}]
        server.make_plan(self.con)
        self.assertIn("This week's weekly dinners:\n1. Chicken Stew\n", self.prompts[1][1])
        plan = self.week()
        look = server.look_up(self.con, server.plan_foods(plan), None)
        due = {2: {"name": "Spaghetti", "source": ""}}
        self.assertEqual(server.check(plan, look, self.TARGETS, [], due)["problems"],
                         ["Spaghetti is a weekly dinner this week: cook it, with saved 2 on its recipe card"])
        plan["recipes"][0]["saved"] = 2
        self.assertEqual(server.check(plan, look, self.TARGETS, [], due)["problems"], [])

    def test_preferences_change_what_is_known_about_people(self):
        server.put(self.con, "household", "Sam and Kim")
        server.household_people(self.con)
        server.preferences(self.con, add="Sam: the same lunch every day")
        server.household_people(self.con)
        server.household_people(self.con)  # nothing changed, so not read again
        asked = [prompt for system, prompt, _ in self.prompts if system is server.PEOPLE]
        self.assertEqual(len(asked), 2)
        self.assertIn("- Sam: the same lunch every day", asked[1])

    def test_a_long_recipe_book_shrinks_instead_of_losing_recipes(self):
        book = [{"name": f"Dish {n}", "servings": 4, "used": "", "ingredients": [
            {"item": f"item {k}", "amount": "100 g"} for k in range(8)]} for n in range(1, 4)]
        lines = server.recipe_lines(book, budget=200).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("100 g item 7"))  # the first fits in full
        self.assertEqual(lines[2], "3. Dish 3 (serves 4, last planned never): item 0, item 1, item 2, item 3, item 4 …")

    def post_a_week(self):
        server.put(self.con, "household", "Sam and Kim")
        self.answers = [self.week(), {"ok": True}]
        server.make_plan(self.con)

    def test_the_button_adds_the_ticked_products_once(self):
        self.post_a_week()
        click = {"type": "block_actions", "user": {"id": "U1"}, "container": {"message_ts": "P1"},
                 "actions": [{"action_id": "plan_add"}], "state": {"values": {
                     "plan-items-0": {"plan_items": {"selected_options": [{"value": "2"}]}}}}}
        server.clicked(click)
        server.clicked(click)
        server.sync([])
        self.assertEqual(self.puts, [{2: 9}])
        self.assertIn(("chat.update", "Approved by <@U1>: 1 of 3 products, about €22.41, go to the AH basket."),
                      [(m, (b or {}).get("text")) for m, b in self.calls])
        self.assertEqual(self.posts[-1], ("Added to the AH basket:\n• meal plan: AH Magere kwark (1 kg) ×9", None))
        self.assertEqual(server.get(self.con, "plan")["todo"], [])

    def test_a_group_slack_sends_no_state_for_stays_ticked(self):
        selected = {"values": {"plan-items-0": {"plan_items": {"selected_options": [{"value": "3"}]}}}}
        self.assertEqual(server.ticked({"lines": list(range(12))}, selected), [3, 10, 11])

    def test_an_old_plans_button_only_says_so(self):
        self.post_a_week()
        server.clicked({"container": {"message_ts": "OLD"}, "actions": [{"action_id": "plan_add"}]})
        self.assertEqual((self.calls[-1][0], self.calls[-1][1]["ts"]), ("chat.update", "OLD"))
        self.assertIn("replaced", self.calls[-1][1]["text"])
        self.assertEqual(self.puts, [])

    def test_one_plan_at_a_time_and_a_failure_is_told(self):
        go = threading.Event()

        def fail(con, note):
            go.wait(2)
            raise ValueError("the planner sent no plan")

        with mock.patch.object(server, "make_plan", side_effect=fail):
            self.assertTrue(server.start_plan())
            self.assertFalse(server.start_plan())
            go.set()
            self.assertTrue(server._planning.acquire(timeout=2))
            server._planning.release()
        self.assertIn("the planner sent no plan", self.posts[-1][0])


class PlanTiming(unittest.TestCase):
    def test_weekend_plans_are_for_next_week_once(self):
        con = fresh_db(self)
        self.assertEqual(server.plan_week(datetime.date(2026, 12, 2)), "2026-11-30")
        self.assertEqual(server.plan_week(datetime.date(2026, 12, 4)), "2026-12-07")  # AH shows next week's bonus
        saturday = datetime.datetime(2026, 12, 5, 10)
        self.assertFalse(server.plan_due(con, saturday.replace(hour=8)))
        self.assertTrue(server.plan_due(con, saturday))
        server.put(con, "plan:tried", "2026-12-07")
        self.assertFalse(server.plan_due(con, saturday + datetime.timedelta(days=1)))
        self.assertFalse(server.plan_due(con, datetime.datetime(2026, 12, 9, 10)))
        server.put(con, "plan:auto", "off")
        self.assertFalse(server.plan_due(con, saturday + datetime.timedelta(days=7)))
        server.put(con, "plan:auto", None)
        self.assertTrue(server.plan_due(con, saturday + datetime.timedelta(days=7)))

    def test_a_plan_cut_off_by_a_restart_gets_one_more_go(self):
        con = fresh_db(self)
        saturday = datetime.datetime(2026, 12, 12, 9, 30)
        server.put(con, "plan:tried", "2026-12-14")
        server.put(con, "plan:started", {"week": "2026-12-14", "at": saturday.timestamp()})
        self.assertFalse(server.plan_due(con, saturday + datetime.timedelta(hours=1)))  # may still be running
        self.assertTrue(server.plan_due(con, saturday + datetime.timedelta(hours=3)))  # it never finished
        server.put(con, "plan:retried", "2026-12-14")
        self.assertFalse(server.plan_due(con, saturday + datetime.timedelta(hours=6)))  # once only
        server.put(con, "plan:retried", None)
        server.put(con, "plan:done", "2026-12-14")
        self.assertFalse(server.plan_due(con, saturday + datetime.timedelta(hours=3)))  # posted, or failed and said so

    def test_deals_come_from_the_bonus_pages_for_that_week(self):
        def section(url, name, kind="NATIONAL"):
            return {"url": url, "description": name, "bonusType": kind}

        meta = {"periods": [
            {"bonusStartDate": "2026-11-30", "bonusEndDate": "2026-12-06", "tabs": []},
            {"bonusStartDate": "2026-12-07", "bonusEndDate": "2026-12-13", "tabs": [{"urlMetadataList": [
                section("s?c=Vlees", "Vlees"), section("s?c=Kaas", "Kaas"), section("s?c=Etos", "Etos", "ETOS")]}]}]}
        entries = [{"bonusGroup": {"segmentDescription": "AH Kipdijfilet", "discountDescription": "1 EURO KORTING"}},
                   {"product": {"title": "AH Rundergehakt 500 gram", "bonusMechanism": "VOOR 4.49",
                                "currentPrice": 4.49}}]

        def fake_ah(path, body=None, token=None, method=None):
            if path.endswith("Kaas"):
                raise urllib.error.HTTPError(path, 404, "gone", {}, None)
            self.assertNotIn("Etos", path)
            return meta if path.endswith("metadata") else {"bonusGroupOrProducts": entries}

        with mock.patch.object(server, "ah", side_effect=fake_ah), \
                mock.patch.object(server, "anon_token", return_value="anon"), mock.patch.object(server, "log"):
            self.assertEqual(server.deals("2026-12-07"), ["Vlees: AH Kipdijfilet: 1 EURO KORTING",
                                                          "Vlees: AH Rundergehakt 500 gram: VOOR 4.49 (€4.49)"])


class Tokens(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(server, "DATABASE_URL", os.path.join(tempfile.mkdtemp(), "test.db"))
        patch.start()
        self.addCleanup(patch.stop)
        self.con = server.connect().thing
        self.addCleanup(self.con.close)
        for statement in server.SCHEMA:
            server.sql(self.con, statement)
        server.put(self.con, "ah_tokens", {"access": "old", "refresh": "r1", "expires": time.time() - 1})

    def test_expired_access_token_is_refreshed_and_saved(self):
        with mock.patch.object(server, "ah", return_value={"access_token": "new", "refresh_token": "r2",
                                                            "expires_in": 600}) as call:
            self.assertEqual(server.user_token(self.con), "new")
        self.assertEqual(call.call_args.args[1], {"clientId": server.CLIENT, "refreshToken": "r1"})
        self.assertEqual(server.get(self.con, "ah_tokens")["refresh"], "r2")

    def test_a_dead_refresh_token_logs_out(self):
        dead = urllib.error.HTTPError("u", 401, "no", {}, None)
        with mock.patch.object(server, "ah", side_effect=dead), self.assertRaises(server.LoggedOut):
            server.user_token(self.con)
        self.assertIsNone(server.get(self.con, "ah_tokens"))


class AnonToken(unittest.TestCase):
    def setUp(self):
        server._anon.update(token="stale", until=time.time() + 3600)
        self.addCleanup(server._anon.update, token="", until=0.0)
        self.sent = []

    def fake_http(self, refuse):
        def call(url, body=None, headers=(), method=None, timeout=30):
            self.sent.append(dict(headers).get("Authorization"))
            if url.endswith("/token/anonymous"):
                return {"access_token": "fresh", "expires_in": 600}
            if dict(headers).get("Authorization") in refuse:
                raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
            return []
        return call

    def test_a_refused_anonymous_token_is_replaced_and_the_call_retried(self):
        with mock.patch.object(server, "http_json", side_effect=self.fake_http({"Bearer stale"})), \
                mock.patch.object(server, "log"):
            self.assertEqual(server.products_by_id([1]), [])
        self.assertEqual(self.sent, ["Bearer stale", None, "Bearer fresh"])
        self.assertEqual(server._anon["token"], "fresh")

    def test_a_second_refusal_is_raised_not_looped(self):
        with mock.patch.object(server, "http_json", side_effect=self.fake_http({"Bearer stale", "Bearer fresh"})), \
                mock.patch.object(server, "log"), self.assertRaises(urllib.error.HTTPError):
            server.products_by_id([1])
        self.assertEqual(len(self.sent), 3)

    def test_a_refused_user_token_is_not_retried(self):
        with mock.patch.object(server, "http_json", side_effect=self.fake_http({"Bearer mine"})), \
                self.assertRaises(urllib.error.HTTPError):
            server.ah("/graphql", {}, "mine")
        self.assertEqual(self.sent, ["Bearer mine"])


class Booked(unittest.TestCase):
    def check(self, basket, active=None, placed=()):
        def fake_ah(path, body=None, token=None, method=None):
            if path.startswith("/mobile-services/order/"):
                if active is None:
                    raise urllib.error.HTTPError(path, 404, "no order", {}, None)
                return active
            return {"data": {"orderFulfillments": {"result": list(placed)}}}
        with mock.patch.object(server, "ah", side_effect=fake_ah):
            return server.booked("token", basket)

    def test_a_plain_basket_is_free(self):
        self.assertEqual(self.check({"itemsInOrder": None, "summary": {"shoppingType": None}}), "")

    def test_any_sign_of_an_order_stops_writes(self):
        self.assertIn("2026-11-12", self.check({"summary": {"deliveryDate": "2026-11-12"}}))
        self.assertIn("REOPENED", self.check({}, active={"id": 9, "state": "REOPENED"}))
        self.assertIn("booked", self.check({}, placed=[{"delivery": {"slot": {"date": "2026-11-12"}}}]))

    def test_an_unexpected_answer_stops_writes(self):
        with mock.patch.object(server, "ah", side_effect=urllib.error.HTTPError("u", 500, "x", {}, None)):
            with self.assertRaises(urllib.error.HTTPError):
                server.booked("token", {})


class LoginCode(unittest.TestCase):
    def test_code_from_what_people_paste(self):
        for pasted in ("appie://login-exit?code=ab-12", " ab-12 ",
                       '{"pageProps":{"__N_REDIRECT":"appie://login-exit?code=ab-12","__N_REDIRECT_STATUS":302}}'):
            self.assertEqual(server.code_from(pasted), "ab-12", pasted)
        self.assertEqual(server.code_from("  "), "")


class Http(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.dict(os.environ, {"BRIDGE_TOKEN": "s3cret"}),
                      mock.patch.object(server, "sync", return_value=(["A"], [])),
                      mock.patch.object(server, "log")):
            patch.start()
            self.addCleanup(patch.stop)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/api/sync"

    def post(self, headers):
        req = urllib.request.Request(self.url, data=b'{"items": []}', headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp)

    def test_api_needs_the_bridge_token(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post({"Authorization": "Bearer wrong"})
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(self.post({"Authorization": "Bearer s3cret"})["complete"], ["A"])

    def test_the_bridge_token_does_not_open_the_web_api(self):
        req = urllib.request.Request(self.url.replace("/api/sync", "/api/recipes"),
                                     headers={"Authorization": "Bearer s3cret"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(caught.exception.code, 401)

    def test_the_dinners_token_opens_the_dinners_and_nothing_else(self):
        def status(path, token):
            req = urllib.request.Request(self.url.replace("/api/sync", path), headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                return e.code, None

        with mock.patch.object(server, "connect", return_value=mock.MagicMock()), \
                mock.patch.object(server, "dinners", return_value=[]):
            self.assertEqual(status("/api/dinners", "")[0], 401)
            with mock.patch.dict(os.environ, {"DINNERS_TOKEN": "supper"}):
                self.assertEqual(status("/api/dinners", "s3cret")[0], 401)
                self.assertEqual(status("/api/dinners", "supper"), (200, {"dinners": []}))
                self.assertEqual([status(path, "supper")[0] for path in ("/", "/api/plan")], [401, 401])

    def test_every_route_the_web_app_uses_reaches_the_web_api(self):
        paths = ["/api/auth/login/options", "/api/recipes", "/api/recipes/7", "/api/health", "/api/health/weigh-in",
                 "/api/plan"]
        with mock.patch.object(server, "web_api", return_value=(200, {"web": True}, [])) as web_api:
            for path in paths:
                with urllib.request.urlopen(self.url.replace("/api/sync", path), timeout=5) as resp:
                    self.assertEqual(json.load(resp), {"web": True}, path)
        self.assertEqual([c.args[1] for c in web_api.call_args_list], paths)

    def test_slack_clicks_need_slacks_signature(self):
        payload = {"actions": [{"action_id": "plan_add"}]}
        body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()

        def click(secret, stamp):
            digest = hmac.new(secret.encode(), f"v0:{stamp}:".encode() + body, "sha256").hexdigest()
            req = urllib.request.Request(self.url.replace("/api/sync", "/slack/interactions"), data=body, headers={
                "X-Slack-Request-Timestamp": str(stamp), "X-Slack-Signature": "v0=" + digest})
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status

        done = threading.Event()
        with mock.patch.dict(os.environ, {"SLACK_SIGNING_SECRET": "shh"}), \
                mock.patch.object(server, "clicked", side_effect=lambda p: done.set()) as clicked:
            for secret, stamp in (("wrong", int(time.time())), ("shh", int(time.time()) - 600)):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    click(secret, stamp)
                self.assertEqual(caught.exception.code, 401)
            self.assertEqual(click("shh", int(time.time())), 200)
            self.assertTrue(done.wait(2))
        clicked.assert_called_once_with(payload)


class ParseItem(unittest.TestCase):
    def test_quantities(self):
        for title, want in [("melk", ("melk", 1)), ("2x melk", ("melk", 2)), ("2 X Melk", ("Melk", 2)),
                            ("melk x3", ("melk", 3)), ("eieren 2x", ("eieren", 2)),
                            ("2 xylitol gum", ("2 xylitol gum", 1)), ("  volkoren   brood ", ("volkoren brood", 1))]:
            self.assertEqual(server.parse_item(title), want, title)


class WebApp(unittest.TestCase):
    ENVIRON = {"APP_ORIGIN": "https://app.example", "HOUSEHOLD_EMAILS": "a@example.com, B@example.com",
               "ACCESS_TEAM_DOMAIN": "team.example", "ACCESS_PROXY_AUD": "proxy", "ACCESS_PROXY_CLIENT_ID": "fn",
               "ACCESS_ENROLL_AUD": "enrol"}

    def setUp(self):
        self.con, self.viewer = fresh_db(self), None
        for patch in (mock.patch.dict(os.environ, self.ENVIRON),
                      mock.patch.object(server, "access_claims", side_effect=self.claims),
                      mock.patch.object(server, "SIGN_INS", server.Limit(10))):
            patch.start()
            self.addCleanup(patch.stop)

    def claims(self, token, audience):
        if (token, audience) == ("proxy-jwt", "proxy"):
            return {"common_name": "fn"}
        return self.viewer if (token, audience) == ("viewer-jwt", "enrol") else None

    def call(self, method, path, body=None, cookie="", origin="https://app.example", proxy="proxy-jwt", **more):
        headers = {"Cf-Access-Jwt-Assertion": proxy, "Origin": origin, "Cookie": cookie, "X-Client-Ip": "1.2.3.4",
                   **{k.replace("_", "-"): v for k, v in more.items()}}
        return server.web_api(method, path, headers, b"" if body is None else json.dumps(body).encode())

    @staticmethod
    def session(headers):
        return next(v for k, v in headers if k == "Set-Cookie").split(";")[0]

    def test_only_the_pages_function_gets_in(self):
        self.assertEqual(self.call("GET", "/api/recipes", proxy="forged")[0], 401)
        self.assertEqual(self.call("POST", "/api/auth/login/options", origin="https://evil.example")[0], 403)
        self.assertEqual(self.call("GET", "/api/recipes")[0], 401)  # through the Function, but not signed in
        cookie = self.session(server.start_session(self.con, "a@example.com"))
        self.assertEqual(self.call("GET", "/api/recipes", cookie=cookie)[:2], (200, []))
        with mock.patch.dict(os.environ, {"HOUSEHOLD_EMAILS": "b@example.com"}):  # left the household
            self.assertEqual(self.call("GET", "/api/recipes", cookie=cookie)[0], 401)

    def test_a_phone_shortcut_sends_weigh_ins_with_its_token(self):
        cookie = self.session(server.start_session(self.con, "a@example.com"))
        self.assertEqual(self.call("POST", "/api/health/token", {"person": "Sam"})[0], 401)  # needs a session
        code, made, _ = self.call("POST", "/api/health/token", {"person": " Sam "}, cookie=cookie)
        self.assertEqual((code, made["person"]), (200, "Sam"))
        when = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).replace(microsecond=0)
        at = when.astimezone(datetime.timezone(datetime.timedelta(hours=1))).isoformat()

        def weigh(body, token=made["token"], **more):  # a Shortcut sends no Origin
            return self.call("POST", "/api/health/weigh-in", body, origin="", Authorization=f"Bearer {token}", **more)
        self.assertEqual(weigh({"kg": 110.4, "at": at}, token="wrong")[0], 401)
        self.assertEqual(weigh({"kg": 110.4, "at": at}, proxy="forged")[0], 401)  # only through the Function
        code, answer, _ = weigh({"kg": 110.4, "at": at, "fat": 31.5})
        self.assertEqual((code, answer["saved"], answer["kg"]), (200, True, 110.4))
        self.assertEqual(answer["got"], {"kg": "110.4", "at": repr(at), "fat": "31.5"})  # what the phone really sent
        self.assertEqual(server.sql(self.con, "select fat from weights").fetchone(), (31.5,))
        self.assertEqual(weigh({"kg": 110.4, "at": at, "fat": 0.302})[0], 200)  # a fraction, as Health may store it
        self.assertEqual(server.sql(self.con, "select fat from weights").fetchone(), (30.2,))
        self.assertEqual(weigh({"kg": "243.4", "unit": "lb", "at": at, "fat": "n/a"})[0], 200)  # replaced; fat dropped
        for bad in ({"kg": "heavy", "at": at}, {"kg": 5, "at": at}, {"kg": 110, "at": at[:19]},
                    {"kg": 110, "at": "1999-01-01T00:00:00+00:00"}, {"kg": 110}, ["kg", 110]):
            self.assertEqual(weigh(bad)[0], 400, bad)
        self.assertEqual(server.sql(self.con, "select person, kg, fat from weights").fetchall(), [("Sam", 110.4, None)])
        earlier = (when - datetime.timedelta(days=7)).isoformat()
        self.assertEqual(weigh({"kg": 111.2, "at": earlier, "fat": 32, "steps_7d": 35000, "height": 1.81,
                                "height_unit": "m"})[0], 200)  # a week before, sent late
        self.assertEqual(weigh({"kg": 110.4, "at": at, "steps_7d": "52500", "height": "182", "height_unit": "cm",
                                "waist": 41, "waist_unit": "in"})[0], 200)
        self.assertEqual(weigh({"kg": 110.4, "at": at, "steps_7d": "lots", "height": 9})[0], 200)  # extras dropped
        code, status, _ = self.call("GET", "/api/health", cookie=cookie)
        self.assertEqual(status, {"people": [{"person": "Sam", "last": when.isoformat(), "kg": 110.4, "fat": None,
                                              "previous_kg": 111.2, "steps": 7500, "height_cm": 182.0,
                                              "waist_cm": 104.1}]})
        self.call("POST", "/api/health/token", {"person": "Sam"}, cookie=cookie)
        self.assertEqual(weigh({"kg": 110, "at": at})[0], 401)  # a new token retires the old one

    def test_weigh_ins_take_numbers_as_a_dutch_phone_writes_them(self):
        self.assertEqual([server.number(v) for v in (80.5, "80,5", "80.5", " 80,50 ")], [80.5] * 4)
        self.assertEqual([server.number(v, whole=True) for v in ("52.345", "52,345", "52345", "1.234.567", 52345.0)],
                         [52345, 52345, 52345, 1234567, 52345])
        for bad in ("1.080,5", "heavy", None):
            with self.assertRaises((TypeError, ValueError)):
                server.number(bad)
        cookie = self.session(server.start_session(self.con, "a@example.com"))
        token = self.call("POST", "/api/health/token", {"person": "Sam"}, cookie=cookie)[1]["token"]
        at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).replace(microsecond=0)
        body = {"kg": "80,5", "at": at.isoformat(), "fat": "0,25", "steps_7d": "52.345", "height": "176,0"}
        self.assertEqual(self.call("POST", "/api/health/weigh-in", body, origin="",
                                   Authorization=f"Bearer {token}")[0], 200)
        self.assertEqual(server.sql(self.con, "select kg, fat from weights").fetchall(), [(80.5, 25.0)])
        self.assertEqual(dict(server.sql(self.con, "select kind, value from health").fetchall()),
                         {"steps_day": 7478, "height_cm": 176.0})
        devices = {**body, "steps_watch_7d": "35.012", "steps_phone_7d": "41.926", "steps_7d": "78.681"}
        self.assertEqual(self.call("POST", "/api/health/weigh-in", devices, origin="",
                                   Authorization=f"Bearer {token}")[0], 200)
        self.assertEqual(server.sql(self.con, "select value from health where kind = 'steps_day'").fetchone(),
                         (5989,))  # the larger device's week, never both added up
        dates = [(at.date() - datetime.timedelta(days=d)).isoformat() for d in range(8, -1, -1)]  # 8 days ago to today
        counts = ["6.426", "6.500", "5.385", "5.667", "7.813", "7.323", "4.808", "4.430", "408"]
        grouped = {**body, "steps_daily": "\n".join(counts + ["3.000"]), "steps_dates": "\n".join(dates + [dates[-2]])}
        code, answer, _ = self.call("POST", "/api/health/weigh-in", grouped, origin="", Authorization=f"Bearer {token}")
        self.assertEqual((code, answer["steps_days"]), (200, dict(zip(dates[1:8], (6500, 5385, 5667, 7813, 7323, 4808,
                                                                                    4430)))))
        self.assertEqual(server.sql(self.con, "select value from health where kind = 'steps_day'").fetchone(),
                         (5989,))  # the 7 full days before the weigh-in; a day sent twice keeps its larger count
        # Each device's hours, the Watch's list then the iPhone's: an hour both counted keeps the larger count, and
        # hours only one device counted (Watch alone, phone alone) both add to the day.
        days = [at.date() - datetime.timedelta(days=d) for d in (3, 2, 1)]
        watch = [(f"{d}T08:00:00+01:00", "1.000") for d in days] + [(f"{d}T09:00:00+01:00", "500") for d in days]
        phone = [(f"{d}T08:00:00+01:00", "800") for d in days] + [(f"{d}T10:00:00+01:00", "700") for d in days]
        hourly = {**body, "steps_hourly": "\n".join(n for _, n in watch + phone),
                  "steps_hours": "\n".join(h for h, _ in watch + phone)}
        code, answer, _ = self.call("POST", "/api/health/weigh-in", hourly, origin="", Authorization=f"Bearer {token}")
        self.assertEqual((code, answer["steps_days"]), (200, {d.isoformat(): 2200 for d in days}))
        self.assertEqual(server.sql(self.con, "select value from health where kind = 'steps_day'").fetchone(),
                         (2200,))
        code, answer, _ = self.call("POST", "/api/health/weigh-in", {**body, "kg": "106\n9"}, origin="",
                                    Authorization=f"Bearer {token}")
        self.assertEqual((code, answer["error"]), (400, "weight isn't a number: got '106\\n9'"))
        self.assertEqual(answer["got"], {"kg": "'106\\n9'", "at": repr(at.isoformat()), "fat": "'0,25'",
                                         "steps_7d": "'52.345'", "height": "'176,0'"})

    def test_the_app_gets_this_week_and_next_from_the_planner(self):
        for monday in ("2026-11-30", "2026-12-07", "2026-12-14", "2026-12-21"):
            server.put(self.con, "week:" + monday, {"monday": monday})
        server.put(self.con, "plan:tried", "2026-12-07")
        self.assertEqual(server.plan_weeks(self.con, datetime.date(2026, 12, 13)),
                         [{"monday": "2026-12-07"}, {"monday": "2026-12-14"}])
        self.assertEqual(server.plan_weeks(self.con, datetime.date(2026, 12, 14)),
                         [{"monday": "2026-12-14"}, {"monday": "2026-12-21"}])
        self.assertEqual(server.plan_weeks(self.con, datetime.date(2027, 1, 4)), [])
        self.assertEqual(self.call("GET", "/api/plan")[0], 401)
        cookie = self.session(server.start_session(self.con, "a@example.com"))
        today = datetime.date.today()
        server.put(self.con, "week:" + (today - datetime.timedelta(days=today.weekday())).isoformat(), {"now": 1})
        code, got, _ = self.call("GET", "/api/plan", cookie=cookie)
        self.assertEqual((code, got), (200, {"weeks": server.plan_weeks(self.con), "house": []}))
        self.assertEqual(got["weeks"][0], {"now": 1})

    def test_dinners_say_the_dish_and_nothing_else(self):
        server.put(self.con, "week:2026-12-07", {"monday": "2026-12-07", "people": [{"name": "Sam", "kcal": 2000}], "days": [
            {"day": "Sat", "date": "2026-12-12", "dinner": "Soup", "cook": True, "meals": []},
            {"day": "Sun", "date": "2026-12-13", "dinner": "Chilli", "cook": True, "meals": [{"dish": "Eggs"}]}]})
        server.put(self.con, "week:2026-12-14", {"monday": "2026-12-14", "days": [
            {"day": "Mon", "date": "2026-12-14", "dinner": "Chilli", "cook": False, "meals": []}]})
        self.assertEqual(server.dinners(self.con, datetime.date(2026, 12, 13)), [
            {"date": "2026-12-13", "dinner": "Chilli", "cook": True}, {"date": "2026-12-14", "dinner": "Chilli", "cook": False}])
        self.assertEqual(server.dinners(self.con, datetime.date(2027, 1, 4)), [])

    def test_the_family_keeps_the_house_list_in_the_app(self):
        cookie = self.session(server.start_session(self.con, "a@example.com"))
        server.put(self.con, "stock", {"after": "2026-12-07", "freezer": {"kipgehakt": 300}})  # before the list
        self.assertEqual(self.call("GET", "/api/plan", cookie=cookie)[1]["house"],
                         [{"item": "kipgehakt", "amount": "300 g in the freezer"}])
        rows = [{"item": "  walnoten ", "amount": " 310  g"}, {"item": " ", "amount": "1"}, "rice"]
        self.assertEqual(self.call("PUT", "/api/plan", {"house": rows}, cookie=cookie)[:2],
                         (200, {"house": [{"item": "walnoten", "amount": "310 g"}]}))
        self.assertEqual(server.get(self.con, "stock"),
                         {"after": "2026-12-07", "items": [{"item": "walnoten", "amount": "310 g"}]})
        self.assertEqual(self.call("PUT", "/api/plan", {"house": "walnoten"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("PUT", "/api/plan", {"house": []}, cookie=cookie, origin="https://evil.example")[0],
                         403)
        self.assertEqual(self.call("PUT", "/api/plan", {"house": []})[0], 401)

    def test_enrol_then_sign_in_with_the_passkey(self):
        self.assertEqual(self.call("POST", "/api/auth/enroll/options", X_Viewer_Assertion="viewer-jwt")[0], 401)
        self.viewer = {"email": "c@example.com"}
        self.assertEqual(self.call("POST", "/api/auth/enroll/options", X_Viewer_Assertion="viewer-jwt")[0], 403)
        self.viewer = {"email": "b@example.com"}
        code, made, _ = self.call("POST", "/api/auth/enroll/options", X_Viewer_Assertion="viewer-jwt")
        self.assertEqual((code, made["options"]["rp"]["id"]), (200, "app.example"))
        registered = mock.Mock(credential_id=b"cred", credential_public_key=b"key", sign_count=0)
        with mock.patch("webauthn.verify_registration_response", return_value=registered):
            code, who, headers = self.call("POST", "/api/auth/register", {"challenge_id": made["challenge_id"],
                                                                          "credential": {"id": "x"}})
            self.assertEqual((code, who), (200, {"email": "b@example.com"}))
            self.assertIn("HttpOnly; SameSite=Strict", headers[0][1])
            self.assertEqual(self.call("POST", "/api/auth/register", {"challenge_id": made["challenge_id"]})[:2],
                             (400, {"error": "challenge expired, start again"}))  # a challenge works once
        cookie = self.session(headers)
        self.assertEqual(self.call("GET", "/api/auth/me", cookie=cookie)[:2], (200, {"email": "b@example.com"}))

        code, asked, _ = self.call("POST", "/api/auth/login/options")
        with mock.patch("webauthn.verify_authentication_response", return_value=mock.Mock(new_sign_count=5)):
            code, who, headers = self.call("POST", "/api/auth/login/verify", {
                "challenge_id": asked["challenge_id"], "credential": {"rawId": "Y3JlZA"}})  # base64url of b"cred"
        self.assertEqual((code, who), (200, {"email": "b@example.com"}))
        self.assertEqual(server.sql(self.con, "select sign_count from passkeys").fetchall(), [(5,)])
        cookie = self.session(headers)
        self.assertEqual(self.call("POST", "/api/auth/logout", cookie=cookie)[0], 204)
        self.assertEqual(self.call("GET", "/api/auth/me", cookie=cookie)[0], 401)

    def test_sign_in_tries_are_limited(self):
        codes = [self.call("POST", "/api/auth/login/options")[0] for _ in range(11)]
        self.assertEqual(codes, [200] * 10 + [429])

    def test_recipes_can_be_added_changed_and_deleted(self):
        cookie = self.session(server.start_session(self.con, "a@example.com"))
        code, made, _ = self.call("POST", "/api/recipes", {
            "name": " Lentil  soup ", "servings": "4", "steps": "Boil.",
            "ingredients": [{"item": "rode linzen", "amount": "250 g"}, {"item": ""}]}, cookie=cookie)
        self.assertEqual((code, made["name"], made["servings"], made["ingredients"]),
                         (201, "Lentil soup", 4, [{"item": "rode linzen", "amount": "250 g"}]))
        self.assertEqual(self.call("PUT", "/api/recipes/" + made["id"], dict(made, servings=6), cookie=cookie)[1],
                         dict(made, servings=6))
        self.assertFalse(made["weekly"])
        self.assertTrue(self.call("PUT", "/api/recipes/" + made["id"], dict(made, weekly=True), cookie=cookie)[1]["weekly"])
        old_app = {k: v for k, v in made.items() if k != "weekly"}  # a phone that hasn't updated yet
        self.assertTrue(self.call("PUT", "/api/recipes/" + made["id"], old_app, cookie=cookie)[1]["weekly"])
        self.assertTrue(self.call("GET", "/api/recipes", cookie=cookie)[1][0]["weekly"])
        for bad in ({"name": "No steps", "servings": 2, "ingredients": [{"item": "ui"}]},
                    {"name": "Bad link", "servings": 2, "ingredients": [{"item": "ui"}], "source": "javascript:x"}):
            self.assertEqual(self.call("POST", "/api/recipes", bad, cookie=cookie)[0], 400)
        self.assertEqual(self.call("DELETE", "/api/recipes/" + made["id"], cookie=cookie)[0], 204)
        self.assertEqual(self.call("GET", "/api/recipes", cookie=cookie)[1], [])


class AccessTokens(unittest.TestCase):
    def test_only_tokens_access_signed_for_the_audience_pass(self):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        client = mock.Mock(**{"get_signing_key_from_jwt.return_value": mock.Mock(key=key.public_key())})

        def token(**claims):
            claims = {"iss": "https://team.example", "aud": "proxy", "exp": time.time() + 60, **claims}
            return jwt.encode(claims, key, algorithm="RS256")

        with mock.patch.dict(os.environ, {"ACCESS_TEAM_DOMAIN": "team.example"}), \
                mock.patch.object(jwt, "PyJWKClient", return_value=client), mock.patch.dict(server._jwks, clear=True):
            self.assertEqual(server.access_claims(token(common_name="fn"), "proxy")["common_name"], "fn")
            for bad in (token(aud="other"), token(iss="https://evil.example"), token(exp=time.time() - 60)):
                self.assertIsNone(server.access_claims(bad, "proxy"))
            self.assertIsNone(server.access_claims("", "proxy"))


if __name__ == "__main__":
    unittest.main()
