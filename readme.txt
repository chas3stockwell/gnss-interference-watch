GNSS Interference Watch
Northwestern CS 310, Fall 2026

This file is the install note for the course artifact zip. The full guide,
architecture diagram, API, and teammate checklists are in README.md.

Requirements
- Python 3.12
- AWS SAM CLI and the AWS CLI, with course AWS credentials configured
- Docker, only when you switch the Reader Lambda to its container image

Run the tests
    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r requirements-dev.txt
    pytest
    ruff check .
    ruff format --check .

Run the map locally
    cd alert-show/web
    python3 -m http.server 8080
Then open http://localhost:8080 . The October slider uses illustrative
colors until config.js sets GNSSIW_API_BASE, or you open the page with
?api=https://... (the publish script writes config.js on S3).

Deploy
    sam build -t infra/template.yaml
    sam deploy -t infra/template.yaml --guided
Set an AWS budget alarm before the first backfill. Sample events for
`sam local invoke` are in events/.

StubMode is one stack-wide parameter. Detect and Alert & Show are implemented
and run against DynamoDB (and, for Alert & Show, GPSJam, S3, and SNS) at
StubMode=0. Collect still raises NotImplementedError there, and the Reader
turns that into an SQS retry, so leave StubMode at 1 until Collect lands.
Seed the Regions table with
    REGIONS_TABLE=<RegionsTableName> python3 scripts/seed_regions.py --write
Publish the map with
    WEBSITE_BUCKET=<WebsiteBucketName> API_BASE_URL=<ApiBaseUrl> \
      python3 scripts/publish_site.py --write

There are no credentials and no data files in this tree. UCAR is still a
Collect TODO. GPSJam is fetched at runtime by the Cross-checker when
StubMode is 0.
