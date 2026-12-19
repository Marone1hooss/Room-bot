#!/usr/bin/env python3
"""Watch ARPEJ residences and send a Telegram alert when one gets availability.

Meant to run every 15 minutes (GitHub Actions); the memory between runs is state.json.

    python check_arpej.py [--dry-run] [--state PATH]

Environment: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, PRIM_API_KEY (optional), PRIX_MAX,
DISTANCE_MAX_TRAVAIL_KM, FILTRE_VILLES, FILTRE_REGION (default Île-de-France, "*" = all).
"""

import argparse
import datetime
import json
import math
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

LISTING_URL = "https://www.arpej.fr/fr/nos-residences/"
USER_AGENT = "arpej-watcher/1.0"
TIMEOUT = 20  # seconds, for HTTP requests
PRIM_TIMEOUT = 10  # seconds; transit times are optional and must not hold the alerts back
ARPEJ_INTERVAL = 1.0  # minimum seconds between two requests to arpej.fr
LISTING_TRIES = 3
MAX_GEO_ATTEMPTS = 3
MIN_RESIDENCES = 5
DEFAULT_REGION = "Île-de-France"

WORK = (48.897125, 2.226636)  # VINCI "L'Archipel", 1973 bd de la Défense, Nanterre
CENTER = (48.861212, 2.347689)  # Châtelet – Les Halles, Paris 1er
EARTH_RADIUS_KM = 6371.0088

GEOCODERS = (
    ("api-adresse", "https://api-adresse.data.gouv.fr/search/"),
    ("geopf", "https://data.geopf.fr/geocodage/search"),
)
MIN_GEOCODE_SCORE = 0.5
PRIM_URL = "https://prim.iledefrance-mobilites.fr/marketplace/v2/navitia/journeys"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_LIMIT = 4096
TELEGRAM_PAUSE = 1.0  # seconds between two messages of the same run
TELEGRAM_MAX_WAIT = 30  # longest "retry_after" the bot will wait for, once

# Geo statuses that may be retried (up to MAX_GEO_ATTEMPTS in total).
RETRYABLE = {"erreur_page", "erreur_geocodage"}
RESIDENCE_TYPES = {"ApartmentComplex", "LodgingBusiness", "Residence"}
SMALL_WORDS = {"d", "l", "de", "du", "des", "la", "le", "les", "sur", "sous", "en", "et", "lès", "lez", "au", "aux"}


def log(message):
    print(message, flush=True)


