"""Probe the Culture Trois-Rivières AudienceView API for data that the calendar
search (TScontentBO) does not return: the event page URL (performance_url),
performers, keywords and marketing data.

Exploration only: run by culture3r-audienceview-explore.yml, never writes
output/ or pushes to Artsdata. Each probe is one request; its response (or the
API's error, which usually names what is wrong) is logged and saved to
explore.json for the next round. The Postman collection documents the fields
of TSsearchBO (/search) but not how to build a query, so some probes are
guesses.

    AUDIENCEVIEW_PASSWORD=... python src/culture3r-audienceview/explore.py
"""

import json
import logging
import os
import sys
from datetime import date
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import main as av  # noqa: E402

OUT = "explore.json"
LOG_CHARS = 4000
RESULTS: List[Dict[str, Any]] = []


def probe(session, name: str, path: str, payload: Dict[str, Any]) -> Any:
    try:
        data = av.call(session, path, payload)
        ok = True
    except Exception as error:  # noqa: BLE001 - every failure is a finding here
        data, ok = str(error), False
    RESULTS.append({"name": name, "path": path, "payload": payload, "ok": ok, "response": data})
    dump = json.dumps(data, ensure_ascii=False)
    logging.info("=== %s (%s) %s, %d chars\n%s", name, path, "OK" if ok else "FAILED", len(dump), dump[:LOG_CHARS])
    return data if ok else None


def find_keys(data: Any, words=("url", "artist", "perform", "keyword", "marketing", "credit", "cast")) -> Dict[str, Any]:
    """Keys anywhere in a response that mention one of the words, with their values."""
    found: Dict[str, Any] = {}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                p = f"{path}/{k}"
                leaf = not isinstance(v, (dict, list)) or (isinstance(v, dict) and "standard" in v)
                if leaf and any(w in k.lower() for w in words):
                    found[p] = v
                walk(v, p)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}/{i}")

    walk(data, "")
    return found


def sample_performances(session) -> List[Dict[str, str]]:
    data = av.call(session, "content", {
        "actions": [{"method": "search"}],
        "set": {"SearchCriteria::object_type_filter": "P", "SearchCriteria::search_from": "+0D",
                "SearchResultsInfo::page_size": "50"},
        "get": ["SearchResults"], "objectName": "exploreSearch"})
    today = date.today().isoformat()
    rows = [r for r in av.rows_of(data) if not av.text(r.get("name")).upper().startswith("TEST")
            and (av.text(r.get("start_date")) or "")[:10] >= today]
    picks = []
    for row in rows:
        group = av.text(row.get("group"))
        if row is rows[0] or "OSTR" in group.upper() or "RIVARD" in av.text(row.get("name")).upper():
            picks.append({"id": av.text(row.get("id")), "name": av.text(row.get("name")), "group": group})
        if len(picks) == 3:
            break
    logging.info("Sample performances: %s", picks)
    return picks


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with av.new_session() as session:
        av.authenticate(session, os.environ["AUDIENCEVIEW_PASSWORD"])
        try:
            perfs = sample_performances(session)
            pid = perfs[0]["id"] if perfs else ""

            # 1. A performance business object, if the API user may load one
            # (TSperformanceBO is not in the collection; content/customer/map/
            # order/search follow the same naming).
            for p in perfs:
                probe(session, f"performance load {p['name']}", "performance",
                      {"actions": [{"method": "load", "params": {"performance_id": p["id"]}}], "get": ["Performance"]})
            probe(session, "performance load (Performance:: param)", "performance",
                  {"actions": [{"method": "load", "params": {"Performance::performance_id": pid}}],
                   "get": ["Performance"]})
            probe(session, "performance details", "performance", {"details": ["Performance"]})

            # 2. TSsearchBO: what it accepts, then a query on ts_performance.
            probe(session, "search details Search+Query", "search", {"details": ["Search", "Query"]})
            probe(session, "search loadFields ts_performance", "search",
                  {"set": {"Search::object": "ts_performance"}, "actions": [{"method": "loadFields"}],
                   "get": ["Search", "Query"], "objectName": "exploreQuery"})
            probe(session, "search searchFields ts_performance", "search",
                  {"set": {"Search::object": "ts_performance"}, "actions": [{"method": "searchFields"}],
                   "get": ["Search", "Query"], "objectName": "exploreQuery"})
            members = ["performance_id", "performance_name", "performance_url", "performance_short_description"]
            for label, set_ in [
                ("ResultMember by index", {"Search::object": "ts_performance", **{
                    f"Query::ResultMember::{i}::name": m for i, m in enumerate(members)}}),
                ("ResultMember entity::field", {"Search::object": "ts_performance", **{
                    f"Query::ResultMember::{i}::name": f"ts_performance::{m}" for i, m in enumerate(members)}}),
                ("business_object", {"Search::business_object": "ts_performance", **{
                    f"Query::ResultMember::{i}::name": m for i, m in enumerate(members)}}),
            ]:
                probe(session, f"search {label}", "search",
                      {"set": {**set_, "Query::max_rows": "5"}, "actions": [{"method": "search"}],
                       "get": ["Search", "Query", "Results", "Result", "SearchResults"], "objectName": "exploreQuery"})
            probe(session, "search count", "search", {"actions": [{"method": "count"}], "get": ["Query"],
                                                       "objectName": "exploreQuery"})

            # 3. Articles: are they linked to performances, do they hold credits?
            articles = probe(session, "content search articles", "content", {
                "actions": [{"method": "search"}],
                "set": {"SearchCriteria::object_type_filter": "A", "SearchResultsInfo::page_size": "20"},
                "get": ["SearchResultsInfo::total_records", "SearchResults"], "objectName": "exploreArticles"})
            article_ids = [av.text(r.get("id")) for r in av.rows_of(articles or {})][:3]
            for aid in article_ids:
                probe(session, f"loadArticle {aid}", "content",
                      {"actions": [{"method": "loadArticle", "params": {"article_id": aid}}], "get": ["Article"]})
                probe(session, f"getArticleBody {aid}", "content",
                      {"actions": [{"method": "getArticleBody", "params": {"article_id": aid}}]})

            # 4. The calendar search's filter details (any URL or keyword filters).
            probe(session, "content details SearchCriteria", "content",
                  {"actions": [{"method": "search"}], "details": ["SearchCriteria"]})
        finally:
            for handle in ("exploreSearch", "exploreArticles", "exploreQuery"):
                try:
                    av.call(session, "content" if handle != "exploreQuery" else "search", {"objectRelease": handle})
                except Exception:  # noqa: BLE001
                    pass
            session.post(f"{av.API_ROOT}/session/logout", json={}, timeout=30)
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump(RESULTS, f, ensure_ascii=False, indent=1)

    logging.info("=== Summary")
    for r in RESULTS:
        keys = find_keys(r["response"]) if r["ok"] else {}
        logging.info("%-45s %s %s", r["name"], "OK" if r["ok"] else "FAILED",
                     json.dumps(keys, ensure_ascii=False)[:1500] if keys else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
