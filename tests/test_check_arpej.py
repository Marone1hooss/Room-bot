"""Offline tests for check_arpej.py. Every HTTP call goes to FakeSession; the real network is blocked."""

import datetime
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_arpej as bot  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
LISTING = (FIXTURES / "listing.html").read_text(encoding="utf-8")
RESIDENCE = (FIXTURES / "residence_bezons.html").read_text(encoding="utf-8")
RESIDENCE_PAGES = "https://www.arpej.fr/fr/residence/"
TELEGRAM = "https://api.telegram.org/"
TOKEN = "123456789:AAFakeTokenForTests-xyz_0123456789"
BEZONS_URL = "https://www.arpej.fr/fr/residence/etudiant-bezons/"
JAZZ_JA = "jazz-residence-jeunes-actifs-mantes-la-ville"
IDF_SLUGS = {
    "residence-etudiants-joinville-le-pont-les-nouveaux-ponts-arpej-2", "etudiant-bezons", "bonneuil",
    "pierre-bourdieu-residence-etudiante-bonneuil-sur-marne", "les-choux-de-creteil-residence-etudiante",
    "jazz-residence-etudiante-mantes-la-ville", JAZZ_JA, "residence-etudiante-suresnes", "etudiante-suresnes",
}
ENV_VARS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "PRIM_API_KEY", "PRIX_MAX",
            "DISTANCE_MAX_TRAVAIL_KM", "FILTRE_VILLES", "FILTRE_REGION")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Clean environment, no real sleeping, and any real HTTP request fails the test."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bot.time, "sleep", lambda seconds: None)

    def no_network(*args, **kwargs):
        raise AssertionError("a test tried to use the real network")

    monkeypatch.setattr(requests.Session, "request", no_network)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", no_network)


@pytest.fixture
def telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "4242")


class FakeResponse:
    def __init__(self, status=200, text="", payload=None, headers=None):
        self.status_code = status
        self.text = text
        self.payload = payload
        self.headers = headers if headers is not None else {"Content-Type": "text/html; charset=UTF-8"}
        self.encoding = None

    def json(self):
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


class FakeSession:
    """Answers by longest matching URL prefix: a FakeResponse, an exception to raise,
    or a callable(url, kwargs) returning one of those."""

    def __init__(self, routes=None):
        self.routes = {
            bot.LISTING_URL: FakeResponse(text=LISTING),
            RESIDENCE_PAGES: FakeResponse(text=RESIDENCE),
            TELEGRAM: FakeResponse(payload={"ok": True, "result": {}}),
            **(routes or {}),
        }
        self.calls = []

    def _answer(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                answer = self.routes[prefix]
                if callable(answer):
                    answer = answer(url, kwargs)
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected request to {url}")

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)

    def urls(self, prefix):
        return [url for _, url, _ in self.calls if url.startswith(prefix)]

    def sent_texts(self):
        return [kwargs["json"]["text"] for method, url, kwargs in self.calls if method == "POST"]


def run(session, state_path, *args):
    return bot.main(["--state", str(state_path), *args], session=session)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, state):
    Path(path).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def with_jsonld(edit, page=RESIDENCE):
    """The residence fixture with its JSON-LD graph modified by edit(graph_list)."""
    match = re.search(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S)
    data = json.loads(match.group(1))
    edit(data["@graph"])
    return page[:match.start(1)] + json.dumps(data, ensure_ascii=False) + page[match.end(1):]


def residence_node(graph):
    return next(n for n in graph if "ApartmentComplex" in n["@type"])


def view(slug, disponibles, prix=500, km=5.0, ville="Bezons"):
    return {"slug": slug, "nom": slug.title(), "ville": ville, "region": "Île-de-France",
            "url": f"https://www.arpej.fr/fr/residence/{slug}/", "prix": prix, "disponibles": disponibles,
            "km_travail": km, "km_centre": None if km is None else km + 1}


NO_FILTER = bot.read_config({})


# ------------------------------------------------------------------ price parsing

@pytest.mark.parametrize("text, expected", [
    ("· dès 492 €/mois", 492),
    ("dès 492€/mois", 492),
    ("DÈS 492 €/mois", 492),
    ("des 492 €/mois", 492),
    ("à partir de 450 €/mois", 450),
    ("A partir de 450 €", 450),
    ("a partir de 450 €", 450),
    ("À PARTIR DE 450 €", 450),
    ("dès\u00a0492\u00a0€/mois", 492),
    ("dès\u202f492\u202f€/mois", 492),
    ("dès 1 050 €/mois", 1050),
    ("dès 1\u00a0050\u00a0€/mois", 1050),
    ("dès 1\u202f050\u202f€/mois", 1050),
    ("à partir de 1.050 €", 1050),
    ("dès 10 500 €", 10500),
    ("dès 492,49 €/mois", 492),  # cents dropped
    ("\n\t\t· dès 450 €/mois\t\t\t· 166 logements\t", 450),
    ("· 166 logements · complet", None),
    ("· 120 logements", None),
    ("dès maintenant !", None),
    ("", None),
])
def test_parse_prix(text, expected):
    assert bot.parse_prix(text) == expected


# ------------------------------------------------------------------ listing parsing

def by_slug(html=LISTING):
    return {r["slug"]: r for r in bot.parse_residences(html)}


def test_parse_residences_from_real_markup():
    residences = by_slug()
    assert len(residences) == 15
    assert residences["etudiant-bezons"] == {
        "slug": "etudiant-bezons", "nom": "Guy de Maupassant", "ville": "Bezons", "region": "Île-de-France",
        "url": BEZONS_URL, "prix": 492, "disponibles": 1, "statut": None,
    }
    joinville = residences["residence-etudiants-joinville-le-pont-les-nouveaux-ponts-arpej-2"]
    assert (joinville["nom"], joinville["ville"], joinville["prix"], joinville["disponibles"]) == \
        ("Les Nouveaux Ponts – Joinville Le Pont", "Joinville-le-Pont", 450, 0)  # "166 logements" ignored
    assert (residences["bonneuil"]["prix"], residences["bonneuil"]["disponibles"]) == (None, 0)
    assert residences[JAZZ_JA]["disponibles"] == 2
    recouvrance = residences["recouvrance-residence-etudiante-brest"]
    assert (recouvrance["region"], recouvrance["ville"], recouvrance["disponibles"]) == ("Bretagne", "Brest", 2)
    assert residences["residence-etudiante-vol-de-nuit-rennes"]["prix"] == 100  # no "logements" part
    assert residences["etudiante-le-tandem-metz"]["region"] == "Grand Est"