def warn(message):
    print(f"warning: {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- text helpers

def clean(text):
    """Collapse every run of whitespace (NBSP and narrow NBSP included) to one space."""
    return " ".join(text.split())


def match_key(text):
    """Comparison key ignoring case, accents, hyphens and spacing: 'Île-de-France' -> 'ile de france'."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^0-9a-z]+", " ", text).split())


def normalize_city(raw):
    """' JOINVILLE-LE-PONT ' -> 'Joinville-le-Pont'; names already in mixed case are only trimmed."""
    name = clean(raw)
    if name != name.upper():
        return name
    parts = re.split(r"([\s'’-]+)", name.lower())
    for i, part in enumerate(parts):
        is_word = i % 2 == 0
        if is_word and not (i > 0 and part in SMALL_WORDS):
            parts[i] = part[:1].upper() + part[1:]
    return "".join(parts)


# ---------------------------------------------------------------- listing page

_PRIX_RE = re.compile(
    r"(?<!\w)(?:d[eè]s|[aà] partir de) ?(\d{1,3}(?:[ .]\d{3})+|\d+)(?:,\d+)? ?(?:€|eur)",
    re.IGNORECASE,
)


def parse_prix(text):
    """'dès 1 050 €/mois' -> 1050. None when there is no 'dès' / 'à partir de' price."""
    match = _PRIX_RE.search(clean(unicodedata.normalize("NFC", text)))
    if not match:
        return None
    return int(re.sub(r"[ .]", "", match.group(1)))


def parse_status(item, meta):
    """(places available, None) for a known status, (0, raw text) when the wording is unknown.

    The CSS class is the fallback for a reworded "N disponible(s)", and an unknown wording is
    reported instead of being read as "complet": a change on the site must not silently hide
    every opening."""
    dispo = re.search(r"(\d+) disponibles?\b", meta, re.IGNORECASE)
    if dispo:
        return int(dispo.group(1)), None
    available = item.select_one(".residences-index__meta--available")
    if available is not None:
        number = re.search(r"\d+", available.get_text(" "))
        return (int(number.group(0)) if number else 1), None
    if re.search(r"\bcomplet\b", meta, re.IGNORECASE):
        return 0, None
    flagged = item.select('[class*="residences-index__meta--"]')
    text = clean(flagged[-1].get_text(" ")).strip("· ") if flagged else ""
    return 0, text or "missing"


def parse_residences(html):
    """All residences of the listing page, as dicts keyed by their URL slug."""
    soup = BeautifulSoup(html, "html.parser")
    residences, seen = [], set()
    for block in soup.select(".residences-index__region"):
        title = block.select_one(".residences-index__region-title")
        region = re.sub(r"\(\s*\d+\s*\)$", "", clean(title.get_text(" "))).strip() if title else ""
        for city in block.select(".residences-index__city"):
            city_name = city.select_one(".residences-index__city-name")
            ville = normalize_city(city_name.get_text()) if city_name else ""
            for item in city.select(".residences-index__item"):
                link = item.find("a", href=True)
                if link is None:
                    continue
                url = urljoin(LISTING_URL, link["href"].strip())
                slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                meta = clean(" ".join(m.get_text(" ") for m in item.select(".residences-index__meta")))
                disponibles, statut = parse_status(item, meta)
                residences.append({
                    "slug": slug,
                    "nom": clean(link.get_text(" ")),
                    "ville": ville,
                    "region": region,
                    "url": url,
                    "prix": parse_prix(meta),
                    "disponibles": disponibles,
                    "statut": statut,  # None when recognised, else the unknown wording
                })
    return residences


def in_region(residence, region):
    return region == "*" or match_key(residence["region"]) == match_key(region)


# ---------------------------------------------------------------- residence page

def _jsonld_nodes(data):
    """Every dict found in a JSON-LD document, nested ones included."""
    if isinstance(data, dict):
        yield data
        children = data.values()
    elif isinstance(data, list):
        children = data
    else:
        return
    for child in children:
        yield from _jsonld_nodes(child)


def _types(node):
    value = node.get("@type")
    values = value if isinstance(value, list) else [value]
    return {v for v in values if isinstance(v, str)}


def residence_node(soup):
    """The JSON-LD node describing the residence. The graph also holds ARPEJ's own
    Organization node (head office in Vincennes), which must never be used."""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        for node in _jsonld_nodes(data):
            types = _types(node)
            if types & RESIDENCE_TYPES and "Organization" not in types:
                return node
    return None


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def read_residence_page(html):
    """Coordinates and postal address of a residence page; missing parts are None."""
    soup = BeautifulSoup(html, "html.parser")
    info = {"lat": None, "lon": None, "adresse": None, "code_postal": None}
    node = residence_node(soup) or {}
    # False for a placeholder served with HTTP 200 (maintenance, anti-bot): not a residence page.
    info["page_ok"] = bool(node) or soup.select_one("address.description-address") is not None
    geo = node.get("geo")
    if isinstance(geo, dict):
        info["lat"], info["lon"] = _number(geo.get("latitude")), _number(geo.get("longitude"))
    address = node.get("address")
    if isinstance(address, dict):
        parts = [address.get(k) for k in ("streetAddress", "postalCode", "addressLocality")]
        info["adresse"] = clean(" ".join(str(p) for p in parts if p)) or None
        info["code_postal"] = clean(str(address.get("postalCode") or "")) or None
    elif isinstance(address, str):
        info["adresse"] = clean(address) or None
    if not info["adresse"]:
        # Only the residence's own address block: a bare <address> could be the head office.
        tag = soup.select_one("address.description-address")
        if tag:
            info["adresse"] = clean(tag.get_text(" ")) or None
    if info["adresse"] and not info["code_postal"]:
        postcode = re.search(r"\b\d{5}\b", info["adresse"])
        info["code_postal"] = postcode.group(0) if postcode else None
    return info


def in_france(lat, lon):
    """Metropolitan France bounding box."""
    return lat is not None and lon is not None and 41.0 <= lat <= 51.5 and -5.5 <= lon <= 10.0


# ---------------------------------------------------------------- network

class Arpej:
    """Requests to arpej.fr, never more than one per ARPEJ_INTERVAL seconds."""

    def __init__(self, session):
        self.session = session
        self.last = None

    def get(self, url):
        if self.last is not None:
            delay = self.last + ARPEJ_INTERVAL - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        try:
            resp = self.session.get(url, timeout=TIMEOUT)
        finally:
            self.last = time.monotonic()
        resp.raise_for_status()
        if "charset" not in resp.headers.get("Content-Type", "").lower():
            resp.encoding = "utf-8"  # requests would assume Latin-1 and garble "dès"
        return resp.text


def make_session():
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def fetch_listing(arpej):
    for attempt in range(1, LISTING_TRIES + 1):
        try:
            return arpej.get(LISTING_URL)
        except requests.RequestException as exc:
            warn(f"listing fetch failed (try {attempt}/{LISTING_TRIES}): {exc}")
            if attempt < LISTING_TRIES:
                time.sleep(5 * attempt)
    return None


class GeocodeUnavailable(Exception):
    """Every address service failed (network, HTTP or JSON error)."""


def geocode(session, address):
    """(lat, lon, postcode, source) of a postal address, or None if not found."""
    for source, url in GEOCODERS:
        try:
            resp = session.get(url, params={"q": address, "limit": 1}, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            log(f"geocode: {source} failed ({type(exc).__name__})")
            continue
        features = data.get("features") if isinstance(data, dict) else None
        if not features:
            return None
        try:
            lon, lat = (float(v) for v in features[0]["geometry"]["coordinates"][:2])
            props = features[0].get("properties") or {}
            score = float(props.get("score", 0))
        except (KeyError, TypeError, ValueError):
            return None
        if score < MIN_GEOCODE_SCORE or not in_france(lat, lon):
            return None
        return {"lat": lat, "lon": lon, "code_postal": props.get("postcode"), "source": source}
    raise GeocodeUnavailable()


# ---------------------------------------------------------------- geolocation cache

def needs_geo(entry):
    geo = entry.get("geo")
    if not geo:
        return True
    return geo.get("statut") in RETRYABLE and geo.get("essais", 0) < MAX_GEO_ATTEMPTS


def _geo(statut, essais, adresse, code_postal, **extra):
    geo = {"statut": statut, "essais": essais, "adresse": adresse, "code_postal": code_postal, **extra}
    return {k: v for k, v in geo.items() if v is not None}


def locate(slug, entry, arpej, session):
    """Fill entry["geo"] for one residence. Return True if its page was requested."""
    old = entry.get("geo") or {}
    essais = old.get("essais", 0) + 1
    adresse, code_postal = old.get("adresse"), old.get("code_postal")
    page_requested = False
    if old.get("statut") != "erreur_geocodage":  # otherwise the page was already read
        page_requested = True
        try:
            page = read_residence_page(arpej.get(entry["url"]))
        except requests.RequestException as exc:
            entry["geo"] = _geo("erreur_page", essais, None, None)
            log(f"geo {slug}: page fetch failed ({type(exc).__name__}), attempt {essais}/{MAX_GEO_ATTEMPTS}")
            return page_requested
        if not page["page_ok"]:
            entry["geo"] = _geo("erreur_page", essais, None, None)
            log(f"geo {slug}: not a residence page, attempt {essais}/{MAX_GEO_ATTEMPTS}")
            return page_requested
        adresse, code_postal = page["adresse"], page["code_postal"]
        if in_france(page["lat"], page["lon"]):
            entry["geo"] = _geo("ok", essais, adresse, code_postal, source="jsonld", lat=page["lat"], lon=page["lon"])
            log(f"geo {slug}: json-ld")
            return page_requested
    found = None
    if adresse:
        try:
            found = geocode(session, adresse)
        except GeocodeUnavailable:
            entry["geo"] = _geo("erreur_geocodage", essais, adresse, code_postal)
            log(f"geo {slug}: address services unavailable, attempt {essais}/{MAX_GEO_ATTEMPTS}")
            return page_requested
    if found:
        entry["geo"] = _geo("ok", essais, adresse, code_postal or found["code_postal"],
                            source=found["source"], lat=found["lat"], lon=found["lon"])
        log(f"geo {slug}: {found['source']}")
    else:
        entry["geo"] = _geo("introuvable", essais, adresse, code_postal)
        log(f"geo {slug}: no coordinates (address: {adresse or 'none'})")
    return page_requested


def coords(entry):
    geo = entry.get("geo") or {}
    return (geo["lat"], geo["lon"]) if geo.get("statut") == "ok" else None


def haversine_km(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def with_distances(residence, entry):
    point = coords(entry)
    return {
        **residence,
        "km_travail": round(haversine_km(point, WORK), 1) if point else None,
        "km_centre": round(haversine_km(point, CENTER), 1) if point else None,
    }


# ---------------------------------------------------------------- public transport (PRIM)

def next_weekday(today):
    """First Monday-to-Friday date after today."""
    day = today + datetime.timedelta(days=1)
    while day.weekday() >= 5:
        day += datetime.timedelta(days=1)
    return day


def transit_minutes(session, api_key, origin, destination, day):
    """Shortest public-transport journey in minutes at 08:30 on `day`, or None on any failure."""
    params = {
        "from": f"{origin[1]:.6f};{origin[0]:.6f}",  # Navitia wants lon;lat
        "to": f"{destination[1]:.6f};{destination[0]:.6f}",
        "datetime": day.strftime("%Y%m%dT083000"),
        "datetime_represents": "departure",
    }
    try:
        resp = session.get(PRIM_URL, headers={"apikey": api_key}, params=params, timeout=PRIM_TIMEOUT)
        if resp.status_code != 200:
            log(f"transit: HTTP {resp.status_code}")
            return None
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log(f"transit: failed ({type(exc).__name__})")
        return None
    journeys = data.get("journeys") if isinstance(data, dict) else None
    journeys = journeys if isinstance(journeys, list) else []
    durations = [j.get("duration") for j in journeys if isinstance(j, dict)]
    durations = [d for d in durations if isinstance(d, (int, float)) and not isinstance(d, bool) and d >= 0]
    if not durations:
        log("transit: no journey")
        return None
    return int((min(durations) + 30) // 60)


def add_transit(alerts, stored, session, api_key, today):
    """Fetch (once per residence and destination) and cache transit minutes for the alerts.

    Transit times are a bonus: the first failed lookup ends the lookups for this run, so a slow
    or broken PRIM delays the alerts by one timeout at most."""
    day = next_weekday(today)
    for alert in alerts:
        entry = stored[alert["slug"]]
        point = coords(entry)
        if point is None:
            continue
        transit = dict(entry.get("transit") or {})
        for key, destination in (("travail_min", WORK), ("centre_min", CENTER)):
            if key in transit:
                continue
            minutes = transit_minutes(session, api_key, point, destination, day)
            if minutes is None:
                if transit:
                    entry["transit"] = transit
                log("transit: skipped for the rest of this run")
                return
            transit[key] = minutes
        if transit:
            entry["transit"] = transit


# ---------------------------------------------------------------- alert decision

def env_number(env, name):
    raw = env.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        value = None
    if value is None or not math.isfinite(value) or value < 0:
        warn(f"{name}={raw!r} is not a valid number, ignored")
        return None
    return value


def read_config(env):
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if bool(token) != bool(chat_id):
        warn("only one of TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID is set: Telegram is not configured")
    return {
        "region": env.get("FILTRE_REGION", "").strip() or DEFAULT_REGION,
        "prix_max": env_number(env, "PRIX_MAX"),
        "distance_max": env_number(env, "DISTANCE_MAX_TRAVAIL_KM"),
        "villes": {match_key(v) for v in env.get("FILTRE_VILLES", "").split(",")} - {""},
        "prim_key": env.get("PRIM_API_KEY", "").strip(),
        "token": token if chat_id else "",
        "chat_id": chat_id if token else "",
        "telegram_incomplete": bool(token) != bool(chat_id),
    }


def is_candidate(disponibles, acknowledged):
    """Available now, and acknowledged as complet (0) or never seen (None)."""
    return disponibles > 0 and not acknowledged


def city_matches(ville, wanted):
    """'cergy' matches 'Cergy' and 'Cergy-Pontoise' (whole leading words), not 'Cergyville'."""
    key = match_key(ville)
    return any(key == name or key.startswith(name + " ") for name in wanted)


def filter_reason(view, cfg):
    """Why a candidate is filtered out, or None to keep it. Unknown price/distance is kept."""
    if cfg["prix_max"] is not None and view["prix"] is not None and view["prix"] > cfg["prix_max"]:
        return f"price {view['prix']} > {cfg['prix_max']:g}"
    if cfg["distance_max"] is not None and view["km_travail"] is not None and view["km_travail"] > cfg["distance_max"]:
        return f"{view['km_travail']} km from work > {cfg['distance_max']:g}"
    if cfg["villes"] and not city_matches(view["ville"], cfg["villes"]):
        return "city not in FILTRE_VILLES"
    return None


def select_alerts(views, stored, cfg):
    """Return (alerts, to_record): residences to alert, and those whose count is recorded now.

    A candidate removed by a filter is in neither list: it stays pending, so it is alerted as
    soon as the filter is loosened instead of being lost."""
    alerts, to_record = [], []
    for view in views:
        entry = stored.get(view["slug"], {})
        if view.get("statut") is not None:  # wording the bot does not know: tell the owner once
            candidate = entry.get("statut_inconnu") != view["statut"]
        else:
            candidate = is_candidate(view["disponibles"], entry.get("disponibles"))
        if not candidate:
            to_record.append(view)
            continue
        reason = filter_reason(view, cfg)
        if reason:
            log(f"filtered: {view['nom']} ({view['ville']}): {reason}")
        else:
            alerts.append(view)
    alerts.sort(key=lambda v: (v["km_travail"] is None, v["km_travail"] or 0.0, v["nom"].casefold(), v["slug"]))
    return alerts, to_record


def acknowledge(entry, view):
    """Record what the owner has been told about a residence (or did not need to be told)."""
    entry["disponibles"] = view["disponibles"]
    if view.get("statut") is None:
        entry.pop("statut_inconnu", None)
    else:
        entry["statut_inconnu"] = view["statut"]


def forget_absent(stored, watched_slugs):
    """A residence that left the watched listing is set back to 'complet', so that it alerts
    again if it returns with places. Its location stays cached."""
    for slug, entry in stored.items():
        if slug not in watched_slugs and (entry.get("disponibles") or "statut_inconnu" in entry):
            entry["disponibles"] = 0
            entry.pop("statut_inconnu", None)


# ---------------------------------------------------------------- messages

def _transit_part(minutes):
    return f" (~{minutes} min by transit)" if minutes is not None else ""


def format_alert(alert):
    if alert.get("statut") is not None:
        head = f"⚠️ {alert['nom']} ({alert['ville']}): unrecognised status \"{alert['statut']}\" (check the site), "
    else:
        head = f"✅ {alert['nom']} ({alert['ville']}): {alert['disponibles']} available, "
    head += "price unknown" if alert["prix"] is None else f"from {alert['prix']} €/month"
    if alert["km_travail"] is None:
        where = ["📍 distance unknown"]
    else:
        where = [
            f"📍 Work (Archipel Vinci): {alert['km_travail']:.1f} km{_transit_part(alert.get('min_travail'))}",
            f"📍 Châtelet: {alert['km_centre']:.1f} km{_transit_part(alert.get('min_centre'))}",
        ]
    return "\n".join([head, *where, alert["url"]])


def telegram_length(text):
    """Telegram counts UTF-16 code units: 📍 counts as 2."""
    return len(text.encode("utf-16-le")) // 2


def pack_messages(items, limit=TELEGRAM_LIMIT):
    """[(alert, text), ...] -> [(message, [alerts]), ...]: as few messages as possible,
    each within the limit, alerts joined by a blank line and never split."""
    messages = []
    for alert, text in items:
        while telegram_length(text) > limit:  # cannot happen with real data; stay within the limit anyway
            text = text[:-1]
        if messages and telegram_length(messages[-1][0] + "\n\n" + text) <= limit:
            message, alerts = messages[-1]
            messages[-1] = (message + "\n\n" + text, alerts + [alert])
        else:
            messages.append((text, [alert]))
    return messages


def scrub(text, secret):
    for form in {secret, quote(secret, safe="")}:
        text = text.replace(form, "***")
    return text


def send_telegram(session, token, chat_id, text):
    """True if Telegram accepted the message. The token never reaches a log."""
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    detail = ""
    for attempt in (1, 2):
        try:
            resp = session.post(TELEGRAM_URL.format(token=token), json=payload, timeout=TIMEOUT)
            body = resp.json()
        except Exception as exc:  # the message would contain the URL, hence the token: name only
            detail = type(exc).__name__
            break
        body = body if isinstance(body, dict) else {}
        if resp.status_code == 200 and body.get("ok") is True:
            return True
        detail = f"HTTP {resp.status_code} {body.get('description', '')}"
        parameters = body.get("parameters")
        wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if attempt == 1 and resp.status_code == 429 and isinstance(wait, int) and 0 < wait <= TELEGRAM_MAX_WAIT:
            log(f"telegram: rate limited, retrying in {wait} s")
            time.sleep(wait)
            continue
        break
    warn(f"telegram: send failed: {scrub(detail, token)}")
    return False


def deliver(messages, cfg, dry_run, session):
    """Send (or print) the messages. Return (alerts Telegram accepted, whether a send failed)."""
    if dry_run or not cfg["token"]:
        reason = "dry run" if dry_run else "Telegram not configured"
        for number, (text, _) in enumerate(messages, 1):
            print(f"----- NOT SENT ({reason}) - message {number}/{len(messages)} -----")
            print(text)
        return [], False
    accepted = []
    for number, (text, alerts) in enumerate(messages, 1):
        if number > 1:
            time.sleep(TELEGRAM_PAUSE)
        if not send_telegram(session, cfg["token"], cfg["chat_id"], text):
            return accepted, True
        log(f"telegram: message {number}/{len(messages)} sent ({len(alerts)} alerts)")
        accepted.extend(alerts)
    return accepted, False


# ---------------------------------------------------------------- state file

def empty_state():
    return {"version": 1, "residences": {}}


def load_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        log(f"state: {path} not found, starting empty")
        return empty_state()
    except (OSError, ValueError) as exc:
        warn(f"state file {path} unreadable ({type(exc).__name__}), starting empty")
        return empty_state()
    if not isinstance(data, dict) or not isinstance(data.get("residences"), dict):
        warn(f"state file {path} has an unexpected structure, starting empty")
        return empty_state()
    data["residences"] = {k: v for k, v in data["residences"].items() if isinstance(v, dict)}
    data.setdefault("version", 1)
    return data


def save_state(path, state):
    """Atomic write; the file is left untouched when its content would not change."""
    path = Path(path)
    data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        if path.read_bytes() == data:
            return
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------- main

def fail(message):
    print(f"error: {message}", file=sys.stderr, flush=True)
    return 1


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Alert on Telegram when an ARPEJ residence gets availability.")
    parser.add_argument("--dry-run", action="store_true",
                        help="never send; the state file only gains cached locations / transit times")
    parser.add_argument("--state", default=str(Path(__file__).with_name("state.json")), help="state file path")
    return parser.parse_args(argv)


def main(argv=None, session=None):
    args = parse_args(argv)
    cfg = read_config(os.environ)
    state = load_state(args.state)
    session = session or make_session()
    arpej = Arpej(session)

    html = fetch_listing(arpej)
    if html is None:
        return fail(f"listing page could not be fetched after {LISTING_TRIES} tries")
    residences = parse_residences(html)
    if len(residences) < MIN_RESIDENCES:
        return fail(f"only {len(residences)} residences parsed: the page markup probably changed")
    watched = [r for r in residences if in_region(r, cfg["region"])]
    if not watched:
        found = ", ".join(sorted({r["region"] for r in residences}))
        return fail(f"no residence in region {cfg['region']!r}; regions found: {found}")
    unknown = [r for r in watched if r["statut"] is not None]
    if len(unknown) * 2 > len(watched):
        return fail(f"availability not recognised for {len(unknown)} of {len(watched)} residences "
                    f"(e.g. {unknown[0]['statut']!r}): the page wording probably changed")
    for res in unknown:
        warn(f"unrecognised status {res['statut']!r} for {res['nom']} ({res['ville']})")
    available = sum(1 for r in watched if r["disponibles"] > 0)
    log(f"listing: {len(residences)} residences, {len(watched)} watched, {available} available")

    stored = state["residences"]
    pages = sent = 0
    send_failed = False
    try:  # the state (geo cache) is saved whatever happens below
        for res in watched:
            entry = stored.setdefault(res["slug"], {})
            entry.update(nom=res["nom"], ville=res["ville"], url=res["url"], prix=res["prix"])
            if needs_geo(entry):
                pages += locate(res["slug"], entry, arpej, session)
        views = [with_distances(res, stored[res["slug"]]) for res in watched]
        alerts, to_record = select_alerts(views, stored, cfg)
        if alerts and cfg["prim_key"]:
            try:
                add_transit(alerts, stored, session, cfg["prim_key"], datetime.date.today())
            except Exception as exc:  # optional extra: it must never stop the alerts
                warn(f"transit: unexpected {type(exc).__name__}, alerts go out without transit times")
        for alert in alerts:
            transit = stored[alert["slug"]].get("transit") or {}
            alert["min_travail"], alert["min_centre"] = transit.get("travail_min"), transit.get("centre_min")
            log(f"alert: {alert['nom']} ({alert['ville']}), {alert['disponibles']} available")
        messages = pack_messages([(a, format_alert(a)) for a in alerts])
        accepted, send_failed = deliver(messages, cfg, args.dry_run, session)
        sent = len(accepted)
        if not args.dry_run:  # a dry run only ever adds to the location / transit cache
            # Alerts Telegram did not accept keep their old count: they are produced again next run.
            for view in to_record + accepted:
                acknowledge(stored[view["slug"]], view)
            forget_absent(stored, {res["slug"] for res in watched})
    finally:
        save_state(args.state, state)
    log(f"summary: {len(watched)} watched, {available} available, {len(alerts)} alerts, "
        f"{sent} sent, {pages} residence pages fetched")
    if cfg["telegram_incomplete"] and not args.dry_run:
        return fail("only one of TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID is set: alerts cannot be sent")
    return 1 if send_failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # emojis on a Windows console
    sys.exit(main())
