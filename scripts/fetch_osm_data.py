#!/usr/bin/env python3
"""Fetch an OpenStreetMap snapshot for the walkability dashboard.

Why this module is written defensively
--------------------------------------
The monthly ``Refresh OSM dashboard data`` workflow runs once and cannot be
retried by a human. A single hard-coded Overpass endpoint therefore turned a
one-off outage into a failed refresh (2026-12-02: ``curl: (7) Failed to
connect to overpass-api.de port 443``). Overpass mirrors fail independently:
they hang, refuse connections, rate-limit with HTTP 429 and return 504 when a
query is too heavy. This module treats those as expected conditions:

* **mirror failover** — every attempt moves to the next endpoint in the list;
* **bounded retries** — exponential backoff with jitter, honouring
  ``Retry-After`` from the server;
* **error classification** — connection problems / 429 / 5xx are transient and
  retried, while a malformed query (4xx) fails fast instead of hammering four
  mirrors with a request that can never succeed;
* **auditability** — every attempt lands in a receipt written next to the raw
  payload, so a later reader can tell which mirror answered and when;
* **all-or-nothing publication** — the published snapshot is only replaced
  after every bounding-box tile answers *and* validates.

The module is importable on purpose (``scripts`` is a plain directory) so the
parsing, retry and failover rules can be unit-tested without the network.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import itertools
import json
import math
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "actual"
#: The study rectangle: the only area that is scored and summarised.
BBOX = "37.480,127.020,37.520,127.080"

#: Facilities and streets are collected this far *beyond* the study rectangle.
#: A cell on the boundary still walks to a café across the line, so cutting the
#: inputs at the boundary systematically under-scores edge cells (measured in
#: docs/research/robustness.md: -4.8 points within 200 m of a cut). 1,600 m is
#: the largest distance the walkability score gives weight to (the 20-minute
#: "far" band), so beyond it a missing facility cannot change any cell's score.
CONTEXT_BUFFER_M = 1600

#: Largest tile sent to Overpass in one request (degrees of latitude, longitude);
#: the original 2x2 split of the study rectangle used tiles of this size.
MAX_TILE_DEG = (0.02, 0.03)

_M_PER_DEG_LAT = 111_320.0


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    south, west, north, east = map(float, bbox.split(","))
    if not (south < north and west < east):
        raise ValueError(f"Degenerate bbox: {bbox}")
    return south, west, north, east


def _fmt_bbox(south: float, west: float, north: float, east: float) -> str:
    return f"{south:.3f},{west:.3f},{north:.3f},{east:.3f}"


def expand_bbox(bbox: str, metres: float) -> str:
    """Grow ``bbox`` by at least ``metres`` on every side.

    Longitude degrees are converted at the latitude closest to the pole, where
    a degree is shortest, and the result is rounded *outward* to 0.001°, so the
    buffer is never smaller than requested anywhere along the edge.
    """
    if metres < 0:
        raise ValueError("Buffer must be non-negative")
    south, west, north, east = _parse_bbox(bbox)
    dlat = metres / _M_PER_DEG_LAT
    widest_lat = max(abs(south), abs(north)) + dlat
    dlon = metres / (_M_PER_DEG_LAT * math.cos(math.radians(widest_lat)))
    return _fmt_bbox(
        math.floor((south - dlat) * 1000 - 1e-9) / 1000,
        math.floor((west - dlon) * 1000 - 1e-9) / 1000,
        math.ceil((north + dlat) * 1000 + 1e-9) / 1000,
        math.ceil((east + dlon) * 1000 + 1e-9) / 1000,
    )


def tile_bbox(bbox: str, max_deg: tuple[float, float] = MAX_TILE_DEG) -> list[str]:
    """Split ``bbox`` into equal tiles no larger than ``max_deg``.

    Tiles share edges exactly, so a node on a seam may arrive twice; ``pois``
    and ``graph`` deduplicate on OSM IDs.
    """
    south, west, north, east = _parse_bbox(bbox)
    rows = math.ceil(round((north - south) / max_deg[0], 9))
    cols = math.ceil(round((east - west) / max_deg[1], 9))
    lats = [south + (north - south) * i / rows for i in range(rows + 1)]
    lons = [west + (east - west) * j / cols for j in range(cols + 1)]
    return [
        _fmt_bbox(lats[i], lons[j], lats[i + 1], lons[j + 1])
        for i in range(rows)
        for j in range(cols)
    ]


def split_bbox(bbox: str) -> list[str]:
    """Quarter ``bbox`` (2x2) for a retry after the whole tile kept timing out."""
    south, west, north, east = _parse_bbox(bbox)
    return tile_bbox(bbox, ((north - south) / 2, (east - west) / 2))


#: Server-side Overpass time budget in seconds. The client timeout (``--timeout``)
#: must stay above it, or the client hangs up on a query the server would finish.
QUERY_TIMEOUT_S = 180

#: How many times a tile that keeps timing out may be quartered (2 -> 1/16 area).
MAX_SPLIT_DEPTH = 2

#: Attempts spent on a tile before quartering it; the last level gets the full policy.
ATTEMPTS_BEFORE_SPLIT = 3

COLLECTION_BBOX = expand_bbox(BBOX, CONTEXT_BUFFER_M)
ROAD_BBOXES = tile_bbox(COLLECTION_BBOX)

#: Overpass mirrors in preference order. Every entry serves the *global* planet
#: (a regional extract such as overpass.osm.ch would silently return an empty
#: result for Seoul). ``overpass-api.de`` is the reference instance but also the
#: one that refused connections to the runner on 2026-12-02, so the fetch never
#: depends on it alone. Override with ``--endpoints`` or ``$OVERPASS_ENDPOINTS``.
DEFAULT_ENDPOINTS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)

USER_AGENT = "smartcity-gis/0.5 (+https://github.com/DongsooJung/smart-city-gis)"

#: HTTP statuses that mean "try again later" rather than "this request is wrong".
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

DEFAULT_MAX_ATTEMPTS = 8

WALK_HIGHWAYS = frozenset(
    {
        "primary",
        "secondary",
        "tertiary",
        "residential",
        "unclassified",
        "service",
        "living_street",
        "pedestrian",
        "footway",
        "path",
        "steps",
    }
)


# ----------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------
class OverpassError(RuntimeError):
    """Base class for every failure raised while collecting OSM data."""


class OverpassUnavailable(OverpassError):
    """Every endpoint and every retry was exhausted (transient condition)."""


class OverpassQueryRejected(OverpassError):
    """The server rejected the query itself; retrying cannot help."""


# ----------------------------------------------------------------------
# HTTP plumbing (injectable for tests)
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class HttpResponse:
    """Status, body and headers of one HTTP response."""

    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


def http_post(
    endpoint: str,
    payload: bytes,
    timeout: float,
    user_agent: str = USER_AGENT,
) -> HttpResponse:
    """POST an Overpass query and return the raw response.

    POST is used instead of GET because the query contains four feature
    selectors for four bounding boxes and easily exceeds a comfortable URL
    length. ``urllib`` is used instead of shelling out to ``curl`` so that
    status codes and headers are available to the retry logic.
    """
    request = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "User-Agent": user_agent,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return HttpResponse(
            status=int(response.status),
            body=response.read(),
            headers={k.lower(): v for k, v in response.headers.items()},
        )


# ----------------------------------------------------------------------
# Retry policy
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry policy for transient Overpass failures.

    ``max_attempts`` counts HTTP attempts across *all* mirrors, not attempts
    per mirror: with four endpoints and the default of eight attempts each
    mirror gets two chances before the refresh gives up.
    """

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_delay: float = 5.0
    max_delay: float = 60.0
    jitter: float = 0.25

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must be non-negative")
        if not 0.0 <= self.jitter < 1.0:
            raise ValueError("jitter must be in [0, 1)")

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        """Seconds to wait after failed ``attempt`` (0-indexed)."""
        if retry_after is not None and retry_after >= 0:
            return min(self.max_delay, retry_after)
        backoff = min(self.max_delay, self.base_delay * (2**attempt))
        return backoff * (1.0 + random.uniform(0.0, self.jitter))


