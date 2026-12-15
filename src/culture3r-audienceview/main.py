"""Convert Culture Trois-Rivières performances from the AudienceView API to schema.org JSON-LD.

Culture Trois-Rivières (culture3r.com) sells tickets with AudienceView
Unlimited (billets.culture3r.com). Its WebAPI gives the calendar listings that
the ticket site shows, with prices and availability that the website feed
(src/culture3r) doesn't have:

    POST https://api.billets.culture3r.com/app/WebAPI/v2/session/authenticateUser
    POST https://api.billets.culture3r.com/app/WebAPI/v2/content   (TScontentBO search)

The API user is `dici.ca`, set up by AudienceView for Culture Mauricie (DICI.ca).
Its password is read from AUDIENCEVIEW_PASSWORD (GitHub secret
CULTURE3R_AUDIENCEVIEW_PASSWORD). The session is held by cookies, so one
requests.Session does the whole run.

The calendar search (object_type_filter P = performances) returns one
SearchResults row per performance. Each row becomes a schema:Event, except
that an exhibition's daily visiting slots become one Event. The output is
expanded JSON-LD in OUTPUT_FILE, for the artsdata-pipeline-action to push.
The full mapping is in README.md.

Usage:
    AUDIENCEVIEW_PASSWORD=... python src/culture3r-audienceview/main.py --save-raw raw.json
    python src/culture3r-audienceview/main.py --input raw.json   # convert a saved response
    ... --drift-report drift.json   # also list problems that need a code change
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import date, datetime
from itertools import groupby
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, XSD
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

###############################################################################
# Configuration
###############################################################################

API_ROOT = "https://api.billets.culture3r.com/app/WebAPI/v2"
ONLINE = "https://billets.culture3r.com/Online/"
# Base of the URIs of the entities made here: events are ID_BASE + performance ID.
ID_BASE = "https://billets.culture3r.com/id/"
API_USER = os.environ.get("AUDIENCEVIEW_USERNAME", "dici.ca")
OUTPUT_FILE = "output/culture3r-audienceview-events.jsonld"
USER_AGENT = "ArtsdataOrionBot/1.0 (https://artsdata.ca/; info@culturecreates.com)"
TZ = ZoneInfo("America/Toronto")
PAGE_SIZE = 100
MAX_PAGES = 50

SCHEMA = Namespace("http://schema.org/")
ARTSDATA = Namespace("http://kg.artsdata.ca/resource/")
SITE = "https://www.culture3r.com"

ORGANIZER = {
    "id": f"{SITE}/#organization",
    "name": "Culture Trois-Rivières",
    "sameAs": ARTSDATA["K16-40"],
    "url": f"{SITE}/",
}

# venue_short_description (normalized with key()) -> Artsdata place ID.
# AudienceView has a venue_id per seating plan (venue_name "..._réservé",
# "... AdmGen"), so places are matched on the short description instead.
# Unmatched venues are logged and go out without sameAs.
VENUES = {
    "salle j.- antonio-thompson": "K2-187",
    "salle j.-antonio-thompson": "K2-187",
    "salle louis-philippe-poisson": "K5-454",
    "salle anais-allard-rousseau": "K2-196",
    "theatre du cegep de trois-rivieres": "K16-246",
    "musee borealis": "K5-694",
    "centre d'exposition raymond-lasnier": "K5-453",
    "espace pauline-julien": "K5-456",
    "bibliotheque aline-piche": "K5-457",
    "cathedrale de l'assomption de trois-rivieres": "K5-738",
    "chapelle du seminaire saint-joseph": "K5-696",
    "chapelle du musee des ursulines de trois-rivieres": "K4-1390",
    "embarcations electriques": "K5-1090",
}

# category (normalized with key()) -> Artsdata event type concept.
EVENT_TYPES = {
    "chanson": "Chanson",
    "humour": "ComedyPerformance",
    "theatre": "TheatrePerformance",
    "danse": "DancePerformance",
    "cirque": "CircusPerformance",
    "musique": "MusicPerformance",
    "varietes": "VarietyPerformance",
    "projections": "ScreeningEvent",
    "conference": "Conference",
    "atelier": "WorkshopEvent",
    "atelier de cinema d'animation": "WorkshopEvent",
    "conte et atelier": "StorytellingPerformance",
    "exposition": "ExhibitionEvent",
}
# Categories that are programme labels, not kinds of event.
IGNORED_CATEGORIES = {"inaugurale"}

# data9 is a type code that is also set when category is empty or "Inaugurale".
# Codes inferred on 2026-11-30 from the rows that have both (e.g. 5 is on all
# 76 Humour rows). 6 is on both Chanson and Musique rows, so it maps to the
# broader MusicPerformance. Used only when category gives no type.
DATA9_TYPES = {
    "2": "CircusPerformance",
    "3": "Conference",
    "4": "DancePerformance",
    "5": "ComedyPerformance",
    "6": "MusicPerformance",
    "7": "TheatrePerformance",
    "8": "VarietyPerformance",
    "10": "ExhibitionEvent",
    "14": "StorytellingPerformance",
    "15": "WorkshopEvent",
    "18": "ScreeningEvent",
}

FRENCH_MONTHS = {m: i for i, m in enumerate(
    ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre", "novembre", "decembre"], 1)}
# data2 on exhibitions, e.g. "Du 19 septembre 2026 au 10 janvier 2027" or "Du 26 septembre au 13 décembre 2026".
RUN = re.compile(r"du (\d{1,2})(?:er)? ?([a-z]+)? ?(\d{4})? au (\d{1,2})(?:er)? ([a-z]+) (\d{4})")

# availability_status -> schema:availability. E and G mean seats are
# available, L few left (availability_num 1-4), S none (availability_num 0).
AVAILABILITY = {"E": SCHEMA.InStock, "G": SCHEMA.InStock, "L": SCHEMA.LimitedAvailability, "S": SCHEMA.SoldOut}
# U: sales not open (availability_num -1, prices 0.00 as placeholders; seen
# 2026-12-04). The offer then gets no price, no availability and no free flag.
NO_SALES = {"U"}

# Rows that are not public events: museum admission time slots, and test
# performances.
SKIP_GROUPS = {"entree au musee"}
SKIP_NAME = re.compile(r"^(test|lorem ipsum)", re.IGNORECASE)

# TEMPORARY, until the Footlight graph culture-creates/footlight/culture3r-com
# is removed. Footlight already minted many of these performances, but most of
# its titles differ slightly ("BEN ET JARROD COUCOU!" vs "BEN ET JARROD –
# COUCOU!"), so Artsdata doesn't link our events to those IDs, and auto-minting
# would hold them back as potential duplicates. link_existing_events() looks up
# the Artsdata event at the same venue and start time and adds schema:sameAs to
# it. To remove: delete this block, link_existing_events() and its call in main().
SPARQL_ENDPOINT = "https://query.artsdata.ca/query"
EXISTING_EVENTS_QUERY = """
SELECT ?k ?start ?place (SAMPLE(?n) AS ?name) WHERE {
  VALUES ?place { %s }
  GRAPH <http://kg.artsdata.ca/core> {
    ?k a <http://schema.org/Event> ;
       <http://schema.org/location> ?place ;
       <http://schema.org/startDate> ?start .
    OPTIONAL { ?k <http://schema.org/name> ?n }
  }
  FILTER(STRSTARTS(STR(?k), "http://kg.artsdata.ca/resource/K"))
  FILTER(DATATYPE(?start) = <http://www.w3.org/2001/XMLSchema#dateTime> && ?start >= NOW())
}
GROUP BY ?k ?start ?place
"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

# Problems that need a code change (a VENUES, EVENT_TYPES, DATA9_TYPES or
# AVAILABILITY entry, or a fix for a changed API response), written to
# --drift-report for the culture3r-audienceview-heal workflow. Keys are only
# present when there is a problem. See "Automatic repair" in README.md.
DRIFT: Dict[str, Any] = {}
DRIFT_SEEN: Dict[str, set] = {}


def report_drift(kind: str, item: Any, unique: Any = None) -> bool:
    """Add item to DRIFT[kind] unless an item with the same `unique` value
    (default: the item itself) is there. True when it was added, so each
    problem is logged once."""
    unique = json.dumps(item, sort_keys=True) if unique is None else unique
    seen = DRIFT_SEEN.setdefault(kind, set())
    if unique in seen:
        return False
    seen.add(unique)
    DRIFT.setdefault(kind, []).append(item)
    return True


class AuthenticationError(RuntimeError):
    """The API refused the login (e.g. expired password): fixed by a person, not by code."""


###############################################################################
# Helpers
###############################################################################


def key(value: str) -> str:
    """Lower case, no accents, single spaces: for matching venue and category names."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return " ".join(value.casefold().replace("’", "'").split())


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", key(value)).strip("-")


def unwrap(value: Any) -> Any:
    """Properties come as {"standard": ..., "input": ..., "display": ...}; keep the
    standard value. Dates are one-item lists."""
    if isinstance(value, dict):
        for k in ("standard", "value", "input", "display"):
            if k in value:
                return unwrap(value[k])
    if isinstance(value, list) and len(value) == 1:
        return unwrap(value[0])
    return value


def text(value: Any) -> str:
    value = unwrap(value)
    if value is None or isinstance(value, list):
        return ""
    return html.unescape(str(value)).replace("\xa0", " ").replace("​", "").strip()


def html_to_text(value: Any) -> str:
    """Plain text of an HTML fragment: one line per <br>, a blank line between blocks."""
    raw = text(value)
    if "<" not in raw:
        return raw
    node = BeautifulSoup(raw, "html.parser")
    for br in node.find_all("br"):
        br.replace_with("\n")
    for block in node.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"]):
        block.append("\n\n")
    lines = [" ".join(line.split()) for line in node.get_text().split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_datetime(value: Any) -> Optional[datetime]:
    """Dates are local times like 2026-12-03T20:00:00.000."""
    raw = text(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        if report_drift("unparsed_dates", raw):
            logging.warning("Cannot parse date %r", raw)
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=TZ)


def date_literal(moment: datetime) -> Literal:
    return Literal(moment.astimezone(TZ).replace(microsecond=0).isoformat(), datatype=XSD.dateTime)


def price(value: Any) -> Optional[str]:
    raw = text(value).replace("$", "").replace(",", ".")
    try:
        return f"{float(raw):.2f}" if raw else None
    except ValueError:
        return None


def ticket_url(row: Dict[str, Any]) -> str:
    """The ticket page of a performance, chosen the way culture3r.com does:
    the seat map (mapSelect) for reserved seating, otherwise best available
    (seatSelect). The seat map of a general admission performance only says
    the page isn't available; seatSelect works for both kinds, so it is also
    used when venue_type has another value."""
    performance_id = text(row.get("id"))
    if text(row.get("venue_type")) == "reserved":
        return (f"{ONLINE}mapSelect.asp?doWork::WSmap::loadMap=Load&createBO::WSmap=1"
                f"&BOparam::WSmap::loadMap::performance_ids={performance_id}")
    return (f"{ONLINE}seatSelect.asp?createBO::WSmap=1"
            f"&BOparam::WSmap::loadBestAvailable::performance_ids={performance_id}")


def heading(row: Dict[str, Any]) -> str:
    """The description's first <h2>: the show title (or, for some theatre, the producer)."""
    match = re.search(r"<h2[^>]*>(.*?)</h2>", text(row.get("description")), re.S | re.I)
    return " ".join(html_to_text(match.group(1)).split()) if match else ""


def title(row: Dict[str, Any]) -> str:
    """`name` is an internal code (CEG_20261203). The artist or show is in
    short_description and the show title in the description's first <h2>; the
    website shows them as "ARTIST – TITLE" (same for 226 of 228 performances
    on 2026-11-30), so this does the same."""
    main_title = text(row.get("short_description")) or text(row.get("name"))
    subtitle = heading(row)
    if subtitle and key(subtitle) != key(main_title):
        return f"{main_title} – {subtitle}"
    return main_title


def exhibition_run(row: Dict[str, Any]) -> Optional[tuple]:
    """(first day, last day) of an exhibition from data2, or None."""
    match = RUN.search(key(text(row.get("data2"))))
    if not match:
        return None
    d1, m1, y1, d2, m2, y2 = match.groups()
    try:
        end = date(int(y2), FRENCH_MONTHS[m2], int(d2))
        start_month = FRENCH_MONTHS[m1] if m1 else end.month
        start_year = int(y1) if y1 else (end.year if start_month <= end.month else end.year - 1)
        start = date(start_year, start_month, int(d1))
    except (KeyError, ValueError):
        return None
    return (start, end) if start <= end else None


###############################################################################
# AudienceView API
###############################################################################


def new_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"})
    retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=None)
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def call(session: requests.Session, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    response = session.post(f"{API_ROOT}/{path}", json=payload, timeout=120)
    try:
        data = response.json()
    except ValueError:
        response.raise_for_status()
        raise
    if response.status_code >= 400 or "exception" in data or "error" in data:
        detail = data.get("exception") or data.get("error") or data
        raise RuntimeError(f"AudienceView {path} failed ({response.status_code}): {json.dumps(detail, ensure_ascii=False)}")
    return data


def authenticate(session: requests.Session, password: str) -> None:
    try:
        call(session, "session/authenticateUser", {"userid": API_USER, "password": password})
    except RuntimeError as error:
        raise AuthenticationError(str(error)) from error
    logging.info("Authenticated as %s", API_USER)


def search_payload(method: str, page: Optional[int] = None) -> Dict[str, Any]:
    # "SearchResults" must be requested whole: "SearchResults::name" returns null.
    payload: Dict[str, Any] = {
        "actions": [{"method": method}],
        "get": ["SearchResultsInfo::total_records", "SearchResultsInfo::current_page",
                "SearchResultsInfo::total_pages", "SearchResults"],
        "objectName": "artsdataSearch",
    }
    if method == "search":
        payload["set"] = {"SearchCriteria::object_type_filter": "P", "SearchResultsInfo::page_size": str(PAGE_SIZE)}
    if page is not None:
        payload["set"] = {"SearchResultsInfo::current_page": str(page)}
    return payload


def fetch_pages(session: requests.Session) -> List[Dict[str, Any]]:
    """All pages of the performance calendar, as raw API responses."""
    pages = [call(session, "content", search_payload("search"))]
    info = pages[0].get("data", {})
    total_pages = int(text(info.get("SearchResultsInfo::total_pages")) or 1)
    logging.info("%s performances on %s pages", text(info.get("SearchResultsInfo::total_records")) or "?", total_pages)
    for page in range(2, min(total_pages, MAX_PAGES) + 1):
        pages.append(call(session, "content", search_payload("getPage", page)))
    try:
        call(session, "content", {"objectRelease": "artsdataSearch"})
        session.post(f"{API_ROOT}/session/logout", json={}, timeout=30)
    except (RuntimeError, requests.RequestException) as error:
        logging.info("Logout: %s", error)
    return pages


def rows_of(page: Dict[str, Any]) -> List[Dict[str, Any]]:
    """SearchResults rows of one response. Rows are keyed "0", "1", ...; the
    object also has a "state" key that is not a row."""
    results = (page.get("data") or {}).get("SearchResults") or {}
    if isinstance(results, list):
        return [row for row in results if isinstance(row, dict)]
    return [row for k, row in results.items() if k.isdigit() and isinstance(row, dict)]


###############################################################################
# Conversion
###############################################################################


def add_organizer(g: Graph) -> URIRef:
    iri = URIRef(ORGANIZER["id"])
    g.add((iri, RDF.type, SCHEMA.Organization))
    g.add((iri, SCHEMA.name, Literal(ORGANIZER["name"], lang="fr")))
    g.add((iri, SCHEMA.url, URIRef(ORGANIZER["url"])))
    g.add((iri, SCHEMA.sameAs, ORGANIZER["sameAs"]))
    return iri


def organizer_of(g: Graph, row: Dict[str, Any], culture3r: URIRef) -> URIRef:
    """Rentals (series AS-Location) are organized by the renter; everything
    else (AS-Diffusion, Arts visuels, Patrimoine) by Culture Trois-Rivières."""
    renter = text(row.get("organization_short_description"))
    if text(row.get("series_name")) != "AS-Location" or not renter:
        return culture3r
    iri = URIRef(f"{ID_BASE}{text(row.get('organization_id')) or 'organization-' + slug(renter)}")
    g.add((iri, RDF.type, SCHEMA.Organization))
    g.add((iri, SCHEMA.name, Literal(renter, lang="fr")))
    return iri


def add_venue(g: Graph, row: Dict[str, Any]) -> Optional[URIRef]:
    name = text(row.get("venue_short_description")) or text(row.get("venue_name"))
    if not name:
        return None
    iri = URIRef(f"{ID_BASE}venue-{slug(name)}")
    if (iri, RDF.type, SCHEMA.Place) in g:
        return iri
    g.add((iri, RDF.type, SCHEMA.Place))
    g.add((iri, SCHEMA.name, Literal(name, lang="fr")))
    address = BNode()
    g.add((iri, SCHEMA.address, address))
    g.add((address, RDF.type, SCHEMA.PostalAddress))
    region = text(row.get("state")).removeprefix("CA-") or "QC"
    for prop, value in ((SCHEMA.streetAddress, text(row.get("street"))),
                        (SCHEMA.addressLocality, text(row.get("city")) or "Trois-Rivières"),
                        (SCHEMA.addressRegion, region),
                        (SCHEMA.postalCode, text(row.get("zip"))),
                        (SCHEMA.addressCountry, text(row.get("country")) or "CA")):
        if value:
            g.add((address, prop, Literal(value)))
    lat, lon = text(row.get("latitude")), text(row.get("longitude"))
    if lat and lon:
        geo = BNode()
        g.add((iri, SCHEMA.geo, geo))
        g.add((geo, RDF.type, SCHEMA.GeoCoordinates))
        g.add((geo, SCHEMA.latitude, Literal(lat)))
        g.add((geo, SCHEMA.longitude, Literal(lon)))
    artsdata_id = VENUES.get(key(name))
    if artsdata_id:
        g.add((iri, SCHEMA.sameAs, ARTSDATA[artsdata_id]))
    else:
        if report_drift("unmapped_venues", {"name": name, "street": text(row.get("street")), "city": text(row.get("city")),
                                            "zip": text(row.get("zip")), "example_performance": text(row.get("id"))}, key(name)):
            logging.warning("Venue %r has no Artsdata ID in VENUES", name)
    return iri


def event_type(row: Dict[str, Any]) -> Optional[str]:
    category = key(text(row.get("category")))
    if category and category not in IGNORED_CATEGORIES:
        if category in EVENT_TYPES:
            return EVENT_TYPES[category]
        if report_drift("unmapped_categories", {"category": text(row.get("category")), "example_title": title(row)}, category):
            logging.warning("Category %r has no entry in EVENT_TYPES or IGNORED_CATEGORIES", text(row.get("category")))
    code = text(row.get("data9"))
    if code and code not in DATA9_TYPES:
        if report_drift("unmapped_type_codes", {"data9": code, "category": text(row.get("category")),
                                                "example_title": title(row)}, code):
            logging.warning("Type code data9=%r has no entry in DATA9_TYPES", code)
    return DATA9_TYPES.get(code)


def add_offer(g: Graph, event: URIRef, row: Dict[str, Any]) -> None:
    url = ticket_url(row)
    status = text(row.get("availability_status"))
    low, high = (None, None) if status in NO_SALES else (price(row.get("min_price")), price(row.get("max_price")))
    low, high = low or high, high or low
    offer = URIRef(f"{event}#offer")
    g.add((event, SCHEMA.offers, offer))
    g.add((offer, SCHEMA.url, URIRef(url)))
    if low and high and low != high:
        g.add((offer, RDF.type, SCHEMA.AggregateOffer))
        g.add((offer, SCHEMA.lowPrice, Literal(low, datatype=XSD.decimal)))
        g.add((offer, SCHEMA.highPrice, Literal(high, datatype=XSD.decimal)))
    else:
        g.add((offer, RDF.type, SCHEMA.Offer))
        if low:
            g.add((offer, SCHEMA.price, Literal(low, datatype=XSD.decimal)))
    if low:
        g.add((offer, SCHEMA.priceCurrency, Literal("CAD")))
        if float(high) == 0:
            g.add((event, SCHEMA.isAccessibleForFree, Literal(True)))
    availability = AVAILABILITY.get(status)
    if availability:
        g.add((offer, SCHEMA.availability, availability))
    elif status and status not in NO_SALES:
        if report_drift("unmapped_availability", {"availability_status": status, "availability_num": text(row.get("availability_num")),
                                                  "example_title": title(row)}, status):
            logging.warning("availability_status %r has no entry in AVAILABILITY or NO_SALES", status)
    on_sale = parse_datetime(row.get("on_sale_date"))
    if on_sale:
        g.add((offer, SCHEMA.validFrom, date_literal(on_sale)))


def add_event(g: Graph, rows: List[Dict[str, Any]], iri: URIRef, culture3r: URIRef) -> None:
    """One Event from one row, or from an exhibition's daily slots (rows sorted by start)."""
    first, last = rows[0], rows[-1]
    g.add((iri, RDF.type, SCHEMA.Event))
    g.add((iri, SCHEMA.name, Literal(title(first), lang="fr")))
    if len(rows) == 1:
        g.add((iri, SCHEMA.identifier, Literal(text(first.get("id")))))
    description = next((html_to_text(r.get("description")) for r in rows if text(r.get("description"))), "")
    if description:
        g.add((iri, SCHEMA.description, Literal(description, lang="fr")))
    g.add((iri, SCHEMA.url, URIRef(ticket_url(first))))
    start = parse_datetime(first.get("start_date"))
    end = parse_datetime(last.get("end_date")) or (parse_datetime(last.get("start_date")) if len(rows) > 1 else None)
    run = exhibition_run(first) if len(rows) > 1 or is_exhibition_slot(first) else None
    if not run and (len(rows) > 1 or is_exhibition_slot(first)) and text(first.get("data2")):
        # Falls back to the first and last slot, but the run text has a new form.
        if report_drift("unparsed_exhibition_runs", {"data2": text(first.get("data2")), "title": title(first)}):
            logging.warning("Cannot parse the exhibition run %r", text(first.get("data2")))
    if run:
        # The whole run, as dates: the daily slots only cover the days left.
        g.add((iri, SCHEMA.startDate, Literal(run[0].isoformat(), datatype=XSD.date)))
        g.add((iri, SCHEMA.endDate, Literal(run[1].isoformat(), datatype=XSD.date)))
    else:
        g.add((iri, SCHEMA.startDate, date_literal(start)))
        if end and end > start:
            g.add((iri, SCHEMA.endDate, date_literal(end)))
    image = next((text(r.get("image1")) for r in rows if text(r.get("image1"))), "")
    if image:
        g.add((iri, SCHEMA.image, URIRef(urljoin(ONLINE, image))))

    g.add((iri, SCHEMA.organizer, organizer_of(g, first, culture3r)))
    venue = add_venue(g, first)
    if venue:
        g.add((iri, SCHEMA.location, venue))
    else:
        logging.warning("No venue for %s", iri)
        report_drift("events_without_venue", str(iri))

    types = {t for t in (event_type(r) for r in rows) if t}
    if len(rows) > 1:
        types.add("ExhibitionEvent")
    for concept in sorted(types):
        g.add((iri, SCHEMA.additionalType, ARTSDATA[concept]))

    # sales_status is always S (on sale); the API has no cancelled flag.
    g.add((iri, SCHEMA.eventStatus, SCHEMA.EventScheduled))
    g.add((iri, SCHEMA.eventAttendanceMode, SCHEMA.OfflineEventAttendanceMode))
    add_offer(g, iri, first)


def keep(row: Dict[str, Any], today: date) -> bool:
    if text(row.get("object_type")) != "P" or not text(row.get("id")) or not title(row):
        return False
    if key(text(row.get("group"))) in SKIP_GROUPS or SKIP_NAME.match(title(row)) or SKIP_NAME.match(text(row.get("name"))):
        return False
    start = parse_datetime(row.get("start_date"))
    if not start:
        return False
    end = parse_datetime(row.get("end_date")) or start
    return end.date() >= today


def is_exhibition_slot(row: Dict[str, Any]) -> bool:
    """Exhibitions are sold as one performance per day, with visiting hours as
    start and end on the same day."""
    start, end = parse_datetime(row.get("start_date")), parse_datetime(row.get("end_date"))
    return bool(start and end and end.date() == start.date() and end > start)


def convert(pages: List[Dict[str, Any]], today: Optional[date] = None) -> Graph:
    today = today or datetime.now(TZ).date()
    g = Graph()
    g.bind("schema", SCHEMA)
    culture3r = add_organizer(g)
    all_rows = [row for page in pages for row in rows_of(page)]
    rows = sorted((r for r in all_rows if keep(r, today)), key=lambda r: text(r.get("start_date")))

    events = 0
    for row in rows:
        if not is_exhibition_slot(row):
            add_event(g, [row], URIRef(f"{ID_BASE}{text(row['id'])}"), culture3r)
            events += 1

    def exhibition_key(row):
        return slug(text(row.get("short_description"))), slug(text(row.get("venue_short_description")))

    slots = sorted((r for r in rows if is_exhibition_slot(r)), key=lambda r: (exhibition_key(r), text(r.get("start_date"))))
    for (name, venue), group in groupby(slots, key=exhibition_key):
        add_event(g, list(group), URIRef(f"{ID_BASE}exhibition-{name}-{venue}"), culture3r)
        events += 1

    logging.info("%s rows, %s kept, %s events", len(all_rows), len(rows), events)
    if not events:
        raise ValueError("No events produced; the API response may have changed (run with --save-raw to inspect it)")
    return g


def words(value: str) -> set:
    return {w for w in re.split(r"[^a-z0-9]+", key(value)) if len(w) > 2}


def link_existing_events(g: Graph) -> None:
    """TEMPORARY (see EXISTING_EVENTS_QUERY): add schema:sameAs from each event
    to the Artsdata event at the same venue and start time. When several
    Artsdata events share the venue and time, the one whose name shares words
    with ours is used; if that is still ambiguous, the event is left unlinked."""
    places = sorted(set(VENUES.values()))
    query = EXISTING_EVENTS_QUERY % " ".join(f"<{ARTSDATA[p]}>" for p in places)
    try:
        response = requests.get(SPARQL_ENDPOINT, params={"query": query}, timeout=120,
                                headers={"Accept": "application/sparql-results+json", "User-Agent": USER_AGENT})
        response.raise_for_status()
        bindings = response.json()["results"]["bindings"]
    except (requests.RequestException, ValueError, KeyError) as error:
        logging.warning("Could not look up existing Artsdata events, so none are linked: %s", error)
        return

    existing: Dict[tuple, List[tuple]] = {}
    for b in bindings:
        moment = datetime.fromisoformat(b["start"]["value"]).astimezone(TZ).replace(second=0, microsecond=0)
        existing.setdefault((b["place"]["value"], moment), []).append((b["k"]["value"], b.get("name", {}).get("value", "")))

    linked = ambiguous = 0
    for event in set(g.subjects(RDF.type, SCHEMA.Event)):
        start = g.value(event, SCHEMA.startDate)
        place = g.value(g.value(event, SCHEMA.location), SCHEMA.sameAs)
        if start is None or start.datatype != XSD.dateTime or place is None:
            continue  # exhibitions (dates only) and venues without an Artsdata ID
        moment = datetime.fromisoformat(str(start)).astimezone(TZ).replace(second=0, microsecond=0)
        candidates = existing.get((str(place), moment), [])
        if len(candidates) > 1:
            ours = words(str(g.value(event, SCHEMA.name)))
            candidates = [c for c in candidates if words(c[1]) & ours]
        if len(candidates) == 1:
            g.add((event, SCHEMA.sameAs, URIRef(candidates[0][0])))
            linked += 1
        elif candidates:
            ambiguous += 1
            logging.warning("Not linked, several Artsdata events at the same venue and time: %s %s",
                            event, [c[0] for c in candidates])
    logging.info("Linked %s events to existing Artsdata events (%s ambiguous)", linked, ambiguous)


###############################################################################
# Main
###############################################################################


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", help="Convert saved API responses (from --save-raw) instead of calling the API")
    parser.add_argument("--output", default=OUTPUT_FILE)
    parser.add_argument("--save-raw", help="Also save the API responses to this file")
    parser.add_argument("--today", help="Override today's date (YYYY-MM-DD), for tests")
    parser.add_argument("--no-link", action="store_true", help="Don't link events to existing Artsdata events")
    parser.add_argument("--drift-report", help="Write problems that need a code change to this JSON file "
                                               "(only created when there are any)")
    args = parser.parse_args()

    if not args.input and not os.environ.get("AUDIENCEVIEW_PASSWORD"):
        parser.error("Set AUDIENCEVIEW_PASSWORD (or use --input)")
    try:
        if args.input:
            with open(args.input, encoding="utf-8") as f:
                pages = json.load(f)
        else:
            with new_session() as session:
                authenticate(session, os.environ["AUDIENCEVIEW_PASSWORD"])
                pages = fetch_pages(session)
            if args.save_raw:
                with open(args.save_raw, "w", encoding="utf-8") as f:
                    json.dump(pages, f, ensure_ascii=False, indent=2)
                logging.info("Saved %s API responses to %s", len(pages), args.save_raw)

        graph = convert(pages, date.fromisoformat(args.today) if args.today else None)
    except (requests.ConnectionError, requests.Timeout, AuthenticationError):
        raise  # the API is down, or the password expired: not something a code change fixes
    except Exception as error:
        DRIFT["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        if args.drift_report and DRIFT:
            with open(args.drift_report, "w", encoding="utf-8") as f:
                json.dump(DRIFT, f, ensure_ascii=False, indent=2)
            logging.warning("Wrote drift report to %s: %s", args.drift_report, ", ".join(DRIFT))
    if not args.no_link:
        link_existing_events(graph)
    graph.serialize(destination=args.output, format="json-ld", auto_compact=False, indent=2)
    logging.info("Wrote %s triples to %s", len(graph), args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
