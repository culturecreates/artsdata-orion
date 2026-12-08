"""Probe the Culture Trois-Rivières AudienceView API for data that the calendar
search (TScontentBO) does not return: the event page URL (performance_url),
performers, keywords and marketing data.

Exploration only: run by culture3r-audienceview-explore.yml, never writes
output/ or pushes to Artsdata. Each probe is one request; its response (or the
API's error, which usually names what is wrong) is logged and saved to
explore.json for the next round.

Round 1 (run 48164725139) found that the performance business object is
forbidden (403) but that TSsearchBO (/search) runs queries on "Configured
Events" (ts_performance) with any of its fields as result members. This round
gets the upcoming performances and summarizes every field. The Postman
collection lists the fields but not the query syntax, so the ordering and
filter variants are guesses. Only event and article entities are queried.

    AUDIENCEVIEW_PASSWORD=... python src/culture3r-audienceview/explore.py
"""

import json
import logging
import os
import re
import sys
from datetime import date
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import main as av  # noqa: E402

OUT = "explore.json"
LOG_CHARS = 1500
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


PERFORMANCE_FIELDS = [
    "performance_id", "performance_name", "performance_start_date", "performance_end_date", "performance_url",
    "performance_short_description", "performance_description", "performance_additional_info",
    "performance_group", "performance_series_name", "performance_series_description", "performance_series_group",
    "performance_external_reference_code", "performance_twitter_search_term", "performance_performance_type",
    "performance_listing_publish_status", "performance_state", "performance_access", "performance_sales_type",
    "performance_organization_id", "performance_venue_id", "performance_merchant_description",
    "performance_terms_conditions", "performance_popupmessage", "performance_options", "performance_rank",
    "performance_total_seats", "performance_entry_date", "performance_addon_article", "performance_upsell_article",
    "performance_logo1", "performance_logo2", "performance_thumbnail", "performance_app_image",
    "performance_alternative_detailed_image", "performance_alternative_overview_image",
    "performance_display_addon_full_screen", "performance_caps_customer_group", "performance_contract_id",
    "performance_chart_id", "performance_ticket_template_id", "performance_delivery_method_gateway",
]
ARTICLE_FIELDS = ["article_id", "article_name", "article_type", "article_permalink", "article_short_description",
                  "article_additional_info", "article_redirect", "article_search_id"] + [
                  f"article_data{i}" for i in range(1, 9)]
HANDLES: List[str] = []


def query(session, name: str, obj: str, members: List[str], max_rows: int = 5, extra: Dict[str, str] = None):
    """One TSsearchBO query on a fresh handle. Only event and article
    entities are queried here, never customers, orders or users."""
    assert obj in ("ts_performance", "ts_article")
    handle = f"explore{len(HANDLES)}"
    HANDLES.append(handle)
    set_ = {"Search::object": obj, "Query::max_rows": str(max_rows),
            **{f"Query::ResultMember::{i}::name": m for i, m in enumerate(members)}, **(extra or {})}
    return probe(session, name, "search", {"set": set_, "actions": [{"method": "search"}],
                                           "get": ["Query::total_records", "Result"], "objectName": handle})


def rows(data: Any) -> List[Dict[str, str]]:
    result = ((data or {}).get("data") or {}).get("Result") or {}
    return [{k: av.text(v) for k, v in row.items() if k != "state"}
            for key, row in result.items() if key.isdigit() and isinstance(row, dict)]


def is_upcoming(row: Dict[str, str], today: str) -> bool:
    """By start date, or else by the date in the performance code (BOR_20260814_12h00)."""
    if row.get("performance_name", "").upper().startswith("TEST"):
        return False
    start = row.get("performance_start_date", "")[:10]
    if not start:
        m = re.search(r"_(\d{4})(\d{2})(\d{2})", row.get("performance_name", ""))
        start = "-".join(m.groups()) if m else ""
    return start >= today


def first_dates(data: Any) -> List[str]:
    return [r.get("performance_start_date", "")[:16] for r in rows(data)]


def summarize(name: str, data_rows: List[Dict[str, str]]) -> None:
    """Per field: how many rows have a value, and up to 4 distinct examples."""
    logging.info("=== Field summary: %s (%d rows)", name, len(data_rows))
    for field in (data_rows[0].keys() if data_rows else []):
        values = [r[field] for r in data_rows if r.get(field)]
        examples = list(dict.fromkeys(v[:150] for v in values))[:4]
        logging.info("%-45s %4d/%d  %s", field, len(values), len(data_rows), json.dumps(examples, ensure_ascii=False))


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    today = date.today().isoformat()
    with av.new_session() as session:
        av.authenticate(session, os.environ["AUDIENCEVIEW_PASSWORD"])
        try:
            short = ["performance_id", "performance_name", "performance_start_date", "performance_url"]

            # 1. Get the upcoming performances: order by start date
            # descending, or filter on it. The first variant whose first
            # rows are in the future is used below.
            variants = {
                "OrderBy type DESC": {"Query::OrderBy::0::name": "performance_start_date", "Query::OrderBy::0::type": "DESC"},
                "OrderBy order DESC": {"Query::OrderBy::0::name": "performance_start_date", "Query::OrderBy::0::order": "DESC"},
                "OrderBy type D": {"Query::OrderBy::0::name": "performance_start_date", "Query::OrderBy::0::type": "D"},
                "Clause value": {"Query::Clause::0::name": "performance_start_date", "Query::Clause::0::oper": ">=",
                                 "Query::Clause::0::value": today},
                "Filter value": {"Query::Filter::0::name": "performance_start_date", "Query::Filter::0::oper": ">=",
                                 "Query::Filter::0::value": today},
            }
            chosen = None
            for label, extra in variants.items():
                data = query(session, f"upcoming via {label}", "ts_performance", short, 10, extra)
                dates = first_dates(data)
                total = av.text(((data or {}).get("data") or {}).get("Query::total_records"))
                logging.info("%s: total %s, first start dates %s", label, total, dates)
                if chosen is None and dates and all(d[:10] >= today for d in dates):
                    chosen = (label, extra)
            logging.info("Upcoming performances selected with: %s", chosen and chosen[0])

            # 2. Every non-audit field of the upcoming performances.
            # Without a working order or filter, read fewer fields of every
            # performance and keep the upcoming ones here.
            if chosen:
                data = query(session, "upcoming, all fields", "ts_performance", PERFORMANCE_FIELDS, 800, chosen[1])
            else:
                data = query(session, "all performances, main fields", "ts_performance", PERFORMANCE_FIELDS[:15], 30000)
            summarize("upcoming performances", [r for r in rows(data) if is_upcoming(r, today)])

            # 3. Fields of related tables, as columns of ts_performance.
            for field in ["performancekeyword_keyword", "performancecategory_category",
                          "performancemultidata1_keyword", "performancemarketingdata_data1",
                          "performancemarketingdata_comment1", "performancelistingtype_listing_type"]:
                data = query(session, f"related field {field}", "ts_performance",
                             ["performance_id", "performance_start_date", field], 20,
                             chosen[1] if chosen else None)
                summarize(field, rows(data))

            # 4. Configured Articles, with their data1-8 fields.
            summarize("articles", rows(query(session, "articles", "ts_article", ARTICLE_FIELDS, 300)))
        finally:
            for handle in HANDLES:
                try:
                    av.call(session, "search", {"objectRelease": handle})
                except Exception:  # noqa: BLE001
                    pass
            session.post(f"{av.API_ROOT}/session/logout", json={}, timeout=30)
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump(RESULTS, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
