# DynamoDB schema

Five on-demand tables. Attribute names below are the names in
`infra/template.yaml`. There is no GSI: every read in the MVP is a GetItem
or a Query on the primary key, except the region list, which is a Scan of a
four-row table.

Numbers are DynamoDB `N`. Write them with `decimal.Decimal` when the boto3
calls land; float round-trips are a common source of failed updates.

## Regions

Owned by Detect. Read by every part.

| | |
| --- | --- |
| Partition key | `regionId` (S) |
| Sort key | none |

| Attribute | Type | Notes |
| --- | --- | --- |
| `regionId` | S | `baltic`, `black-sea`, `north-atlantic`, `north-pacific`, or `custom-...` |
| `name` | S | |
| `minLat`, `maxLat`, `minLon`, `maxLon` | N | Inclusive box. No antimeridian crossing. |
| `type` | S | `hotspot`, `control`, or `custom` |
| `areaKm2` | N | Spherical-rectangle approximation used to scale the baseline |

Access: GetItem by id. Scan for `GET /regions`. Seed the four rows with
`REGIONS_TABLE=<RegionsTableName> python scripts/seed_regions.py --write`
(PutItem, so running it twice is harmless). `GET /regions` falls back to the
four seed boxes while the table is empty, and `gnssiw.store.seed_order` keeps
the seed regions ahead of custom ones so the Reader's first-match tagging is
stable.

## DailyCounts

Written by Collect. Ratio updated by Detect. Read by Detect for the API and
the z-score window.

| | |
| --- | --- |
| Partition key | `pk` (S) = `{regionId}#{provider}` |
| Sort key | `date` (S) = `YYYY-MM-DD` |

| Attribute | Type | Written by |
| --- | --- | --- |
| `count` | N | Collect, via PutItem |
| `expected` | N | Collect writes the unscaled baseline; Detect replaces it with the fitted one |
| `ratio` | N | Detect (`count / expected`) |
| `z` | N or null | Detect. Null when the window holds fewer than 7 normal days. |

Access: Query `pk = :pk AND #date BETWEEN :from AND :to` for one timeseries
and for the trailing z-score window (suggested 30 days, minimum 7). `date` is
a reserved word, so the key condition needs the `#date` placeholder.

PutItem is Collect's idempotency rule: re-processing a day replaces the item.
Detect comes back with **UpdateItem** on `expected`, `ratio`, and `z` so it
cannot drop the `count` Collect owns. A day Detect has not scored yet reports
`count` with a null `ratio` in `GET /regions/{id}/timeseries`.

Example key: `pk = baltic#planetiq`, `date = 2026-10-04`.

## Anomalies

Detect creates the row. Alert & Show fills GPSJam fields, risk, summary,
and `alerted`.

| | |
| --- | --- |
| Partition key | `date` (S) |
| Sort key | `sk` (S) = `{regionId}#{provider}` |

| Attribute | Type | Written by |
| --- | --- | --- |
| `regionId`, `provider` | S | Detect |
| `count`, `expected`, `ratio` | N | Detect |
| `z` | N or null | Detect. Null when the window holds fewer than 7 normal days. |
| `flagged` | BOOL | Detect |
| `streakDays` | N | Detect, from the stored window (`gnssiw.detection.drop_streak`) |
| `gpsjamOverlap` | N | Alert & Show. Fraction in `[0, 1]`. |
| `correlation` | N or null | Alert & Show |
| `risk` | S | `Low`, `Medium`, or `High` |
| `summary` | S | Placeholder sentence, or Bedrock when enabled |
| `alerted` | BOOL | True after an email is sent for this ongoing event |

Access: Query `date = :day` for `GET /hotspots` and for the Cross-checker.
GetItem `date` + `sk` to see whether this event was already alerted.

Both parts write this item with **UpdateItem**, not PutItem. A PutItem from a
re-run of the Detector would wipe `risk`, `summary`, and `alerted`, and the
next Cross-check would email the same ongoing event a second time.

## Jobs

Detect creates the job on `POST /analyses`. Collect increments progress.

| | |
| --- | --- |
| Partition key | `jobId` (S) |
| Sort key | none |

| Attribute | Type | Notes |
| --- | --- | --- |
| `from`, `to` | S | Inclusive UTC dates |
| `providers` | L of S | |
| `status` | S | `queued`, `running`, `done`, `failed` |
| `filesTotal`, `filesDone` | N | The Planner adds each day's ticket count and the Reader adds one per completed archive |
| `created` | S | ISO-8601 timestamp, written with the job |
| `days` | N | Number of days in the requested range |
| `plannedDays` | SS | Dates whose ticket counts were added to `filesTotal` |
| `completedFiles` | SS | Provider/archive pairs whose completions were added to `filesDone` |

Access: GetItem for `GET /analyses/{id}`. Finding an overlapping running job
is a Scan with `#status IN (:queued, :running)` — `status` is a reserved word.
The table stays tiny (one row per backfill), so a status GSI is optional and
not in the template.

`POST /analyses` writes the row, then invokes the Planner once per day in the
range with that `jobId`. The Planner marks the job running when it records
the first ticket count. The job becomes done once every day is planned and
all tickets are processed. An API fan-out failure marks the job failed and
returns 502.

## Subscriptions

Owned by Alert & Show.

| | |
| --- | --- |
| Partition key | `subscriptionId` (S) |
| Sort key | none |

| Attribute | Type | Notes |
| --- | --- | --- |
| `email` | S | |
| `regionIds` | L of S | Empty means "not stored"; omitted in the request means all seed regions |
| `minRisk` | S | Default `High` |
| `confirmed` | BOOL | Stays false. SNS sends the confirmation email; there is no webhook here that sees the click, so this column does not flip. Delivery still waits on that click, which SNS enforces itself. |
| `snsSubscriptionArn` | S | Whatever `sns.subscribe` returned. For email that is `PendingConfirmation` until the link is accepted. |
| `created` | S | ISO-8601 timestamp, written with the row |

## How email filtering works

There is one SNS topic, `alerts`. The Cross-checker publishes one message per
new High region, with message attributes `regionId` and `risk`.
`POST /subscriptions` sets a filter policy on those attributes: `regionId`
is the requested list, and `risk` is every level at or above `minRisk`. A
Baltic-only subscriber therefore does not receive a Black Sea email. The
address in the `AlertEmail` parameter is subscribed without a filter.

`should_notify` in `gnssiw.risk` is the publish rule, including the
`alerted` flag. The Cross-checker also looks back across the streak, so the
second day of the same event does not send another email, and it clears the
flag when that day's row is no longer flagged.

## Related objects that are not DynamoDB

| Store | Location |
| --- | --- |
| Cleaned profiles | `s3://<profiles>/profiles/provider=<p>/date=<d>/part-0.parquet` |
| GPSJam cache | `s3://<profiles>/gpsjam/date=<d>/h3_4.csv` |
| Demo site | `s3://<website>/` (`alert-show/web/`), website hosting on, public read. `scripts/publish_site.py` uploads it and writes `config.js`. |
| Ingest queue | one ticket per file; 3 receives, then the DLQ |
| Alert topic | one `High` alert per ongoing event |
