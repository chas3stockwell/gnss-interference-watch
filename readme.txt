GNSS Interference Watch
Northwestern CS 310, Fall 2026

This file is the install note for the course artifact zip. The full guide,
architecture diagram, API, and teammate checklists are in README.md.

Requirements
- Python 3.12
- AWS SAM CLI and the AWS CLI, with course AWS credentials configured
- Docker, to build the Reader Lambda image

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
    sam build --use-buildkit --build-in-source -t infra/template.yaml
    sam deploy -t .aws-sam/build/template.yaml --guided

Set an AWS budget alarm before the first backfill. Sample events for
`sam local invoke` are in events/. Set CollectStubMode=0 for live UCAR
ingest and StubMode=0 for live Detect and Alert & Show.

Seed Regions with
    REGIONS_TABLE=<RegionsTableName> python3 scripts/seed_regions.py --write
Publish the map with
    WEBSITE_BUCKET=<WebsiteBucketName> API_BASE_URL=<ApiBaseUrl> \
      python3 scripts/publish_site.py --write

Collect fetches UCAR archives at runtime. Alert & Show downloads GPSJam
data in live mode.
