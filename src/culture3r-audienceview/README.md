# culture3r-audienceview

Converts Culture Trois-Rivières performances from its AudienceView Unlimited
ticketing API to schema.org JSON-LD for Artsdata. Run by
`.github/workflows/culture3r-audienceview.yml`.

- API: `https://api.billets.culture3r.com/app/WebAPI/v2/` (AudienceView WebAPI
  7.94). AudienceView sent a Postman collection, "(Culture3R) Calendar
  Listings", to Culture Creates on 2026-11-27. This script follows its
  "Calendar Listings" folder.
- User: `dici.ca`, created for Culture Mauricie. The password is the
  `CULTURE3R_AUDIENCEVIEW_PASSWORD` secret, passed to the script as
  `AUDIENCEVIEW_PASSWORD`. AudienceView passwords expire. When the run fails
  with `Le mot de passe a expiré`, reset the password at
  https://billets.culture3r.com/Online/login.asp (log in with the old one) and
  update the secret.
- Output: `output/culture3r-audienceview-events.jsonld`
- Graph: `http://kg.artsdata.ca/culture-creates/artsdata-orion-api/culture3r-audienceview`

```bash
pip install -r src/culture3r-audienceview/requirements.txt
AUDIENCEVIEW_PASSWORD=... python src/culture3r-audienceview/main.py --save-raw raw.json
python src/culture3r-audienceview/main.py --input raw.json   # convert a saved response
```

Each run uploads the API response (`audienceview-raw.json`) and the output as
the `culture3r-audienceview-raw` run artifact. To test without changing
Artsdata, dispatch the workflow with "push-to-artsdata" off.

## API calls

1. `POST session/authenticateUser` `{"userid", "password"}`. The session is
   kept in cookies.
2. `POST content` with the `search` action, `SearchCriteria::object_type_filter`
   = `P` (performances), `SearchResultsInfo::page_size` = 100, and `get` set to
   `SearchResults`. Asking for single fields (`SearchResults::name`) returns
   null: the collection has to be requested whole.
3. `POST content` with `getPage` for pages 2 to `total_pages`. Then
   `objectRelease` and `session/logout`.

## Mapping

Checked against the API response of 2026-11-30 (394 performances, 248 events).

Every property comes as `{"standard", "input", "display"}`, and the
`standard` value is used. Dates are one-item lists of local times
(`["2026-12-03T20:00:00.000"]`).

**Rows skipped:** past performances, museum admission slots (`group` "ENTREE AU
MUSEE", 114 rows for Musée Boréalis), and test performances (name starting with
"Test" or "Lorem ipsum").

**One Event per performance.** The exception is exhibitions, which are sold as
one performance per day with the visiting hours as `start_date` and `end_date`.
These slots are grouped by `short_description` and venue into one Event, with
the @id `https://billets.culture3r.com/id/exhibition-<title>-<venue>`. Its
dates are the whole run, read from `data2` ("Du 19 septembre 2026 au 10 janvier
2027"), as xsd:date. Without a parsable `data2`, it runs from the first
upcoming slot to the last one.

| AudienceView `SearchResults` | JSON-LD |
|---|---|
| `id` (performance GUID) | Event `@id` `https://billets.culture3r.com/id/<id>`, and `schema:identifier`. `schema:url` is the ticket page (see `venue_type`). |
| `venue_type` | Which ticket page `schema:url` and the offer's `url` link to, the same choice culture3r.com makes: `reserved` → the seat map, `https://billets.culture3r.com/Online/mapSelect.asp?doWork::WSmap::loadMap=Load&createBO::WSmap=1&BOparam::WSmap::loadMap::performance_ids=<id>`; `general admission` (or anything else) → best available, `https://billets.culture3r.com/Online/seatSelect.asp?createBO::WSmap=1&BOparam::WSmap::loadBestAvailable::performance_ids=<id>`. The seat map of a general admission performance only says the page isn't available (checked 2026-12-10); best available works for both kinds. |
| `short_description` + the description's first `<h2>` | `schema:name` @fr, as "ARTIST – TITLE" ("SAM BRETON – GA-LÉ ALLER"), the way culture3r.com shows it (identical for 224 of 230 performances on 2026-11-30). Only `short_description` when there is no `<h2>`. (`name` is an internal code such as `CEG_20261203`, so it isn't used.) |
| `description` (HTML) | `schema:description` @fr, as plain text |
| `start_date` | `schema:startDate`, America/Toronto |
| `end_date` | `schema:endDate`, when later than the start |
| `image1` (path such as `/content/Images/...`) | `schema:image` on https://billets.culture3r.com |
| `category`, else `data9` | `schema:additionalType` from `EVENT_TYPES` (Humour → ComedyPerformance, Chanson → Chanson, Théâtre → TheatrePerformance, ...). When `category` is empty or "Inaugurale", from the type code in `data9` (`DATA9_TYPES`: 5 → ComedyPerformance, 7 → TheatrePerformance, 10 → ExhibitionEvent, ...). Grouped exhibitions also get ExhibitionEvent. |
| `venue_short_description` | `schema:location` → `schema:Place` `https://billets.culture3r.com/id/venue-<name>`, `schema:sameAs` its Artsdata ID from `VENUES`. (`venue_name` and `venue_id` differ per seating plan, e.g. "Salle J.- Antonio-Thompson_réservé" and "... AdmGen".) |
| `street`, `city`, `state` (QC or CA-QC), `zip`, `country` | the Place's `schema:PostalAddress` (region becomes QC) |
| `series_name`, `organization_short_description`, `organization_id` | `schema:organizer`: for `series_name` "AS-Location" (rentals), the renter, `Organization` `https://billets.culture3r.com/id/<organization_id>` named `organization_short_description`; otherwise Culture Trois-Rivières (K16-40) |
| `min_price`, `max_price` | `schema:offers`: `Offer` with `price` when they are equal, otherwise `AggregateOffer` with `lowPrice`/`highPrice`; CAD; `url` is the ticket page (see `venue_type`). A maximum price of 0 adds `schema:isAccessibleForFree` true, except when sales aren't open (see below). |
| `availability_status` | Offer `schema:availability`: E, G → InStock; L → LimitedAvailability; S → SoldOut. U (sales not open: `availability_num` -1, prices 0.00) → no availability and no price (`NO_SALES`) |
| `on_sale_date` | Offer `schema:validFrom` (always empty so far) |
| (constant) | `schema:eventStatus` EventScheduled (`sales_status` is always S, and there is no cancelled flag); `schema:eventAttendanceMode` Offline |

