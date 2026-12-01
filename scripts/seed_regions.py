"""Print the seed regions, or load them into the Regions table.

    python scripts/seed_regions.py             # print what GET /regions returns
    python scripts/seed_regions.py --write     # PutItem the four rows

The four boxes are the MVP set (two hotspots, two controls). ``--write`` needs
``REGIONS_TABLE`` in the environment and AWS credentials for that account; it
refuses rather than guessing a table name. PutItem is idempotent, so running
it twice leaves the same four rows.

    REGIONS_TABLE=$(aws cloudformation describe-stacks --stack-name <stack> \\
      --query "Stacks[0].Outputs[?OutputKey=='RegionsTableName'].OutputValue" \\
      --output text) python scripts/seed_regions.py --write
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared" / "python"))

from gnssiw.regions import SEED_REGIONS  # noqa: E402
from gnssiw.store import REGIONS_TABLE_ENV, DetectStore  # noqa: E402


def write_regions() -> list[str]:
    """PutItem every seed region. Returns the ids written."""
    if not os.environ.get(REGIONS_TABLE_ENV):
        sys.exit(
            f"{REGIONS_TABLE_ENV} is not set. Export the Regions table name from the "
            "stack outputs before --write."
        )
    store = DetectStore.from_env()
    if store is None:  # pragma: no cover - from_env sees the same variable
        sys.exit(f"{REGIONS_TABLE_ENV} is not set.")
    for region in SEED_REGIONS:
        store.put_region(region)
    return [region.region_id for region in SEED_REGIONS]


def main() -> None:
    if "--write" in sys.argv:
        written = write_regions()
        print(f"wrote {len(written)} regions to {os.environ[REGIONS_TABLE_ENV]}: {written}")
        return
    payload = {"regions": [region.to_api() for region in SEED_REGIONS]}
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