def test_region_names_exclude_the_count_span():
    assert {r["region"] for r in bot.parse_residences(LISTING)} == {"Île-de-France", "Bretagne", "Grand Est"}


def test_city_names_are_normalised():
    residences = by_slug()
    assert residences["etudiante-le-tandem-metz"]["ville"] == "Metz"  # " Metz"
    assert residences["les-choux-de-creteil-residence-etudiante"]["ville"] == "Créteil"  # trailing NBSP
    assert residences["residence-etudiante-suresnes"]["ville"] == "Suresnes"  # "SURESNES"
    assert residences["etudiante-suresnes"]["ville"] == "Suresnes"


@pytest.mark.parametrize("raw, expected", [
    (" JOINVILLE-LE-PONT ", "Joinville-le-Pont"),
    ("SURESNES", "Suresnes"),
    ("BOIS D'ARCY", "Bois d'Arcy"),
    ("L'HAY-LES-ROSES", "L'Hay-les-Roses"),
    (" Metz", "Metz"),
    ("Villeneuve d'Ascq ", "Villeneuve d'Ascq"),
    ("Le Kremlin-Bicêtre", "Le Kremlin-Bicêtre"),
])
def test_normalize_city(raw, expected):
    assert bot.normalize_city(raw) == expected


BRUZ = "terre-des-hommes-residence-etudiante-bruz"


def test_reworded_availability_is_still_read_from_the_css_class():
    # The site rewords "7 disponibles" but keeps the "--available" class: still 7 places.
    bruz = by_slug(LISTING.replace("· 7 disponibles", "· 7 logements libres"))[BRUZ]
    assert (bruz["disponibles"], bruz["statut"]) == (7, None)
    # No number at all: at least one place.
    bruz = by_slug(LISTING.replace("· 7 disponibles", "· places libres"))[BRUZ]
    assert (bruz["disponibles"], bruz["statut"]) == (1, None)


def test_unknown_status_is_reported_not_read_as_complet():
    html = LISTING.replace(
        '<span class="residences-index__meta residences-index__meta--available">· 7 disponibles</span>',
        '<span class="residences-index__meta residences-index__meta--soon">· ouverture prochaine</span>')
    assert html != LISTING
    bruz = by_slug(html)[BRUZ]
    assert (bruz["disponibles"], bruz["statut"]) == (0, "ouverture prochaine")
    assert all(r["statut"] is None for r in by_slug().values())  # every real status is recognised


@pytest.mark.parametrize("region, count", [
    ("Île-de-France", 9), ("ile de france", 9), ("ILE-DE-FRANCE", 9), ("Bretagne", 5), ("*", 15), ("Normandie", 0),
])
def test_region_filter_ignores_case_and_accents(region, count):
    assert sum(bot.in_region(r, region) for r in bot.parse_residences(LISTING)) == count


# ------------------------------------------------------------------ residence page (JSON-LD)

def test_jsonld_uses_the_residence_node_not_the_head_office():
    assert "Vincennes" in RESIDENCE  # the trap is really in the fixture, before the residence node
    assert bot.read_residence_page(RESIDENCE) == {
        "lat": 48.9299321, "lon": 2.212891,
        "adresse": "43-47 avenue Gabriel Péri 95870 Bezons", "code_postal": "95870", "page_ok": True,
    }


def test_jsonld_type_may_be_a_plain_string():
    def edit(graph):
        residence_node(graph)["@type"] = "ApartmentComplex"
    page = with_jsonld(edit)
    assert bot.read_residence_page(page)["lat"] == 48.9299321


def test_jsonld_head_office_is_never_used_even_with_coordinates():
    def edit(graph):
        graph.remove(residence_node(graph))
        graph[0]["geo"] = {"@type": "GeoCoordinates", "latitude": 48.85, "longitude": 2.43}
    info = bot.read_residence_page(with_jsonld(edit))
    assert info["lat"] is None
    assert info["adresse"] == "43-47 avenue Gabriel Péri 95870 Bezons"  # from the <address> tag


def test_address_tag_fallback_when_no_jsonld():
    page = re.sub(r'<script type="application/ld\+json".*?</script>', "", RESIDENCE, flags=re.S)
    assert bot.read_residence_page(page) == {
        "lat": None, "lon": None, "adresse": "43-47 avenue Gabriel Péri 95870 Bezons", "code_postal": "95870",
        "page_ok": True,
    }


def test_placeholder_page_is_not_a_residence_page():
    assert bot.read_residence_page("<html><body><h1>Maintenance</h1></body></html>")["page_ok"] is False


# ------------------------------------------------------------------ distances and geolocation

def test_haversine_work_to_center():
    distance = bot.haversine_km(bot.WORK, bot.CENTER)
    assert 9.0 <= distance <= 10.5
    assert distance == pytest.approx(9.71, abs=0.01)


def geocoder_answer(lon=2.2128, lat=48.9299, score=0.93, postcode="95870"):
    return FakeResponse(payload={"type": "FeatureCollection", "features": [{
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": {"score": score, "postcode": postcode, "label": "43 Avenue Gabriel Péri 95870 Bezons"},
    }]})


def locate_with(session, entry=None):
    entry = entry if entry is not None else {"url": BEZONS_URL}
    requested = bot.locate("etudiant-bezons", entry, bot.Arpej(session), session)
    return entry, requested


def test_locate_from_jsonld():
    entry, requested = locate_with(FakeSession())
    assert requested is True
    assert entry["geo"] == {"statut": "ok", "source": "jsonld", "lat": 48.9299321, "lon": 2.212891,
                            "adresse": "43-47 avenue Gabriel Péri 95870 Bezons", "code_postal": "95870", "essais": 1}


