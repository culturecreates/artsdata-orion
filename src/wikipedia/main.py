"""Publish the Wikipedia articles about the entities Artsdata links to Wikidata.

1. Query Artsdata for every person, organization and place with a
   schema:sameAs to a Wikidata item.
2. Get those items' English and French Wikipedia sitelinks from the Wikidata
   API (wbgetentities), 50 items per request.
3. Write output/wikipedia-articles.ttl: each Wikidata item has the Artsdata
   entity's type (schema:Person, schema:Organization or schema:Place, so
   Nebula can reconcile it), is schema:sameAs its Artsdata ID(s) and
   schema:subjectOf its articles; each article is a
   schema:Article about the Artsdata ID(s), with its language, wiki and license.

Only article URLs are published, never article text, so every value comes from
Wikidata (CC0). Websites fetch the lead paragraph live from the Wikipedia
summary API and display it with attribution.

If Artsdata or Wikidata can't be read completely, the script exits with an
error and leaves the previous output untouched, so a failed run never removes
data.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Set, Tuple

import requests
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF

###############################################################################
# Configuration
###############################################################################

ARTSDATA_ENDPOINT = "https://db.artsdata.ca/repositories/artsdata"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"

OUTPUT_FILE = "output/wikipedia-articles.ttl"

# Wikimedia's API rate limits (2026) give identified clients higher limits, so
# the User-Agent names the bot and a contact, per the User-Agent policy.
USER_AGENT = "ArtsdataBot/1.0 (https://artsdata.ca/; support@culturecreates.com) artsdata-orion/wikipedia"

BATCH_SIZE = 50          # wbgetentities accepts up to 50 ids per request
REQUEST_DELAY = 1.0      # seconds between Wikidata requests
HTTP_RETRIES = 5
MAXLAG_RETRIES = 20     # waits add up to about 25 minutes per batch at most

# Wikis to publish: sitelink key -> (language, wiki home page)
WIKIS = {
    "enwiki": ("en", "https://en.wikipedia.org/"),
    "frwiki": ("fr", "https://fr.wikipedia.org/"),
}

WIKIPEDIA_LICENSE = URIRef("https://creativecommons.org/licenses/by-sa/4.0/")

SPARQL_QUERY = """
SELECT DISTINCT ?entity ?type ?wikidata
WHERE {
    VALUES ?type { <http://schema.org/Person> <http://schema.org/Organization> <http://schema.org/Place> }
    ?entity a ?type ;
            <http://schema.org/sameAs> ?wikidata .
    FILTER(STRSTARTS(STR(?entity), "http://kg.artsdata.ca/resource/K"))
    FILTER(CONTAINS(STR(?wikidata), "wikidata.org/entity/Q"))
}
"""

SCHEMA = Namespace("http://schema.org/")
WD = "http://www.wikidata.org/entity/"

QID_RE = re.compile(r"wikidata\.org/entity/(Q\d+)$")
ARTSDATA_RE = re.compile(r"^http://kg\.artsdata\.ca/resource/K\d+-\d+$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")


###############################################################################
# Network operations
###############################################################################

def get_with_retries(session: requests.Session, url: str, params: dict, timeout: int,
                     headers: Optional[dict] = None) -> requests.Response:
    """GET, retrying on network errors, 429 and 5xx (honouring Retry-After)."""
    for attempt in range(1, HTTP_RETRIES + 1):
        try:
            response = session.get(url, params=params, headers=headers, timeout=timeout)
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdigit() else 10 * attempt
                raise requests.exceptions.HTTPError(f"HTTP {response.status_code}, retry in {wait}s", response=response)
            response.raise_for_status()
            return response
        except requests.exceptions.RequestException as exc:
            if attempt == HTTP_RETRIES:
                raise
            wait = 10 * attempt
            if exc.response is not None and exc.response.headers.get("Retry-After", "").isdigit():
                wait = int(exc.response.headers["Retry-After"])
            logging.warning("Request to %s failed (%s), retrying in %ds", url, exc, wait)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def fetch_wikidata_links(session: requests.Session) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Return ({QID: {Artsdata URI}}, {QID: {type URI}}) for every Artsdata entity linked to Wikidata."""
    logging.info("Fetching Wikidata links from Artsdata...")
    response = get_with_retries(
        session,
        ARTSDATA_ENDPOINT,
        {"query": SPARQL_QUERY},
        timeout=180,
        headers={"Accept": "application/sparql-results+json"},
    )
    bindings = response.json().get("results", {}).get("bindings", [])
    return group_links(bindings)


def fetch_sitelinks(session: requests.Session, qids: List[str]) -> Dict[str, Dict[str, str]]:
    """Return {QID: {sitelink key: article URL}} for the wikis in WIKIS.

    Items with no article in those wikis are returned with an empty dict.
    Raises requests.RequestException if Wikidata keeps failing.
    """
    sitelinks: Dict[str, Dict[str, str]] = {}
    for start in range(0, len(qids), BATCH_SIZE):
        batch = qids[start:start + BATCH_SIZE]
        logging.info("Wikidata batch %d-%d of %d", start + 1, start + len(batch), len(qids))
        params = {
            "action": "wbgetentities",
            "ids": "|".join(batch),
            "props": "sitelinks/urls",
            "sitefilter": "|".join(WIKIS),
            "format": "json",
            "maxlag": 5,
        }
        # maxlag: when Wikidata's servers are lagged it refuses the request;
        # wait (longer each time) and retry the batch, as the API etiquette asks.
        for attempt in range(1, MAXLAG_RETRIES + 1):
            data = get_with_retries(session, WIKIDATA_API, params, timeout=60).json()
            if data.get("error", {}).get("code") != "maxlag" or attempt == MAXLAG_RETRIES:
                break
            wait = min(10 * attempt, 120)
            logging.warning("Wikidata is lagged (%ss), waiting %ds", data["error"].get("lag"), wait)
            time.sleep(wait)
        if "error" in data:
            raise requests.exceptions.RequestException(f"Wikidata API error: {data['error']}")
        sitelinks.update(parse_entities(data, batch))
        time.sleep(REQUEST_DELAY)
    return sitelinks


###############################################################################
# Parsing
###############################################################################

def normalise_qid(uri: str) -> Optional[str]:
    """Extract the QID from a Wikidata entity URI (http or https)."""
    match = QID_RE.search(uri.strip())
    return match.group(1) if match else None


def group_links(bindings: Iterable[dict]) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Group SPARQL bindings into {QID: {Artsdata URI}} and {QID: {type URI}}."""
    links: Dict[str, Set[str]] = defaultdict(set)
    types: Dict[str, Set[str]] = defaultdict(set)
    for row in bindings:
        entity = row.get("entity", {}).get("value", "")
        wikidata = row.get("wikidata", {}).get("value", "")
        qid = normalise_qid(wikidata)
        if qid and ARTSDATA_RE.match(entity):
            links[qid].add(entity)
            if row.get("type", {}).get("value"):
                types[qid].add(row["type"]["value"])
        elif wikidata:
            logging.warning("Ignoring malformed link %s -> %s", entity, wikidata)
    logging.info("Found %d Wikidata items linked from %d Artsdata entities",
                 len(links), len({e for es in links.values() for e in es}))
    multi = sorted(q for q, t in types.items() if len(t) > 1)
    if multi:
        logging.warning("%d Wikidata items get more than one type (e.g. %s)", len(multi), ", ".join(multi[:5]))
    return dict(links), dict(types)


def parse_entities(data: dict, requested: List[str]) -> Dict[str, Dict[str, str]]:
    """Parse a wbgetentities response into {requested QID: {sitelink key: URL}}.

    A requested item that was merged into another is answered with the target
    item, listed under "redirects"; it is mapped back to the QID Artsdata uses.
    Missing (deleted) items are left out.
    """
    entities = data.get("entities", {})
    result: Dict[str, Dict[str, str]] = {}
    for qid in requested:
        entity = entities.get(qid)
        if entity is None:
            # Merged items are keyed by their target, with redirects.from = qid.
            entity = next((e for e in entities.values() if e.get("redirects", {}).get("from") == qid), None)
        if entity is None or "missing" in entity:
            logging.warning("Wikidata item %s not found (deleted?)", qid)
            continue
        if entity.get("redirects"):
            logging.info("Wikidata item %s was merged into %s", qid, entity["redirects"].get("to"))
        result[qid] = {
            site: link["url"]
            for site, link in entity.get("sitelinks", {}).items()
            if site in WIKIS and link.get("url")
        }
    return result


###############################################################################
# Graph
###############################################################################

def build_graph(links: Dict[str, Set[str]], types: Dict[str, Set[str]],
                sitelinks: Dict[str, Dict[str, str]]) -> Graph:
    graph = Graph()
    graph.bind("schema", SCHEMA, override=True, replace=True)
    graph.bind("adr", Namespace("http://kg.artsdata.ca/resource/"))
    graph.bind("wd", Namespace(WD))

    for qid in sorted(links):
        articles = sitelinks.get(qid, {})
        if not articles:
            continue
        item = URIRef(WD + qid)
        entities = [URIRef(e) for e in sorted(links[qid])]
        for type_uri in sorted(types.get(qid, ())):
            graph.add((item, RDF.type, URIRef(type_uri)))
        for entity in entities:
            graph.add((item, SCHEMA.sameAs, entity))
        for site, url in sorted(articles.items()):
            language, wiki = WIKIS[site]
            article = URIRef(url)
            graph.add((item, SCHEMA.subjectOf, article))
            graph.add((article, RDF.type, SCHEMA.Article))
            for entity in entities:
                graph.add((article, SCHEMA.about, entity))
            graph.add((article, SCHEMA.inLanguage, Literal(language)))
            graph.add((article, SCHEMA.isPartOf, URIRef(wiki)))
            graph.add((article, SCHEMA.license, WIKIPEDIA_LICENSE))
    return graph


def save_graph(graph: Graph, filename: str) -> None:
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    graph.serialize(filename, format="turtle")
    logging.info("Wrote %d triples to %s", len(graph), filename)


###############################################################################
# Main
###############################################################################

def main() -> int:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

    try:
        links, types = fetch_wikidata_links(session)
    except requests.exceptions.RequestException as exc:
        logging.error("Could not query Artsdata: %s", exc)
        return 1
    if not links:
        logging.error("Artsdata returned no Wikidata links; keeping the previous output")
        return 1

    try:
        sitelinks = fetch_sitelinks(session, sorted(links, key=lambda q: int(q[1:])))
    except requests.exceptions.RequestException as exc:
        logging.error("Could not read Wikidata, keeping the previous output: %s", exc)
        return 1

    graph = build_graph(links, types, sitelinks)
    counts = {lang: sum(1 for a in sitelinks.values() if site in a) for site, (lang, _) in WIKIS.items()}
    logging.info("Articles: %s; items with no article: %d",
                 ", ".join(f"{lang} {n}" for lang, n in counts.items()),
                 sum(1 for a in sitelinks.values() if not a))
    save_graph(graph, OUTPUT_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
