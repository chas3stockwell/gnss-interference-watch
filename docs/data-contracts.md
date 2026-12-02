# Data contracts

Agree on these shapes first. The three parts can be built and tested in
parallel as long as the JSON on each handoff stays as written here. The
Python types in `shared/python/gnssiw/` match this file; change both together.

Dates are UTC calendar days, `YYYY-MM-DD`. Providers are `planetiq`, `spire`,
and `cosmic2`.

## SQS ticket (Collect, also enqueued for a backfill)

One message per supported level-2 archive. The live ticket URL points to
the archive. Stub tickets use the CDAAC directory URL.

```json
{
  "provider": "spire",
  "date": "2026-10-04",
  "url": "https://data.cosmic.ucar.edu/gnss-ro/spire/noaa/nrt/level2/2026/277/atmPrf_nrt_2026_277.tar.gz",
  "jobId": "optional"
}
```

`jobId` is omitted on the daily timer run and set when `POST /analyses`
asked for the day.

UCAR prefixes (public HTTPS):

| Provider | Directory |
| --- | --- |
| `planetiq` | `https://data.cosmic.ucar.edu/gnss-ro/planetiq/noaa/nrt/level2/{YYYY}/{DDD}/` |
| `spire` | `https://data.cosmic.ucar.edu/gnss-ro/spire/noaa/nrt/level2/{YYYY}/{DDD}/` |
| `cosmic2` | `https://data.cosmic.ucar.edu/gnss-ro/cosmic2/nrt/level2/{YYYY}/{DDD}/` |

`DDD` is the day of year, three digits. A day directory holds `atmPrf` and
`wetPf2` netCDF profiles and BUFR products.

## Profile row (Parquet)

S3 key, overwritten on retry:

```text
profiles/provider=planetiq/date=2026-10-04/part-0.parquet
```

Part 0 is atmPrf, part 1 is wetPf2, and part 2 is BUFR. Only atmPrf
supplies daily counts. The partition date is the date of the UCAR archive.

Columns: `lat`, `lon`, `time`, `lowest_height_km`, `quality`, `region_id`,
`source_file`. `region_id` is null when the profile is outside every watched
region. Those rows stay in the file and are excluded from `DailyCounts`.

## DailyCounts row (Collect → Detect)

```json
{
  "pk": "baltic#spire",
  "date": "2026-10-04",
  "count": 28,
  "expected": 278.0
}
```

`pk` is `{regionId}#{provider}`. The Reader writes this with **PutItem**.
A rerun replaces the counts. Seed regions without a quality-passing atmPrf
profile get a count of zero. The initial `expected` comes from the unscaled
latitude-band rate in `gnssiw.detection.expected_profiles`.

The Detector then writes `expected`, `ratio` (`count / expected`), and `z`
back onto the same item with **UpdateItem**, so `count` survives. Its
`expected` is the authoritative one: the band rate times that day's scale,
fitted on the control regions (`gnssiw.detection.daily_scale`). This is the
"Detect replaces the rate" handoff — the two parts do not have to agree on the
constellations' daily yield, because the fit absorbs it.

## Anomaly row (Detect → Alert & Show)

DynamoDB key: partition `date`, sort `sk` = `{regionId}#{provider}`.

Detect fills `count`, `expected`, `ratio`, `z`, `flagged`, and `streakDays`.
Alert & Show fills the rest. `z` is null when the window holds fewer than 7
normal days, and a null `z` is not flagged. Both parts write the item with
UpdateItem so neither clears the other's attributes.

```json
{
  "date": "2026-10-04",
  "sk": "baltic#planetiq",
  "regionId": "baltic",
  "provider": "planetiq",
  "count": 35,
  "expected": 251.0,
  "ratio": 0.139,
  "z": -4.2,
  "flagged": true,
  "gpsjamOverlap": 0.42,
  "correlation": -0.8,
  "streakDays": 5,
  "risk": "High",
  "summary": "Baltic Sea profiles are at 0.14× the expected rate and GPSJam high-overlap is 42%. Risk is High.",
  "alerted": true
}
```

Step Functions passes the Detector's return value straight to the
Cross-checker. The Cross-checker scores rows with `flagged: true`. It reads
optional maps on that same event:

```json
{
  "gpsjamOverlap": {"baltic": 0.42},
  "correlation": {"baltic": -0.8},
  "streakDays": {"baltic#planetiq": 5},
  "scales": {"planetiq": 0.98},
  "skipped": [{"regionId": "baltic", "provider": "cosmic2", "reason": "..."}]
}
```