def test_locate_geocodes_the_address_when_jsonld_has_no_geo():
    page = with_jsonld(lambda graph: residence_node(graph).pop("geo"))
    session = FakeSession({RESIDENCE_PAGES: FakeResponse(text=page),
                           bot.GEOCODERS[0][1]: geocoder_answer()})
    entry, _ = locate_with(session)
    assert entry["geo"]["statut"] == "ok" and entry["geo"]["source"] == "api-adresse"
    assert (entry["geo"]["lat"], entry["geo"]["lon"]) == (48.9299, 2.2128)
    geocode_call = [kw for _, url, kw in session.calls if url == bot.GEOCODERS[0][1]][0]
    assert geocode_call["params"] == {"q": "43-47 avenue Gabriel Péri 95870 Bezons", "limit": 1}


def test_locate_rejects_coordinates_outside_france_and_falls_back_to_geopf():
    def swap(graph):  # latitude and longitude swapped: outside metropolitan France
        residence_node(graph)["geo"] = {"latitude": 2.212891, "longitude": 48.9299321}
    session = FakeSession({RESIDENCE_PAGES: FakeResponse(text=with_jsonld(swap)),
                           bot.GEOCODERS[0][1]: requests.ConnectionError("down"),
                           bot.GEOCODERS[1][1]: geocoder_answer()})
    entry, _ = locate_with(session)
    assert entry["geo"]["source"] == "geopf"


@pytest.mark.parametrize("answer", [
    geocoder_answer(score=0.2),                 # poor match
    geocoder_answer(lon=-61.5, lat=16.2),       # outside metropolitan France
    FakeResponse(payload={"features": []}),     # nothing found
])
def test_locate_not_found_is_final(answer):
    page = with_jsonld(lambda graph: residence_node(graph).pop("geo"))
    session = FakeSession({RESIDENCE_PAGES: FakeResponse(text=page), bot.GEOCODERS[0][1]: answer})
    entry, _ = locate_with(session)
    assert entry["geo"]["statut"] == "introuvable"
    assert not bot.needs_geo(entry)


def test_locate_retries_geocoding_without_refetching_the_page():
    page = with_jsonld(lambda graph: residence_node(graph).pop("geo"))
    down = {bot.GEOCODERS[0][1]: requests.Timeout("t"), bot.GEOCODERS[1][1]: requests.Timeout("t")}
    session = FakeSession({RESIDENCE_PAGES: FakeResponse(text=page), **down})
    entry, _ = locate_with(session)
    assert entry["geo"]["statut"] == "erreur_geocodage" and bot.needs_geo(entry)

    session = FakeSession({bot.GEOCODERS[0][1]: geocoder_answer()})
    entry, requested = locate_with(session, entry)
    assert requested is False and session.urls(RESIDENCE_PAGES) == []
    assert entry["geo"]["statut"] == "ok" and entry["geo"]["essais"] == 2


