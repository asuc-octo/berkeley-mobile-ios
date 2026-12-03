# Map data sync report — 2026-11-30T08:08:47Z
Fetched 188 source records + 528 Firestore markers in 2.66s (total 3.11s).

| Category | update | new | stale | missing_metadata | lint |
|---|---|---|---|---|---|
| Cafe |  |  |  |  | 1 |
| Campus Garden |  |  |  |  | 1 |
| Dining Hall | 4 | 3 |  | 3 | 1 |
| Gender Inclusive Restrooms |  |  |  |  | 2 |
| Menstrual Products |  |  |  |  | 3 |
| Mental Health |  |  |  |  | 1 |
| Printer |  |  |  |  | 3 |
| Rest |  |  |  |  | 2 |
| Store |  |  |  |  | 2 |
| Water |  |  |  |  | 1 |

## update — Dining Hall (4)
- **Brown's** — Cal Dining lists as 'Temporarily closed'
- **Bear Market** — {"address": {"old": "2700 Durant Ave Berkeley, CA  94704 United States", "new": "2400 Durant Avenue"}} (`Bear Market`)
- **Brown's** — {"address": {"old": "1951 Oxford St Berkeley, CA 94709 United States", "new": "2255 Hearst Avenue"}} (`Browns Cafe`)
- **Café 3** — {"address": {"old": "2436 Durant Ave, Berkeley, CA 94704", "new": "2400 Durant Avenue"}} (`Cafe 3`)

## new — Dining Hall (3)
- **Cub Market** — needs manual geocode
- **Gateway Café** — needs manual geocode
- **Qualcomm Café** — needs manual geocode

## missing_metadata — Dining Hall (3)
- **Cub Market** — in 'Dining Halls V2' (scraped) but no 'Dining Halls' doc → no address/lat/lon in app (`Cub Market`)
- **Gateway Café** — in 'Dining Halls V2' (scraped) but no 'Dining Halls' doc → no address/lat/lon in app (`Gateway Café`)
- **Qualcomm Café** — in 'Dining Halls V2' (scraped) but no 'Dining Halls' doc → no address/lat/lon in app (`Qualcomm Café`)

## lint — Cafe (1)
- **Babette South Hall Coffee Bar** — references 'Babette South Hall', not in Facilities building inventory (`Babette South Hall Coffee Bar`)

## lint — Campus Garden (1)
- **People� Park Community Garden** — mojibake (U+FFFD) in name/address (`People� Park Community Garden`)

## lint — Dining Hall (1)
- **Brown's** — scraper hasn't refreshed since 2026-05-13 (`Brown's`)

## lint — Gender Inclusive Restrooms (2)
- **2607 Hearst Ave** — latitude/longitude stored as strings (MapDataSource drops these) (`GN @ 2607 Hearst Ave`)
- **Social Sciences Building** — references 'Barrows Hall', not in Facilities building inventory (`GN @ Social Sciences Building`)

## lint — Menstrual Products (3)
- **MPD @ Evans Hall** — field with trailing space: ['address '] (`MPD @ Evans Hall`)
- **MPD @ Latimer Hall** — field with trailing space: ['address '] (`MPD @ Latimer Hall`)
- **MPD @ Social Sciences** — references 'Barrows Hall', not in Facilities building inventory (`MPD @ Social Sciences`)

## lint — Mental Health (1)
- **Anna Head Alumnae Hall** — references 'Anna Head Alumnae Hall', not in Facilities building inventory (`Anna Head Alumnae Hall`)

## lint — Printer (3)
- **Printer 1** — references 'Kroeber Hall', not in Facilities building inventory (`Printer 1`)
- **Printer 11** — references 'Moses Hall', not in Facilities building inventory (`Printer 11`)
- **Printer 16** — references 'Le Conte Hall', not in Facilities building inventory (`Printer 16`)

## lint — Rest (2)
- **Tolman Hall Nap Pod** — references 'Tolman Hall', not in Facilities building inventory (`Tolman Hall Nap Pod`)
- **University Village Massage Chairs** — hours are placeholder (open == close every day) (`University Village Massage Chairs`)

## lint — Store (2)
- **Safeway�** — mojibake (U+FFFD) in name/address (`Safeway�`)
- **Safeway�** — duplicate name (also Safeway) (`Safeway�`)

## lint — Water (1)
- **Station @ Moses Hall** — references 'Moses Hall', not in Facilities building inventory (`Station @ Moses Hall`)
