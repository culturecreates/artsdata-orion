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

One `SearchResults` row is one performance and becomes one `schema:Event`.
Rows whose start (or end) date has passed are skipped.

| AudienceView `SearchResults::` | JSON-LD |
|---|---|
| `id` (performance GUID) | Event `@id` and `schema:url`: the seat map link, `https://billets.culture3r.com/Online/mapSelect.asp?doWork::WSmap::loadMap=Load&createBO::WSmap=1&BOparam::WSmap::loadMap::performance_ids=<id>` (the link culture3r.com uses). Also `schema:identifier`. |
| `name` (or `series_name` if empty) | `schema:name` @fr |
| `description` (or `short_description`) | `schema:description` @fr, with the HTML turned into plain text |
| `start_date` | `schema:startDate`, an xsd:dateTime in America/Toronto |
| `end_date` | `schema:endDate`, only when later than the start |
| `image1` (or `image2`, `app_image`) | `schema:image`; relative paths are resolved against billets.culture3r.com/Online/ |
| `category`, `type`, `keywords` | `schema:additionalType` Artsdata concept, from `EVENT_TYPES` |
| `venue_id`, `venue_name` | `schema:location` → `schema:Place` `<Online/#venue-<venue_id>>` with `schema:name` @fr, linked with `schema:sameAs` to its Artsdata ID from `VENUES` (matched by name) |
| `street`, `city`, `state`, `zip`, `country` | the Place's `schema:PostalAddress` (city, province and country default to Trois-Rivières, QC, CA) |
| `latitude`, `longitude` | the Place's `schema:GeoCoordinates` |
| `min_price`, `max_price` | `schema:offers`: an `Offer` with `price` when they are equal, otherwise an `AggregateOffer` with `lowPrice`/`highPrice`; `priceCurrency` CAD; `url` is the seat map link. A price of 0 adds `schema:isAccessibleForFree` true. |
| `availability_num`, `availability_status`, `sales_status` | Offer `schema:availability`: SoldOut when no seats are left or the status says complet/sold out, otherwise InStock |
| `availability_status`, `sales_status` | `schema:eventStatus`: Cancelled (annulé/cancel), Postponed (reporté/postpone), otherwise Scheduled |
| `on_sale_date` | Offer `schema:validFrom` |
| (constant) | `schema:organizer` Culture Trois-Rivières (K16-40); `schema:eventAttendanceMode` Offline |

Not mapped yet: `organization_id`, `organization_short_description`,
`group`, `redirect`, `meta_description`, `sales_type`, `venue_short_description`,
`venue_type`, `data1`–`data5`.

Dates may come back as epoch milliseconds (as `month_filter` uses) or as date
strings; both are handled. Property values may be wrapped as
`{"standard": ..., "display": ...}`; the `standard` value is used.

When the logs say `has no Artsdata ID in VENUES` or `has no entry in
EVENT_TYPES`, add the venue or category to the table in `main.py`.
