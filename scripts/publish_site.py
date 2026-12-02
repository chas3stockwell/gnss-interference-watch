"""Upload the Leaflet map and point it at the deployed API.

    python scripts/publish_site.py
    WEBSITE_BUCKET=<WebsiteBucketName> API_BASE_URL=<ApiBaseUrl> \\
      python scripts/publish_site.py --write

``--write`` puts ``alert-show/web/`` into the website bucket and writes
``config.js`` so ``window.GNSSIW_API_BASE`` is the stack's ``ApiBaseUrl``.
Without ``--write`` it only prints the object keys it would upload. The bucket
name and the URL have to be passed in; the script will not guess an account.

    WEBSITE_BUCKET=$(aws cloudformation describe-stacks --stack-name <stack> \\
      --query "Stacks[0].Outputs[?OutputKey=='WebsiteBucketName'].OutputValue" \\
      --output text)
    API_BASE_URL=$(aws cloudformation describe-stacks --stack-name <stack> \\
      --query "Stacks[0].Outputs[?OutputKey=='ApiBaseUrl'].OutputValue" \\
      --output text)
    WEBSITE_BUCKET="$WEBSITE_BUCKET" API_BASE_URL="$API_BASE_URL" \\
      python scripts/publish_site.py --write
"""

import os
import sys
from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parents[1] / "alert-show" / "web"
BUCKET_ENV = "WEBSITE_BUCKET"
API_ENV = "API_BASE_URL"
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
}


def config_js(api_base: str) -> str:
    """One assignment the map reads before ``app.js``."""
    url = api_base.strip().rstrip("/")
    if not url.startswith(("http://", "https://")) or any(char in url for char in "\"'\n\r\\"):
        raise ValueError("API_BASE_URL must be an http(s) URL with no quotes")
    return f'window.GNSSIW_API_BASE = "{url}";\n'


def site_files() -> list[Path]:
    """Static files, minus ``config.js`` which is generated at upload time."""
    files = [
        path
        for path in sorted(WEB_ROOT.iterdir())
        if path.is_file() and path.suffix in _TYPES and path.name != "config.js"
    ]
    return files


def upload(bucket: str, api_base: str) -> list[str]:
    """Put the site, then ``config.js``. Returns the object keys written."""
    import boto3

    client = boto3.client("s3")
    keys: list[str] = []
    for path in site_files():
        client.put_object(
            Bucket=bucket,
            Key=path.name,
            Body=path.read_bytes(),
            ContentType=_TYPES[path.suffix],
            CacheControl="public, max-age=60",
        )
        keys.append(path.name)
    client.put_object(
        Bucket=bucket,
        Key="config.js",
        Body=config_js(api_base).encode("utf-8"),
        ContentType=_TYPES[".js"],
        CacheControl="public, max-age=60",
    )
    keys.append("config.js")
    return keys


def main() -> None:
    writing = "--write" in sys.argv
    if not writing:
        names = [path.name for path in site_files()] + ["config.js"]
        print("would upload: " + ", ".join(names))
        print(f"pass --write with {BUCKET_ENV} and {API_ENV} to publish")
        return
    bucket = os.environ.get(BUCKET_ENV, "")
    api_base = os.environ.get(API_ENV, "")
    if not bucket or not api_base:
        sys.exit(
            f"--write needs {BUCKET_ENV} and {API_ENV}. "
            "Both are stack outputs (WebsiteBucketName and ApiBaseUrl)."
        )
    try:
        keys = upload(bucket, api_base)
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"uploaded {len(keys)} objects to {bucket}: {keys}")


if __name__ == "__main__":
    main()
