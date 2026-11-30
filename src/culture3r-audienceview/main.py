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
SearchResults row per performance. This script maps each row to a schema:Event
and writes expanded JSON-LD to OUTPUT_FILE, for the artsdata-pipeline-action
to push. The full mapping is in README.md.

Usage:
    AUDIENCEVIEW_PASSWORD=... python src/culture3r-audienceview/main.py
    python src/culture3r-audienceview/main.py --input raw.json   # convert a saved response
    AUDIENCEVIEW_PASSWORD=... python src/culture3r-audienceview/main.py --save-raw raw.json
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
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional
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
API_USER = os.environ.get("AUDIENCEVIEW_USERNAME", "dici.ca")
OUTPUT_FILE = "output/culture3r-audienceview-events.jsonld"
USER_AGENT = "ArtsdataOrionBot/1.0 (https://artsdata.ca/; info@culturecreates.com)"
TZ = ZoneInfo("America/Toronto")
PAGE_SIZE = 100
MAX_PAGES = 50

# Fields requested for each performance (TScontentBO SearchResults primitives).
FIELDS = [
    "id", "object_type", "name", "series_name", "short_description", "description", "meta_description",
    "start_date", "end_date", "on_sale_date", "category", "type", "group", "keywords",
    "image1", "image2", "app_image", "redirect",
    "min_price", "max_price", "availability_status", "availability_num", "sales_status", "sales_type",
    "organization_id", "organization_short_description",
    "venue_id", "venue_name", "venue_short_description", "venue_type",
    "street", "city", "state", "zip", "country", "latitude", "longitude",
    "data1", "data2", "data3", "data4", "data5",
]

SCHEMA = Namespace("http://schema.org/")
ARTSDATA = Namespace("http://kg.artsdata.ca/resource/")
SITE = "https://www.culture3r.com"

ORGANIZER = {
    "id": f"{SITE}/#organization",
    "name": "Culture Trois-Rivières",
    "sameAs": ARTSDATA["K16-40"],
    "url": f"{SITE}/",
}

# Venue name (normalized with key()) -> Artsdata place ID. Same places as
# VENUES in src/culture3r/main.py; AudienceView venue IDs are GUIDs, so they
# are matched by name. Unmatched venues are logged and go out without sameAs.
VENUES = {
    "salle j.-antonio-thompson": "K2-187",
    "salle j-antonio-thompson": "K2-187",
    "salle louis-philippe-poisson": "K5-454",
    "salle anais-allard-rousseau": "K2-196",
    "theatre du cegep de trois-rivieres": "K16-246",
    "borealis": "K5-694",
    "centre d'exposition raymond-lasnier": "K5-453",
    "espace pauline-julien": "K5-456",
    "bibliotheque aline-piche": "K5-457",
}

