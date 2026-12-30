# Gezond

Fills your Albert Heijn basket from an Apple Reminders shopping list, and keeps the household's meal plan, recipes
and weigh-ins in a web app. You check out yourself. The bridge's Keychain entry and config folder keep the name auto-heijn.

Three parts:

- **The server** (`server.py`, a container) matches list items to AH products with AH's product search
  and an LLM, adds them to your AH basket through the API behind the AH app, and posts what it added to
  Slack. Every weekend it also posts a meal plan for the coming week.
- **The bridge** (`auto_heijn.py`, a Homebrew service on a Mac) sends the open reminders to the server
  every few minutes and ticks the ones the server put in the basket. Reminders only exist on Apple
  devices, so this part has to run on a Mac.
- **The web app** (`web/`, on Cloudflare Pages) keeps the household's recipes, which the meal plan uses
  first. It installs on a phone's home screen.

Not affiliated with Albert Heijn. AH doesn't document its app API and may change it.

## What it won't do

- Check out or place an order. It only adds items to the basket.
- Add anything while an order is open or a delivery is booked. With a slot booked, AH puts new items in
  that order, which changes what you pay. The items stay on the list until the delivery is done.
- See your AH password. You log in yourself in a browser and paste back the login code; the server keeps
  AH's refresh token.

## Server

```sh
docker run -p 8080:8080 -e BRIDGE_TOKEN=... -e DATABASE_URL=... ghcr.io/calebsargeant/gezond:<version>
```

| Variable | |
|---|---|
| `BRIDGE_TOKEN` | Shared secret the bridge sends. Also the password for the web page (any user name). |
| `DINNERS_TOKEN` | Optional. Bearer token for `GET /api/dinners`: the date and dish of each planned dinner from today on, for a voice assistant. It opens nothing else. |
| `DATABASE_URL` | `postgresql://...`, or a SQLite file path for local runs (default `auto-heijn.db`). |
| `AH_WRITE` | `true` to add to the basket. Default `false`: it reads the basket and reports what it would add. |
| `PUBLIC_URL` | The server's address, used in Slack messages. |
| `LLM_URL`, `LLM_MODEL`, `LLM_API_KEY` | An OpenAI-compatible chat endpoint (`/v1/chat/completions`). |
| `PLAN_MODEL`, `PLAN_EFFORT` | The model on that endpoint that writes the meal plans, and how hard it thinks (default `claude-opus-5-5`, `high`). |
| `SLACK_BOT_TOKEN`, `SLACK_CHANNEL` | Where it posts. The bot needs `chat:write`, `reactions:write` and `channels:history` (`groups:history` for a private channel), and must be in the channel. |
| `SLACK_SIGNING_SECRET` | The Slack app's signing secret, for the meal plan buttons. Slack sends each click to `/slack/interactions`, the app's Interactivity Request URL, so Slack must be able to reach that path. When another service holds the app's Socket Mode connection, it can pass the clicks on to that path instead, signed the same way. |
| `APP_ORIGIN` | The recipes web app's address, such as `https://recipes.example.com`. Passkeys belong to its host. |
| `HOUSEHOLD_EMAILS` | Comma-separated emails that may add a passkey and sign in to the web app. |
| `ACCESS_TEAM_DOMAIN`, `ACCESS_PROXY_AUD`, `ACCESS_PROXY_CLIENT_ID`, `ACCESS_ENROLL_AUD` | Cloudflare Access for the web app: the team domain, the audience tags of the origin and enrol apps, and the client id of the Pages Function's service token. |
| `PORT` | Default `8080`. |

Run it where AH sees a home internet connection. AH's bot protection is stricter with datacenter
addresses. Keep it off the public internet: the web page and API only check `BRIDGE_TOKEN`.

### Log in to AH

Open the server's page in a private window on a computer and follow the steps there. In short: with the
browser's developer tools on the Network tab (Preserve log on), log in on AH's own login page, then copy
the `appie://login-exit?code=...` address from the first `ingelogd.json` response and paste it into the
page within a minute. When AH stops accepting the saved login, Slack asks you to do this again.

## Bridge

```sh
brew install magmamoose/tap/gezond
security add-generic-password -U -s auto-heijn -a bridge-token -w   # paste BRIDGE_TOKEN
```

`~/.config/auto-heijn/config.json`:

```json
{"list": "Shopping List", "server": "https://ah.example.com"}
```

```sh
brew services start gezond
```

The first run makes macOS ask whether `remindctl` may use Reminders: click Allow. The grant belongs to
`remindctl`, not to Python. Reminders sync through iCloud, so run it on a Mac signed in to the Apple
Account that owns the list.

## Use

1. Add items to the list as usual. `2x melk`, `melk x2` and `melk 2x` mean two.
2. Within a few minutes the item is in the AH basket, Slack says so, and the reminder is ticked.
3. Items the server isn't sure about stay open, and Slack lists them with its best guess. Fix one with a
   `map` command in the channel.
4. Check out on ah.nl or in the AH app.

## Slack commands

Post these in the channel. The server reads it whenever the bridge syncs, so the answer, in a thread
under your message, can take a few minutes. Other messages are left alone.

