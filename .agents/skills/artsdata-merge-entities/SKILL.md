---
name: artsdata-merge-entities
description: Merge two Artsdata IDs that are the same entity (duplicate events, places, people or organizations) into one, through nebula's merge, which deprecates one ID. Use when asked to "merge" two K-numbers, fix a duplicate in Artsdata, or when a check finds two Artsdata IDs for the same performance, venue or organization.
---

# Merge duplicate Artsdata entities

A merge combines two Artsdata IDs (`http://kg.artsdata.ca/resource/K<n>-<n>`)
for the same thing into one. The Artsdata API keeps the ID with the most
incoming links, re-points the other ID's sources to it, and rebuilds the kept
entity's facts from all their sources. The other ID is deprecated: it stays
with `owl:deprecated true` and a `schema:sameAs` to the kept ID, so links to it
still resolve.

Nebula is the source of truth: `MaintenanceController#merge_entity`
(`~/repos/culturecreates/nebula/app/controllers/maintenance_controller.rb`),
shown as "Merge" on an entity page (`app/views/entity/_merge_button.html.erb`).
At the time of writing it POSTs `{uri: [a, b], publisher, dryrun}` to
`https://api.artsdata.ca/maintenance/merge_entities`. Treat that as a
description, not a recipe: go through nebula's code (the script below) or its
web UI, so a change in nebula is picked up automatically.

A merge changes production Artsdata and can't be undone with a command, so
merge only when the user asks, and check first that the two IDs really are the
same entity.

## Steps

1. **Check they are duplicates.** Compare the two IDs in the core graph. For
   events: same name (allowing for punctuation), start time and venue. For
   places and organizations: same name and address or website.

   ```sparql
   PREFIX schema: <http://schema.org/>
   SELECT ?k ?p ?o WHERE {
     VALUES ?k { <http://kg.artsdata.ca/resource/K1> <http://kg.artsdata.ca/resource/K2> }
     GRAPH <http://kg.artsdata.ca/core> { ?k ?p ?o }
     FILTER(?p IN (schema:name, schema:startDate, schema:location, schema:address, schema:url, schema:performer))
   } ORDER BY ?p ?k
   ```

   Two events with the same name at the same venue but different times are
   two performances: don't merge them.

   Also check neither ID is already deprecated (`owl:deprecated true`, with a
   `schema:sameAs` to the ID it was merged into). Someone may have merged the
   pair in nebula since it was reported; if so, there is nothing to do.

2. **Pull nebula's `main`** so the code is current.

3. **Dry run** (changes nothing). It prints which ID is kept and which is
   deprecated (with each one's incoming link count), and the triples added,
   removed and re-claimed:

   ```bash
   zsh -lc 'cd ~/repos/culturecreates/nebula && bin/rails runner \
     ~/repos/culturecreates/artsdata-orion/.agents/skills/artsdata-merge-entities/scripts/merge_entities.rb \
     --dry-run <ARTSDATA_URI> <OTHER_ARTSDATA_URI>'
   ```

   The order of the two URIs doesn't decide which is kept. Read the dry run.
   If it would remove facts that are only on one of the IDs and look right,
   tell the user before merging.

4. **Merge** with the same command without `--dry-run`. The publisher recorded
   on the merge is `https://github.com/<handle>#this`. The handle comes from
   `GITHUB_HANDLE`, or else `gh api user`. Run it through a login shell
   (`zsh -lc`) so rvm picks nebula's Ruby.

   Web UI alternative: sign in at https://kg.artsdata.ca (you need minting
   access), open one of the entity pages, choose "Merge", enter the other
   ID, press "Preview", then confirm.

5. **Verify** in the core graph: the deprecated ID has `owl:deprecated true`
   and `schema:sameAs` the kept ID, and the sources of both now point to the
   kept ID.

   ```sparql
   PREFIX schema: <http://schema.org/>
   SELECT ?k ?p ?o WHERE {
     VALUES ?k { <http://kg.artsdata.ca/resource/K1> <http://kg.artsdata.ca/resource/K2> }
     { GRAPH <http://kg.artsdata.ca/core> { ?k ?p ?o }
       FILTER(?p IN (schema:sameAs, <http://www.w3.org/2002/07/owl#deprecated>, schema:name)) }
     UNION { GRAPH <http://kg.artsdata.ca/core> { ?o schema:sameAs ?k } BIND("incoming sameAs" AS ?p) }
   } ORDER BY ?k ?p
   ```

6. Report the kept and deprecated IDs. If the duplicate came from a source
   that minted the same thing twice (e.g. two pages for one show), say so: it
   will keep happening until that source is fixed. Note it in the source's log
   (`artsdata-source-log` skill).

If the script stops because a nebula method was renamed or changed shape,
read the controller and update the script. Don't call the maintenance API or
write a SPARQL update by hand.

## Example

2026-12-03: Footlight minted Ludovick Bourgeois "Karaoké 90" (2027-02-27
20:00, Théâtre du Cégep) twice, from two culture3r.com pages for the same
show. The merge kept K23-7812 and deprecated K23-11768.
