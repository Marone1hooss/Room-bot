# ARPEJ residence watcher

A small bot that checks the ARPEJ residence list (https://www.arpej.fr/fr/nos-residences/) every 15 minutes
and sends a Telegram message when a residence gets availability: either it was full ("complet") and now has
places available, or it appears for the first time with places available. By default it only watches
Île-de-France. It runs on GitHub Actions and keeps its memory in `state.json`, which the workflow commits back
to this repository.

## Example alert

```
✅ Guy de Maupassant (Bezons): 1 available, from 492 €/month
📍 Work (Archipel Vinci): 3.8 km (~25 min by transit)
📍 Châtelet: 12.5 km (~40 min by transit)
https://www.arpej.fr/fr/residence/etudiant-bezons/
```

(The transit minutes above are illustrative.) Other forms:

```
✅ <name> (<city>): <N> available, price unknown
📍 distance unknown
```

- The first line ends with "price unknown" when the listing shows no price.
- "distance unknown" replaces both distance lines when the residence's coordinates are unknown.
- The `(~NN min by transit)` part appears only when a transit time is known for that line (see
  [Transit time](#optional-transit-time-prim)).
- If the site shows a status the bot does not know (neither "complet" nor "N disponible(s)"), the first
  line becomes `⚠️ <name> (<city>): unrecognised status "<text>" (check the site), from <prix> €/month`.
  It is sent once per residence and wording, so a new kind of status is never silently read as "full".
- Several alerts from the same run are separated by a blank line and packed into as few Telegram messages as
  possible (4096 characters max each). One alert is never split across two messages. Link previews are off.

## How it runs

The workflow `.github/workflows/check.yml`:

- runs at minutes 7, 22, 37 and 52 of every hour, plus on demand (Actions tab → "Check ARPEJ" →
  "Run workflow");
- installs the dependencies and runs `python check_arpej.py` (step "Check residences");
- commits `state.json` back to the repository, as `github-actions[bot]`, only if it changed (step
  "Commit state.json if it changed"). This step also runs when the script failed, so the cache is never lost,
  but not when the run was cancelled;
- never runs twice at the same time (a new run waits for the current one) and stops after 15 minutes.

## Setup

1. **Create the Telegram bot.** In Telegram, open a chat with `@BotFather`, send `/newbot`, pick a display
   name and a username ending in `bot`. BotFather replies with the bot token (looks like `123456789:AAH...`).
   Treat it like a password.
2. **Get the chat id.** Open a chat with your new bot and send it any message (a bot cannot write to you
   first). Then open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser (replace `<TOKEN>`); the
   number after `"chat":{"id":` is the chat id. Do not share that URL: it contains the token.
3. **Add the secrets.** On GitHub, in this repository: **Settings → Secrets and variables → Actions**, tab
   **Secrets**, button **New repository secret**. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, and
   optionally `PRIM_API_KEY`.
4. **Add the variables you want (all optional).** Same page, tab **Variables**, button
   **New repository variable**. See [Settings](#settings).
5. **Run it once by hand.** Actions tab → "Check ARPEJ" → "Run workflow". Open the run, then the step
   "Check residences": it ends with a one-line summary (watched / available / alerts sent). When alerts
   were delivered, the run is followed by an "Update state.json" commit.

The repository ships with every residence's location already cached in `state.json`, so a normal run only
requests the listing page and takes a few seconds. If `state.json` is deleted, the next run fetches every
watched residence page once (about 90 pages, one per second, a couple of minutes).

Expect a burst of alerts on the first run that has the Telegram secrets: every residence that currently has
availability and passes the filters is either new to the bot or has never been delivered, so each one is
alerted once.

## Settings

The workflow passes these to the script as environment variables. An empty value means "not set".

| Name | Where | Required | Meaning | Example |
|---|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Secret | Required to send alerts | Bot token from `@BotFather` | `123456789:AAH...` |
| `TELEGRAM_CHAT_ID` | Secret | Required to send alerts | Chat that receives the alerts | `123456789` |
| `PRIM_API_KEY` | Secret | Optional | Île-de-France Mobilités PRIM API key; enables transit times | (your key) |
| `PRIX_MAX` | Variable | Optional | Maximum rent in €/month; more expensive residences are not alerted | `650` |
| `DISTANCE_MAX_TRAVAIL_KM` | Variable | Optional | Maximum straight-line distance in km from the work point | `15` |
| `FILTRE_VILLES` | Variable | Optional | Comma-separated list of cities to keep (`cergy` also matches Cergy-Pontoise) | `palaiseau, massy` |
| `FILTRE_REGION` | Variable | Optional | Region to watch, as named on the ARPEJ site. Default `Île-de-France`; `*` = all regions | `*` |

Without both Telegram secrets the bot still runs, but only prints the alerts in the log, marked as not sent
(see [Acknowledgement](#acknowledgement-when-an-alert-counts-as-done)).

## How alerts are decided

**Which residences are watched.** Only those of the region in `FILTRE_REGION` (default `Île-de-France`;
compared ignoring case and accents). Residences of other regions are never alerted and their pages are
never fetched.

**What triggers an alert.** For each residence the bot remembers the last availability count it has
acknowledged. A residence is an alert candidate when it has at least one place available now and its
acknowledged count is 0 (it was full) or missing (never seen before). A change from 2 to 5 available is not
an alert; going to 0 and later back above 0 is. A residence that disappears from the watched listing is set
back to 0, so it alerts again if it comes back with places.

**Filters**, applied to the candidates:

- `PRIX_MAX`: drop residences whose price is above it. A residence with no price is kept.
- `DISTANCE_MAX_TRAVAIL_KM`: drop residences farther than this (straight line) from the work point. A
  residence with unknown distance is kept.
- `FILTRE_VILLES`: keep a residence only if its city matches one of the listed names. The comparison ignores
  case, accents, hyphens and extra spaces, and a name matches a city that starts with it as whole words:
  `cergy` matches Cergy and Cergy-Pontoise, `evry` matches Evry-Courcouronnes.

A value that is not a valid number (for `PRIX_MAX` or `DISTANCE_MAX_TRAVAIL_KM`) is ignored with a warning
in the log; the run does not fail.

**Order.** Alerts are sorted by straight-line distance to the work point, closest first; residences with
unknown distance come last.

### Acknowledgement: when an alert counts as done

- A candidate removed by a filter is not alerted and not acknowledged: it stays pending. If you loosen the
  filter later (say `PRIX_MAX` from 500 to 600), the residences that are still available and now pass are
  alerted on the next run. Filters never make the bot forget an opening.
- A candidate that was alerted and accepted by Telegram is acknowledged.
- A candidate that was alerted but not delivered is **not** acknowledged, so the same alert is produced again
  on the next run. "Not delivered" means: the Telegram secrets are missing, the run is a `--dry-run`, or the
  send failed.
- Residences that are not candidates have their current count recorded (for example a residence that
  becomes full is recorded as 0, so its next reopening triggers an alert).
- A `--dry-run` records none of this. It only ever adds cached locations and transit times to `state.json`.

In practice: while the Telegram secrets are missing, every run logs the same "not sent" alerts, and the first
run after you add the secrets sends them (for the residences still available and still passing the filters
at that moment). When a send fails, the run is marked as failed, but `state.json` is still saved and
committed, and the alert is retried on the next run.

### When a run fails

The script stops with an error (run shown as failed in the Actions tab) when:

- the listing page cannot be fetched after 3 tries;
- fewer than 5 residences are found on the page (the site's markup probably changed);
- the availability status of more than half of the watched residences is not recognised (the site's wording
  probably changed; without this check the bot would report "nothing available" forever);
- the region filter matches no residence (the log lists the region names that were found);
- a Telegram send fails (after saving `state.json`, see above);
- only one of `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` is set, for example a misnamed secret. Alerts stay
  pending and are sent once both are set. With neither set, runs succeed and only log the alerts.

GitHub emails you when a scheduled run fails, which is how you find out about any of these.

## Distances

Two reference points are hard-coded in `check_arpej.py`:

| Constant | Label in alerts | Place | Latitude, longitude |
|---|---|---|---|
| `WORK` | Work (Archipel Vinci) | VINCI headquarters "L'Archipel", 1973 boulevard de la Défense, 92000 Nanterre | 48.897125, 2.226636 |
| `CENTER` | Châtelet | Châtelet – Les Halles, Paris 1er | 48.861212, 2.347689 |

Distances are straight-line (as the crow flies, haversine formula), in km, rounded to one decimal. They are
not road or transit distances: for reference, `WORK` to `CENTER` is 9.71 km in a straight line.

To use other reference points, change the two constants `WORK` and `CENTER` in `check_arpej.py`. The labels
"Work (Archipel Vinci)" and "Châtelet" are part of the message text, so update them too. Transit times
already cached in `state.json` were computed for the old points: remove the `transit` entries (see
[state.json](#statejson)) so they are fetched again.

**Where a residence's coordinates come from.** The first time a watched residence is seen, the bot opens its
page on arpej.fr (at most one request per second) and takes the coordinates from the page's structured data
(the residence itself, not ARPEJ's head office in Vincennes, which is also on the page). If there are none,
it looks up the residence's postal address with the French government address service
(api-adresse.data.gouv.fr, with data.geopf.fr as fallback). Coordinates outside metropolitan France are
rejected. If nothing usable is found, the residence shows "distance unknown" from then on. A page that is
not a residence page at all (maintenance or anti-bot placeholder) is treated like a network error and
retried, 3 attempts in total.

### Optional: transit time (PRIM)

With the secret `PRIM_API_KEY` set, each distance line also gets `(~NN min by transit)`: the shortest public
transport journey from the residence to that point, leaving at 08:30 on the next weekday (Monday to Friday,
so the result does not depend on the time the bot runs). It uses the Île-de-France Mobilités journey planner
(Navitia) on PRIM, so it only covers Île-de-France.

- Get a free key: create an account on https://prim.iledefrance-mobilites.fr and generate an API token in
  your account (if the site asks, subscribe to the journey-planner API in its catalogue first).
- To save quota, transit times are fetched only for residences about to be alerted, then cached in
  `state.json` for each residence and destination and never requested again.
- If a request fails (error, timeout, no journey found), the alert is sent without the transit part and
  nothing is cached. The bot also stops asking PRIM for the rest of that run, so a slow or broken PRIM
  delays the alerts by 10 seconds at most. Transit times never block an alert.

## state.json

The bot's memory between runs, committed by the workflow. For each residence, under `residences` and keyed by
the last part of its URL (for example `etudiant-bezons`):

- name, city, URL and price;
- `disponibles`: the last acknowledged availability count (see [Acknowledgement](#acknowledgement-when-an-alert-counts-as-done)).
  A residence with no `disponibles` field has an alert pending;
- `statut_inconnu`: an unrecognised status text that has already been announced, when there is one;
- `geo`: the geolocation result (status, source, latitude, longitude, address, postal code, number of
  attempts);
- `transit`: cached transit times in minutes to the work point and to Châtelet, when known.

Good to know:

- Each residence page is fetched only once. Once every watched residence is cached, a normal run only
  requests the listing page from arpej.fr. A residence whose page could not be fetched because of a
  network error is retried on later runs, 3 attempts in total.
- The file contains no timestamps: a run where nothing happened leaves it byte-identical, so the workflow
  only commits when something actually changed.
- Residences that disappear from the listing stay in the file (their location stays cached).
- If the file is missing or not valid JSON, the bot starts from empty (and says so in the log). That means every page
  is fetched again and every residence currently available is alerted again. Keep the JSON valid when you
  edit it by hand.

**Forcing a new geolocation.** Delete that residence's entry from `residences` (for example with GitHub's
web editor) and commit; the next run fetches its page again. To redo every residence, delete `state.json`.
Either way, this also forgets the acknowledged count, so residences that are available at that moment are
alerted again.

## Running locally and tests

```
pip install -r requirements.txt
python check_arpej.py --dry-run
```

- `--dry-run` never sends anything to Telegram and never records availability, whatever filters are set.
  The only thing it can add to `state.json` is cached locations and transit times.
- `--state PATH` uses another state file instead of `state.json` next to the script, which keeps the
  committed file untouched while you experiment.
- Settings are read from environment variables, e.g. in bash `PRIX_MAX=650 python check_arpej.py --dry-run`,
  in PowerShell `$env:PRIX_MAX = "650"` before the command.
- On Windows, if the emoji in the printed messages cause an encoding error, run Python in UTF-8 mode:
  `python -X utf8 check_arpej.py --dry-run`.

Tests (in `tests/`):

```
pip install pytest
python -m pytest
```

## GitHub limits worth knowing

All from GitHub's documentation (checked December 2026).

- **Scheduled runs can be late or skipped.** The `schedule` trigger can be delayed when GitHub Actions is
  under high load, especially at the start of every hour, and under enough load some queued jobs are
  dropped. That is why this workflow avoids minute 0. Expect the occasional late or missing run.
- **60 days of inactivity.** In a public repository, scheduled workflows are disabled automatically when
  there has been no repository activity for 60 days. If alerts stop, check the Actions tab: select
  "Check ARPEJ" and click "Enable workflow".
- **Actions minutes on a private repository.** On the GitHub Free plan, a private repository draws from
  $12 USD of included compute per month. The standard Linux runner used here (`ubuntu-latest`, 2 cores)
  costs $0.006 per minute, so that is 12 / 0.006 = **2,000 minutes** per month. Each job is billed rounded up
  to the next whole minute, so a normal run, though short, counts as at least 1 minute. At 1 minute per run:
  - 4 runs per hour × 24 = 96 runs per day;
  - 96 × 30 = **2,880 minutes** in a 30-day month (96 × 31 = 2,976 in a 31-day month);
  - that is more than the 2,000 included: they run out after 2,000 / 96 ≈ 20.8 days.

  Without a payment method on file, Actions usage is blocked once the included amount is used, until it
  resets at the start of the next billing cycle. With one, the extra minutes are billed, within any budget
  you have set (880 to 976 minutes × $0.006 ≈ $5.28 to $5.86 per month). Ways around it: run every
  30 minutes instead (cron `"7,37 * * * *"`: 48 × 31 = 1,488 minutes, which fits), or make the repository
  public.
- **Public repositories are not billed** for standard GitHub-hosted runners. The secrets stay secret, but the
  code and `state.json` become public, and the 60-day inactivity rule above applies.