def test_arpej_client_waits_one_second_between_requests(monkeypatch):
    clock, sleeps = [100.0], []
    monkeypatch.setattr(bot.time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(bot.time, "sleep", fake_sleep)
    client = bot.Arpej(FakeSession())
    client.get(bot.LISTING_URL)
    clock[0] += 0.3
    client.get(BEZONS_URL)
    assert sleeps == [pytest.approx(0.7)]


def test_arpej_page_without_charset_is_read_as_utf8():
    resp = requests.Response()
    resp.status_code, resp._content = 200, "· dès 492 €/mois".encode("utf-8")
    resp.headers["Content-Type"] = "text/html"
    assert bot.Arpej(FakeSession({bot.LISTING_URL: resp})).get(bot.LISTING_URL) == "· dès 492 €/mois"


def test_generic_user_agent():
    assert bot.make_session().headers["User-Agent"] == "arpej-watcher/1.0"


# ------------------------------------------------------------------ alert decision and filters

@pytest.mark.parametrize("stored, now, alerted", [
    ({"disponibles": 0}, 1, True),    # complet -> available
    (None, 3, True),                  # never seen / new opening
    ({"geo": {}}, 3, True),           # geo cached but never acknowledged
    ({"disponibles": 2}, 5, False),   # 2 -> 5 is not news
    ({"disponibles": 1}, 0, False),   # available -> complet
    ({"disponibles": 0}, 0, False),
])
def test_alert_decision_table(stored, now, alerted):
    alerts, recorded = bot.select_alerts([view("r", now)], {} if stored is None else {"r": stored}, NO_FILTER)
    assert [a["slug"] for a in alerts] == (["r"] if alerted else [])
    assert [v["slug"] for v in recorded] == ([] if alerted else ["r"])


def config(**env):
    return bot.read_config(env)


def test_prix_max_keeps_unknown_price():
    cfg = config(PRIX_MAX="500")
    assert bot.filter_reason(view("a", 1, prix=492), cfg) is None
    assert bot.filter_reason(view("a", 1, prix=500), cfg) is None
    assert bot.filter_reason(view("a", 1, prix=551), cfg) == "price 551 > 500"
    assert bot.filter_reason(view("a", 1, prix=None), cfg) is None


def test_distance_max_keeps_unknown_distance():
    cfg = config(DISTANCE_MAX_TRAVAIL_KM="10")
    assert bot.filter_reason(view("a", 1, km=10.0), cfg) is None
    assert bot.filter_reason(view("a", 1, km=10.1), cfg) is not None
    assert bot.filter_reason(view("a", 1, km=None), cfg) is None
    assert config(DISTANCE_MAX_TRAVAIL_KM="7,5")["distance_max"] == 7.5


def test_filtre_villes_ignores_case_accents_hyphens_and_spaces():
    cfg = config(FILTRE_VILLES=" palaiseau,  MASSY ,joinville  le pont,creteil, ")
    for ville in ("Palaiseau", "Massy", "Joinville-le-Pont", "Créteil"):
        assert bot.filter_reason(view("a", 1, ville=ville), cfg) is None
    assert bot.filter_reason(view("a", 1, ville="Bezons"), cfg) == "city not in FILTRE_VILLES"


def test_filtre_villes_matches_leading_words():
    cfg = config(FILTRE_VILLES="cergy, evry")
    for ville in ("Cergy", "Cergy-Pontoise", "Evry-Courcouronnes"):
        assert bot.filter_reason(view("a", 1, ville=ville), cfg) is None
    for ville in ("Cergyville", "Neuilly-sur-Seine", "Saint-Cergy"):
        assert bot.filter_reason(view("a", 1, ville=ville), cfg) == "city not in FILTRE_VILLES"


def test_empty_filters_are_unset(capsys):
    cfg = config(PRIX_MAX="", DISTANCE_MAX_TRAVAIL_KM="  ", FILTRE_VILLES="", FILTRE_REGION="")
    assert (cfg["prix_max"], cfg["distance_max"], cfg["villes"], cfg["region"]) == (None, None, set(), "Île-de-France")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("raw", ["abc", "12 km", "nan", "inf", "1e999", "-3"])
def test_invalid_numbers_are_ignored_with_a_warning(raw, capsys):
    cfg = config(PRIX_MAX=raw, DISTANCE_MAX_TRAVAIL_KM=raw)
    assert cfg["prix_max"] is None and cfg["distance_max"] is None
    err = capsys.readouterr().err
    assert "PRIX_MAX" in err and "DISTANCE_MAX_TRAVAIL_KM" in err


def test_filtered_candidate_stays_pending():
    # Neither alerted nor recorded: it will be alerted as soon as the filter lets it through.
    alerts, recorded = bot.select_alerts([view("r", 2, prix=700)], {"r": {"disponibles": 0}}, config(PRIX_MAX="600"))
    assert alerts == [] and recorded == []


def test_alerts_sorted_by_distance_unknown_last():
    views = [view("far", 1, km=12.0), view("unknown", 1, km=None), view("near", 1, km=3.1)]
    alerts, _ = bot.select_alerts(views, {}, NO_FILTER)
    assert [a["slug"] for a in alerts] == ["near", "far", "unknown"]


# ------------------------------------------------------------------ message format and chunking

ALERT = {"slug": "etudiant-bezons", "nom": "Guy de Maupassant", "ville": "Bezons", "url": BEZONS_URL,
         "prix": 492, "disponibles": 1, "km_travail": 8.4, "km_centre": 12.1, "min_travail": None, "min_centre": None}


def test_message_full():
    assert bot.format_alert(ALERT) == (
        "✅ Guy de Maupassant (Bezons): 1 available, from 492 €/month\n"
        "📍 Work (Archipel Vinci): 8.4 km\n"
        "📍 Châtelet: 12.1 km\n"
        "https://www.arpej.fr/fr/residence/etudiant-bezons/"
    )


def test_message_with_transit():
    alert = dict(ALERT, min_travail=35, min_centre=40)
    assert bot.format_alert(alert) == (
        "✅ Guy de Maupassant (Bezons): 1 available, from 492 €/month\n"
        "📍 Work (Archipel Vinci): 8.4 km (~35 min by transit)\n"
        "📍 Châtelet: 12.1 km (~40 min by transit)\n"
        "https://www.arpej.fr/fr/residence/etudiant-bezons/"
    )


def test_message_without_price():
    alert = dict(ALERT, prix=None, disponibles=3, km_travail=10.0, km_centre=5.0)
    assert bot.format_alert(alert) == (
        "✅ Guy de Maupassant (Bezons): 3 available, price unknown\n"
        "📍 Work (Archipel Vinci): 10.0 km\n"
        "📍 Châtelet: 5.0 km\n"
        "https://www.arpej.fr/fr/residence/etudiant-bezons/"
    )


def test_message_without_coordinates():
    alert = dict(ALERT, km_travail=None, km_centre=None)
    assert bot.format_alert(alert) == (
        "✅ Guy de Maupassant (Bezons): 1 available, from 492 €/month\n"
        "📍 distance unknown\n"
        "https://www.arpej.fr/fr/residence/etudiant-bezons/"
    )


def test_telegram_length_counts_utf16_units():
    assert bot.telegram_length("📍") == 2 and bot.telegram_length("✅é") == 2


def test_chunking_at_4096_without_splitting_an_alert():
    alerts = [dict(ALERT, slug=f"r{i}", nom=f"Résidence {i} " + "x" * 150) for i in range(60)]
    messages = bot.pack_messages([(a, bot.format_alert(a)) for a in alerts])
    assert len(messages) > 1
    for message, group in messages:
        assert bot.telegram_length(message) <= 4096
        assert message == "\n\n".join(bot.format_alert(a) for a in group)  # whole alerts, blank line between
    assert [a["slug"] for _, group in messages for a in group] == [a["slug"] for a in alerts]
    for (message, _), (_, next_group) in zip(messages, messages[1:]):  # as few messages as possible
        assert bot.telegram_length(message + "\n\n" + bot.format_alert(next_group[0])) > 4096


def test_chunking_boundary_is_exactly_4096():
    assert len(bot.pack_messages([(1, "a" * 2047), (2, "b" * 2047)])) == 1  # 2047 + 2 + 2047 = 4096
    assert len(bot.pack_messages([(1, "a" * 2047), (2, "b" * 2048)])) == 2
    [(message, _)] = bot.pack_messages([(1, "c" * 5000)])
    assert len(message) == 4096


# ------------------------------------------------------------------ public transport (PRIM)

@pytest.mark.parametrize("today, expected", [
    (datetime.date(2026, 12, 17), datetime.date(2026, 12, 18)),  # Thursday -> Friday
    (datetime.date(2026, 12, 18), datetime.date(2026, 12, 21)),  # Friday -> Monday
    (datetime.date(2026, 12, 19), datetime.date(2026, 12, 21)),  # Saturday -> Monday
    (datetime.date(2026, 12, 20), datetime.date(2026, 12, 21)),  # Sunday -> Monday
])
def test_next_weekday(today, expected):
    assert bot.next_weekday(today) == expected


def test_transit_minutes_takes_the_shortest_journey():
    seen = {}

    def answer(url, kwargs):
        seen.update(kwargs)
        return FakeResponse(payload={"journeys": [{"duration": 2400}, {"duration": 2075}, {"duration": 3600}]})

    minutes = bot.transit_minutes(FakeSession({bot.PRIM_URL: answer}), "KEY", (48.9299321, 2.212891),
                                  bot.WORK, datetime.date(2026, 12, 21))
    assert minutes == 35  # 2075 s = 34.6 min
    assert seen["headers"] == {"apikey": "KEY"}
    assert seen["params"] == {"from": "2.212891;48.929932", "to": "2.226636;48.897125",
                              "datetime": "20261221T083000", "datetime_represents": "departure"}


@pytest.mark.parametrize("answer", [
    FakeResponse(status=401, payload={"message": "Invalid key"}),
    FakeResponse(status=500),
    requests.Timeout("timed out"),
    FakeResponse(text="<html>not json</html>"),
    FakeResponse(payload={"journeys": []}),
    FakeResponse(payload={"error": {"id": "no_solution"}}),
    FakeResponse(payload=["unexpected"]),
])
def test_transit_failure_gives_none(answer):
    assert bot.transit_minutes(FakeSession({bot.PRIM_URL: answer}), "KEY", (48.93, 2.21), bot.WORK,
                               datetime.date(2026, 12, 21)) is None


def test_run_with_transit_caches_minutes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PRIM_API_KEY", "KEY")
    session = FakeSession({bot.PRIM_URL: FakeResponse(payload={"journeys": [{"duration": 1800}]})})
    state = tmp_path / "state.json"
    assert run(session, state, "--dry-run") == 0
    assert "📍 Work (Archipel Vinci): 3.8 km (~30 min by transit)" in capsys.readouterr().out
    assert load(state)["residences"]["etudiant-bezons"]["transit"] == {"travail_min": 30, "centre_min": 30}
    assert len(session.urls(bot.PRIM_URL)) == 4  # 2 alerts x 2 destinations, nothing for the others

    again = FakeSession({bot.PRIM_URL: AssertionError("must not be asked again")})
    assert run(again, state, "--dry-run") == 0
    assert again.urls(bot.PRIM_URL) == []


def test_run_with_transit_failure_skips_it_without_caching(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PRIM_API_KEY", "KEY")
    session = FakeSession({bot.PRIM_URL: requests.ConnectionError("down")})
    state = tmp_path / "state.json"
    assert run(session, state, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "📍 Work (Archipel Vinci): 3.8 km\n" in out and "by transit" not in out
    assert "transit" not in load(state)["residences"]["etudiant-bezons"]


def test_no_prim_request_without_key(tmp_path):
    session = FakeSession()
    run(session, tmp_path / "state.json", "--dry-run")
    assert session.urls(bot.PRIM_URL) == []


# ------------------------------------------------------------------ full runs: acknowledgement rule

def test_not_configured_prints_and_does_not_acknowledge(tmp_path, capsys):
    state = tmp_path / "state.json"
    save(state, {"version": 1, "residences": {"etudiant-bezons": {"disponibles": 0}}})
    session = FakeSession()
    assert run(session, state) == 0
    out = capsys.readouterr().out
    assert "NOT SENT (Telegram not configured)" in out
    assert "✅ Guy de Maupassant (Bezons): 1 available, from 492 €/month\n📍 Work (Archipel Vinci): 3.8 km\n" in out
    stored = load(state)["residences"]
    assert stored["etudiant-bezons"]["disponibles"] == 0  # left as it was
    assert "disponibles" not in stored[JAZZ_JA]  # was absent, stays absent
    assert stored["bonneuil"]["disponibles"] == 0  # non-candidates are recorded
    assert session.urls(TELEGRAM) == []

    before = state.read_bytes()
    assert run(FakeSession(), state) == 0
    assert "Guy de Maupassant" in capsys.readouterr().out  # produced again
    assert state.read_bytes() == before


def test_dry_run_never_sends_nor_acknowledges(tmp_path, capsys, telegram):
    state = tmp_path / "state.json"
    session = FakeSession()
    assert run(session, state, "--dry-run") == 0
    assert "NOT SENT (dry run)" in capsys.readouterr().out
    assert session.urls(TELEGRAM) == []
    stored = load(state)["residences"]
    assert "disponibles" not in stored["etudiant-bezons"]
    assert stored["etudiant-bezons"]["geo"]["statut"] == "ok"  # geo cache still warmed


def test_send_failure_keeps_count_saves_state_and_exits_1(tmp_path, capsys, telegram):
    state = tmp_path / "state.json"
    save(state, {"version": 1, "residences": {"etudiant-bezons": {"disponibles": 0}}})
    session = FakeSession({TELEGRAM: FakeResponse(status=400, payload={"ok": False, "description": "Bad Request: chat not found"})})
    assert run(session, state) == 1
    assert "chat not found" in capsys.readouterr().err
    stored = load(state)["residences"]
    assert stored["etudiant-bezons"]["disponibles"] == 0
    assert "disponibles" not in stored[JAZZ_JA]
    assert stored["etudiant-bezons"]["geo"]["statut"] == "ok"  # geo cache saved anyway


def test_send_success_acknowledges(tmp_path, capsys, telegram):
    state = tmp_path / "state.json"
    save(state, {"version": 1, "residences": {"etudiant-bezons": {"disponibles": 0}}})
    session = FakeSession()
    assert run(session, state) == 0
    [(method, url, kwargs)] = [c for c in session.calls if c[0] == "POST"]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert kwargs["json"]["chat_id"] == "4242" and kwargs["json"]["disable_web_page_preview"] is True
    assert "parse_mode" not in kwargs["json"]
    # one message, two alerts (same fake coordinates: ties are sorted by name)
    assert kwargs["json"]["text"].startswith("✅ Guy de Maupassant (Bezons)")
    assert "\n\n✅ Jazz (partie Pour Jeunes Actifs) (Mantes-la-Ville): 2 available" in kwargs["json"]["text"]
    stored = load(state)["residences"]
    assert stored["etudiant-bezons"]["disponibles"] == 1 and stored[JAZZ_JA]["disponibles"] == 2
    out, err = capsys.readouterr()
    assert TOKEN not in out + err and "4242" not in out + err

    again = FakeSession()
    assert run(again, state) == 0
    assert again.urls(TELEGRAM) == []


def test_partial_send_acknowledges_only_the_delivered_message():
    replies = iter([FakeResponse(payload={"ok": True}), FakeResponse(status=502)])
    session = FakeSession({TELEGRAM: lambda url, kwargs: next(replies)})
    cfg = {"token": TOKEN, "chat_id": "1"}
    accepted, failed = bot.deliver([("m1", ["a1"]), ("m2", ["a2"]), ("m3", ["a3"])], cfg, False, session)
    assert accepted == ["a1"] and failed is True
    assert len(session.urls(TELEGRAM)) == 2  # stops at the first failure


@pytest.mark.parametrize("error", [
    requests.ConnectionError(f"HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded "
                             f"with url: /bot{TOKEN}/sendMessage (Caused by NameResolutionError)"),
    requests.HTTPError(f"401 Client Error: Unauthorized for url: https://api.telegram.org/bot{TOKEN}/sendMessage"),
    requests.Timeout(f"Read timed out: https://api.telegram.org/bot{quote(TOKEN, safe='')}/sendMessage"),
])
def test_token_never_printed_when_send_raises(tmp_path, capsys, telegram, error):
    session = FakeSession({TELEGRAM: error})
    assert run(session, tmp_path / "state.json") == 1
    assert TOKEN in session.urls(TELEGRAM)[0]  # the token really was in play
    out, err = capsys.readouterr()
    assert "send failed" in err
    assert TOKEN not in out + err and quote(TOKEN, safe="") not in out + err


def test_half_configured_telegram_fails_the_run_without_acknowledging(tmp_path, capsys, monkeypatch):
    # e.g. the chat-id secret is missing or misnamed: a green run would hide that no alert can go out.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    state = tmp_path / "state.json"
    session = FakeSession()
    assert run(session, state) == 1
    out, err = capsys.readouterr()
    assert "NOT SENT (Telegram not configured)" in out and "TELEGRAM_CHAT_ID" in err
    assert session.urls(TELEGRAM) == []
    assert "disponibles" not in load(state)["residences"]["etudiant-bezons"]  # still pending
    assert TOKEN not in out + err


# ------------------------------------------------------------------ full runs: state file and geo cache

def test_unchanged_run_leaves_state_byte_identical(tmp_path, capsys, telegram):
    state = tmp_path / "state.json"
    first = FakeSession()
    assert run(first, state) == 0
    assert set(first.urls(RESIDENCE_PAGES)) == {f"https://www.arpej.fr/fr/residence/{s}/" for s in IDF_SLUGS}
    content, mtime = state.read_bytes(), state.stat().st_mtime_ns

    second = FakeSession()
    assert run(second, state) == 0
    assert state.read_bytes() == content and state.stat().st_mtime_ns == mtime
    assert second.urls(RESIDENCE_PAGES) == [] and second.urls(TELEGRAM) == []
    assert "0 residence pages fetched" in capsys.readouterr().out


def test_state_file_format(tmp_path):
    state = tmp_path / "state.json"
    run(FakeSession(), state, "--dry-run")
    raw = state.read_bytes()
    assert raw.endswith(b"}\n") and b"\r\n" not in raw
    text = raw.decode("utf-8")
    data = json.loads(text)
    assert text == json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert "Péri" in text  # not \u00e9
    assert data["version"] == 1 and set(data["residences"]) == IDF_SLUGS
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_page_fetch_is_retried_at_most_3_times(tmp_path):
    state = tmp_path / "state.json"
    routes = {BEZONS_URL: requests.ConnectionError("reset")}
    for attempt in (1, 2, 3):
        session = FakeSession(routes)
        run(session, state, "--dry-run")
        fetched = session.urls(RESIDENCE_PAGES)
        assert len(fetched) == (9 if attempt == 1 else 1) and BEZONS_URL in fetched
        assert load(state)["residences"]["etudiant-bezons"]["geo"] == {"statut": "erreur_page", "essais": attempt}
    session = FakeSession(routes)
    run(session, state, "--dry-run")
    assert session.urls(RESIDENCE_PAGES) == []


def test_page_without_coordinates_is_never_fetched_again(tmp_path, capsys):
    state = tmp_path / "state.json"
    bare = FakeResponse(text='<html><body><address class="description-address"> </address></body></html>')
    run(FakeSession({BEZONS_URL: bare}), state, "--dry-run")
    assert load(state)["residences"]["etudiant-bezons"]["geo"] == {"statut": "introuvable", "essais": 1}
    assert "✅ Guy de Maupassant (Bezons): 1 available, from 492 €/month\n📍 distance unknown\n" in capsys.readouterr().out
    session = FakeSession()
    run(session, state, "--dry-run")
    assert session.urls(RESIDENCE_PAGES) == []


def test_residence_gone_from_listing_stays_in_state(tmp_path):
    state = tmp_path / "state.json"
    save(state, {"version": 1, "residences": {"old-one": {"nom": "Old", "disponibles": 0, "geo": {"statut": "ok"}}}})
    run(FakeSession(), state, "--dry-run")
    assert load(state)["residences"]["old-one"] == {"nom": "Old", "disponibles": 0, "geo": {"statut": "ok"}}


@pytest.mark.parametrize("content", ["{not json", "[]", '{"residences": 3}'])
def test_corrupt_state_starts_empty_with_a_warning(tmp_path, capsys, content):
    state = tmp_path / "state.json"
    state.write_text(content, encoding="utf-8")
    assert run(FakeSession(), state, "--dry-run") == 0
    assert "warning: state file" in capsys.readouterr().err
    assert set(load(state)["residences"]) == IDF_SLUGS


def test_all_regions_with_star(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FILTRE_REGION", "*")
    assert run(FakeSession(), tmp_path / "state.json", "--dry-run") == 0
    assert "Recouvrance (Brest): 2 available" in capsys.readouterr().out


# ------------------------------------------------------------------ sanity checks

def test_too_few_residences_exits_1(tmp_path, capsys):
    page = "<html><body><p>Maintenance</p></body></html>"
    assert run(FakeSession({bot.LISTING_URL: FakeResponse(text=page)}), tmp_path / "state.json") == 1
    assert "only 0 residences parsed" in capsys.readouterr().err
    assert not (tmp_path / "state.json").exists()


def test_unknown_region_exits_1_and_lists_regions(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FILTRE_REGION", "Normandie")
    assert run(FakeSession(), tmp_path / "state.json") == 1
    assert "Bretagne, Grand Est, Île-de-France" in capsys.readouterr().err


def test_listing_unreachable_after_3_tries_exits_1(tmp_path, capsys):
    session = FakeSession({bot.LISTING_URL: requests.ConnectionError("unreachable")})
    assert run(session, tmp_path / "state.json") == 1
    assert len(session.urls(bot.LISTING_URL)) == 3
    assert "could not be fetched after 3 tries" in capsys.readouterr().err


def test_listing_recovers_on_third_try(tmp_path):
    replies = iter([FakeResponse(status=503), requests.Timeout("slow"), FakeResponse(text=LISTING)])
    session = FakeSession({bot.LISTING_URL: lambda url, kwargs: next(replies)})
    assert run(session, tmp_path / "state.json", "--dry-run") == 0


# ------------------------------------------------------------------ nothing may be lost silently

def listing_without(slug):
    """The listing fixture with one residence removed."""
    start = LISTING.index('<li class="residences-index__item">', LISTING.rindex("<li", 0, LISTING.index(slug)))
    end = LISTING.index("</li>", LISTING.index(slug)) + len("</li>")
    assert slug not in LISTING[:start] + LISTING[end:]
    return LISTING[:start] + LISTING[end:]


def listing_session(html, **routes):
    return FakeSession({bot.LISTING_URL: FakeResponse(text=html), **routes})


def test_dry_run_with_a_filter_changes_nothing_but_the_cache(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state.json"
    run(FakeSession(), state, "--dry-run")  # warm the location cache
    stored = load(state)["residences"]
    assert set(stored) == IDF_SLUGS and all(entry["geo"]["statut"] == "ok" for entry in stored.values())
    # No availability is recorded at all, not even for residences that are simply complet.
    assert not any("disponibles" in entry for entry in stored.values())
    before = state.read_bytes()
    monkeypatch.setenv("PRIX_MAX", "400")  # filters out Bezons (492 €), keeps Jazz JA (342 €)
    assert run(FakeSession(), state, "--dry-run") == 0
    assert "filtered: Guy de Maupassant" in capsys.readouterr().out
    assert state.read_bytes() == before


def test_filtered_residence_is_alerted_once_the_filter_is_loosened(tmp_path, monkeypatch, telegram):
    state = tmp_path / "state.json"
    monkeypatch.setenv("PRIX_MAX", "400")
    first = FakeSession()
    assert run(first, state) == 0
    assert "Guy de Maupassant" not in "".join(first.sent_texts())
    assert "disponibles" not in load(state)["residences"]["etudiant-bezons"]  # pending, not acknowledged

    monkeypatch.setenv("PRIX_MAX", "600")
    second = FakeSession()
    assert run(second, state) == 0
    assert "✅ Guy de Maupassant (Bezons): 1 available" in "".join(second.sent_texts())
    assert load(state)["residences"]["etudiant-bezons"]["disponibles"] == 1


def test_complet_available_complet_available_alerts_twice(tmp_path, telegram):
    state = tmp_path / "state.json"
    full = LISTING.replace(
        '<span class="residences-index__meta residences-index__meta--available">· 1 disponible</span>',
        '<span class="residences-index__meta residences-index__meta--full">· complet</span>')
    assert full != LISTING
    sent = []
    for html in (full, LISTING, LISTING, full, LISTING):
        session = listing_session(html)
        assert run(session, state) == 0
        sent.append("Guy de Maupassant" in "".join(session.sent_texts()))
    assert sent == [False, True, False, False, True]


def test_residence_that_leaves_the_listing_and_returns_is_alerted_again(tmp_path, telegram):
    state = tmp_path / "state.json"
    assert run(FakeSession(), state) == 0
    assert load(state)["residences"]["etudiant-bezons"]["disponibles"] == 1

    gone = listing_session(listing_without("etudiant-bezons"))
    assert run(gone, state) == 0
    entry = load(state)["residences"]["etudiant-bezons"]
    assert entry["disponibles"] == 0 and entry["geo"]["statut"] == "ok"  # forgotten, location kept
    assert gone.urls(TELEGRAM) == []

    back = FakeSession()
    assert run(back, state) == 0
    assert "✅ Guy de Maupassant (Bezons): 1 available" in "".join(back.sent_texts())
    assert back.urls(RESIDENCE_PAGES) == []  # and its page is not fetched again


def test_wording_change_on_the_whole_page_fails_loudly(tmp_path, capsys, telegram):
    # "complet" becomes "plein" everywhere: without the check the bot would see 0 available for ever.
    session = listing_session(LISTING.replace("· complet", "· plein"))
    assert run(session, tmp_path / "state.json") == 1
    err = capsys.readouterr().err
    assert "availability not recognised" in err and "'plein'" in err
    assert session.urls(TELEGRAM) == [] and session.urls(RESIDENCE_PAGES) == []


def test_single_unknown_status_is_announced_once_then_a_real_opening_alerts(tmp_path, capsys, telegram):
    state = tmp_path / "state.json"
    soon = LISTING.replace(
        '<span class="residences-index__meta residences-index__meta--full">· complet</span>',
        '<span class="residences-index__meta residences-index__meta--soon">· ouverture prochaine</span>', 1)
    slug = "residence-etudiants-joinville-le-pont-les-nouveaux-ponts-arpej-2"
    assert bot.parse_residences(soon)[0]["slug"] == slug

    first = listing_session(soon)
    assert run(first, state) == 0
    assert '⚠️ Les Nouveaux Ponts – Joinville Le Pont (Joinville-le-Pont): unrecognised status ' \
           '"ouverture prochaine" (check the site), from 450 €/month' in "".join(first.sent_texts())
    assert "unrecognised status 'ouverture prochaine'" in capsys.readouterr().err
    assert load(state)["residences"][slug]["statut_inconnu"] == "ouverture prochaine"

    second = listing_session(soon)
    assert run(second, state) == 0
    assert second.urls(TELEGRAM) == []  # same wording: not repeated every 15 minutes

    opened = listing_session(soon.replace(
        '<span class="residences-index__meta residences-index__meta--soon">· ouverture prochaine</span>',
        '<span class="residences-index__meta residences-index__meta--available">· 3 disponibles</span>'))
    assert run(opened, state) == 0
    assert "✅ Les Nouveaux Ponts – Joinville Le Pont (Joinville-le-Pont): 3 available" in "".join(opened.sent_texts())
    entry = load(state)["residences"][slug]
    assert entry["disponibles"] == 3 and "statut_inconnu" not in entry


def test_placeholder_page_is_retried_instead_of_cached_as_no_coordinates(tmp_path):
    state = tmp_path / "state.json"
    placeholder = FakeResponse(text="<html><body><h1>Checking your browser…</h1></body></html>")
    run(FakeSession({BEZONS_URL: placeholder}), state, "--dry-run")
    assert load(state)["residences"]["etudiant-bezons"]["geo"] == {"statut": "erreur_page", "essais": 1}
    session = FakeSession()  # the real page is back
    run(session, state, "--dry-run")
    assert session.urls(RESIDENCE_PAGES) == [BEZONS_URL]
    assert load(state)["residences"]["etudiant-bezons"]["geo"]["statut"] == "ok"


# ------------------------------------------------------------------ optional parts never block alerts

def test_first_transit_failure_stops_the_lookups_for_the_run(tmp_path, monkeypatch, capsys, telegram):
    monkeypatch.setenv("PRIM_API_KEY", "prim-secret-key-0123")
    session = FakeSession({bot.PRIM_URL: requests.Timeout("read timed out")})
    assert run(session, tmp_path / "state.json") == 0
    assert len(session.urls(bot.PRIM_URL)) == 1  # two alerts, four lookups wanted, one attempted
    text = "".join(session.sent_texts())
    assert "✅ Guy de Maupassant (Bezons)" in text and "by transit" not in text  # alerts still go out
    out, err = capsys.readouterr()
    assert "prim-secret-key-0123" not in out + err


def test_transit_timeout_is_shorter_than_the_default(tmp_path, monkeypatch, telegram):
    monkeypatch.setenv("PRIM_API_KEY", "k")
    session = FakeSession({bot.PRIM_URL: FakeResponse(payload={"journeys": [{"duration": 1500}]})})
    assert run(session, tmp_path / "state.json") == 0
    timeouts = {kwargs["timeout"] for _, url, kwargs in session.calls if url.startswith(bot.PRIM_URL)}
    assert timeouts == {bot.PRIM_TIMEOUT} and bot.PRIM_TIMEOUT < bot.TIMEOUT


@pytest.mark.parametrize("payload", [{"journeys": 5}, {"journeys": "none"}, {"journeys": {"duration": 60}}])
def test_malformed_transit_answer_is_no_journey(payload):
    session = FakeSession({bot.PRIM_URL: FakeResponse(payload=payload)})
    assert bot.transit_minutes(session, "k", (48.93, 2.21), bot.WORK, datetime.date(2026, 12, 21)) is None


def test_crash_in_the_transit_step_does_not_stop_the_alerts(tmp_path, monkeypatch, capsys, telegram):
    monkeypatch.setenv("PRIM_API_KEY", "k")

    def boom(*args, **kwargs):
        raise TypeError("unexpected")

    monkeypatch.setattr(bot, "add_transit", boom)
    session = FakeSession()
    assert run(session, tmp_path / "state.json") == 0
    assert "✅ Guy de Maupassant (Bezons)" in "".join(session.sent_texts())
    assert "transit: unexpected TypeError" in capsys.readouterr().err


# ------------------------------------------------------------------ Telegram delivery details

def test_rate_limited_send_waits_and_retries_once(monkeypatch, capsys):
    waits = []
    monkeypatch.setattr(bot.time, "sleep", waits.append)
    replies = iter([
        FakeResponse(status=429, payload={"ok": False, "description": "Too Many Requests: retry after 3",
                                          "parameters": {"retry_after": 3}}),
        FakeResponse(payload={"ok": True}),
    ])
    session = FakeSession({TELEGRAM: lambda url, kwargs: next(replies)})
    assert bot.send_telegram(session, TOKEN, "1", "hello") is True
    assert waits == [3] and len(session.urls(TELEGRAM)) == 2


def test_rate_limit_is_retried_only_once_and_never_for_long(monkeypatch, capsys):
    monkeypatch.setattr(bot.time, "sleep", lambda seconds: None)
    busy = FakeResponse(status=429, payload={"ok": False, "parameters": {"retry_after": 2}})
    session = FakeSession({TELEGRAM: busy})
    assert bot.send_telegram(session, TOKEN, "1", "hello") is False
    assert len(session.urls(TELEGRAM)) == 2
    too_long = FakeSession({TELEGRAM: FakeResponse(status=429, payload={"ok": False, "parameters": {"retry_after": 3600}})})
    assert bot.send_telegram(too_long, TOKEN, "1", "hello") is False
    assert len(too_long.urls(TELEGRAM)) == 1


def test_pause_between_two_messages_of_the_same_run(monkeypatch):
    waits = []
    monkeypatch.setattr(bot.time, "sleep", waits.append)
    session = FakeSession()
    accepted, failed = bot.deliver([("m1", ["a1"]), ("m2", ["a2"])], {"token": TOKEN, "chat_id": "1"}, False, session)
    assert accepted == ["a1", "a2"] and failed is False and waits == [bot.TELEGRAM_PAUSE]


def test_malformed_token_is_not_leaked_in_its_url_encoded_form(tmp_path, capsys, monkeypatch):
    # A token pasted with a space: requests would print it as "AA%20bad%20token" in its error text.
    token = "123456:AA bad token"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "4242")
    error = requests.ConnectionError("HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries "
                                     "exceeded with url: /bot123456:AA%20bad%20token/sendMessage")
    assert run(FakeSession({TELEGRAM: error}), tmp_path / "state.json") == 1
    out, err = capsys.readouterr()
    assert "send failed: ConnectionError" in err
    assert "bad" not in out + err and "123456:AA" not in out + err