| Post | |
|---|---|
| `search pindakaas` | AH products with their ids. |
| `map pindakaas 220739` | Always use that product for "pindakaas". |
| `map shampoo none` | Not from AH: leave it on the list. |
| `prefer Hellmann's for mayonnaise` | Add a preference. Preferences beat price and health. |
| `preferences` | List the preferences, numbered. |
| `unprefer 1` | Remove preference 1. |
| `weekly spaghetti bolognese` | Repeat that saved recipe as a weekly dinner. `weekly spaghetti bolognese off` stops it, `weekly` lists them. |
| `household two adults losing weight, a toddler` | Who the meal plans are for: the people, their goals, how much they want to cook. `household` shows it. |
| `plan` | Make a meal plan now. `plan more fish` adds a note for this one. |

## How it picks

The server searches AH for each item and has the LLM choose from the results, by these rules in order:

1. It must be the thing on the list. A brand, variety, flavour or size you write is kept.
2. Your preferences win, even over a cheaper or healthier product.
3. Price per kg, litre or piece, counting bonus prices. A bigger pack or a multipack wins when it is
   cheaper per unit.
4. Health, among products at about the same price: a better Nutri-Score (A best, E worst). With equal
   scores, more protein, then fat over carbohydrates, then fewer calories.
5. Something you bought before.

Prices and bonuses change every week, so the server makes a pick again once it is a week old, or when
the preferences change. Products you set with `map` stay.

## Specials

Once per bonus week (Monday to Sunday), Slack lists the products it has matched for your list before
that are on bonus, in a thread with a 🛒 under each. Tap the 🛒 (or add ✅, ✔️ or 👍) and the next run
adds one to the AH basket and marks it ✅. The same checks apply as for the list: nothing is added while
an order is open or a delivery is booked, or while `AH_WRITE` is off. Deals that run longer than two
more weeks, such as standing volume discounts, are left out.

## Meal plans

On Saturday from 09:00 (server time) the server plans the coming week: breakfast, lunch, dinner and snacks for
each person, built around next week's AH bonus deals, which AH shows from Friday. The week goes in the web app's
Meal plan tab, and Slack gets its shopping list.

- Each person's kcal and protein a day come from what `household` says about them (sex, birth date, height,
  weight, goals, weight to lose and from when, breastfeeding) and their weigh-ins: Mifflin-St Jeor times 1.2, so
  training and steps are never eaten back. Losing weight takes up to 1 kg a week off, or 500 kcal and never under
  1,800 while breastfeeding. A goal reached means eating to stay there, and the weigh-in trend corrects a target
  by 150 kcal at a time (kv `offsets`). Children get a usual amount for their age; babies on milk are left out.
- The preferences count here too, and beat the household text where they differ. "Sam: the same lunch every day,
  soup" or "Sam: lose 0.75 kg a week" changes that person's days from the next plan on.
- Losing faster than 1 kg a week (0.5 kg while breastfeeding) over three weeks of weigh-ins adds food, whatever the
  pace asked for.
- Weekly dinners are saved recipes that come back: the easy ones for busy nights. Tick **Weekly dinner** on a recipe
  in the app, or post `weekly <name>`. Each week cooks two of them, on weekdays, and with more than two they take
  turns. The other dinners still change from week to week. The check sends a week without its weekly dinners back.
- `PLAN_MODEL` writes the week from the household text, the targets, the saved recipes (least recently planned
  first), the last three weeks, the freezer (kv `stock`) and the deals. Every food is matched to an AH product
  like a list item and counted from AH's nutrition label. The check (each person within 8% of their kcal every
  day, adults at 90% of their protein, red and processed meat, fish, the fish to avoid while breastfeeding, whole
  packs) goes back to the model until the week passes, in at most five rounds. A week that never passes isn't
  posted.
- The post lists the products, each with a ticked box, the packs and the price. Untick what you already have and
  press **Add to AH basket**, which adds them with the same checks as the list: nothing while an order is open or
  a delivery is booked, and nothing while `AH_WRITE` is off. The thread has the dinners and a link to the app.
- A target that moved over 200 kcal since last week with no planned reason is flagged in the thread and in the
  week's notes.
- To stop the Saturday plan, set the kv key `plan:auto` to `"off"`. `plan` still makes one when asked.
- **Make a new plan** replaces it, and so does `plan`. Before Friday, `plan` plans the current week.
  Prices are today's, so the total is an estimate.

## Gezond web app

`web/` is Gezond, the web app: the weekly meal plan, weigh-ins, and the household's recipes for the plan to build on: a name, servings, ingredients with
amounts, steps or a link, and whether it's a weekly dinner. It installs on an iPhone from Safari with Share, Add to Home Screen.
Its Meal plan tab shows the planned week: each day's meals with each person's amounts, the recipes,
notes and the shopping list, and next week's once that is planned.

- It runs on Cloudflare Pages. A Pages Function passes `/api/auth/*`, `/api/recipes*`, `/api/health*`
  and `/api/plan` to the server
  through a Cloudflare Tunnel, behind an Access app that admits only the Function's service token, and
  the server checks the JWT Access adds to each of those requests.
