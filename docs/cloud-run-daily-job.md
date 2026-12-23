# Cloud Run daily UCAR `bfrPrf` job

The Cloud Run demo (`gnss-watch-us-east1`) still scores the seeded
September–October 2026 window in memory. Live days come from a separate
Cloud Run job that downloads UCAR CDAAC near-real-time `bfrPrf` archives,
writes compact DailyCounts JSON, and discards the raw archives.

`bfrPrf` is the BUFR rendering of the same occultations as `atmPrf`. Each
message carries latitude, longitude, time, and
`radioOccultationDataQualityFlags`. DailyCounts keep a profile when BUFR
bit 1 (non-nominal quality) is clear. That bit is the summary UCAR sets
from the `atmPrf` `bad` flag. Bits such as ascending occultation and L2C
stay set on usable profiles and are not treated as a reject.

The AWS SAM Reader in `collect/` is unchanged. It still counts
quality-passing `atmPrf` and still treats BUFR as a parallel product.

## What the job stores

One UTC day becomes:

```text
days/YYYY-MM-DD.json     compact per-region counts, decode stats, GPSJam overlap
gpsjam/YYYY-MM-DD.csv    the day's GPSJam H3 cells, used by the Cross-checker
manifest.json            dates currently available to the demo
```

A rerun of a complete day is a no-op unless `FORCE_RELOAD=1`. Writes replace
the same object keys, so a retry cannot duplicate a day.

The first run backfills the last 14 available days (`BACKFILL_DAYS`). Seven
days would fill the map, but the Detector needs 7 prior quiet days before a
z-score is defined, so 14 lets the later live days score.

Downloads are sequential, with a one-second pause between UCAR requests.

## Resources

Keep the serving service at 1 CPU, 512Mi, min 0, max 5.

Create only:

| Resource | Name | Notes |
| --- | --- | --- |
| Cloud Storage bucket | `$PROJECT-gnss-watch-live` | Compact JSON/CSV only. Standard class, `us-east1`. |
| Cloud Run job | `gnss-watch-bfrprf-daily` | 1 CPU. Start at 1Gi; local decode of one provider peaked near 135 MiB, so 512Mi may also fit. Timeout 3 hours for the first backfill. |
| Cloud Scheduler job | `gnss-watch-bfrprf-daily` | `0 14 * * *` UTC, after UCAR's morning publish. |
| Artifact Registry image | `gnss-watch-job` | Built from `Dockerfile.job`. |

Do not add a min-instance on the serving service. Do not keep raw `.tar.gz`
archives in the bucket.

## Deploy commands

These commands are for project `stride-edge-infra`, region `us-east1`.
They were not run from this change: the environment that wrote it had no
GCP credentials. Run them after the pull request is verified, and do not
merge until you mean to.

```bash
PROJECT=stride-edge-infra
REGION=us-east1
BUCKET="${PROJECT}-gnss-watch-live"
REPO=gnss-watch
JOB=gnss-watch-bfrprf-daily
SERVICE=gnss-watch-us-east1

gcloud services enable \
  run.googleapis.com \
  cloudscheduler.googleapis.com \
  artifactregistry.googleapis.com \
  storage.googleapis.com \
  --project "$PROJECT"

if ! gcloud storage buckets describe "gs://${BUCKET}" --project "$PROJECT" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${BUCKET}" \
    --project "$PROJECT" \
    --location "$REGION" \
    --uniform-bucket-level-access
fi

gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
JOB_IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}/gnss-watch-job:manual"
docker build -f Dockerfile.job -t "$JOB_IMAGE" .
docker push "$JOB_IMAGE"

# Job identity needs object write on the compact bucket.
JOB_SA="$(gcloud iam service-accounts list --project "$PROJECT" --format='value(email)' --filter='displayName:Compute Engine default service account')"
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="serviceAccount:${JOB_SA}" \
  --role="roles/storage.objectAdmin"

gcloud run jobs deploy "$JOB" \
  --project "$PROJECT" \
  --region "$REGION" \
  --image "$JOB_IMAGE" \
  --cpu=1 \
  --memory=1Gi \
  --task-timeout=3h \
  --max-retries=1 \
  --set-env-vars "LIVE_COUNTS_BUCKET=${BUCKET},BACKFILL_DAYS=14" \
  --quiet

# Serving stays 512Mi / min 0. Point it at the same bucket.
gcloud run services update "$SERVICE" \
  --project "$PROJECT" \
  --region "$REGION" \
  --update-env-vars "LIVE_COUNTS_BUCKET=${BUCKET}"

# First fill, including the 14-day backfill.
gcloud run jobs execute "$JOB" --project "$PROJECT" --region "$REGION" --wait

# Daily 14:00 UTC. Scheduler needs a service account that can invoke the job.
SCHEDULER_SA="$JOB_SA"
gcloud run jobs add-iam-policy-binding "$JOB" \
  --project "$PROJECT" \
  --region "$REGION" \
  --member="serviceAccount:${SCHEDULER_SA}" \
  --role="roles/run.invoker"

gcloud scheduler jobs create http "$JOB" \
  --project "$PROJECT" \
  --location "$REGION" \
  --schedule "0 14 * * *" \
  --time-zone "UTC" \
  --uri "https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/${JOB}:run" \
  --http-method POST \
  --oauth-service-account-email "$SCHEDULER_SA"
```

If the default compute service account is the wrong identity, create a
dedicated job service account instead of widening the default one.

## Local run

```bash
pip install -r cloudrun/requirements-job.txt
LIVE_COUNTS_DIR=/tmp/gnss-live-counts INGEST_DATE=2026-12-22 \
  PYTHONPATH=shared/python:. python -m cloudrun.ingest

LIVE_COUNTS_DIR=/tmp/gnss-live-counts \
  PYTHONPATH=shared/python:. uvicorn cloudrun.app:app --host 0.0.0.0 --port 8080
```

`GET /health` and `GET /days` label live dates as `ucar-bfrPrf` and seeded
dates as `seeded`. Timeseries points and `/hotspots` carry the same
`source` field.
