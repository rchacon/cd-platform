"""Measure the full text of every known bill (cd-platform#130/#131, PR 0).

A one-off spike, not part of any DAG. For each bill in the `bills` table it:

  1. calls Congress.gov's /bill/{congress}/{type}/{number}/text
  2. picks the latest text version (see _latest_version) and downloads
     its "Formatted XML", or its USLM XML if that's all it has (falling
     back to the govinfo.gov copy if congress.gov refuses)
  3. splits the XML on its outermost <section> elements and records
     sizes

and writes one CSV row per bill plus a summary to stdout. The numbers
replace the full-text plan's estimates: corpus size and embedding cost,
chunk count (and so `halfvec` storage and HNSW sizing on db.t4g.micro),
how many sections exceed Titan's 50k-character input limit (#191), and
how long downloads take (bills_etl's added run time and the
`execution_timeout` for the embed DAG).

Nothing is written to the database or S3. Costs one /text call per bill
against the 5,000/hr API-key limit; the XML downloads aren't counted.

Run from the repo root (scripts/ isn't baked into the image, so it's
bind-mounted here):

    docker compose up -d postgres
    docker compose run --rm -v ./cd-etl/scripts:/app/scripts cd-etl \\
        uv run python scripts/measure_bill_text.py

Options: --congress N (default: every congress in `bills`), --limit N
(first N bills, for a quick check), --workers N (default 4), --out PATH
(default scripts/bill_text_measurements.csv, gitignored).
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import statistics
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, fields
from typing import Any
from xml.etree.ElementTree import Element

import psycopg2
import requests
from cd.etl.clients import congress_gov
from cd.etl.http import build_session, fetch_concurrently
from defusedxml import ElementTree as SafeET

CONGRESS_BILL_API = "https://api.congress.gov/v3/bill/"
GOVINFO_XML_URL = "https://www.govinfo.gov/content/pkg/{package}/xml/{package}.xml"

# Same identifying UA senate_gov.py sends; congress.gov's document host
# sits behind bot protection that's likelier to block python-requests'.
REQUEST_HEADERS = {
    "User-Agent": "cd-platform-etl (+https://github.com/rchacon/cd-platform)",
}

# Generous for a measurement run -- the point is to see the real
# outliers, not cut them off. PR 4's sync_bill picks its own tighter cap
# from these numbers.
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
DOWNLOAD_TIMEOUT = (10, 180)  # connect, read

# Retrieval-quality target chunk size from the plan, and Titan Text
# Embeddings V2's hard input limit (#191).
TARGET_CHUNK_CHARS = 8_000
TITAN_MAX_CHARS = 50_000

# Rough characters-per-token for English legal text, on the conservative
# (more tokens) side. Titan bills per input token.
CHARS_PER_TOKEN = 4.0
TITAN_USD_PER_1M_TOKENS = 0.02

# halfvec(1024) = 2 bytes/dimension + a small header.
HALFVEC_BYTES = 1024 * 2 + 8

# Bill/resolution front matter (Dublin Core metadata in the bill DTD,
# <meta> in USLM) isn't body text and wouldn't be chunked.
SKIP_ELEMENTS = {"metadata", "meta"}


@dataclass
class Measurement:
    bill_key: str
    n_versions: int = 0
    latest_type: str = ""
    latest_date: str = ""
    # Is the API's first-listed version also the one picked? Decides
    # whether PR 4 can trust list order or has to sort.
    first_is_latest: bool | None = None
    versions_null_date: int = 0
    undated_types: str = ""
    formats: str = ""
    xml_format: str = ""  # Formatted XML | United States Legislative Markup
    xml_source: str = ""  # congress.gov | govinfo | ""
    xml_bytes: int = 0
    download_seconds: float = 0.0
    text_chars: int = 0
    n_sections: int = 0
    largest_section_chars: int = 0
    sections_over_target: int = 0
    sections_over_titan_limit: int = 0
    chars_outside_sections: int = 0
    est_chunks: int = 0
    error: str = ""


def _local(tag: Any) -> str | None:
    # Comments/processing instructions have a non-str tag.
    if not isinstance(tag, str):
        return None
    return tag.rsplit("}", 1)[-1]


def _norm_len(parts: list[str]) -> int:
    return len(" ".join("".join(parts).split()))


def split_sections(root: Element) -> tuple[list[int], int]:
    """Returns (character count of each outermost <section>, characters
    of body text outside any section). Whitespace is collapsed first, so
    counts reflect what a chunker would actually embed."""
    sections: list[int] = []
    outside: list[str] = []

    def walk(el: Element) -> None:
        if el.text:
            outside.append(el.text)
        for child in el:
            name = _local(child.tag)
            if name == "section":
                sections.append(_norm_len(list(child.itertext())))
            elif name is not None and name not in SKIP_ELEMENTS:
                walk(child)
            if child.tail:
                outside.append(child.tail)

    walk(root)
    return sections, _norm_len(outside)


def chunks_for(chars: int) -> int:
    return math.ceil(chars / TARGET_CHUNK_CHARS) if chars else 0


def _latest_version(versions: list[dict[str, Any]]) -> dict[str, Any]:
    # Neither list order nor dates can be trusted on their own: the API
    # lists "Enrolled Bill" first with a null date, and "Public Law" (the
    # only version dated after it) last. A public law's text is the
    # enrolled bill's, republished with USLM as its only XML, so the
    # enrolled bill stands in for it.
    for v in versions:
        if v.get("type") == "Enrolled Bill":
            return v
    dated = [v for v in versions if v.get("date")]
    if not dated:
        return versions[0]
    return max(dated, key=lambda v: v["date"])


XML_FORMATS = ("Formatted XML", "United States Legislative Markup")


def _xml_url(version: dict[str, Any]) -> tuple[str, str] | None:
    by_type = {f.get("type"): f.get("url") for f in version.get("formats") or []}
    for fmt in XML_FORMATS:
        if by_type.get(fmt):
            return fmt, by_type[fmt]
    return None


def _govinfo_fallback(url: str) -> str | None:
    # congress.gov document URLs end in the govinfo package name, e.g.
    # .../BILLS-119hr1enr.xml -> govinfo's BILLS-119hr1enr package.
    match = re.search(r"((?:BILLS|PLAW)-[0-9a-z]+)\.xml$", url)
    return GOVINFO_XML_URL.format(package=match.group(1)) if match else None


def _download(session: requests.Session, url: str) -> bytes:
    with session.get(
        url, headers=REQUEST_HEADERS, timeout=DOWNLOAD_TIMEOUT, stream=True,
    ) as response:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "")
        if "html" in content_type:
            # A 200 bot-challenge page, not the document.
            raise ValueError(f"got {content_type} instead of XML")
        body = bytearray()
        for block in response.iter_content(chunk_size=1 << 16):
            body.extend(block)
            if len(body) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"larger than {MAX_DOWNLOAD_BYTES} bytes")
        return bytes(body)


def measure(session: requests.Session, bill: tuple[int, str, int]) -> Measurement:
    congress, bill_type, bill_number = bill
    m = Measurement(bill_key=f"{congress}-{bill_type.lower()}-{bill_number}")
    try:
        payload = congress_gov.api_get(
            session, f"{CONGRESS_BILL_API}{congress}/{bill_type.lower()}/{bill_number}/text",
        )
        versions = payload.get("textVersions") or []
        m.n_versions = len(versions)
        if not versions:
            m.error = "no text versions"
            return m

        m.versions_null_date = sum(1 for v in versions if not v.get("date"))
        m.undated_types = "|".join(sorted({v.get("type") or "" for v in versions if not v.get("date")}))
        latest = _latest_version(versions)
        m.latest_type = latest.get("type") or ""
        m.latest_date = latest.get("date") or ""
        m.first_is_latest = versions[0] is latest
        m.formats = "|".join(sorted({f.get("type", "") for f in latest.get("formats") or []}))

        found = _xml_url(latest)
        if not found:
            m.error = "no XML for latest version"
            return m
        m.xml_format, url = found

        started = time.monotonic()
        try:
            xml = _download(session, url)
            m.xml_source = "congress.gov"
        except (requests.RequestException, ValueError) as first_exc:
            fallback = _govinfo_fallback(url)
            if not fallback:
                raise
            try:
                xml = _download(session, fallback)
            except (requests.RequestException, ValueError) as exc:
                raise RuntimeError(f"congress.gov: {first_exc}; govinfo: {exc}") from exc
            m.xml_source = "govinfo"
        m.download_seconds = round(time.monotonic() - started, 2)
        m.xml_bytes = len(xml)

        sections, outside = split_sections(SafeET.fromstring(xml))
        m.n_sections = len(sections)
        m.largest_section_chars = max(sections, default=0)
        m.sections_over_target = sum(1 for s in sections if s > TARGET_CHUNK_CHARS)
        m.sections_over_titan_limit = sum(1 for s in sections if s > TITAN_MAX_CHARS)
        m.chars_outside_sections = outside
        m.text_chars = sum(sections) + outside
        m.est_chunks = sum(chunks_for(s) for s in sections) + chunks_for(outside)
    except Exception as exc:
        m.error = f"{type(exc).__name__}: {exc}"[:300]
    return m


def known_bills(dsn: str, congress: int | None, limit: int | None) -> list[tuple[int, str, int]]:
    sql = "SELECT congress, bill_type::text, bill_number FROM bills"
    params: list[Any] = []
    if congress is not None:
        sql += " WHERE congress = %s"
        params.append(congress)
    sql += " ORDER BY congress, bill_type, bill_number"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    with psycopg2.connect(dsn) as conn, conn.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[int(p) - 1]


def summarize(rows: list[Measurement], elapsed: float) -> str:
    ok = [r for r in rows if not r.error]
    failed = [r for r in rows if r.error]
    chars = [r.text_chars for r in ok]
    total_chars = sum(chars)
    tokens = total_chars / CHARS_PER_TOKEN
    chunks = sum(r.est_chunks for r in ok)
    chunk_text_bytes = total_chars  # ~1 byte/char; most bill text is ASCII
    downloads = [r.download_seconds for r in ok]

    lines = [
        f"Bills: {len(rows)}  measured: {len(ok)}  failed: {len(failed)}  ({elapsed:.0f}s wall)",
        "",
        "Corpus",
        f"  XML downloaded (S3 size): {sum(r.xml_bytes for r in ok) / 1e6:,.1f} MB",
        f"  body text: {total_chars:,} chars  ~{tokens / 1e6:,.2f}M tokens"
        f" (at {CHARS_PER_TOKEN} chars/token)",
        f"  per bill chars: p50 {_pct(chars, 50):,.0f}  p90 {_pct(chars, 90):,.0f}"
        f"  p99 {_pct(chars, 99):,.0f}  max {max(chars, default=0):,}",
        f"  Titan V2 backfill cost: ~${tokens / 1e6 * TITAN_USD_PER_1M_TOKENS:,.2f}",
        "",
        f"Chunking (outermost <section>, {TARGET_CHUNK_CHARS:,}-char target)",
        f"  sections: {sum(r.n_sections for r in ok):,}"
        f"  bills with no <section>: {sum(1 for r in ok if r.n_sections == 0)}",
        f"  sections over {TARGET_CHUNK_CHARS:,}: {sum(r.sections_over_target for r in ok):,}"
        f"  over Titan's {TITAN_MAX_CHARS:,}: {sum(r.sections_over_titan_limit for r in ok):,}",
        f"  largest section: {max((r.largest_section_chars for r in ok), default=0):,} chars",
        f"  text outside sections: {sum(r.chars_outside_sections for r in ok):,} chars",
        f"  estimated chunks: {chunks:,}",
        f"  halfvec(1024) vectors: {chunks * HALFVEC_BYTES / 1e6:,.1f} MB"
        f"  + chunk text ~{chunk_text_bytes / 1e6:,.1f} MB (before HNSW index)",
        "",
        "Downloads",
        f"  seconds per bill: p50 {_pct(downloads, 50):.2f}  p90 {_pct(downloads, 90):.2f}"
        f"  max {max(downloads, default=0):.2f}  total {sum(downloads):,.0f}",
        f"  source: {dict(Counter(r.xml_source for r in ok))}"
        f"  format: {dict(Counter(r.xml_format for r in ok))}",
        "",
        "Text versions",
        f"  latest version types: {dict(Counter(r.latest_type for r in ok).most_common())}",
        f"  bills where the first-listed version isn't the one picked: "
        f"{sum(1 for r in rows if r.first_is_latest is False)}",
        f"  bills with an undated version: {sum(1 for r in rows if r.versions_null_date)}"
        f"  undated types: {dict(Counter(t for r in rows for t in r.undated_types.split('|') if t))}",
        "",
        "Largest bills",
    ]
    for r in sorted(ok, key=lambda r: r.text_chars, reverse=True)[:10]:
        lines.append(
            f"  {r.bill_key:<18} {r.text_chars:>11,} chars  {r.n_sections:>5} sections"
            f"  largest {r.largest_section_chars:>9,}  {r.xml_bytes / 1e6:6.1f} MB"
            f"  {r.download_seconds:6.2f}s  ({r.latest_type})",
        )
    if failed:
        lines += ["", "Failures"]
        lines += [f"  {k}: {n}" for k, n in Counter(r.error.split(":")[0] for r in failed).most_common()]
        lines += [f"  e.g. {r.bill_key}: {r.error}" for r in failed[:10]]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--congress", type=int)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", default="scripts/bill_text_measurements.csv")
    parser.add_argument(
        "--dsn",
        default=os.environ.get("AIRFLOW_CONN_CONGRESSIONAL_POSTGRES"),
        help="Postgres DSN (default: $AIRFLOW_CONN_CONGRESSIONAL_POSTGRES)",
    )
    args = parser.parse_args()
    if not args.dsn:
        parser.error("no --dsn and $AIRFLOW_CONN_CONGRESSIONAL_POSTGRES is unset")

    bills = known_bills(args.dsn, args.congress, args.limit)
    print(f"Measuring {len(bills)} bills with {args.workers} workers...", file=sys.stderr)

    session = build_session(pool_maxsize=args.workers)
    started = time.monotonic()
    # measure() never raises (errors land in the row), so
    # fetch_concurrently's skip-on-exception never drops a bill.
    rows = fetch_concurrently(bills, lambda bill: measure(session, bill), args.workers)
    elapsed = time.monotonic() - started

    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[fl.name for fl in fields(Measurement)])
        writer.writeheader()
        writer.writerows(asdict(r) for r in sorted(rows, key=lambda r: r.bill_key))

    print(summarize(rows, elapsed))
    print(f"\nPer-bill rows: {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
