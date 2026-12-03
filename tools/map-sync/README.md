# map-sync: keeping Home-tab map data accurate (#596)

`map_sync.py` reads the app's Firestore map data and compares it against
authoritative campus sources. It reports entries that are **stale**, entries
that need an **update**, **new** entries to add, and data-quality **lint**.
It is stdlib-only Python, fetches every source concurrently, and a full run
takes about 2.5 seconds.

```bash
python3 tools/map-sync/map_sync.py --out /tmp/map_report   # writes .json + .md
python3 tools/map-sync/map_sync.py --only gir,mpd,bikes
```

On its own, `map_sync.py` is read-only. `apply_changeset.py` writes a reviewed change set
back to Firestore (see [Applying changes](#applying-changes-to-firestore)).
[`sample_report.md`](sample_report.md) is the report after the 2026-11-30 apply,
which lists what is still open.

## What the app reads today

| Firestore collection | Used by | Last edited | Notes |
|---|---|---|---|
| `Map Marker` (445 docs) | `MapDataSource` | **2021-08** for 85% of docs | Water, Waste, Microwave, Lactation and Garden counts match the Foodscape GeoJSON exactly, so that was the original import. |
| `Dining Halls V2` (13) | `DiningHallsViewModel` | nightly, ~00:00 PT | Already scraped (`scrapedAt`) from dining.berkeley.edu by a job not in this repo. |
| `Dining Halls` (10) | address, lat/lon, photo for the above | 2025–26 | Hand-maintained; **missing Cub Market, Gateway Café, Qualcomm Café**. |

## Sources

| Marker tag | Source | Format | Freshness | Confidence |
|---|---|---|---|---|
| Gender Inclusive Restrooms | Facilities ArcGIS `Restrooms_by_Building/FeatureServer/21` (backs restrooms.berkeley.edu) | GeoJSON query | edited Nov 2026 | **High**: per-building accessible and non-accessible room lists, same shape as our schema |
| Menstrual Products | Facilities ArcGIS `Menstrual_Equity_Site/FeatureServer/27` | GeoJSON | Nov 2026 | **High**: rooms by restroom gender |
| *(new tag?)* Changing tables | Facilities ArcGIS `Changing_Table/FeatureServer/9` | GeoJSON | Nov 2026 | High |
| Building gazetteer (geocoding, rename and demolition lint) | Facilities ArcGIS `FS_Buildings/FeatureServer/0` (600 buildings with address and lat/lon) | JSON | 2024+ | High |
| Lyft Bike | Bay Wheels GBFS `station_information.json` (+ `station_status.json` for live bikes) | GBFS JSON | real-time | High |
| Dining halls, cafés, markets | dining.berkeley.edu/locations, plus the existing nightly menu scraper | HTML (numbered list) | live | Medium-high |
| Cafe (MLK / Eshleman vendors) | studentunion.berkeley.edu/food | HTML (no semantic markup) | live | Medium: names are heuristic |
| Mental Health | uhs.berkeley.edu/counseling/about/satellite-offices | HTML (`<h2>` per office) | live | Medium: no coordinates, geocoded through the gazetteer |
| Water, Waste, Microwave, Lactation, Campus Garden, Cafe | food.berkeley.edu Foodscape map (`/embeds/geo2021/data/*.geojson`) | JS-wrapped GeoJSON | **frozen since 2023-06** | Baseline only; this is where our 2021 data came from |
| Lactation | UHS Breastfeeding Support (campus lactation room PDF map) | PDF | ~yearly | Manual |
| Printer, Rest (nap pods) | lib.berkeley.edu printing pages | HTML | ad hoc | Manual |
| Store (off-campus grocery) | OpenStreetMap Overpass, or Google Places `businessStatus` | JSON | live | Good for "is it still open?" |

## Problems found in the first run

The first run was applied to `Map Marker` on 2026-11-30: 12 removed, 34 updated and 95 added,
taking the collection from 445 to 528 markers. Dining and lint items are still open.

- **Mental Health:** satellite offices at Hildebrand, Wurster, Chavez and the GA Wellness office are no longer listed by UHS. The Multicultural Center and Undocumented Student Program offices are missing from Firestore.
- **MLK food vendors:** Noodle Girl, A Girl Named Pinky, Pinky & Reds, El Mesan de Violeta, Bear's Lair and 1951 Coffee are gone. The current vendors are Goldie's, Headlands, Take It Easy, Ladle & Leaf (with Almare Gelato inside) and Monsoon Kitchen.
- **Gender-inclusive restrooms:** Facilities lists 133 buildings and we have 55. 81 are missing, and 29 of ours have changed room lists.
- **Menstrual products:** Facilities lists 28 sites and we have 10.
- **Dining:** Brown's is "Temporarily closed" with a new address. The Bear Market and Café 3 addresses are wrong. Three V2 halls have no metadata doc, so they have no map pin.
- **Lint:**
  - Demolished or renamed buildings: Tolman nap pod; Barrows, LeConte, Kroeber and Moses in printer, water and MPD entries.
  - Mojibake: `Safeway�`, `People� Park`.
  - 4 GIR docs have missing or string-typed coordinates, which `MapDataSource.parseMarker` silently drops.
  - An `address ` field with a trailing space.

## How the matcher works

1. Fetch Firestore and all sources in parallel. A source that fails is reported in `source_errors` and its category is skipped, so an outage never marks entries stale.
2. For each tag, match existing docs to source candidates one-to-one, greedily. A pair qualifies on any of these signals:
   - same Facilities building (`GISID` of the nearest building);
   - distance under 40–60 m with a reasonable name match;
   - fuzzy name similarity;
   - token containment ("Tan Hall" ≈ "Tan Kah Kee Hall").

   Pairs are ranked by the *sum* of their signals, so "same building and same name" beats "same building" alone.
3. For matched pairs, diff the fields the source owns. Addresses are compared by normalized "number + street"; room lists ignore footnote `*`.
4. Unmatched existing docs become **stale**. Unmatched candidates become **new**. When the source has no coordinates, they are geocoded through the building gazetteer: by address, then by `HINTS` (MLK, Eshleman, Chavez), then by building name. Geocoding is limited to campus, so names never resolve to off-campus field stations.

## Where it should run

| | Fully JIT on the client | Scheduled backend job | **Hybrid (recommended)** |
|---|---|---|---|
| Freshness | live | daily or weekly | live where it matters, daily elsewhere |
| Fixing a broken parser | App Store release | redeploy job | redeploy job |
| Human review of fuzzy HTML data | impossible | possible | possible |
| Offline, Firestore cache, fields we add (photos, descriptions) | lost | kept | kept |
| Third-party calls per user session | 6+ origins | 0 | 1 (GBFS) |

**Recommended hybrid**

1. **Client JIT, only for live, structured data.** Show Bay Wheels bike availability from GBFS `station_status.json`. Gym occupancy already works the same way. Do not scrape HTML on the client.
2. **Nightly job, auto-applied, for structured authoritative sources:** ArcGIS GIR, MPD and changing tables, GBFS station list, and Cal Dining open/closed status.
   - Each doc gets `source`, `sourceKey` (GISID or `station_id`), `lastVerifiedAt` and `staleSince`.
   - Never hard-delete. After 3 consecutive misses, set `hidden: true`; `MapDataSource` skips hidden docs.
   - Circuit breaker: abort writes if more than 20% of a tag would go stale in one run. That almost always means a parser broke.
3. **Weekly job, review-gated, for HTML and fuzzy sources:** counseling, Student Union food and cafés.
   - The job posts or updates one tracking issue with `report.md`.
   - A maintainer approves specific finding IDs. An `--apply ids` workflow (`workflow_dispatch` input, or a label) writes them.
4. **Lint in CI.** Run lint mode on a schedule and fail loudly on mojibake, string coordinates or missing metadata.

**Where to host the job.** Prefer adding it next to the existing nightly scraper that writes `Dining Halls V2`, `scrapedAt`, News, Events and Gym occupancy. It already has a service account and a schedule; its location needs confirming. If that code isn't accessible, a GitHub Actions cron in this repo works well:
- free for public repos;
- `FIREBASE_SERVICE_ACCOUNT` stored as a repo secret for writes (reads need only the public API key);
- the report uploaded as a workflow artifact and posted to the tracking issue.

## Next steps

- [x] Schedule it: weekly report + review-gated apply in GitHub Actions (see "Scheduled runs"). Moving it next to the existing nightly scraper is still an option.
- [x] Apply step through `firebase-admin`, with a backup, precondition checks, a circuit breaker and `--restore` (`apply_changeset.py`).
- [ ] Switch removals to soft-delete (`hidden`/`staleSince` after N misses) before running unattended; the app would need to skip `hidden` docs.
- [ ] Fix the remaining lint: mojibake (`Safeway�`, `People� Park`), the Tolman nap pod, renamed buildings, string coordinates on `GN @ 2607 Hearst Ave`, and trailing-space `address ` fields.
- [ ] Add a `Dining Halls` metadata doc for Cub Market, Gateway Café and Qualcomm Café.
- [ ] Decide on the frozen categories (water, waste, microwave, gardens, printers, nap pods). Either do a one-time manual audit against current pages, or ask Basic Needs and the Library for a maintained list.

## Scheduled runs (GitHub Actions)

`.github/workflows/map-sync.yml` runs the check every Monday at 15:00 UTC and on demand
(**Actions → Map sync → Run workflow**). It never writes Firestore on its own:

1. **Report** (scheduled or manual with no inputs): runs `map_sync.py`, uploads `report.md`,
   `report.json` and `changeset.json` as the `map-sync-report` artifact (kept 30 days), and
   rewrites the body of the open issue labelled `map-sync` (created on the first run).
   It adds a comment only when there are changes to apply or a source failed, and the run fails
   if any source errored so a broken parser is noticed.
2. **Apply** (manual): after reviewing a report, apply exactly that run's change set:
   ```bash
   gh workflow run map-sync.yml -f apply_run_id=<report run id>
   gh workflow run map-sync.yml -f apply_run_id=<report run id> -f dry_run=true   # backup + checks + plan only
   ```
   The backup, change set and log are uploaded as `map-sync-backup` (kept 90 days).
3. **Restore** (manual): undo an apply run from its backup:
   ```bash
   gh workflow run map-sync.yml -f restore_run_id=<apply run id>
   ```

Setup (once, by a repo admin):
- Secret `FIREBASE_API_KEY`: the `API_KEY` from `GoogleService-Info.plist` (that file isn't
  committed, so CI can't read it). Needed for every run.
- Secret `FIREBASE_SERVICE_ACCOUNT`: the full service-account JSON. Needed only to apply or restore.
- Optional: add required reviewers to the `map-sync-apply` environment
  (Settings → Environments) so every write needs a second approval.
- The schedule only runs from `master`, and GitHub pauses it after 60 days without repo activity.

## Applying changes to Firestore

```bash
python3 map_sync.py --out runs/report --changeset runs/changeset.json
python3 apply_changeset.py runs/changeset.json                      # dry run: backup + checks + plan
python3 apply_changeset.py runs/changeset.json --credentials sa.json --yes
python3 apply_changeset.py runs/changeset.json --credentials sa.json --restore runs/backup-<ts>.json --yes   # undo
```

`--yes` needs `pip install firebase-admin` and admin credentials. Either use a service-account key
(Firebase console → Project settings → Service accounts), or omit `--credentials` after
`gcloud auth application-default login` with an account that can write to the project.
Backups and change sets go in `runs/`, which is gitignored.
The change set only covers the `Map Marker` collection. Dining findings are listed under
`skipped` for a manual fix. Menstrual-dispenser source rows with no building or rooms are ignored.