`streakDays` is Detect's: it has the window, so it counts the consecutive low
days (ratio below 0.5) ending on the scored day and the Cross-checker's
two-day rule reads them from the event. `gpsjamOverlap` and `correlation`
remain Alert & Show's to compute. `scales` is the day's fitted baseline
multiplier per provider, and `skipped` lists the region/provider pairs that
cannot be scored at all — COSMIC-2 flies at 24° inclination, so it never sees
the Baltic.

In stub mode, or when the event does not carry `gpsjamOverlap` and nothing
is injected, missing overlap is `0`, which cannot score `High`. That is
deliberate: a provider outage alone must not email anyone. At `StubMode=0`
the Cross-checker downloads the day's CSV (see below) instead of leaving the
overlap at 0. The fitted scale works the same way from the other side: an
outage drags the controls down with the hotspots, so the ratios stay near
1.0 and nothing is flagged in the first place.

`correlation` is the Pearson coefficient of that region and provider's
recent ratios against the GPSJam overlap of the same days. Only days whose
CSV is already in the cache are paired, and fewer than three pairs leaves it
null. Jamming lowers the ratio while overlap rises, so a real agreement is
usually negative, which is why the example is `-0.8`. An event that passes
`correlation` already filled in is used as given and is not recomputed.

## Risk rule

| Risk | Rule |
| --- | --- |
| High | ratio < 0.5, z ≤ −2, GPSJam overlap ≥ 0.10, and the streak is at least 2 days |
| Medium | a strong drop without that agreement, or a moderate drop (ratio < 0.75, z ≤ −1.5) that GPSJam does agree with |
| Low | every other row |

The shared topic emails `High` only. `alerted: true` suppresses a second
email for the same ongoing event. The Cross-checker treats the event as
already alerted when this row, or any earlier day in its streak, has the
flag. A day that is no longer flagged clears the flag on that row (UpdateItem
of `alerted`, `risk`, and `flagged` only) so a later, separate event can
email again. Re-running the Detector uses UpdateItem too, so it does not
wipe the flag between the two states.

## GPSJam file

Confirm the header and the site's terms before the scheduled job downloads it.

* Manifest: `https://gpsjam.org/data/manifest.csv`
* Day file: `https://gpsjam.org/data/YYYY-MM-DD-h3_4.csv`
* The body is gzip (`Content-Encoding: gzip`) even when the client did not ask. Decode it before parsing.
* Header: `hex,count_good_aircraft,count_bad_aircraft`
* Cells are H3 resolution 4.
* Bad-aircraft fraction: `(count_bad_aircraft - 1) / (count_good_aircraft + count_bad_aircraft)`.
* High is above 10%, medium is 2% through 10%, low is below 2%.

Overlap is the fraction of a region's cells that are high. A cell counts
for a region when its H3 resolution-4 centroid falls inside the box; other
resolutions are skipped. The 0.10 gate is unchanged. The public file for
2026-10-04 put about 9.9% of the Baltic box's cells in the high bin and
about 27% of the Black Sea box, with both controls at 0, so that one Baltic
day would stay Medium until the box or the gate is tuned. Cache the CSV at
`gpsjam/date=YYYY-MM-DD/h3_4.csv` in the profiles bucket. The Cross-checker
writes the object only after the header parses, and a later run of the same
day reads it back instead of downloading again.

## Regions

Seed boxes live in `gnssiw.regions` and `alert-show/web/regions.json`. They
are approximate and do not overlap. Custom boxes from `POST /regions` use
the same inclusive lat/lon test and cannot cross the antimeridian.

A custom box **may** overlap a seed box — a sub-region such as the Gulf of
Bothnia inside the Baltic is a reasonable thing to ask for. The Reader tags a
profile with the first box that contains it and `gnssiw.store.seed_order`
lists the seed regions first, so an overlapping custom region sees only the
profiles the seed regions did not claim. Keep that in mind before reading its
ratio: carve a box out of open water, or accept that it counts a subset.

| id | type | box (minLat, maxLat, minLon, maxLon) |
| --- | --- | --- |
| `baltic` | hotspot | 53, 66, 9, 30.5 |
| `black-sea` | hotspot | 40.5, 47.5, 27, 42 |
| `north-atlantic` | control | 35, 48, -45, -20 |
| `north-pacific` | control | 30, 45, 150, 175 |

## Jobs

`POST /analyses` returns 202 with a `jobId`. A second job whose dates overlap
a `queued` or `running` job returns 409. Ranges are inclusive and capped at
120 days. The Reader increments `filesDone` when `jobId` is on the ticket.
