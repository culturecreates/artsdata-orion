# Wikipedia articles for Artsdata

`main.py` publishes the English and French Wikipedia articles about the people,
organizations and places Artsdata links to Wikidata. It is run by
[`.github/workflows/wikipedia-org.yml`](../../.github/workflows/wikipedia-org.yml)
every week, writes `output/wikipedia-articles.ttl`, and registers it on the
Databus as the `wikipedia-org` artifact (graph
`http://kg.artsdata.ca/culture-creates/artsdata-orion-api/wikipedia-org`).
See issue #503.

## How it works

1. Query `db.artsdata.ca` for every `schema:Person`, `schema:Organization` and
   `schema:Place` with a `schema:sameAs` to a Wikidata item (`http` or `https`).
2. Get the items' `enwiki` and `frwiki` sitelinks from the Wikidata API
   (`wbgetentities`, `props=sitelinks/urls`), 50 items per request, one
   request per second, with an identifying User-Agent (Wikimedia's API rate
   limits). Merged items are followed to their target; deleted ones are skipped.
3. Write Turtle (below). Items with no English or French article are left out.

If Artsdata or Wikidata can't be read completely, the script exits with an
error and the previous output stays, so a failed run never removes data.

## Output

```turtle
wd:Q4640425 a schema:Organization ;
    schema:sameAs adr:K10-234 ;
    schema:subjectOf <https://en.wikipedia.org/wiki/54-40_(band)> .

<https://en.wikipedia.org/wiki/54-40_(band)> a schema:Article ;
    schema:about adr:K10-234 ;
    schema:inLanguage "en" ;
    schema:isPartOf <https://en.wikipedia.org/> ;
    schema:license <https://creativecommons.org/licenses/by-sa/4.0/> .
```

- The Wikidata item is reconciled in Nebula. It has the Artsdata entity's type
  (`schema:Person`, `schema:Organization` or `schema:Place`), and its `sameAs`
  to the Artsdata ID makes the match certain. An item linked from entities of
  different types gets every type (the run log lists them). A Q-ID linked from two Artsdata IDs gets both, which
  shows the duplicate.
- Only URLs are published, never article text, so the data is CC0 (Wikidata
  sitelinks). `schema:license` is the license of the article itself.
- A website shows the lead paragraph by taking the title from the article URL
  and calling `https://<lang>.wikipedia.org/api/rest_v1/page/summary/<title>`,
  with attribution to Wikipedia under CC BY-SA 4.0.

## Run locally

```sh
pip install -r src/wikipedia/requirements.txt
python src/wikipedia/main.py
```