- The Shortcut can also post to `/weigh-in` on another custom domain of the Pages project (never
  `*.pages.dev`), so weigh-ins can have a host of their own. That is the app's `/api/health/weigh-in`.
- Sign-in uses passkeys. Add one once at `/enroll`, which sits behind an Access login, with an email
  from `HOUSEHOLD_EMAILS`. After that the app signs in with Face ID, and a session lasts a year.
- Each recipe is a row in the server's database, so edits from two phones don't overwrite each other.
  The plan sees every recipe; a long book goes to it in short form rather than cut.
- Name ingredients the way you would search for them at AH. The plan matches them like list items.
- `GET /api/plan` returns the weeks a planner saved in kv `week:<Monday>` (JSON, as the Meal plan tab
  reads it), from the one running today: at most this week and the next.

To set it up:

1. Create the Pages project, `npx wrangler pages project create gezond --production-branch main`,
   and give it a custom domain.
2. In the project's production environment, set `APP_HOST` (the custom domain), `API_ORIGIN` (the
   tunnel's hostname, with `https://`), and `ACCESS_CLIENT_ID` and `ACCESS_CLIENT_SECRET` (the service
   token). Previews get none of these, so they never reach the server.
3. In this repository, set the secrets `CLOUDFLARE_API_TOKEN` (Pages edit) and `CLOUDFLARE_ACCOUNT_ID`
   and the variable `PAGES_DEPLOY` to `true`. Every push to `main` that touches `web/` then deploys.
4. Give the server `APP_ORIGIN`, `HOUSEHOLD_EMAILS` and the `ACCESS_*` variables.

The icons are drawn from `web/public/icons/icon.svg` and `icon-full.svg`; replace the PNGs to change them.

## Weigh-ins

Each adult's scale app writes to Apple Health. A Shortcut on their iPhone sends the newest weigh-in to
`POST /api/health/weigh-in` on the web app's host, so the meal plan can size food from real weights. Health
data can't be read while a phone is locked, so the Shortcut runs when the scale app is closed, right after
weighing.

1. In the web app, open **Weigh-ins from Apple Health**, enter your first name and press **Make a token**. Copy it.
2. In Shortcuts, make a shortcut called "Send weigh-in":
   - **Find Health Samples** where Type is Weight, sorted by Start Date, Latest First, limit 1.
   - **Get Details of Health Sample**: Value. Add two more for Unit and Start Date.
   - **Format Date** on the Start Date: ISO 8601, with time.
   - Optionally **Find Health Samples** where Type is Body Fat Percentage, latest one, and get its Value.
   - Steps, once per device: **Find Health Samples** where Type is Steps, Source is the device, and Start Date
     is in the last 8 days, grouped by Hour. Get each search's Value and Start Date, and **Format Date** the
     Start Date as ISO 8601 with time. Shortcuts' grouped totals add up every device that counted, which the
     Health app doesn't, so the server keeps the larger count for an hour both devices counted and adds up the
     rest. It averages the 7 full days before the weigh-in. (Lists grouped by Day, `steps_7d`, or
     `steps_watch_7d` and `steps_phone_7d` also work, less exactly.) Also the latest Height (Value and Unit) and,
     if you log it, Waist Circumference.
   - **Get Contents of URL**: `https://<weigh-in host>/weigh-in` (or `https://<web app host>/api/health/weigh-in`),
     method POST, header `Authorization: Bearer <your token>`,
     request body JSON with `kg` (the Value), `unit` (the Unit),
     `at` (the formatted date), `steps_hourly` (the Watch's Values, a new line, then the iPhone's) and
     `steps_hours` (their formatted Start Dates in the same order),
     `height` and `height_unit`, and, if you added them, `fat`, `waist` and `waist_unit`. The answer lists the
     days and steps it used, to compare with the Health app.
3. Run it once by hand and allow Health access and the connection.
4. In Automation, add one for when the scale's app **Is Closed**, set to **Run Immediately**, running "Send weigh-in".

Weights land in the `weights` table, one row per person and moment, and the extras (daily steps averaged over the
week, height, waist) in `health`. The page shows each person's latest weigh-in, the change since the one before,
their steps a day, height and waist. A bad extra is dropped without losing the weight. Making a new token retires the old one.

## Run by hand

```sh
gezond --dry-run                              # what the server would add, changes nothing
tail -f "$(brew --prefix)/var/log/gezond.log"
python3 -m unittest                           # tests, from a checkout
```

## Limits

- If AH takes the items but its answer times out, the next run adds them again.
- How long AH keeps a login alive is unknown.

## Roadmap

The goal is a shopping assistant that keeps you on budget and on your health goals. Planned:

- A weekly budget the meal plan has to fit.
- Snack swaps: flag snacks that cost a lot or score badly on health, and suggest a cheaper or healthier
  one.
- Approve in Slack: you approve or drop a few items before anything is ordered.
- Delivery: book a slot and check out once you approve the basket, then post the week's recipes and meal
  plan in the channel. Until this exists, it never checks out.
- Siri: adding by voice already works, since the list is a Reminders list ("add yoghurt to my shopping
  list").
