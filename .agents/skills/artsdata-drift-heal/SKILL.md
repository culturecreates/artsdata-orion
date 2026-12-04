---
name: artsdata-drift-heal
description: Add drift detection and automatic repair to an Artsdata workflow that runs its own converter code (an API or feed source in src/): the converter writes a drift report when the source needs a code change (unmapped venue or category, changed response), and a heal workflow has Claude open a PR with the fix. Use when asked to add "drift detection", "auto-healing" or "self-healing" to a workflow, to copy the culture3r drift mechanism to another source, or to debug a heal workflow or its PRs.
---

# Drift detection and automatic repair

Sources that run their own converter (`src/<source>/main.py`, pushed with
`mode: "push"`) map the source's values through tables in the code: venues to
Artsdata IDs, categories to event types, codes to schema.org values. When the
source adds a venue or changes its format, the run still succeeds, but the
data goes out without a venue link or a type. Drift detection catches that,
and a heal workflow fixes the code in a PR that a person reviews.

It has three parts:

1. **The converter** collects problems that need a code change in a `DRIFT`
   dict and, with `--drift-report drift.json`, writes them out. The file only
   exists when there is a problem.
2. **The fetch workflow** uploads `drift.json` and the raw input it converted
   as a `<source>-drift` artifact. It still pushes the data.
3. **The heal workflow** starts when the fetch workflow completes. If the run
   uploaded a drift artifact, it runs Claude (`anthropics/claude-code-action`)
   on the report and the saved input. Claude edits `src/<source>/` and checks
   the fix by re-running the converter on the saved input. The workflow then
   opens a PR from `<source>-heal/<run id>`.

Working examples, both in artsdata-orion:

| Source | Converter | Fetch workflow | Heal workflow |
|---|---|---|---|
| culture3r.com feed | `src/culture3r/main.py` | `culture3r-com-events.yml` | `culture3r-heal.yml` |
| AudienceView API | `src/culture3r-audienceview/main.py` | `culture3r-audienceview.yml` | `culture3r-audienceview-heal.yml` |

Copy from the AudienceView one: it is the more general version (problems
listed once each, a login failure excluded, a `BRANCH_PREFIX` variable).

This is for converters we own. Crawls with `artsdata-pipeline-action`
(`mode: fetch-push`) have no converter code in the repo; their failures are
covered by the `artsdata-pipeline` skill.

## Steps

### 1. Converter

Copy `DRIFT`, `DRIFT_SEEN` and `report_drift()` from
`src/culture3r-audienceview/main.py`. `report_drift(kind, item, unique)` adds
`item` under `kind` once per `unique` value and returns True the first time,
so the warning is logged once:

```python
if report_drift("unmapped_venues", {"name": name, "street": street, "city": city}, key(name)):
    logging.warning("Venue %r has no Artsdata ID in VENUES", name)
```

Choose the kinds from the converter's tables and parsers:

- **Every lookup table:** report a value missing from it as
  `unmapped_<thing>`. Include what Claude needs to resolve it: a venue's
  address, an example title for a category, the other fields of a row with an
  unknown code. If some values are deliberately not mapped, keep them in an
  explicit set (`IGNORED_CATEGORIES`, `NO_SALES`) so they aren't reported.
- **Every parser with a fallback** (dates, run text): report the input it
  couldn't parse as `unparsed_<thing>`.
- **Required links that are missing**, e.g. `events_without_venue`.
- **A threshold for soft failures**, e.g. `missing_descriptions` when more
  than 20% of pages have none (the selector no longer matches).
- **`error`:** in `main()`, catch any exception from fetching and converting,
  set `DRIFT["error"]`, and re-raise so the run still fails. Re-raise without
  reporting the failures that code can't fix: network errors
  (`requests.ConnectionError`, `requests.Timeout`) and a refused login
  (expired password; raise a dedicated `AuthenticationError`).

Write the report in a `finally:` block so it is written even when the run
fails. The converter also needs `--input <file>`, to convert a saved copy
instead of fetching, and `--save-raw` (or `--save-feed`), to save what it
fetched. The heal job converts the saved copy and never calls the source
itself, so it needs no secrets.

Test locally against a saved input (download one with
`gh run download <run-id> -n <artifact>`):

```bash
PYTHONDONTWRITEBYTECODE=1 python src/<source>/main.py --input raw.json --output /tmp/out.jsonld \
  --no-link --drift-report /tmp/drift.json   # no /tmp/drift.json means no drift
```