def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        # Retry-After may also be an HTTP date; fall back to normal backoff.
        return None


# ----------------------------------------------------------------------
# Query construction
# ----------------------------------------------------------------------
def build_query(bbox: str) -> str:
    """Overpass QL for tagged node POIs plus selected highway centrelines.

    ``out meta`` keeps the ``osm_base`` timestamp needed to prove which OSM
    planet snapshot the data came from.
    """
    amenity = (
        "^(cafe|restaurant|fast_food|school|kindergarten|college|university|"
        "hospital|clinic|doctors|pharmacy|library)$"
    )
    leisure = "^(park|garden|playground)$"
    railway = "^(station|subway_entrance)$"
    highway = "|".join(sorted(WALK_HIGHWAYS))
    return (
        f"[out:xml][timeout:{QUERY_TIMEOUT_S}];("
        f'node({bbox})[amenity~"{amenity}"];'
        f'node({bbox})[leisure~"{leisure}"];'
        f'node({bbox})[railway~"{railway}"];'
        f"node({bbox})[highway=bus_stop];"
        f"node({bbox})[public_transport=platform];"
        f"node({bbox})[shop];"
        f'way({bbox})[highway~"^({highway})$"];'
        ");(._;>;);out meta;"
    )


# ----------------------------------------------------------------------
# Resilient fetch
# ----------------------------------------------------------------------
@dataclass
class FetchOutcome:
    """Raw bytes, parsed tree and the receipt describing how they were obtained."""

    body: bytes
    root: ET.Element
    receipt: dict


