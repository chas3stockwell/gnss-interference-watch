GNSS Interference Watch
Northwestern CS 310, Fall 2026

From the unzipped gnss-interference-watch folder, use Python 3.12, a current
AWS SAM CLI, AWS CLI and Docker with BuildKit. Docker needs to be running.

Local server and tests
    python3.12 -m venv .venv
    source .venv/bin/activate
    python -m pip install -r requirements-dev.txt boto3
    pytest
    sam build --use-buildkit --build-in-source -t infra/template.yaml
    sam local start-api --skip-pull-image -t .aws-sam/build/template.yaml
    curl http://127.0.0.1:3000/regions

The default SAM parameters run the handlers in stub mode. The local API
returns the four seed regions. Sample Lambda events are under events/.
If SAM cannot find Docker Desktop on macOS, set the socket and retry:
    export DOCKER_HOST="$(docker context inspect --format '{{.Endpoints.docker.Host}}')"

Local client
In another terminal from the project folder, run:
    python3 -m http.server 8080 --directory alert-show/web
Open http://127.0.0.1:8080/?api=http://127.0.0.1:3000 to use the local API.
The map displays the selected day's measurements and flags when the API
has data. The local stub API returns empty measurements and flags.
Use the month arrows and day slider to select a date in UTC.
The map loads Leaflet and basemap tiles over the internet.

Cloud Run demo
    pip install -r cloudrun/requirements.txt
    PYTHONPATH=shared/python:. uvicorn cloudrun.app:app --port 8080
Live UCAR days for that demo:
    pip install -r cloudrun/requirements-job.txt
    LIVE_COUNTS_DIR=/tmp/gnss-live-counts PYTHONPATH=shared/python:. \
      python -m cloudrun.ingest

AWS deployment
Use the AWS CLI profile for your team's AWS account. Replace team-aws
with that configured profile and confirm the account before deployment:
    aws sts get-caller-identity --profile team-aws
    sam deploy -t .aws-sam/build/template.yaml --guided --profile team-aws

Use that same profile and the stack's region for the commands below:
    export AWS_PROFILE=team-aws
    export AWS_DEFAULT_REGION=your-stack-region

Choose or create an ECR repository for the Reader image when prompted.
Set CollectStubMode=0 and StubMode=0 for live processing. Set AlertEmail
if you want a test subscription, then accept its SNS confirmation email.
Use the deployed stack outputs for these commands:
    REGIONS_TABLE=<RegionsTableName> python scripts/seed_regions.py --write
    WEBSITE_BUCKET=<WebsiteBucketName> API_BASE_URL=<ApiBaseUrl> \
      python scripts/publish_site.py --write

Open WebsiteUrl from the stack outputs. For HTTPS, open
https://<WebsiteBucketName>.s3.<region>.amazonaws.com/index.html.
Test one provider and one day before a larger backfill. For October demo
dates, wait for ingest and then run the AnalysisStateMachine for each date
you want to score, with input such as {"date":"2026-10-04"}.

API and data
The API contract is in docs/openapi.yaml. The DynamoDB table definitions
are in infra/template.yaml and the schema is in docs/dynamodb-schema.md.
Sample events and seed region data are included. The live service fetches
UCAR and GPSJam data at runtime.
