"""UCAR CDAAC near-real-time level-2 layout (Part 1 · Collect).

Public HTTPS directory, confirmed against the CDAAC index::

    https://data.cosmic.ucar.edu/gnss-ro/{mission}/nrt/level2/{YYYY}/{DDD}/

``mission`` is ``planetiq/noaa``, ``spire/noaa``, or ``cosmic2``. ``DDD`` is
the day of year. Each directory holds that day's level-2 products (atmPrf and
wetPf2 netCDF, plus BUFR). The Planner lists the directory and enqueues one
ticket per supported archive. Stub tickets point to the directory itself.
"""

from datetime import date
from html.parser import HTMLParser

from gnssiw.models import PROVIDERS, SqsTicket

UCAR_LEVEL2_ROOT = "https://data.cosmic.ucar.edu/gnss-ro"
PRODUCTS = ("atmPrf", "wetPf2", "bfrPrf")

# Path segment under ``gnss-ro/``. COSMIC-2 has no ``/noaa`` component.
PROVIDER_PATH: dict[str, str] = {
    "planetiq": "planetiq/noaa",
    "spire": "spire/noaa",
    "cosmic2": "cosmic2",
}


def day_of_year(day: date) -> str:
    """Three-digit day of year, ``001`` through ``366``."""
    return f"{day.timetuple().tm_yday:03d}"


def level2_prefix(provider: str, day: date) -> str:
    """HTTPS prefix of one provider's level-2 directory for ``day``."""
    try:
        mission = PROVIDER_PATH[provider]
    except KeyError as exc:
        raise ValueError(f"unknown provider: {provider!r}") from exc
    return f"{UCAR_LEVEL2_ROOT}/{mission}/nrt/level2/{day.year}/{day_of_year(day)}/"


def archive_name(product: str, day: date) -> str:
    return f"{product}_nrt_{day.year}_{day_of_year(day)}.tar.gz"


class DirectoryLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.add(dict(attrs).get("href"))


def list_archives(provider: str, day: date) -> list[str]:
    import requests

    prefix = level2_prefix(provider, day)
    response = requests.get(prefix, timeout=(10, 30), allow_redirects=False)
    if response.status_code != 200:
        response.raise_for_status()
        raise ValueError(f"unexpected response for {prefix}: {response.status_code}")
    links = DirectoryLinks()
    links.feed(response.text)
    links.close()
    primary = archive_name("atmPrf", day)
    if primary not in links.links:
        raise ValueError(f"missing {primary} in {prefix}")
    names = [archive_name(product, day) for product in PRODUCTS]
    return [prefix + name for name in names if name in links.links]


def placeholder_tickets(
    day: date,
    providers: list[str] | tuple[str, ...] = PROVIDERS,
    job_id: str | None = None,
) -> list[SqsTicket]:
    """One ticket per provider, URL = that day's directory.

    Used by the local stub.
    """
    unknown = [provider for provider in providers if provider not in PROVIDER_PATH]
    if unknown:
        raise ValueError(f"unknown providers: {unknown}")
    return [
        SqsTicket(
            provider=provider,
            date=day.isoformat(),
            url=level2_prefix(provider, day),
            job_id=job_id,
        )
        for provider in providers
    ]
