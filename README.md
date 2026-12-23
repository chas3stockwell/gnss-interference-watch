# GNSS Interference Watch

A serverless AWS service that flags likely GNSS jamming and spoofing regions
from public data. Each day it collects GPS radio-occultation profiles
published by UCAR (PlanetIQ, Spire, and COSMIC-2), compares regional counts
with each provider's baseline, cross-checks flagged regions against
[GPSJam](https://gpsjam.org/) airplane reports, and can email subscribers.
A Leaflet map is the demo client.

This is a Northwestern CS 310 project. Collect ingests UCAR archives,
Detect scores regional counts in DynamoDB, and Alert & Show cross-checks
flags with GPSJam and publishes High alerts. All three parts start in stub
mode by default. See [Stub mode, part by part](#stub-mode-part-by-part).

The course's three non-trivial server operations, one per teammate:

1. **Collect** — parallel ingest. Fan out one SQS ticket per UCAR file, decode netCDF/BUFR, and tag each profile with a region.
2. **Detect** — anomaly detection. Density ratio against a latitude-band baseline, plus a rolling z-score.
3. **Alert & Show** — fusion. GPSJam overlap and correlation, a Low/Medium/High risk score, and an email alert.

## Architecture

![Architecture diagram](docs/architecture.svg)

A PNG of the same diagram is in `docs/architecture.png`.

Steps 1–7 run every day. EventBridge starts the Planner, which enqueues one
ticket per file. Readers pull the queue (three failures go to the
dead-letter queue), write Parquet to S3, and upsert `DailyCounts`. Later,
Step Functions runs the Detector and then the Cross-checker. The
Cross-checker publishes to SNS when a region scores High.

Steps A and B run when someone uses the site. API Gateway fronts two
Lambdas: Detect serves regions, timeseries, and backfill jobs; Alert & Show
serves hotspots and subscriptions. `POST /analyses` reuses the ingest queue
to backfill a range such as October 2026.

| Color | Part | Folder |
| --- | --- | --- |
| Blue | Collect | `collect/` |
| Yellow | Detect | `detect/` |
| Green | Alert & Show | `alert-show/` |

Dashed boxes in the diagram (Bedrock, SageMaker) are optional. SageMaker is
not in the template.

## Repository layout

```text
collect/planner/            EventBridge -> list the day's UCAR files
collect/reader/             SQS -> decode, tag, Parquet, DailyCounts
                            Dockerfile is the container image for real decoding
detect/detector/            Step Functions state 1: ratio and z-score
detect/request_handler/     GET/POST /regions, /regions/{id}/timeseries, /analyses
alert-show/cross_checker/   Step Functions state 2: GPSJam fusion and alerts
alert-show/api_handler/     GET /hotspots, POST /subscriptions
alert-show/web/             Leaflet map that displays live API readings
shared/python/gnssiw/       Keys, regions, scoring, GPSJam and UCAR URL helpers
shared/python/gnssiw/store.py  DynamoDB access for Regions, DailyCounts, Anomalies, Jobs
cloudrun/                   FastAPI Cloud Run demo (seeded store + live UCAR days)
Dockerfile.job              Daily Cloud Run job that turns bfrPrf into compact counts
infra/template.yaml         SAM template (queue, DLQ, tables, functions, API, state machine)
docs/                       Diagram, OpenAPI, DynamoDB schema, handoff contracts
events/                     Sample payloads for sam local invoke
scripts/seed_regions.py     Print the four seed regions, or --write them to the table
tests/                      Unit tests, plus a check that the template matches the OpenAPI spec
tests/fakes.py              In-memory DynamoDB tables, so the tests need no AWS and no boto3
```

Handoff JSON is specified in [docs/data-contracts.md](docs/data-contracts.md).
Change that file and `shared/python/gnssiw/` together. The API is
[docs/openapi.yaml](docs/openapi.yaml). Table keys and attributes are
[docs/dynamodb-schema.md](docs/dynamodb-schema.md). The Canvas proposal
draft is [docs/milestone-1-proposal.md](docs/milestone-1-proposal.md).

## Local setup

Python 3.12.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
ruff check .
ruff format --check .
```

`make test` and `make lint` run the same checks.

Map (the page loads `regions.json` and `config.js`, so open it through a
local server):

```bash
cd alert-show/web
python3 -m http.server 8080
```

Open <http://localhost:8080>. The map gets Spire measurements from
`GET /regions/{id}/timeseries` and flagged regions from `GET /hotspots`.
If a region has a flag, the map shows the flagged provider's ratio. A
region with no ratio is gray. The slider starts on October 4, the demo date.
Use the arrows to change months and the slider to choose a UTC day.

`config.js` sets `window.GNSSIW_API_BASE`. It is empty in git, and
`scripts/publish_site.py` writes the deployed `ApiBaseUrl` into the copy on
S3. To try a local API, open `http://localhost:8080/?api=http://localhost:3000`.
The `?api=` value takes precedence over `config.js`.

Invoke a stub handler after `sam build`:

```bash
sam local invoke PlannerFunction -t .aws-sam/build/template.yaml -e events/planner.json
sam local invoke ReaderFunction --skip-pull-image -t .aws-sam/build/template.yaml -e events/reader-sqs.json
sam local invoke DetectorFunction -t .aws-sam/build/template.yaml -e events/detector.json
sam local invoke CrossCheckerFunction -t .aws-sam/build/template.yaml -e events/cross-checker.json
sam local invoke RequestHandlerFunction -t .aws-sam/build/template.yaml -e events/api-get-regions.json
```

`sam local invoke` needs Docker. The unit tests cover the same events
without it.

Print the seed regions (this does not call AWS):

```bash
python scripts/seed_regions.py
```

Load them into the deployed Regions table (this does call AWS, and needs the
table name from the stack outputs):

```bash
REGIONS_TABLE=<RegionsTableName> python scripts/seed_regions.py --write
```

## Deploy

Install Docker and the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
and configure the course AWS credentials. Pick one region and keep it.
`samconfig.toml.example` assumes `us-east-1`.

Set an AWS budget alarm before the first deploy. A stub stack should stay
inside the free tier; Bedrock and a long backfill are the pieces that can
spend money.

```bash
sam build --use-buildkit --build-in-source -t infra/template.yaml
sam deploy -t .aws-sam/build/template.yaml --guided
```

Accept the stub defaults for a dry run. SAM will prompt for an ECR image
repository for the Reader. The function uses the `-reader-image` suffix
when replacing the original zip-based Reader. `--guided` writes
`samconfig.toml`, which is gitignored because it records the region and
bucket. You can start from `samconfig.toml.example` instead.

Useful outputs:

| Output | Use |
| --- | --- |
| `ApiBaseUrl` | `API_BASE_URL` for `scripts/publish_site.py`, which writes it into `config.js` |
| `IngestQueueUrl` / `IngestDlqUrl` | Watch tickets drain, and confirm a bad file reaches the DLQ |
| `RegionsTableName` | `REGIONS_TABLE` for `scripts/seed_regions.py --write` |
| `DailyCountsTableName` / `AnomaliesTableName` / `JobsTableName` | Inspect rows with `aws dynamodb` while demoing |
| `ProfilesBucketName` | Parquet and the GPSJam cache (`gpsjam/date=.../h3_4.csv`) |
| `WebsiteBucketName` | `WEBSITE_BUCKET` for `scripts/publish_site.py` |
| `WebsiteUrl` | S3 website endpoint, after the publish script has uploaded the page |
| `AnalysisStateMachineArn` | The daily Detect → Cross-check run |

The website bucket has static hosting and a public-read object policy. The
bucket starts empty. Publish the map, and point it at the API, with:

```bash
WEBSITE_BUCKET=<WebsiteBucketName> API_BASE_URL=<ApiBaseUrl> \
  python scripts/publish_site.py --write
```

Open `WebsiteUrl` after that. An account-level block on public buckets will
reject the bucket policy; this template only relaxes the block on the
website bucket itself.

Schedules, in UTC: the Planner at 12:00, and the state machine at 13:30.
Both default the date to yesterday, because UCAR publishes a day after it
closes. The gap assumes the queue has drained; gating the Detector on an
empty queue is still a TODO.

`AlertEmail` subscribes one address at deploy time, with no filter. AWS sends
a confirmation link that has to be accepted. Further subscribers go through
`POST /subscriptions`, which writes the Subscriptions row and calls
`sns.subscribe` with a filter policy on `regionId` and `risk`. `confirmed` in
that response stays false: SNS, not this API, records the click.

### Running live Collect

Set `CollectStubMode=0` during `sam deploy --guided`. For a Collect-only
run, keep `StubMode=1`. To try a known day before the next scheduled run,
invoke the deployed Planner with `{"date":"2026-10-04","providers":["spire"]}`.
Check the profiles bucket for `profiles/provider=spire/date=2026-10-04/`
and query DailyCounts for that date. Reader failures retry through SQS and
move to the dead-letter queue after three receives.

The Reader streams archives. In each provider/day folder, `part-0.parquet`
contains atmPrf, `part-1.parquet` contains wetPf2, and `part-2.parquet`
contains BUFR when published. DailyCounts uses quality-passing atmPrf
profiles and includes zero counts for seed regions without profiles. The
three products can contain the same occultations.

### Stub mode, part by part

| Setting | Live behavior |
| --- | --- |
| `CollectStubMode=0` | The Planner lists UCAR archives and sends SQS tickets. The Reader writes Parquet and daily counts and records backfill progress. |
| `StubMode=0` | Detect reads DailyCounts and writes scores and anomalies. Alert & Show fetches GPSJam, serves hotspots, and publishes High alerts. |

Set both parameters to `0` for the full workflow. `ENABLE_BEDROCK=1` is
optional and uses the template summary if the model call fails.

## Cloud Run Live Demo

The same map and OpenAPI routes can run as a scale-to-zero Cloud Run service
for `gnss.chasestockwell.fyi`. This path does not replace the SAM stack:
`infra/template.yaml`, the Lambda handlers, and the unit tests stay as they
are. `cloudrun/app.py` serves `alert-show/web/` and scores an in-memory
September–October 2026 window with the Detector and Cross-checker, so opening
`/` on 4 October 2026 shows the Baltic and Black Sea flags against the two
control regions.

Live days come from UCAR `bfrPrf` archives. That BUFR product carries the
same occultation latitude, longitude, and quality decision as `atmPrf`, at
about 50–70 MB per provider-day instead of 1–2 GB. A Cloud Run job downloads
PlanetIQ, Spire, and COSMIC-2 one archive at a time, writes compact
DailyCounts JSON plus the matching GPSJam CSV, and deletes the raw archive.
The demo labels seeded days and live `ucar-bfrPrf` days on `/health`,
`/days`, the timeseries, `/hotspots`, and the map status line. The SAM
Reader still counts `atmPrf`; this job is only for the Cloud Run demo.

```bash
pip install -r cloudrun/requirements.txt
PYTHONPATH=shared/python:. uvicorn cloudrun.app:app --host 0.0.0.0 --port 8080
```

To load live days locally:

```bash
pip install -r cloudrun/requirements-job.txt
LIVE_COUNTS_DIR=/tmp/gnss-live-counts INGEST_DATE=2026-12-22 \
  PYTHONPATH=shared/python:. python -m cloudrun.ingest
LIVE_COUNTS_DIR=/tmp/gnss-live-counts \
  PYTHONPATH=shared/python:. uvicorn cloudrun.app:app --host 0.0.0.0 --port 8080
```

Open <http://localhost:8080>. `/config.js` sets `window.GNSSIW_API_BASE` to
`""`, and the demo map talks to the same origin.

The serving image is the root `Dockerfile` (Python 3.12, non-root, `$PORT`).
The daily job image is `Dockerfile.job`.
`.github/workflows/deploy-cloud-run.yml` deploys service `gnss-watch-us-east1`
in `us-east1` on `stride-edge-infra` with Workload Identity Federation. Set
repository variables `GCP_PROJECT_ID`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, and
`GCP_SERVICE_ACCOUNT`. The job skips cleanly when those variables are unset.
Pushes to `main` and **Actions → Deploy Cloud Run → Run workflow** both use
`--min-instances=0`. Bucket, Cloud Run job, and Scheduler commands are in
[docs/cloud-run-daily-job.md](docs/cloud-run-daily-job.md).

## API

| Verb and path | Success | Also | Owner |
| --- | --- | --- | --- |
| `GET /regions` | 200 | | Detect |
| `POST /regions` | 201 | 400 invalid box | Detect |
| `GET /regions/{id}/timeseries` | 200 | 400 bad query, 404 | Detect |
| `POST /analyses` | 202 | 400 bad range, 409 overlapping job | Detect |
| `GET /analyses/{id}` | 200 | 404 | Detect |
| `GET /hotspots` | 200 | 400 bad date | Alert & Show |
| `POST /subscriptions` | 201 | 400 | Alert & Show |

`POST /analyses` caps a range at 120 days and invokes the Planner once per
day in the range, asynchronously, with the new `jobId`; `filesTotal` stays 0
until the Planner reports its ticket count. Query `provider` is `planetiq`,
`spire`, or `cosmic2`. Timeseries points come from DailyCounts, with a null
`ratio` and `z` on days the Detector has not scored. Hotspots are the flagged
Anomalies rows for that day (empty when the table has none, and empty in stub
mode when no store is injected). Status codes are what the tests
lock in, and `POST /analyses` also answers 502 if the Planner fan-out fails,
leaving the job `failed`.

In stub mode (or without the table environment variables) the same routes
serve the four seed regions, an empty timeseries, and a job that lives only
for the length of the call.

## Scoring rules

Thresholds are still placeholders to tune on real October 2026 data. They
live in `shared/python/gnssiw/` so the Lambdas and the tests share one
definition.

- **Density ratio** = count / expected. 1.0 is a normal day.
- **Expected count** = region area × the provider's latitude-band rate ×
  that day's fitted scale.
  - The **band shape** (`RAW_BAND_SHAPE`) is relative profile density per
    unit area in six bands of |latitude|. PlanetIQ and Spire fly near-polar,
    so their density rises toward the poles; COSMIC-2 flies at 24°
    inclination and its weight is 0 beyond 45°, which is why the Baltic has
    no COSMIC-2 row at all (the Detector reports those pairs under
    `skipped`). The weights are an orbital-geometry approximation, not a
    measured climatology — swap in per-band medians once a year of
    DailyCounts exists.
  - The **daily scale** (`daily_scale`) is one multiplier per provider per
    day, fitted so the control regions' observed counts match their
    expectation. This is what makes the controls land at about 1.0 whatever
    the constellations really delivered that day, and the Baltic at about
    0.10–0.14× when it is jammed. It also means a provider-wide outage drags
    the controls down with everything else, so the ratios stay near 1.0 and
    nothing is flagged. `NOMINAL_DAILY_PROFILES` is only the fallback for a
    day with no usable control counts; a wrong figure there cancels out.
  - The Detector writes the fitted `expected` back onto DailyCounts, so
    Collect does not need the same numbers.
- **Z-score** is the sample z-score of today's ratio against the trailing
  window, excluding today. The window is `Z_WINDOW_DAYS` (30 by default) and
  it counts only the days that looked normal (`quiet_history`): a three-week
  event would otherwise become its own baseline and its z-score would decay
  to about zero while the jamming was still going on. Fewer than 7 normal
  days in the window and `z` is null, and a null `z` is not flagged. Two
  consequences worth knowing: a backfill that starts on 1 October cannot flag
  its first week unless September is in the window, and an event longer than
  the window minus seven days stops flagging until the window is widened.
  `baselineDays` on each row says how many normal days the score used.
- **Flag** when ratio < 0.5 and z ≤ −2.
- **Streak** (`drop_streak`) is the consecutive days ending on the scored day
  whose ratio is below 0.5. The Detector puts it on each row and in the
  `streakDays` map, which is what the Cross-checker's two-day rule reads.
- **Risk** is High only when the drop is strong, GPSJam overlap is at least
  0.10, and the streak is at least 2 days. A provider outage with no GPSJam
  agreement stays Medium and does not email. The topic sends High only.
  `alerted` blocks a second email for the same ongoing event, including the
  next day of a streak that already sent one. A day that is no longer flagged
  clears that row's flag so a later event can email again.

GPSJam files, as published in late 2026: `https://gpsjam.org/data/YYYY-MM-DD-h3_4.csv`
with header `hex,count_good_aircraft,count_bad_aircraft` (H3 resolution 4).
Confirm the header and the site's terms before the scheduled download.
`gnssiw.gpsjam` implements their bad-aircraft fraction,
`(bad - 1) / (good + bad)`, and the 2% / 10% color cutoffs. The Cross-checker
downloads a missing day into `gpsjam/date=YYYY-MM-DD/h3_4.csv` on the profiles
bucket, keeps the object only when the header parses, and scores a cell when
its resolution-4 centroid sits inside the region box. Correlation is the
Pearson r of recent ratios against those daily overlaps (often negative).

UCAR level-2 directories:

```text
https://data.cosmic.ucar.edu/gnss-ro/planetiq/noaa/nrt/level2/{YYYY}/{DDD}/
https://data.cosmic.ucar.edu/gnss-ro/spire/noaa/nrt/level2/{YYYY}/{DDD}/
https://data.cosmic.ucar.edu/gnss-ro/cosmic2/nrt/level2/{YYYY}/{DDD}/
```

`DDD` is the day of year. Each directory holds that day's `atmPrf`, `wetPf2`,
and BUFR files. The stub returns directory URLs for testing. The live
Planner lists the directory and sends one ticket per supported archive.

Seed boxes (approximate, non-overlapping) are `baltic`, `black-sea`,
`north-atlantic`, and `north-pacific`. Tighten them against a coastline
before quoting October ratios. `alert-show/web/regions.json` is checked
against `gnssiw.regions` in the tests.

## Checklists

Milestone 1 is due **Friday, November 20, 2026, 11:59 pm CST**. Milestone 2
is due **Wednesday, December 2, 2026, 11:59 pm CST**, with no late
submission. One teammate submits the Canvas proposal, the video, the 2–3
page description, and the source zip. The zip's install note is `readme.txt`.

### Whole team, before Milestone 1

- [ ] Confirm [docs/data-contracts.md](docs/data-contracts.md), including region boxes and the DailyCounts PutItem rule.
- [ ] Create the AWS account, pick a region, and set a budget alarm.
- [ ] `sam deploy` this skeleton with `StubMode=1`.
- [ ] Paste [docs/milestone-1-proposal.md](docs/milestone-1-proposal.md) into Canvas and click Submit.

### Part 1 · Collect

Milestone 1:

- [ ] `sam local invoke` the Planner with `events/planner.json` and see one ticket per provider.
- [ ] The ingest queue and the dead-letter queue exist, `maxReceiveCount` 3.
- [ ] A stub Reader invocation of `events/reader-sqs.json` succeeds.

Milestone 2, done when:

- [ ] The daily timer runs with nobody starting it.
- [ ] One ticket per supported level-2 archive appears in SQS.
- [ ] A bad file lands in the dead-letter queue instead of stopping the batch.
- [ ] Parquet for one full day is in S3 under `profiles/provider=.../date=.../part-0.parquet`.
- [ ] Counts for the Baltic, the Black Sea, and both controls are in `DailyCounts`.
- [ ] Re-running a day replaces the count. `upsert_counts` is that rule; the DynamoDB call has to be PutItem on `(pk, date)`.

### Part 2 · Detect

Milestone 1:

- [x] Detector on `events/detector.json`: Baltic flagged, North Atlantic not.
- [x] `GET /regions` returns the four seed regions, from the Regions table when it is seeded (`scripts/seed_regions.py --write`) and from `gnssiw.regions` while it is empty.
- [ ] One Step Functions execution completes both states in stub mode. *(Run it on the deployed stack.)*

Milestone 2, code complete; the unchecked boxes need the deployed stack and
Collect's rows:

- [x] The latitude-band baseline replaces the placeholder rates: band shape per provider, scaled each day by a fit on the control regions, so the controls land near 1.0 and a jammed Baltic near 0.10–0.14× whatever the constellations' real yield was. See [Scoring rules](#scoring-rules).
- [x] Z-scores are stored on DailyCounts and on the flagged Anomalies rows, against the normal days in the trailing `Z_WINDOW_DAYS` window. Back-fill September as well as October so the first demo week can flag.
- [x] The API returns the status codes in the table above, including 404 for an unknown region and 409 for an overlapping queued or running job (read from the Jobs table, not just the request).
- [x] `POST /analyses` stores the job and invokes the Planner once per day with `jobId`; `GET /analyses/{id}` reads `filesDone` / `filesTotal` from the Jobs table.
- [ ] Step Functions runs the Detector every day. *(The rule and the state machine are in the template; confirm one scheduled execution on the deployed stack.)*
- [ ] October ratios checked against the research figures. *(Needs Collect's real counts; `tests/test_detect.py` proves the rule on synthetic windows, including that a 10× error in the nominal yield cancels.)*

### Part 3 · Alert & Show

Milestone 1:

- [x] Cross-checker on `events/cross-checker.json` returns one High notification, and a live run publishes it (`sns.publish`, message attributes `regionId` and `risk`).
- [x] The map loads and the slider selects a day. With the API connected, colors follow the returned density ratios and the region panel shows whether it was flagged.
- [x] `POST /subscriptions` returns 201 with `confirmed: false`. A live run also PutItems the row and calls `sns.subscribe`.

Milestone 2, code complete; the unchecked boxes need a real AWS deploy (and,
for the email, someone accepting the SNS confirmation):

- [x] A day's GPSJam CSV is downloaded, cached at `gpsjam/date=.../h3_4.csv`, and matched to regions by H3 resolution-4 centroid. Tests use a fake fetch and a fake bucket. The public `2026-10-04` file was fetched once while writing this: the header matches, the body is gzip, and the parser accepts it. That fetch was not the Lambda.
- [x] Every flagged anomaly is written with a risk score, overlap, correlation (when three cached days line up), and summary. UpdateItem, so the Detector's count and ratio and the `alerted` flag survive.
- [ ] A test subscriber receives an email for a known event, such as the Baltic in October 2026, after accepting the SNS confirmation. *(The publish path is covered by tests against a fake SNS client. An inbox was not checked.)*
- [x] The same ongoing event does not send a second email. A re-run reads `alerted` off the Anomalies row, and the next day of the same streak is suppressed too. Returning the region to unflagged clears the flag, so a later event can alert.
- [ ] After publishing to S3, open the HTTPS map and check the ratio and hotspot status for a date with ingested data.
- [x] Optional: `ENABLE_BEDROCK=1` replaces the placeholder summary with the model text, and a model error falls back to the placeholder. Tests inject a fake client. A real Bedrock model was not called.

### Course artifacts for Milestone 2

- [ ] 5–10 minute video. Every member speaks. Start from the diagram, then the demo in the project write-up: backfill October, move the slider, open the Baltic, show an alert, and `curl` the API including one 404.
- [ ] 2–3 page description PDF: the diagram, the API (verbs, parameters, bodies, status codes), and the DynamoDB schema. `docs/openapi.yaml` and `docs/dynamodb-schema.md` are the source for that section.
- [ ] Zip of this tree, including `readme.txt`, the Dockerfile, and the template. Leave out `.venv`, `.aws-sam`, and `samconfig.toml`.