def fetch_overpass(
    bbox: str,
    *,
    endpoints: Sequence[str] = DEFAULT_ENDPOINTS,
    policy: RetryPolicy | None = None,
    timeout: float = 90.0,
    transport: Callable[[str, bytes, float], HttpResponse] = http_post,
    sleep: Callable[[float], None] = time.sleep,
) -> FetchOutcome:
    """Fetch one bounding box, failing over across mirrors.

    Raises:
        OverpassQueryRejected: the query itself is invalid (4xx, not 429).
        OverpassUnavailable: every attempt failed for a transient reason.
    """
    if not endpoints:
        raise ValueError("at least one Overpass endpoint is required")
    policy = policy or RetryPolicy()
    query = build_query(bbox)
    payload = b"data=" + urllib.parse.quote_plus(query).encode()
    started = datetime.now(UTC).isoformat()
    attempts: list[dict] = []

    for attempt in range(policy.max_attempts):
        endpoint = endpoints[attempt % len(endpoints)]
        attempt_started = datetime.now(UTC).isoformat()
        try:
            response = transport(endpoint, payload, timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            attempts.append(
                {
                    "url": endpoint,
                    "attempt": attempt + 1,
                    "startedAt": attempt_started,
                    "outcome": "connection-error",
                    "error": f"{type(exc).__name__}: {reason}",
                }
            )
            retry_after = None
        else:
            if response.status == 200 and response.body:
                # A mirror can answer 200 with an HTML error page or a runtime
                # error inside <osm>. That is a failure of *this* mirror, so the
                # next one gets a turn instead of aborting the refresh.
                try:
                    root = validate_osm_payload(response.body)
                except ValueError as exc:
                    attempts.append(
                        {
                            "url": endpoint,
                            "attempt": attempt + 1,
                            "startedAt": attempt_started,
                            "outcome": "invalid-payload",
                            "httpStatus": response.status,
                            "error": str(exc)[:300],
                        }
                    )
                    retry_after = None
                else:
                    attempts.append(
                        {
                            "url": endpoint,
                            "attempt": attempt + 1,
                            "startedAt": attempt_started,
                            "outcome": "ok",
                            "httpStatus": response.status,
                            "bytes": len(response.body),
                        }
                    )
                    receipt = {
                        "method": "POST",
                        "query": query,
                        "bbox": bbox,
                        "startedAt": started,
                        "receivedAt": datetime.now(UTC).isoformat(),
                        "endpoint": endpoint,
                        "attempt": attempt + 1,
                        "attempts": attempts,
                        "bytes": len(response.body),
                        "sha256": hashlib.sha256(response.body).hexdigest(),
                        "contentType": response.headers.get("content-type"),
                        "osmBaseTimestamp": root.find("meta").get("osm_base"),
                    }
                    return FetchOutcome(body=response.body, root=root, receipt=receipt)
            else:
                excerpt = response.body[:300].decode("utf8", errors="replace").strip()
                outcome = "empty-body" if response.status == 200 else "http-error"
                attempts.append(
                    {
                        "url": endpoint,
                        "attempt": attempt + 1,
                        "startedAt": attempt_started,
                        "outcome": outcome,
                        "httpStatus": response.status,
                        "error": excerpt or "empty response body",
                    }
                )
                # A 200 with an empty body is a truncated answer, not a bad request.
                if response.status not in RETRYABLE_STATUS and response.status != 200:
                    raise OverpassQueryRejected(
                        f"Overpass rejected the query with HTTP {response.status} "
                        f"({endpoint}): {excerpt}"
                    )
                retry_after = _parse_retry_after(response.headers)

        if attempt + 1 < policy.max_attempts:
            sleep(policy.delay_for(attempt, retry_after))
        if attempt + 1 == policy.max_attempts:
            break

    last = attempts[-1]["error"] if attempts else "no attempts made"
    raise OverpassUnavailable(
        f"All {len(attempts)} Overpass attempts failed for bbox {bbox}; last error: {last}"
    )


def validate_osm_payload(body: bytes) -> ET.Element:
    """Parse and sanity-check an Overpass XML payload.

    A 200 response is not enough: Overpass reports runtime problems inside an
    `<remark>` element or returns an empty document when a query times out.
    """
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError(f"Overpass returned unparseable XML: {exc}") from exc
    if root.tag != "osm":
        raise ValueError(f"Expected <osm> root element, got <{root.tag}>")
    remark = root.find("remark")
    if remark is not None:
        raise ValueError(
            f"Incomplete OSM response (server remark): {(remark.text or '').strip()[:300]}"
        )
    if root.find("error") is not None:
        raise ValueError("Incomplete OSM response: <error> element present")
    meta = root.find("meta")
    osm_base = meta.get("osm_base") if meta is not None else None
    if not osm_base:
        raise ValueError("Missing OSM source timestamp (meta/osm_base)")
    if not root.findall("node") or not root.findall("way"):
        raise ValueError("Missing source nodes/ways")
    return root


def request_map(
    bbox: str,
    raw_dir: Path,
    *,
    endpoints: Sequence[str] = DEFAULT_ENDPOINTS,
    policy: RetryPolicy | None = None,
    timeout: float = 90.0,
    transport: Callable[[str, bytes, float], HttpResponse] = http_post,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[ET.Element, dict]:
    """Fetch one bbox, keep the raw payload and receipt, return the parsed tree."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    try:
        outcome = fetch_overpass(
            bbox,
            endpoints=endpoints,
            policy=policy,
            timeout=timeout,
            transport=transport,
            sleep=sleep,
        )
        root = outcome.root
    except OverpassError as exc:
        _write_failure(raw_dir, bbox, str(exc))
        raise
    except ValueError as exc:
        _write_failure(raw_dir, bbox, str(exc))
        raise

    stem = bbox.replace(",", "_")
    (raw_dir / f"{stem}.osm.xml").write_bytes(outcome.body)
    (raw_dir / f"{stem}.receipt.json").write_text(
        json.dumps(outcome.receipt, indent=2) + "\n", encoding="utf8"
    )
    return root, outcome.receipt


def fetch_tiles(
    bboxes: Sequence[str],
    fetch: Callable[[str, int], tuple[ET.Element, dict]],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_depth: int = MAX_SPLIT_DEPTH,
    attempts_before_split: int = ATTEMPTS_BEFORE_SPLIT,
) -> list[tuple[ET.Element, dict]]:
    """Fetch every tile, quartering any tile the mirrors keep timing out on.

    2026-12-07: the buffered collection failed because one dense tile
    (Apgujeong/Cheongdam) returned ``504 Gateway Time-out`` from every mirror,
    and the all-or-nothing rule then threw away the fifteen tiles that worked.
    A heavy tile is a property of the query, not of the mirror, so retrying the
    same box elsewhere rarely helps; a smaller box usually does.

    Only :class:`OverpassUnavailable` triggers a split. A rejected query or an
    invalid payload would fail the same way at any size, so those still abort.
    Children share their parent's edges exactly, and ``pois``/``graph``
    deduplicate seam nodes on OSM IDs.
    """
    results: list[tuple[ET.Element, dict]] = []

    def visit(bbox: str, depth: int) -> None:
        last_level = depth >= max_depth
        attempts = max_attempts if last_level else min(attempts_before_split, max_attempts)
        try:
            results.append(fetch(bbox, attempts))
        except OverpassUnavailable as exc:
            if last_level:
                raise
            print(f"Tile {bbox} unavailable ({exc}); splitting into 4", file=sys.stderr)
            for child in split_bbox(bbox):
                visit(child, depth + 1)

    for bbox in bboxes:
        visit(bbox, 0)
    return results


# ----------------------------------------------------------------------
# Geofabrik extract (default source)
# ----------------------------------------------------------------------
#: Daily South Korea extract of the same OSM planet that Overpass serves.
#: One static download is not rate-limited the way Overpass is: the monthly
#: Overpass refresh failed every month from 2026-09 to 2026-12 on GitHub
#: runners, and two buffered attempts on 2026-12-07 died on 504/HTML error
#: pages even for 400 m tiles.
GEOFABRIK_URL = "https://download.geofabrik.de/asia/south-korea-latest.osm.pbf"

#: osmium tags-filter expressions equivalent to ``build_query``. Category and
#: highway-type rules are applied afterwards by ``pois``/``graph``, exactly as
#: for an Overpass payload.
PBF_FILTERS = (
    "n/amenity",
    "n/leisure",
    "n/railway",
    "n/highway=bus_stop",
    "n/public_transport=platform",
    "n/shop",
    "w/highway",
)


def _sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def download_extract(url: str, dest: Path, *, timeout: float = 120.0) -> dict:
    """Download ``url`` to ``dest`` and check it against Geofabrik's ``.md5``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC).isoformat()
    headers = {"User-Agent": USER_AGENT}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as r, dest.open("wb") as out:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            out.write(chunk)
    with urllib.request.urlopen(
        urllib.request.Request(url + ".md5", headers=headers), timeout=timeout
    ) as r:
        expected_md5 = r.read().decode().split()[0]
    md5 = hashlib.md5(usedforsecurity=False)
    with dest.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            md5.update(chunk)
    if md5.hexdigest() != expected_md5:
        raise ValueError(f"Extract checksum mismatch for {url}")
    sha256, size = _sha256_and_size(dest)
    return {
        "endpoint": url,
        "url": url,
        "method": "GET",
        "startedAt": started,
        "receivedAt": datetime.now(UTC).isoformat(),
        "bytes": size,
        "sha256": sha256,
        "md5Verified": True,
    }


def _osmium(*args: str) -> str:
    return subprocess.run(
        ["osmium", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def extract_from_pbf(pbf: Path, bbox: str, work_dir: Path) -> tuple[ET.Element, dict]:
    """Cut ``bbox`` out of an OSM extract and return an Overpass-shaped payload.

    ``osmium extract --strategy complete_ways`` keeps every node of a way that
    crosses the box, matching Overpass's ``(._;>;)`` recursion. The extract's
    replication timestamp becomes ``<meta osm_base>`` so the payload passes the
    same validation and provenance rules as an Overpass response.
    """
    south, west, north, east = _parse_bbox(bbox)
    work_dir.mkdir(parents=True, exist_ok=True)
    clipped = work_dir / "collection.osm.pbf"
    filtered = work_dir / "collection.osm"
    _osmium(
        "extract", "--bbox", f"{west},{south},{east},{north}",
        "--strategy", "complete_ways", "--overwrite", "-o", str(clipped), str(pbf),
    )
    _osmium("tags-filter", "--overwrite", "-o", str(filtered), str(clipped), *PBF_FILTERS)
    timestamp = _osmium("fileinfo", "-g", "header.option.osmosis_replication_timestamp", str(pbf))
    if not timestamp:
        raise ValueError(f"Extract has no replication timestamp: {pbf}")

    root = ET.parse(filtered).getroot()
    meta = ET.Element("meta", {"osm_base": timestamp})
    root.insert(0, meta)
    validate_osm_payload(ET.tostring(root))
    version = _osmium("--version").splitlines()[0]
    return root, {"bbox": bbox, "osmBaseTimestamp": timestamp, "osmium": version}


@contextlib.contextmanager
def _ipv4_only():
    """Resolve hostnames to IPv4 addresses only, for the duration of the block.

    GitHub runners intermittently have no IPv6 route: Geofabrik publishes AAAA
    records and the download then fails with ``[Errno 101] Network is
    unreachable`` on every attempt (2026-12-07, four attempts in a row on one
    runner, while two other runners that day succeeded).
    """
    original = socket.getaddrinfo

    def ipv4(host, port, family=0, *args, **kwargs):
        return original(host, port, socket.AF_INET, *args, **kwargs)

    socket.getaddrinfo = ipv4
    try:
        yield
    finally:
        socket.getaddrinfo = original


def download_with_retry(
    url: str,
    dest: Path,
    *,
    attempts: int = 4,
    base_delay: float = 15.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """``download_extract`` with backoff for connection-level failures.

    2026-12-07: a runner got ``[Errno 101] Network is unreachable`` once, then
    the same download succeeded on the next run. A checksum mismatch is not
    retried: it means the file changed or was corrupted, not a flaky network.
    """
    for attempt in range(1, attempts + 1):
        # 첫 시도는 시스템 기본(IPv6 우선 가능), 재시도는 IPv4로만 연결한다.
        family = contextlib.nullcontext() if attempt == 1 else _ipv4_only()
        try:
            with family:
                receipt = download_extract(url, dest)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == attempts:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            print(f"Download attempt {attempt} failed ({exc}); retrying in {delay:.0f}s",
                  file=sys.stderr)
            sleep(delay)
        else:
            return {**receipt, "attempt": attempt, "ipv4Only": attempt > 1}
    raise AssertionError("unreachable")


def collect_from_geofabrik(raw_dir: Path, url: str = GEOFABRIK_URL) -> tuple[list, list]:
    """Download the extract once and cut the collection rectangle from it."""
    pbf = raw_dir / Path(urllib.parse.urlparse(url).path).name
    try:
        receipt = download_with_retry(url, pbf)
        root, extract_receipt = extract_from_pbf(pbf, COLLECTION_BBOX, raw_dir)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        _write_failure(raw_dir, COLLECTION_BBOX, str(exc))
        raise ValueError(f"Geofabrik extract failed: {exc}") from exc
    receipt = {**receipt, **extract_receipt}
    (raw_dir / "geofabrik.receipt.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf8"
    )
    return [root], [receipt]


def _write_failure(raw_dir: Path, bbox: str, message: str) -> None:
    failure = {
        "bbox": bbox,
        "failedAt": datetime.now(UTC).isoformat(),
        "error": message,
    }
    (raw_dir / (bbox.replace(",", "_") + ".failure.json")).write_text(
        json.dumps(failure, indent=2) + "\n", encoding="utf8"
    )


# ----------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------
def category(tags: dict[str, str]) -> str | None:
    """Map OSM tags to the dashboard's POI categories."""
    amenity = tags.get("amenity")
    if amenity == "cafe":
        return "cafe"
    if amenity in {"restaurant", "fast_food"}:
        return "restaurant"
    if amenity in {"school", "kindergarten", "college", "university"}:
        return "school"
    if amenity in {"hospital", "clinic", "doctors", "pharmacy"}:
        return "hospital"
    if amenity == "library":
        return "library"
    leisure = tags.get("leisure")
    if leisure in {"park", "garden", "playground"}:
        return "park"
    if tags.get("railway") in {"station", "subway_entrance"}:
        return "subway"
    if tags.get("highway") == "bus_stop" or tags.get("public_transport") == "platform":
        return "bus_stop"
    if tags.get("shop") in {"supermarket", "convenience", "greengrocer"}:
        return "grocery"
    if tags.get("shop"):
        return "shopping"
    return None


def tags_of(element: ET.Element) -> dict[str, str]:
    """Collect an element's ``<tag k= v=>`` children as a dict."""
    return {tag.attrib["k"]: tag.attrib["v"] for tag in element.findall("tag")}


def pois(payloads: Iterable[ET.Element]) -> dict:
    """Build a POI FeatureCollection from one or more Overpass responses.

    Nodes are kept anywhere inside ``COLLECTION_BBOX``; ``in_study_area`` marks
    the ones inside the scored study rectangle, so the others serve only as
    destinations for edge cells and stay out of counts and maps.

    Node IDs are the identity: two distinct nodes at identical coordinates are
    two facilities, while the same node appearing in two adjacent bbox
    responses is deduplicated. A node that arrives twice with different
    coordinates or tags means the mirrors disagree, which is an error rather
    than something to reconcile silently.
    """
    features: list[dict] = []
    seen: dict[str, tuple] = {}
    south, west, north, east = _parse_bbox(COLLECTION_BBOX)
    s_south, s_west, s_north, s_east = _parse_bbox(BBOX)
    for element in (element for payload in payloads for element in payload.findall("node")):
        tags = tags_of(element)
        cat = category(tags)
        lon, lat = float(element.attrib["lon"]), float(element.attrib["lat"])
        key = element.attrib["id"]
        signature = (lon, lat, tuple(sorted(tags.items())))
        if key in seen:
            if seen[key] != signature:
                raise ValueError(f"Conflicting node across source responses: {key}")
            continue
        seen[key] = signature
        if not cat or not (west <= lon <= east and south <= lat <= north):
            continue
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "osm_id": element.attrib["id"],
                    "osm_type": "node",
                    "category": cat,
                    "name": tags.get("name"),
                    "in_study_area": s_west <= lon <= s_east and s_south <= lat <= s_north,
                },
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance in metres between two WGS84 points."""
    dy = math.radians(lat2 - lat1)
    dx = math.radians(lon2 - lon1)
    h = (
        math.sin(dy / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dx / 2) ** 2
    )
    return 6371000 * 2 * math.atan2(math.sqrt(h), math.sqrt(1 - h))


def graph(payloads: Iterable[ET.Element]) -> dict:
    """Build an undirected walk graph from selected highway centrelines.

    Each edge is ``[node_a, node_b, length_m, [way_id, ...]]``: every way that
    contains the segment. The way IDs let an analysis rebuild what a narrower
    ``way(bbox)`` query would have returned (``smartcity_gis.boundary``); a
    segment shared by two ways belongs to both, because collecting either way
    would have returned it.

    Edges are deduplicated on the unordered node pair so a way that appears in
    two adjacent bbox responses does not double an edge length. A way that
    references a node absent from the payload means a truncated response and is
    reported with the offending way ID.
    """
    nodes: dict[int, list[float]] = {}
    ways: dict[int, list[int]] = {}
    for payload in payloads:
        for node in payload.findall("node"):
            key = int(node.attrib["id"])
            point = [float(node.attrib["lon"]), float(node.attrib["lat"])]
            if key in nodes and nodes[key] != point:
                raise ValueError(f"Conflicting road node coordinates: {key}")
            nodes[key] = point
        for way in payload.findall("way"):
            highway = tags_of(way).get("highway")
            if highway not in WALK_HIGHWAYS:
                continue
            key = int(way.attrib["id"])
            refs = [int(nd.attrib["ref"]) for nd in way.findall("nd")]
            if key in ways and ways[key] != refs:
                raise ValueError(f"Conflicting way across source responses: {key}")
            ways[key] = refs

    edges: list[list] = []
    seen_edges: dict[tuple[int, int], list] = {}
    for way_id, refs in ways.items():
        for a, b in itertools.pairwise(refs):
            if a not in nodes or b not in nodes:
                raise ValueError(
                    f"Incomplete way nodes: way {way_id} references a missing node"
                )
            key = (min(a, b), max(a, b))
            if key in seen_edges:
                members = seen_edges[key][3]
                if way_id not in members:
                    members.append(way_id)
                continue
            lon1, lat1 = nodes[a]
            lon2, lat2 = nodes[b]
            length = _haversine_m(lon1, lat1, lon2, lat2)
            edge = [a, b, round(length, 2), [way_id]]
            seen_edges[key] = edge
            if round(length, 2) > 0:
                edges.append(edge)
    used = {n for edge in edges for n in edge[:2]}
    return {
        "nodes": {str(k): v for k, v in nodes.items() if k in used},
        "edges": edges,
    }


# ----------------------------------------------------------------------
# Publication
# ----------------------------------------------------------------------
def _finite(value: float) -> bool:
    return math.isfinite(value)


def build_snapshot(
    poi_data: dict, road_data: dict, receipts: Sequence[dict], source: str = "overpass"
) -> dict:
    """Assemble the metadata document that accompanies the published snapshot."""
    return {
        "sourceMode": f"{source}-osm",
        "source": "OpenStreetMap contributors (ODbL)",
        "fetchedAt": max(r["receivedAt"] for r in receipts),
        "bbox": BBOX,
        "collectionBbox": COLLECTION_BBOX,
        "contextBufferM": CONTEXT_BUFFER_M,
        "poiCount": len(poi_data["features"]),
        "studyPoiCount": sum(
            1 for f in poi_data["features"] if f["properties"]["in_study_area"]
        ),
        "nodeCount": len(road_data["nodes"]),
        "edgeCount": len(road_data["edges"]),
        "observationDate": None,
        "sourceResponses": list(receipts),
        "scope": (
            "OSM tagged node POIs and selected highway centerlines within the "
            "collection rectangle (study rectangle plus contextBufferM on every side); "
            "only POIs with in_study_area=true are counted or mapped. Distinct node IDs, "
            "not unique real-world facilities; ways/relations are not POIs."
        ),
        "methodVersion": "osm-node-ids-buffered-v6",
        "comparability": (
            "Previous coordinate/category-deduplicated counts are not a comparable time series."
        ),
        "graphLimitations": (
            "Undirected selected-highway graph; foot/access restrictions, crossings "
            "and connectivity to actual entrances not verified."
        ),
    }


def _validate_snapshot(poi_data: dict, road_data: dict) -> None:
    if not poi_data["features"]:
        raise ValueError("Empty source snapshot: no POIs")
    if not road_data["edges"]:
        raise ValueError("Empty source snapshot: no road edges")
    for feature in poi_data["features"]:
        if not all(_finite(v) for v in feature["geometry"]["coordinates"]):
            raise ValueError("Non-finite POI coordinates")
    for point in road_data["nodes"].values():
        if not all(_finite(v) for v in point):
            raise ValueError("Non-finite road coordinates")
    for edge in road_data["edges"]:
        if not (_finite(edge[2]) and edge[2] > 0):
            raise ValueError("Invalid edge length")


def publish(snapshot: dict, out_dir: Path | None = None) -> None:
    """Write the three published files atomically.

    Everything is written into a temporary directory inside ``out_dir`` first,
    so a failure while serialising cannot leave a half-replaced snapshot.
    """
    out_dir = OUT if out_dir is None else out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "gangnam_pois.geojson": snapshot["pois"],
        "gangnam_walk_graph.json": snapshot["graph"],
        "metadata.json": snapshot["meta"],
    }
    with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
        for name, data in files.items():
            indent = 2 if name == "metadata.json" else None
            (Path(tmp) / name).write_text(
                json.dumps(data, ensure_ascii=False, indent=indent) + "\n",
                encoding="utf8",
            )
        for name in files:
            (Path(tmp) / name).replace(out_dir / name)


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def _split_endpoints(value: str | None) -> tuple[str, ...]:
    if not value:
        return DEFAULT_ENDPOINTS
    endpoints = tuple(part.strip() for part in value.split(",") if part.strip())
    if not endpoints:
        raise argparse.ArgumentTypeError("--endpoints must list at least one URL")
    return endpoints


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=ROOT / "data/raw/osm",
        help="directory for raw payloads, receipts and failure records",
    )
    parser.add_argument(
        "--endpoints",
        default=os.environ.get("OVERPASS_ENDPOINTS"),
        help="comma-separated Overpass mirrors in preference order "
        "(default: $OVERPASS_ENDPOINTS, else the built-in list)",
    )
    parser.add_argument(
        "--source",
        choices=("geofabrik", "overpass"),
        default="geofabrik",
        help="geofabrik: one daily regional extract cut with osmium (default); "
        "overpass: tiled Overpass API queries with mirror failover",
    )
    parser.add_argument("--extract-url", default=GEOFABRIK_URL)
    parser.add_argument("--attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    parser.add_argument("--timeout", type=float, default=QUERY_TIMEOUT_S + 30.0)
    return parser.parse_args(argv)


def _collect_from_overpass(args, endpoints, policy) -> tuple[list, list]:
    fetched = fetch_tiles(
        ROAD_BBOXES,
        lambda bbox, attempts: request_map(
            bbox,
            args.raw_dir,
            endpoints=endpoints,
            policy=dataclasses.replace(policy, max_attempts=attempts),
            timeout=args.timeout,
        ),
        max_attempts=policy.max_attempts,
    )
    payloads, receipts = zip(*fetched, strict=True)
    return list(payloads), list(receipts)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    endpoints = _split_endpoints(args.endpoints)
    policy = RetryPolicy(max_attempts=args.attempts)
    try:
        if args.source == "geofabrik":
            payloads, receipts = collect_from_geofabrik(args.raw_dir, args.extract_url)
        else:
            payloads, receipts = _collect_from_overpass(args, endpoints, policy)
        poi_data = pois(payloads)
        road_data = graph(payloads)
        _validate_snapshot(poi_data, road_data)
    except (OverpassError, ValueError) as exc:
        print(f"OSM refresh aborted; existing snapshot retained. {exc}", file=sys.stderr)
        return 1

    meta = build_snapshot(poi_data, road_data, receipts, args.source)
    publish({"pois": poi_data, "graph": road_data, "meta": meta})
    print(
        json.dumps(
            {
                "fetchedAt": meta["fetchedAt"],
                "poiCount": meta["poiCount"],
                "nodeCount": meta["nodeCount"],
                "edgeCount": meta["edgeCount"],
                "endpoints": [r["endpoint"] for r in receipts],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