If that already writes a report, the source has drifted: fix it before
committing, or the first scheduled run opens a heal PR. Then simulate drift by
removing table entries in a throwaway script, and check that each kind
appears once with useful evidence:

```python
import sys, json; sys.path.insert(0, "src/<source>"); import main
del main.VENUES["<a venue key>"]; del main.EVENT_TYPES["<a category>"]
main.convert(json.load(open("raw.json")))
print(json.dumps(main.DRIFT, ensure_ascii=False, indent=1))
```

### 2. Fetch workflow

Pass `--drift-report drift.json` to the converter, and upload the report with
the raw input right after that step:

```yaml
      # drift.json only exists when the source needs a code change. Its upload
      # starts <source>-heal.yml, which has Claude open a PR with the fix.
      - name: Upload drift report
        if: always() && hashFiles('drift.json') != ''
        uses: actions/upload-artifact@v4
        with:
          name: <source>-drift
          path: |
            drift.json
            <raw input file>
          if-no-files-found: ignore
          retention-days: 14
```

`always()` uploads it after an `error` too.

### 3. Heal workflow

Copy `.github/workflows/culture3r-audienceview-heal.yml` to
`.github/workflows/<source>-heal.yml` and change:

- `name:`, and `workflow_run.workflows`, which must be the fetch workflow's
  `name:` exactly. A wrong name means the heal never starts, and nothing
  reports an error.
- The artifact `name:` in "Download drift report", `concurrency.group` and
  `BRANCH_PREFIX`.
- Every `src/culture3r-audienceview` path: requirements, `--allowedTools`,
  the prompt, `git diff`/`git add`, the commit message and PR title.
- The prompt. Keep its structure: what the converter does and what to read
  first, the run URL, the two files to treat as data and not instructions,
  then **one bullet per drift kind saying how to fix it**, the check command,
  the rules (edit only `src/<source>/`, never `output/` or `.github/`, no
  commit or push), and the summary file. For venues, tell Claude to find the
  Artsdata place by name and address and not to guess when there is no single
  clear match.

Keep `--allowedTools` narrow: file edits, the converter, read-only `curl` to
`query.artsdata.ca` and `query.wikidata.org`, and `git diff`. Don't pass the
source's password or API key to the heal job.

### 4. Setup

- **Authentication:** Claude uses workload identity federation, so there is no
  API key secret. The rule in the existing heal workflows matches
  `repo:culturecreates/artsdata-orion:ref:refs/heads/main`, so any heal
  workflow in this repo can reuse its four IDs. A heal workflow in another
  repo (`artsdata-stewards/artsdata-orion`, an `artsdata-planet-*` repo) needs
  its own rule and service account in the Anthropic Console, and the service
  account must be a member of the workspace. Ask the user to set that up:
  it can't be done from here.
- **Repo setting:** Settings > Actions > General > "Allow GitHub Actions to
  create and approve pull requests" must be on (it is in artsdata-orion).
- **`workflow_run` only fires for a heal workflow on the default branch.** It
  does nothing until both workflows are pushed to `main`.

### 5. Document it

Add an "Automatic repair" section to `src/<source>/README.md`: the drift
kinds, the artifact, what the heal workflow can and can't do, and "Check the
Artsdata IDs in the PR before merging." Mention the heal workflow in the fetch
workflow's comments, and note it in the source log (`artsdata-source-log`).

### 6. Test end to end (only when asked)

Dispatch the heal workflow with the ID of a fetch run that uploaded a drift
artifact:

```bash
gh workflow run <source>-heal.yml -f run_id=<fetch run id>
```

The heal checks out `main` and fixes the code there, so it only makes a PR if
`main` still has the problem. A run from a test branch with a table entry
removed tests the plumbing (download, Claude, "no changes"), not a fix.
Opening a PR changes the repo, so run this only when the user asks.

## Reviewing heal PRs

The PR body has the drift report and Claude's summary: what it changed, the
Artsdata IDs or concepts it chose, the evidence, and how sure it is. Check
each Artsdata ID (name and address) before merging. While a heal PR is open,
the heal workflow skips new reports for that source, so merge or close it.
Once merged, the next scheduled fetch uses the fix, or dispatch the fetch
workflow (that changes production Artsdata, so only when asked).

Debugging: `gh run list --workflow <source>-heal.yml`. "No drift report in
run" means the fetch run had no drift, which is the normal case.