# AudienceView category or type (normalized with key()) -> Artsdata event type concept.
EVENT_TYPES = {
    "chanson": "Chanson",
    "humour": "ComedyPerformance",
    "theatre": "TheatrePerformance",
    "danse": "DancePerformance",
    "cirque": "CircusPerformance",
    "musique": "MusicPerformance",
    "variete": "VarietyPerformance",
    "varietes": "VarietyPerformance",
    "cinema": "ScreeningEvent",
    "projection": "ScreeningEvent",
    "projections": "ScreeningEvent",
    "conference": "Conference",
    "atelier": "WorkshopEvent",
    "conte": "StorytellingPerformance",
    "exposition": "ExhibitionEvent",
    "expositions": "ExhibitionEvent",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

###############################################################################
# Helpers
###############################################################################


def key(value: str) -> str:
    """Lower case, no accents, single spaces: for matching venue and category names."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return " ".join(value.casefold().replace("’", "'").split())


def unwrap(value: Any) -> Any:
    """AudienceView properties may come as {"standard": ..., "display": ...}; keep the raw value."""
    if isinstance(value, dict):
        for k in ("standard", "value", "input", "display"):
            if k in value:
                return unwrap(value[k])
    return value


def text(value: Any) -> str:
    value = unwrap(value)
    if value is None:
        return ""
    return html.unescape(str(value)).replace("\xa0", " ").strip()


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
    """Dates come as epoch milliseconds (like month_filter) or as date strings."""
    value = unwrap(value)
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or re.fullmatch(r"-?\d{10,13}", str(value)):
        number = float(value)
        seconds = number / 1000 if abs(number) > 1e11 else number
        return datetime.fromtimestamp(seconds, tz=timezone.utc).astimezone(TZ)
    raw = str(value).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
                "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.fromisoformat(raw) if fmt is None else datetime.strptime(raw, fmt)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=TZ)
    logging.warning("Cannot parse date %r", value)
    return None


def date_literal(moment: datetime) -> Literal:
    return Literal(moment.astimezone(TZ).isoformat(), datatype=XSD.dateTime)


def number(value: Any) -> Optional[str]:
    raw = text(value).replace("$", "").replace(",", ".").strip()
    try:
        return f"{float(raw):.2f}" if raw else None
    except ValueError:
        return None


def ticket_url(performance_id: str) -> str:
    """The seat map of a performance: the ticket link culture3r.com uses."""
    return (f"{ONLINE}mapSelect.asp?doWork::WSmap::loadMap=Load&createBO::WSmap=1"
            f"&BOparam::WSmap::loadMap::performance_ids={performance_id}")


def image_url(value: Any) -> Optional[str]:
    raw = text(value)
    if not raw:
        return None
    return raw if raw.startswith("http") else urljoin(ONLINE, raw)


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
    call(session, "session/authenticateUser", {"userid": API_USER, "password": password})
    logging.info("Authenticated as %s", API_USER)


def search_payload(method: str, page: Optional[int] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "actions": [{"method": method}],
        "get": ["SearchResultsInfo::total_records", "SearchResultsInfo::current_page",
                "SearchResultsInfo::total_pages"] + [f"SearchResults::{f}" for f in FIELDS],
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
    total_pages = int(text(find(pages[0], "total_pages")) or 1)
    logging.info("%s performances on %s pages", text(find(pages[0], "total_records")) or "?", total_pages)
    for page in range(2, min(total_pages, MAX_PAGES) + 1):
        pages.append(call(session, "content", search_payload("getPage", page)))
    try:
        call(session, "content", {"objectRelease": "artsdataSearch"})
        session.post(f"{API_ROOT}/session/logout", json={}, timeout=30)
    except (RuntimeError, requests.RequestException) as error:
        logging.info("Logout: %s", error)
    return pages


def find(data: Any, name: str) -> Any:
    """First value of a key named `name` or `Something::name` anywhere in a response."""
    if isinstance(data, dict):
        for k, v in data.items():
            if k == name or k.endswith(f"::{name}"):
                return v
        for v in data.values():
            found = find(v, name)
            if found is not None:
                return found
    elif isinstance(data, list):
        for v in data:
            found = find(v, name)
            if found is not None:
                return found
    return None


def rows_of(page: Dict[str, Any]) -> List[Dict[str, Any]]:
    """SearchResults rows of one response, with plain field names.

    Rows are accepted as a list of objects or as an object keyed by row ID,
    and field names with or without the "SearchResults::" prefix.
    """
    results = find(page, "SearchResults")
    if isinstance(results, dict):
        results = list(results.values()) if all(isinstance(v, dict) for v in results.values()) else [results]
    rows = []
    for row in results or []:
        if isinstance(row, dict):
            rows.append({k.split("::")[-1]: v for k, v in row.items()})
    return rows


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


def add_venue(g: Graph, row: Dict[str, Any]) -> Optional[URIRef]:
    name = text(row.get("venue_name"))
    venue_id = text(row.get("venue_id"))
    if not name and not venue_id:
        return None
    iri = URIRef(f"{ONLINE}#venue-{venue_id or key(name).replace(' ', '-')}")
    if (iri, RDF.type, SCHEMA.Place) in g:
        return iri
    g.add((iri, RDF.type, SCHEMA.Place))
    if name:
        g.add((iri, SCHEMA.name, Literal(name, lang="fr")))
    address = BNode()
    g.add((iri, SCHEMA.address, address))
    g.add((address, RDF.type, SCHEMA.PostalAddress))
    for field, prop, default in (("street", SCHEMA.streetAddress, None), ("city", SCHEMA.addressLocality, "Trois-Rivières"),
                                 ("state", SCHEMA.addressRegion, "QC"), ("zip", SCHEMA.postalCode, None),
                                 ("country", SCHEMA.addressCountry, "CA")):
        value = text(row.get(field)) or default
        if value:
            g.add((address, prop, Literal(value)))
    lat, lon = number(row.get("latitude")), number(row.get("longitude"))
    if lat and lon and float(lat) != 0 and float(lon) != 0:
        geo = BNode()
        g.add((iri, SCHEMA.geo, geo))
        g.add((geo, RDF.type, SCHEMA.GeoCoordinates))
        g.add((geo, SCHEMA.latitude, Literal(text(row["latitude"]))))
        g.add((geo, SCHEMA.longitude, Literal(text(row["longitude"]))))
    artsdata_id = VENUES.get(key(name))
    if artsdata_id:
        g.add((iri, SCHEMA.sameAs, ARTSDATA[artsdata_id]))
    else:
        logging.warning("Venue %r (%s) has no Artsdata ID in VENUES", name, venue_id)
    return iri


def event_types(row: Dict[str, Any]) -> Iterable[str]:
    for field in ("category", "type", "keywords"):
        raw = unwrap(row.get(field))
        values = raw if isinstance(raw, list) else re.split(r"[,;|]", text(raw))
        for value in values:
            label = key(text(value))
            if not label:
                continue
            concept = EVENT_TYPES.get(label)
            if concept:
                yield concept
            elif field == "category":
                logging.warning("Category %r has no entry in EVENT_TYPES", text(value))


def add_event(g: Graph, row: Dict[str, Any], organizer: URIRef) -> Optional[URIRef]:
    performance_id = text(row.get("id"))
    start = parse_datetime(row.get("start_date"))
    name = text(row.get("name")) or text(row.get("series_name"))
    if not performance_id or not start or not name:
        logging.warning("Skipping row without id, start date or name: %s", {k: text(row.get(k)) for k in ("id", "name", "start_date")})
        return None

    url = ticket_url(performance_id)
    iri = URIRef(url)
    g.add((iri, RDF.type, SCHEMA.Event))
    g.add((iri, SCHEMA.identifier, Literal(performance_id)))
    g.add((iri, SCHEMA.name, Literal(name, lang="fr")))
    description = html_to_text(row.get("description")) or html_to_text(row.get("short_description"))
    if description:
        g.add((iri, SCHEMA.description, Literal(description, lang="fr")))
    g.add((iri, SCHEMA.url, URIRef(url)))
    g.add((iri, SCHEMA.startDate, date_literal(start)))
    end = parse_datetime(row.get("end_date"))
    if end and end > start:
        g.add((iri, SCHEMA.endDate, date_literal(end)))
    for field in ("image1", "image2", "app_image"):
        image = image_url(row.get(field))
        if image:
            g.add((iri, SCHEMA.image, URIRef(image)))
            break

    g.add((iri, SCHEMA.organizer, organizer))
    venue = add_venue(g, row)
    if venue:
        g.add((iri, SCHEMA.location, venue))
    else:
        logging.warning("No venue for %s", performance_id)

    for concept in sorted(set(event_types(row))):
        g.add((iri, SCHEMA.additionalType, ARTSDATA[concept]))

    statuses = key(" ".join(text(row.get(f)) for f in ("availability_status", "sales_status")))
    if "annul" in statuses or "cancel" in statuses:
        g.add((iri, SCHEMA.eventStatus, SCHEMA.EventCancelled))
    elif "report" in statuses or "postpon" in statuses:
        g.add((iri, SCHEMA.eventStatus, SCHEMA.EventPostponed))
    else:
        g.add((iri, SCHEMA.eventStatus, SCHEMA.EventScheduled))
    g.add((iri, SCHEMA.eventAttendanceMode, SCHEMA.OfflineEventAttendanceMode))

    low, high = number(row.get("min_price")), number(row.get("max_price"))
    low = low or high
    high = high or low
    offer = URIRef(f"{url}#offer")
    g.add((iri, SCHEMA.offers, offer))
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
    if low is not None and float(high or 0) == 0:
        g.add((iri, SCHEMA.isAccessibleForFree, Literal(True)))
    available = text(row.get("availability_num"))
    sold_out = (available.isdigit() and int(available) == 0) or "complet" in statuses or "sold" in statuses
    g.add((offer, SCHEMA.availability, SCHEMA.SoldOut if sold_out else SCHEMA.InStock))
    on_sale = parse_datetime(row.get("on_sale_date"))
    if on_sale:
        g.add((offer, SCHEMA.validFrom, date_literal(on_sale)))
    return iri


def convert(pages: List[Dict[str, Any]], today: Optional[date] = None) -> Graph:
    today = today or datetime.now(TZ).date()
    g = Graph()
    g.bind("schema", SCHEMA)
    organizer = add_organizer(g)
    rows = [row for page in pages for row in rows_of(page)]
    events = 0
    for row in rows:
        if text(row.get("object_type")) not in ("", "P"):
            continue
        start = parse_datetime(row.get("start_date"))
        end = parse_datetime(row.get("end_date"))
        if start and max(start, end or start).date() < today:
            continue
        if add_event(g, row, organizer):
            events += 1
    logging.info("%s rows, %s events", len(rows), events)
    if not events:
        raise ValueError("No events produced; the API response may have changed (run with --save-raw to inspect it)")
    return g


###############################################################################
# Main
###############################################################################


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", help="Convert saved API responses (from --save-raw) instead of calling the API")
    parser.add_argument("--output", default=OUTPUT_FILE)
    parser.add_argument("--save-raw", help="Also save the API responses to this file")
    parser.add_argument("--today", help="Override today's date (YYYY-MM-DD), for tests")
    args = parser.parse_args()

    if args.input:
        with open(args.input, encoding="utf-8") as f:
            pages = json.load(f)
    else:
        password = os.environ.get("AUDIENCEVIEW_PASSWORD")
        if not password:
            parser.error("Set AUDIENCEVIEW_PASSWORD (or use --input)")
        with new_session() as session:
            authenticate(session, password)
            pages = fetch_pages(session)
        if args.save_raw:
            with open(args.save_raw, "w", encoding="utf-8") as f:
                json.dump(pages, f, ensure_ascii=False, indent=2)
            logging.info("Saved %s API responses to %s", len(pages), args.save_raw)

    graph = convert(pages, date.fromisoformat(args.today) if args.today else None)
    graph.serialize(destination=args.output, format="json-ld", auto_compact=False, indent=2)
    logging.info("Wrote %s triples to %s", len(graph), args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