Not mapped: `organization_short_description` for presentations (AS-Diffusion);
these are producers and agencies such as "Productions Phaneuf" or "Ko Scène inc.
représenté par Agence Agora". Also `type` (always "Représentation régulière"),
`keywords` (internal codes like `CEG_20261203`), `group`, `data1`, `data3`–`data5`
(title lines), `data6` (phone), `data7`, `data8`, `data10`–`data16` (codes),
`sales_type`, `options` and `access`. There are no performers in
the data: `short_description` is the artist for humour and chanson but the
title for theatre.

## Linking to existing Artsdata events (temporary)

Many of these performances already have Artsdata IDs, mostly minted from the
Footlight graph `http://kg.artsdata.ca/culture-creates/footlight/culture3r-com`.
Their titles differ slightly ("BEN ET JARROD COUCOU!" vs "BEN ET JARROD –
COUCOU!"), so Artsdata doesn't link our events to them, and auto-minting would
hold them back as potential duplicates. So after converting, the script queries
Artsdata's core graph for events at the same venue (its Artsdata ID) and start
time, and adds `schema:sameAs` to the match. When several Artsdata events share
the venue and time, the one whose name shares words with ours is used.
Otherwise the event is left unlinked and logged. Exhibitions (dates only) and
venues without an Artsdata ID are not linked. `--no-link` turns this off.

On 2026-12-03 this linked 165 of 246 events (138 to IDs minted from Footlight).
2 were left unlinked because Artsdata has two IDs for the same performance.

Remove it (`link_existing_events()` and the block above
`EXISTING_EVENTS_QUERY` in `main.py`) once the Footlight graph is gone.

When the logs say `has no Artsdata ID in VENUES`, `has no entry in
EVENT_TYPES` or `has no entry in DATA9_TYPES`, add the venue, category or code
to the table in `main.py`. The automatic repair below usually does this for
you.

## Automatic repair

With `--drift-report drift.json`, the script writes a report of problems that
need a code change, and only creates the file when there are some. Each
problem is listed once, with an example:

- `unmapped_venues`: a `venue_short_description` isn't in `VENUES` (with its
  address).
- `unmapped_categories`: a category is in neither `EVENT_TYPES` nor
  `IGNORED_CATEGORIES`.
- `unmapped_type_codes`: a `data9` code isn't in `DATA9_TYPES` (checked only
  when the category gives no type).
- `unmapped_availability`: an `availability_status` is in neither
  `AVAILABILITY` nor `NO_SALES`.
- `unparsed_exhibition_runs`: an exhibition's `data2` doesn't match `RUN`.
- `unparsed_dates`: a date isn't in the expected form.
- `events_without_venue`: a performance has no venue.
- `error`: the conversion failed, e.g. the API response changed shape. The run
  still fails. Network errors and a refused login (expired password) are not
  reported, because a code change doesn't fix them.

The fetch workflow uploads `drift.json` and the API responses
(`audienceview-raw.json`) as the `culture3r-audienceview-drift` artifact. The
data is still pushed to Artsdata, except after an `error`. The artifact starts
`.github/workflows/culture3r-audienceview-heal.yml`, which runs Claude
(`anthropics/claude-code-action`) to update this folder, check the fix against
the saved responses, and write a summary. The workflow then opens a PR from a
`culture3r-audienceview-heal/<run id>` branch. Claude never gets the API
password, can't commit, push or edit workflows, and the heal workflow skips
while a heal PR is still open. **Check the Artsdata IDs in the PR before
merging.**

To test, dispatch "Heal Culture Trois-Rivières AudienceView Converter" with the
ID of a fetch run that uploaded `culture3r-audienceview-drift`. The same design
is used by `src/culture3r` (`culture3r-heal.yml`); the `artsdata-drift-heal`
skill explains how to add it to another workflow.
