#!/usr/bin/env python3
"""asc_report.py -- read-only report about every app in App Store Connect.

Usage:
  asc_report.py                                   plain-text report for all apps
  asc_report.py --bundle-id com.example.app [--bundle-id ...]
  asc_report.py --json                            collected data as JSON
  asc_report.py --out report.txt                  write the output to a file
  asc_report.py --no-reviews                      skip customer reviews (the slowest section)
  asc_report.py --html [FILE]                     also write an HTML dashboard (default:
                                                  output/asc-report-<local time>.html + latest.html)
  asc_report.py --vendor-number N                 Sales and Trends vendor (default: VENDOR_NUMBER
                                                  from the environment, then from .env)
  asc_report.py --sales-days 7 | --no-sales       daily sales reports to read (default 30, max 90)
  asc_report.py --selftest                        offline checks, no network

Per app: identity, App Store versions, latest builds, review submissions, TestFlight groups,
customer reviews, in-app purchases and subscription groups, availability and price, age
rating and content rights, TestFlight activity (tester and build usage metrics), sales and
downloads (daily Sales and Trends reports, vendor-wide, split per app). A section that fails prints "n/a (<reason>, HTTP <status>)" and
the report continues.

Credentials, from exactly two sources (the real environment wins):
  1. environment variables ASC_ISSUER_ID, ASC_KEY_ID, ASC_PRIVATE_KEY (the .p8 PEM; literal
     "\\n" escapes or real newlines),
  2. the same keys in .env next to the script (never overrides the real environment).
  A missing or partial set (some of the three variables set, others not) is a setup error.

Security:
  - Only HTTP GET is possible: the client raises on any other method. Nothing in App Store
    Connect is created, changed, submitted or released.
  - The private key is kept in memory only. It is never written to disk, printed, passed in
    argv, or included in the output or error messages. Tokens are never printed. The issuer
    ID and key ID are not part of the output either.
  - Errors are reported as one line without a traceback.

Exit codes: 0 ok (even if some sections are n/a), 1 unexpected error, 2 setup problem
(credentials missing or incomplete, bad key, key rejected, cryptography missing).

Needs Python 3.9+ and the `cryptography` package.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import datetime as dt
import decimal
import email.utils
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Callable, Dict, Iterable, List, Mapping, MutableMapping, Optional, Tuple

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import (
        decode_dss_signature,
        encode_dss_signature,
    )
except ImportError:
    print("asc_report: the 'cryptography' package is missing; install it with: "
          "python3 -m venv .venv && .venv/bin/pip install cryptography", file=sys.stderr)
    sys.exit(2)

from asc_report_html import render_html, sample_report, selftest_checks as html_selftest_checks

API = "https://api.appstoreconnect.apple.com"
AUDIENCE = "appstoreconnect-v1"
TOKEN_LIFETIME = 15 * 60  # Apple rejects tokens that expire more than 20 minutes ahead.
HTTP_TIMEOUT = 60
MAX_RETRIES = 3  # extra attempts after the first one, for 429, 5xx and network errors
MAX_RETRY_WAIT = 60
REVIEW_CAP = 200
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "output")
DOTENV_PATH = os.path.join(SCRIPT_DIR, ".env")
ACCEPT_TYPES = ("application/json", "application/a-gzip")
MAX_BODY_BYTES = 20 * 1024 * 1024  # cap on any response body as received
MAX_REPORT_BYTES = 20 * 1024 * 1024  # cap on a decompressed sales report (zip-bomb guard)
SALES_DAYS_DEFAULT = 30
SALES_DAYS_MAX = 90
SALES_WORKERS = 4
NO_VENDOR = "no vendor number: set VENDOR_NUMBER in .env or pass --vendor-number"
CRED_VARS = ("ASC_ISSUER_ID", "ASC_KEY_ID", "ASC_PRIVATE_KEY")

# appStoreState values of versions that are no longer being prepared or reviewed.
DONE_STATES = {"READY_FOR_SALE", "REPLACED_WITH_NEW_VERSION", "REMOVED_FROM_SALE",
               "DEVELOPER_REMOVED_FROM_SALE"}

Json = Dict[str, Any]


class SetupError(Exception):
    """Credentials or local tooling problem (exit code 2)."""


class ApiError(Exception):
    """An App Store Connect request failed. str() is a short, secret-free reason."""

    def __init__(self, reason: str, status: Optional[int] = None, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.detail = detail  # Apple's full error detail (untruncated), for classification

    def short(self) -> str:
        return f"{self.reason}, HTTP {self.status}" if self.status else self.reason


# --- credentials -------------------------------------------------------------------------------


def normalize_pem(value: str) -> str:
    """Accepts a PEM with real newlines or with literal \\n escapes (single-line .env form)."""
    return value.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\r\n", "\n").strip()


def load_private_key(pem: str) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(normalize_pem(pem).encode(), password=None)
    except Exception:  # ValueError/TypeError/UnicodeError or any parser complaint: generic text
        raise SetupError("the private key is not a valid .p8 key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise SetupError("the private key is not a P-256 (ES256) key")
    return key


def check_credentials(issuer: str, key_id: str, pem: str
                      ) -> Tuple[str, str, ec.EllipticCurvePrivateKey]:
    """Validates the three values. Error messages name the variables, never the values."""
    issuer, key_id = issuer.strip(), key_id.strip()
    if not issuer or len(issuer) > 100 or any(c.isspace() for c in issuer):
        raise SetupError("ASC_ISSUER_ID does not look like an Issuer ID (no spaces, e.g. a UUID)")
    if not (key_id.isascii() and key_id.isalnum()) or len(key_id) > 32:
        raise SetupError("ASC_KEY_ID does not look like a Key ID (letters and digits)")
    try:
        key = load_private_key(pem)
    except SetupError as e:
        raise SetupError(f"ASC_PRIVATE_KEY: {e}") from None
    return issuer, key_id, key


def resolve_credentials(environ: Mapping[str, str]
                        ) -> Tuple[str, str, ec.EllipticCurvePrivateKey]:
    """Reads the three ASC_* variables from environ (the real environment, with .env merged in
    by load_dotenv) and validates them. Errors name the variables, never their values."""
    values = {n: (environ.get(n) or "").strip() for n in CRED_VARS}
    missing = [n for n in CRED_VARS if not values[n]]
    if len(missing) == len(CRED_VARS):
        raise SetupError("no App Store Connect credentials: set " + ", ".join(CRED_VARS)
                         + " in the environment or in .env (copy .env.example to .env)")
    if missing:
        raise SetupError("incomplete App Store Connect credentials: missing "
                         + ", ".join(missing) + " (set all of " + ", ".join(CRED_VARS)
                         + " in the environment or in .env)")
    return check_credentials(values["ASC_ISSUER_ID"], values["ASC_KEY_ID"],
                             values["ASC_PRIVATE_KEY"])


# --- JWT ---------------------------------------------------------------------------------------


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_jwt(issuer: str, key_id: str, key: ec.EllipticCurvePrivateKey, now: int) -> str:
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {"iss": issuer, "iat": now, "exp": now + TOKEN_LIFETIME, "aud": AUDIENCE}
    signing_input = (b64url(json.dumps(header, separators=(",", ":")).encode()) + "."
                     + b64url(json.dumps(payload, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return signing_input + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def verify_jwt(token: str, public_key: ec.EllipticCurvePublicKey) -> Tuple[Json, Json]:
    """Returns (header, payload) if the ES256 signature is valid; raises InvalidSignature."""
    head, body, sig = token.split(".")
    raw = b64url_decode(sig)
    if len(raw) != 64:
        raise InvalidSignature("signature is not 64 bytes")
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public_key.verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
    return json.loads(b64url_decode(head)), json.loads(b64url_decode(body))


# --- HTTP (GET only) ---------------------------------------------------------------------------


def retry_after_seconds(value: Optional[str], default: float) -> float:
    """Parses a Retry-After header (seconds or HTTP date), bounded to MAX_RETRY_WAIT."""
    if not value:
        return default
    try:
        wait = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
            wait = (when - dt.datetime.now(dt.timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return default
    return max(0.0, min(wait, MAX_RETRY_WAIT))


def describe_http_error(code: int, body: bytes) -> str:
    try:
        errors = json.loads(body).get("errors") or []
        first = errors[0]
        reason = first.get("title") or first.get("code") or "request failed"
        detail = first.get("detail")
        if detail and len(detail) <= 120:
            reason += f": {detail}"
    except (ValueError, AttributeError, IndexError, TypeError):
        reason = {401: "not authorized", 403: "forbidden", 404: "not found",
                  429: "rate limited"}.get(code, "request failed")
    return " ".join(reason.split())


def error_detail(body: bytes) -> str:
    """Full errors[0].detail of an API error body ("" if absent), capped at 300 characters."""
    try:
        detail = (json.loads(body).get("errors") or [])[0].get("detail") or ""
    except (ValueError, AttributeError, IndexError, TypeError):
        return ""
    return " ".join(str(detail).split())[:300]


class Client:
    """App Store Connect client that can only send GET requests."""

    def __init__(self, issuer: str, key_id: str, key: ec.EllipticCurvePrivateKey,
                 sleep: Callable[[float], None] = time.sleep):
        self._issuer, self._key_id, self._key = issuer, key_id, key
        self._token: Optional[str] = None
        self._token_exp = 0
        self._sleep = sleep
        self._lock = threading.Lock()  # sales reports are fetched from a small thread pool

    def __repr__(self) -> str:  # keep credentials out of any accidental repr
        return "Client(<redacted>)"

    def _auth(self) -> str:
        with self._lock:
            now = int(time.time())
            if self._token is None or now > self._token_exp - 60:
                self._token = make_jwt(self._issuer, self._key_id, self._key, now)
                self._token_exp = now + TOKEN_LIFETIME
            return "Bearer " + self._token

    def _request(self, method: str, url: str) -> Json:
        raw = self._fetch(method, url, "application/json")
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            path = urllib.parse.urlsplit(url).path
            raise ApiError(f"GET {path}: response is not JSON") from None

    def _fetch(self, method: str, url: str, accept: str) -> bytes:
        """The only place that sends requests: GET, API host only, bounded retries."""
        if method != "GET":
            raise ValueError(f"asc_report is read-only; refusing HTTP {method}")
        if not url.startswith(API + "/"):
            raise ApiError("refusing a URL outside the App Store Connect API")
        if accept not in ACCEPT_TYPES:
            raise ValueError(f"unsupported Accept type {accept!r}")
        path = urllib.parse.urlsplit(url).path
        attempt = 0
        while True:
            req = urllib.request.Request(url, method="GET")
            req.add_header("Authorization", self._auth())
            req.add_header("Accept", accept)
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                    raw = resp.read(MAX_BODY_BYTES + 1)
                if len(raw) > MAX_BODY_BYTES:
                    raise ApiError(f"GET {path}: response larger than {MAX_BODY_BYTES} bytes")
                return raw
            except urllib.error.HTTPError as e:
                body = e.read()
                retryable = e.code == 429 or 500 <= e.code < 600
                if retryable and attempt < MAX_RETRIES:
                    attempt += 1
                    self._sleep(retry_after_seconds(e.headers.get("Retry-After"), 2 ** attempt))
                    continue
                raise ApiError(f"GET {path}: {describe_http_error(e.code, body)}", e.code,
                               error_detail(body)) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    self._sleep(2 ** attempt)
                    continue
                reason = getattr(e, "reason", e)
                raise ApiError(f"GET {path}: network error ({reason})") from None

    @staticmethod
    def _url(path: str, params: Optional[Json]) -> str:
        url = path if path.startswith("https://") else API + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return url

    def get(self, path: str, params: Optional[Json] = None) -> Json:
        return self._request("GET", self._url(path, params))

    def get_bytes(self, path: str, params: Optional[Json] = None,
                  accept: str = "application/a-gzip") -> bytes:
        """GET with another Accept type; returns the raw body (e.g. a gzip sales report)."""
        return self._fetch("GET", self._url(path, params), accept)

    def get_all(self, path: str, params: Optional[Json] = None,
                cap: Optional[int] = None) -> Tuple[List[Json], List[Json], Optional[int]]:
        """Follows links.next. Returns (data, included, meta.paging.total of the first page)."""
        doc = self.get(path, params)
        total = ((doc.get("meta") or {}).get("paging") or {}).get("total")
        data = list(doc.get("data") or [])
        included = list(doc.get("included") or [])
        while (doc.get("links") or {}).get("next") and (cap is None or len(data) < cap):
            doc = self.get(doc["links"]["next"])
            data.extend(doc.get("data") or [])
            included.extend(doc.get("included") or [])
        if cap is not None:
            data = data[:cap]
        return data, included, total

    def count(self, path: str) -> int:
        """Item count via meta.paging.total, falling back to paging through everything."""
        doc = self.get(path, {"limit": 1})
        total = ((doc.get("meta") or {}).get("paging") or {}).get("total")
        if isinstance(total, int):
            return total
        return len(self.get_all(path, {"limit": 200})[0])


# --- helpers -----------------------------------------------------------------------------------


def gunzip_capped(raw: bytes, cap: int = MAX_REPORT_BYTES) -> bytes:
    """Decompresses a gzip body, refusing more than cap bytes of output. A body that is not
    gzip (no magic bytes) is returned unchanged; an empty body gives b""."""
    if not raw:
        return b""
    if raw[:2] != b"\x1f\x8b":
        return raw
    dec = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)  # gzip container only
    try:
        out = dec.decompress(raw, cap + 1)
    except zlib.error:
        raise ApiError("sales report is not valid gzip") from None
    if len(out) > cap or dec.unconsumed_tail:
        raise ApiError(f"sales report larger than {cap} bytes when decompressed")
    return out


def rel_id(item: Json, name: str) -> Optional[str]:
    data = ((item.get("relationships") or {}).get(name) or {}).get("data")
    return data.get("id") if isinstance(data, dict) else None


def index_included(included: List[Json]) -> Dict[Tuple[str, str], Json]:
    return {(i.get("type"), i.get("id")): i.get("attributes") or {} for i in included}


def parse_date(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def date_key(value: Optional[str]) -> float:
    parsed = parse_date(value)
    return parsed.timestamp() if parsed else float("-inf")


def section(fn: Callable[..., Json], *args: Any) -> Json:
    """Runs one report section; an API failure becomes {"error": ...} instead of aborting."""
    try:
        return fn(*args)
    except ApiError as e:
        return {"error": e.reason, "status": e.status}
    except (KeyError, TypeError, AttributeError) as e:
        return {"error": f"unexpected response shape ({type(e).__name__})", "status": None}


# --- data collection ---------------------------------------------------------------------------


APP_FIELDS = "name,bundleId,sku,primaryLocale,contentRightsDeclaration,isOrEverWasMadeForKids"


def list_apps(client: Client) -> List[Json]:
    data, _, _ = client.get_all("/v1/apps", {"limit": 200, "fields[apps]": APP_FIELDS})
    return data


def collect_versions(client: Client, app_id: str) -> Json:
    data, _, _ = client.get_all(f"/v1/apps/{app_id}/appStoreVersions", {"limit": 200})
    versions = []
    for v in data:
        a = v.get("attributes") or {}
        versions.append({"id": v.get("id"), "versionString": a.get("versionString"),
                         "platform": a.get("platform"), "appStoreState": a.get("appStoreState"),
                         "appVersionState": a.get("appVersionState"),
                         "releaseType": a.get("releaseType"), "createdDate": a.get("createdDate"),
                         "flag": None})
    versions.sort(key=lambda x: date_key(x["createdDate"]), reverse=True)
    live_platforms = set()
    for v in versions:  # newest first
        if v["appStoreState"] == "READY_FOR_SALE" and v["platform"] not in live_platforms:
            v["flag"] = "live"
            live_platforms.add(v["platform"])
        elif v["appStoreState"] not in DONE_STATES:
            v["flag"] = "in preparation/review"
    return {"versions": versions}


def collect_builds(client: Client, app_id: str, editable_versions: List[Json]) -> Json:
    doc = client.get("/v1/builds", {"filter[app]": app_id, "sort": "-uploadedDate", "limit": 10,
                                    "include": "preReleaseVersion,buildBetaDetail"})
    inc = index_included(doc.get("included") or [])
    total = ((doc.get("meta") or {}).get("paging") or {}).get("total")
    builds = []
    for b in doc.get("data") or []:
        a = b.get("attributes") or {}
        pre = inc.get(("preReleaseVersions", rel_id(b, "preReleaseVersion"))) or {}
        beta = inc.get(("buildBetaDetails", rel_id(b, "buildBetaDetail"))) or {}
        builds.append({"id": b.get("id"), "version": a.get("version"),
                       "marketingVersion": pre.get("version"),
                       "processingState": a.get("processingState"),
                       "uploadedDate": a.get("uploadedDate"), "expired": a.get("expired"),
                       "usesNonExemptEncryption": a.get("usesNonExemptEncryption"),
                       "internalBuildState": beta.get("internalBuildState"),
                       "externalBuildState": beta.get("externalBuildState"),
                       "attachedTo": None})
    attached = []
    for v in editable_versions:
        bdoc = client.get(f"/v1/appStoreVersions/{v['id']}/build",
                          {"fields[builds]": "version,processingState"})
        bdata = bdoc.get("data")
        if not isinstance(bdata, dict):
            attached.append({"versionString": v["versionString"], "build": None})
            continue
        battrs = bdata.get("attributes") or {}
        attached.append({"versionString": v["versionString"], "buildId": bdata.get("id"),
                         "build": battrs.get("version"),
                         "processingState": battrs.get("processingState")})
        for b in builds:
            if b["id"] == bdata.get("id"):
                b["attachedTo"] = v["versionString"]
    return {"total": total, "builds": builds, "attached": attached}


def collect_submissions(client: Client, app_id: str) -> Json:
    data, _, _ = client.get_all(f"/v1/apps/{app_id}/reviewSubmissions", {"limit": 200})
    subs = [{"state": (s.get("attributes") or {}).get("state"),
             "platform": (s.get("attributes") or {}).get("platform"),
             "submittedDate": (s.get("attributes") or {}).get("submittedDate")} for s in data]
    subs.sort(key=lambda s: date_key(s["submittedDate"]), reverse=True)
    return {"count": len(subs), "latest": subs[0] if subs else None, "submissions": subs}


def collect_testflight(client: Client, app_id: str) -> Json:
    data, _, _ = client.get_all(f"/v1/apps/{app_id}/betaGroups", {"limit": 200})
    groups = []
    for g in data:
        a = g.get("attributes") or {}
        groups.append({"id": g.get("id"), "name": a.get("name"), "internal": a.get("isInternalGroup"),
                       "allBuilds": a.get("hasAccessToAllBuilds"),
                       "publicLinkEnabled": a.get("publicLinkEnabled"),
                       "testers": client.count(f"/v1/betaGroups/{g['id']}/relationships/betaTesters")})
    return {"groups": groups}


def collect_reviews(client: Client, app_id: str) -> Json:
    # Field names (rating, title, createdDate, territory) follow Apple's CustomerReview schema.
    data, _, total = client.get_all(f"/v1/apps/{app_id}/customerReviews",
                                    {"limit": 200, "sort": "-createdDate"}, cap=REVIEW_CAP)
    reviews = [{"rating": (r.get("attributes") or {}).get("rating"),
                "title": (r.get("attributes") or {}).get("title"),
                "createdDate": (r.get("attributes") or {}).get("createdDate"),
                "territory": (r.get("attributes") or {}).get("territory")} for r in data]
    ratings = [r["rating"] for r in reviews if isinstance(r["rating"], int)]
    reviews.sort(key=lambda r: date_key(r["createdDate"]), reverse=True)
    return {"seen": len(reviews), "total": total,
            "average": round(sum(ratings) / len(ratings), 2) if ratings else None,
            "stars": {str(n): ratings.count(n) for n in range(5, 0, -1)},
            "recent": reviews[:3]}


def collect_purchases(client: Client, app_id: str) -> Json:
    return {"inAppPurchases": client.count(f"/v1/apps/{app_id}/inAppPurchasesV2"),
            "subscriptionGroups": client.count(f"/v1/apps/{app_id}/subscriptionGroups")}


def collect_availability(client: Client, app_id: str) -> Json:
    avail = client.get(f"/v1/apps/{app_id}/appAvailabilityV2").get("data") or {}
    avail_id = avail.get("id")
    if not avail_id:
        return {"availableInNewTerritories": None, "territories": []}
    data, _, _ = client.get_all(f"/v2/appAvailabilities/{avail_id}/territoryAvailabilities",
                                {"limit": 200, "include": "territory"})
    territories = sorted(rel_id(t, "territory") or "?" for t in data
                         if (t.get("attributes") or {}).get("available"))
    return {"availableInNewTerritories": (avail.get("attributes") or {})
            .get("availableInNewTerritories"),
            "territoriesKnown": len(data), "territories": territories}


def collect_price(client: Client, app_id: str) -> Json:
    data, included, _ = client.get_all(f"/v1/appPriceSchedules/{app_id}/manualPrices",
                                       {"limit": 200, "include": "appPricePoint,territory"})
    inc = index_included(included)
    now = dt.datetime.now(dt.timezone.utc)
    usa = None
    for p in data:
        a = p.get("attributes") or {}
        if rel_id(p, "territory") != "USA":
            continue
        start, end = parse_date(a.get("startDate")), parse_date(a.get("endDate"))
        if (start is None or start <= now) and (end is None or end > now):
            point = inc.get(("appPricePoints", rel_id(p, "appPricePoint"))) or {}
            usa = {"customerPrice": point.get("customerPrice"), "proceeds": point.get("proceeds"),
                   "currency": (inc.get(("territories", "USA")) or {}).get("currency")}
    return {"manualPrices": len(data), "usa": usa}


def collect_age_rating(client: Client, app_id: str, app_attrs: Json) -> Json:
    data, _, _ = client.get_all(f"/v1/apps/{app_id}/appInfos", {"limit": 200})
    if not data:
        return {"appInfo": None}
    # Prefer the editable appInfo (not yet live); otherwise the live one.
    info = next((i for i in data if (i.get("attributes") or {}).get("state")
                 not in ("READY_FOR_DISTRIBUTION", "REPLACED_WITH_NEW_INFO")), data[0])
    a = info.get("attributes") or {}
    decl = (client.get(f"/v1/appInfos/{info['id']}/ageRatingDeclaration").get("data") or {}) \
        .get("attributes") or {}
    skip = {"ageRatingOverride", "ageRatingOverrideV2", "koreaAgeRatingOverride", "kidsAgeBand",
            "gracRatingClassificationNumber", "developerAgeRatingInfoUrl"}
    flagged = sorted(k for k, v in decl.items()
                     if k not in skip and v not in (None, False, "NONE"))
    return {"appInfoState": a.get("state"), "appStoreAgeRating": a.get("appStoreAgeRating"),
            "ageRatingOverride": decl.get("ageRatingOverride"),
            "ageRatingOverrideV2": decl.get("ageRatingOverrideV2"),
            "kidsAgeBand": decl.get("kidsAgeBand"), "declaredContent": flagged,
            "contentRightsDeclaration": app_attrs.get("contentRightsDeclaration"),
            "isOrEverWasMadeForKids": app_attrs.get("isOrEverWasMadeForKids")}


# --- TestFlight activity -----------------------------------------------------------------------

USAGE_PERIOD = "P30D"  # betaTesterUsages window; per-build betaBuildUsages takes no period


def as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def span_of(items: List[Json]) -> Tuple[Optional[str], Optional[str]]:
    """Earliest start and latest end of the dataPoints (ISO dates compare as strings)."""
    starts = [p.get("start") for i in items for p in i.get("dataPoints") or [] if p.get("start")]
    ends = [p.get("end") for i in items for p in i.get("dataPoints") or [] if p.get("end")]
    return (min(starts) if starts else None), (max(ends) if ends else None)


def sum_tester_usage(items: List[Json]) -> Json:
    """Totals of a betaTesterUsages?groupBy=betaTesters response (one item per tester)."""
    tot = {"testersReported": 0, "activeTesters": 0, "sessions": 0, "crashes": 0, "feedback": 0}
    for item in items:
        tot["testersReported"] += 1
        sessions = 0
        for point in item.get("dataPoints") or []:
            v = point.get("values") or {}
            sessions += as_int(v.get("sessionCount"))
            tot["crashes"] += as_int(v.get("crashCount"))
            tot["feedback"] += as_int(v.get("feedbackCount"))
        tot["sessions"] += sessions
        tot["activeTesters"] += 1 if sessions > 0 else 0
    return tot


def build_usage(client: Client, build: Json) -> Json:
    """Per-build betaBuildUsages (Apple picks the window; it is reported as start/end)."""
    row: Json = {"id": build.get("id"), "version": build.get("version"),
                 "marketingVersion": build.get("marketingVersion")}
    try:
        items, _, _ = client.get_all(f"/v1/builds/{build['id']}/metrics/betaBuildUsages")
    except ApiError as e:
        return dict(row, error=e.short())
    if not items:
        return dict(row, noData=True)
    vals = {"installs": 0, "sessions": 0, "crashes": 0, "invites": 0, "feedback": 0}
    for item in items:
        for point in item.get("dataPoints") or []:
            v = point.get("values") or {}
            for key, field in (("installs", "installCount"), ("sessions", "sessionCount"),
                               ("crashes", "crashCount"), ("invites", "inviteCount"),
                               ("feedback", "feedbackCount")):
                vals[key] += as_int(v.get(field))
    start, end = span_of(items)
    return dict(row, **vals, start=start, end=end)


def parallel_map(fn: Callable[[Any], Any], items: List[Any], workers: int = 4) -> List[Any]:
    """Ordered map over a small thread pool; the first exception propagates."""
    if not items:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(fn, items))


def collect_testflight_usage(client: Client, app_id: str, groups: List[Json],
                             builds: List[Json]) -> Json:
    params = {"groupBy": "betaTesters", "period": USAGE_PERIOD}
    items, _, _ = client.get_all(f"/v1/apps/{app_id}/metrics/betaTesterUsages", params)
    start, end = span_of(items)
    group_rows = []
    for g in groups:
        if not g.get("id"):
            continue
        row = {"name": g.get("name"), "internal": g.get("internal"), "testers": g.get("testers")}
        try:
            gitems, _, _ = client.get_all(f"/v1/betaGroups/{g['id']}/metrics/betaTesterUsages",
                                          params)
            row.update(sum_tester_usage(gitems))
        except ApiError as e:
            row["error"] = e.short()
        group_rows.append(row)
    build_rows = parallel_map(lambda b: build_usage(client, b), [b for b in builds if b.get("id")],
                              SALES_WORKERS)
    has_data = bool(items) or any("installs" in b for b in build_rows)
    return {"period": USAGE_PERIOD, "start": start, "end": end, "hasData": has_data,
            "totals": sum_tester_usage(items), "groups": group_rows, "builds": build_rows}


# --- sales and downloads (Sales and Trends reports) --------------------------------------------

# Product type identifiers from Apple's "Product type identifiers" reference
# (developer.apple.com/help/app-store-connect/reference/product-type-identifiers).
# Codes not listed there are reported as "other (code X)".
PRODUCT_TYPES: Dict[str, Tuple[str, str]] = {
    **{c: ("downloads", "Free or paid app") for c in ("1", "1F", "1T", "F1", "1E", "1EP", "1EU")},
    **{c: ("downloads", "App bundle") for c in ("1-B", "F1-B")},
    **{c: ("redownloads", "Re-download") for c in ("3", "3F")},
    **{c: ("updates", "Update") for c in ("7", "7F", "7T", "F7")},
    **{c: ("other", "In-app purchase") for c in ("FI1", "IA1", "IA1-M", "IA9", "IA9-M")},
    **{c: ("other", "Auto-renewable subscription") for c in ("IAY", "IAY-M")},
    "IA3": ("other", "Restored in-app purchase"),
}
CATEGORIES = ("downloads", "redownloads", "updates", "other")
SALES_COLUMNS = ("Product Type Identifier", "Units", "Apple Identifier")


def product_category(code: str) -> Tuple[str, str]:
    """(category, label) for a product type identifier; unknown codes are 'other'."""
    code = (code or "").strip()
    return PRODUCT_TYPES.get(code, ("other", f"other (code {code or '?'})"))


def pacific_today(now: Optional[dt.datetime] = None) -> dt.date:
    """Today in US Pacific time, Apple's reporting timezone (UTC-8 if no tz database)."""
    try:
        from zoneinfo import ZoneInfo
        tz: dt.tzinfo = ZoneInfo("America/Los_Angeles")
    except (ImportError, KeyError, OSError, ValueError):
        tz = dt.timezone(dt.timedelta(hours=-8))
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz).date()


def _cell(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1].replace('""', '"').strip()
    return value


def _number(value: str) -> decimal.Decimal:
    try:
        num = decimal.Decimal(value.replace(",", "")) if value else decimal.Decimal(0)
    except decimal.InvalidOperation:
        return decimal.Decimal(0)
    return num if num.is_finite() else decimal.Decimal(0)


def parse_sales_tsv(text: str) -> List[Json]:
    """Rows of a SALES SUMMARY report (tab-separated, header line first). Cells are stripped and
    may be wrapped in double quotes. Units and per-unit Developer Proceeds become numbers."""
    reader = csv.reader(text.lstrip("\ufeff").splitlines(), delimiter="\t",
                        quoting=csv.QUOTE_NONE)
    header: Optional[List[str]] = None
    rows = []
    for cells in reader:
        if not any(c.strip() for c in cells):
            continue
        if header is None:
            header = [_cell(c) for c in cells]
            if not all(col in header for col in SALES_COLUMNS):
                raise ApiError("sales report has an unexpected format (missing columns)")
            continue
        r = dict(zip(header, (_cell(c) for c in cells)))
        rows.append({"appleId": r.get("Apple Identifier", ""), "sku": r.get("SKU", ""),
                     "parentId": r.get("Parent Identifier", ""),
                     "productType": r.get("Product Type Identifier", ""),
                     "units": int(_number(r.get("Units", ""))),
                     "proceeds": _number(r.get("Developer Proceeds", "")),
                     "currency": r.get("Currency of Proceeds", ""),
                     "country": r.get("Country Code", ""), "device": r.get("Device", "")})
    return rows


def fetch_sales_day(client: Client, vendor: str, day: dt.date) -> Tuple[Json, List[Json]]:
    """One DAILY SUMMARY SALES report. status: data | empty (published, no sales) | missing
    (not published yet or otherwise unavailable)."""
    params = {"filter[frequency]": "DAILY", "filter[reportSubType]": "SUMMARY",
              "filter[reportType]": "SALES", "filter[vendorNumber]": vendor,
              "filter[reportDate]": day.isoformat(), "filter[version]": "1_1"}
    try:
        raw = client.get_bytes("/v1/salesReports", params, "application/a-gzip")
    except ApiError as e:
        if e.status == 404:
            empty = "no sales" in e.detail.lower()
            return {"date": day.isoformat(), "status": "empty" if empty else "missing"}, []
        raise
    rows = parse_sales_tsv(gunzip_capped(raw).decode("utf-8", errors="replace"))
    return {"date": day.isoformat(), "status": "data" if rows else "empty"}, rows


def collect_sales(client: Client, vendor: str, days: int, today: dt.date) -> Json:
    """Vendor-wide daily reports for yesterday (Pacific) and the days before it."""
    dates = [today - dt.timedelta(days=i) for i in range(1, days + 1)]
    try:
        results = parallel_map(lambda d: fetch_sales_day(client, vendor, d), dates, SALES_WORKERS)
    except ApiError as e:
        if e.status in (401, 403):
            raise ApiError("the API key has no access to Sales and Trends reports "
                           f"({e.reason})", e.status) from None
        raise
    return {"days": days, "asOf": today.isoformat(), "dayStatus": [s for s, _ in results],
            "rows": [(s["date"], r) for s, rows in results for r in rows]}


def money(amount: decimal.Decimal) -> str:
    return str(amount.quantize(decimal.Decimal("0.01")))


def sales_for_app(sales: Json, app: Json) -> Json:
    """Per-app aggregation of the vendor-wide reports. Rows match the app by Apple Identifier,
    else by SKU or Parent Identifier (in-app purchases name their app's SKU there)."""
    if "error" in sales:
        return dict(sales)
    app_id, sku = str(app.get("id") or ""), str(app.get("sku") or "")

    def belongs(r: Json) -> bool:
        return r["appleId"] == app_id or (bool(sku) and sku in (r["sku"], r["parentId"]))

    statuses = sorted(sales["dayStatus"], key=lambda s: s["date"])
    daily = {s["date"]: {"date": s["date"], "status": s["status"], "units": 0,
                         **{c: 0 for c in CATEGORIES}, "proceeds": {}} for s in statuses}
    totals = {c: 0 for c in CATEGORIES}
    proceeds: Dict[str, decimal.Decimal] = {}
    day_proceeds: Dict[str, Dict[str, decimal.Decimal]] = {}
    countries: Dict[str, int] = {}
    devices: Dict[str, int] = {}
    other: Dict[str, Json] = {}
    days_with_rows = set()
    for date, r in sales["rows"]:
        if not belongs(r):
            continue
        cat, label = product_category(r["productType"])
        units = r["units"]
        days_with_rows.add(date)
        totals[cat] += units
        day = daily[date]
        day[cat] += units
        day["units"] += units
        amount = r["proceeds"] * units  # Developer Proceeds is per unit
        if amount and r["currency"]:
            proceeds[r["currency"]] = proceeds.get(r["currency"], decimal.Decimal(0)) + amount
            dp = day_proceeds.setdefault(date, {})
            dp[r["currency"]] = dp.get(r["currency"], decimal.Decimal(0)) + amount
        countries[r["country"] or "?"] = countries.get(r["country"] or "?", 0) + units
        devices[r["device"] or "?"] = devices.get(r["device"] or "?", 0) + units
        if cat == "other":
            code = r["productType"] or "?"
            entry = other.setdefault(code, {"code": code, "label": label, "units": 0})
            entry["units"] += units
    for date, dp in day_proceeds.items():
        daily[date]["proceeds"] = {c: money(a) for c, a in sorted(dp.items())}
    published = [s["date"] for s in statuses if s["status"] != "missing"]
    missing = [s["date"] for s in statuses if s["status"] == "missing"]
    top = sorted(countries.items(), key=lambda kv: (-kv[1], kv[0]))
    return {"days": sales["days"], "asOf": sales["asOf"],
            "from": statuses[0]["date"] if statuses else None,
            "to": statuses[-1]["date"] if statuses else None,
            "hasRows": bool(days_with_rows), "totals": dict(totals, units=sum(totals.values())),
            "proceeds": {c: money(a) for c, a in sorted(proceeds.items())},
            "otherTypes": sorted(other.values(), key=lambda e: e["code"]),
            "daily": list(daily.values()),
            "countries": [{"code": c, "units": u} for c, u in top[:10]],
            "countryCount": len(countries),
            "devices": [{"device": d, "units": u}
                        for d, u in sorted(devices.items(), key=lambda kv: (-kv[1], kv[0]))],
            "daysPublished": len(published), "daysMissing": len(missing), "missingDates": missing,
            "daysWithRows": len(days_with_rows),
            "latestPublished": published[-1] if published else None}


# --- .env and vendor number --------------------------------------------------------------------


_DQ_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}


def _unquote(body: str, quote: str) -> Optional[str]:
    """Value up to the closing quote (text after it is ignored), or None if there is none.
    Single quotes are literal; double quotes expand \\n, \\r, \\t, \\\\ and \\"."""
    if quote == "'":
        end = body.find("'")
        return None if end < 0 else body[:end]
    out: List[str] = []
    j = 0
    while j < len(body):
        c = body[j]
        if c == "\\" and j + 1 < len(body):
            out.append(_DQ_ESCAPES.get(body[j + 1], body[j:j + 2]))
            j += 2
            continue
        if c == '"':
            return "".join(out)
        out.append(c)
        j += 1
    return None


def parse_dotenv(text: str) -> Dict[str, str]:
    """KEY=value lines; blank lines and # comments ignored; optional 'export ' prefix; values
    may be wrapped in single quotes (literal) or double quotes (\\n etc. expanded), and a
    quoted value may span several lines; unquoted values drop a ' #' comment. Lines that do
    not parse (and an unterminated quoted value) are skipped."""
    out: Dict[str, str] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key or not (key[0].isalpha() or key[0] == "_") \
                or not key.replace("_", "").isalnum():
            continue
        if value[:1] in ("'", '"'):
            quote, body = value[0], value[1:]
            parsed = _unquote(body, quote)
            while parsed is None and i < len(lines):  # multi-line quoted value
                body += "\n" + lines[i].rstrip("\r")
                i += 1
                parsed = _unquote(body, quote)
            if parsed is None:
                continue
            value = parsed
        else:
            value = value.split(" #", 1)[0].rstrip()
        out[key] = value
    return out


def load_dotenv(path: str = DOTENV_PATH,
                environ: MutableMapping[str, str] = os.environ) -> List[str]:
    """Copies .env entries into environ without overriding keys that are already set.
    Returns the keys it set (never the values). A missing file is not an error."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        raise SetupError(f"cannot read {path}") from None
    added = []
    for key, value in parse_dotenv(text).items():
        if key not in environ:
            environ[key] = value
            added.append(key)
    return added


def resolve_vendor(cli: Optional[str], environ: Mapping[str, str]) -> Optional[str]:
    """--vendor-number beats VENDOR_NUMBER (real environment, then .env via load_dotenv).
    None if neither is set; SetupError if the value is not digits only."""
    if cli is not None:
        value = cli.strip()
        if not value:
            raise SetupError("--vendor-number is empty")
    else:
        value = (environ.get("VENDOR_NUMBER") or "").strip()
        if not value:
            return None
    if not (value.isascii() and value.isdigit()) or len(value) > 20:
        raise SetupError("the vendor number (--vendor-number or VENDOR_NUMBER) must be digits only")
    return value


def collect_app(client: Client, app: Json, with_reviews: bool,
                sales: Optional[Json] = None) -> Json:
    """sales: the vendor-wide result of fetch_sales (None = skipped with --no-sales)."""
    a = app.get("attributes") or {}
    app_id = app["id"]
    out: Json = {"app": {"name": a.get("name"), "bundleId": a.get("bundleId"), "sku": a.get("sku"),
                         "id": app_id, "primaryLocale": a.get("primaryLocale")}}
    out["versions"] = section(collect_versions, client, app_id)
    editable = [v for v in out["versions"].get("versions", []) if v["flag"] == "in preparation/review"]
    out["builds"] = section(collect_builds, client, app_id, editable)
    out["reviewSubmissions"] = section(collect_submissions, client, app_id)
    out["testflight"] = section(collect_testflight, client, app_id)
    tf_groups = out["testflight"].get("groups") or []
    builds = out["builds"].get("builds") or []
    out["testflightUsage"] = section(collect_testflight_usage, client, app_id, tf_groups, builds)
    out["sales"] = None if sales is None else sales_for_app(sales, out["app"])
    out["customerReviews"] = section(collect_reviews, client, app_id) if with_reviews else None
    out["purchases"] = section(collect_purchases, client, app_id)
    out["availability"] = section(collect_availability, client, app_id)
    out["price"] = section(collect_price, client, app_id)
    out["ageRating"] = section(collect_age_rating, client, app_id, a)
    return out


# --- text rendering ----------------------------------------------------------------------------


def fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def table(headers: List[str], rows: List[List[Any]], indent: str = "  ") -> List[str]:
    cells = [[fmt(c) for c in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]
    lines = []
    for r in [headers] + cells:
        lines.append(indent + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    return lines


def na_text(sec: Json) -> str:
    return f"{sec['error']}, HTTP {sec['status']}" if sec.get("status") else str(sec["error"])


def na(sec: Json) -> Optional[str]:
    return f"  n/a ({na_text(sec)})" if "error" in sec else None


def render_app(d: Json) -> List[str]:
    app = d["app"]
    lines = ["=" * 78, f"{app['name']}"]
    for label, key in (("Bundle ID", "bundleId"), ("SKU", "sku"), ("App ID", "id"),
                       ("Primary locale", "primaryLocale")):
        lines.append(f"  {label:<15} {fmt(app.get(key))}")

    def head(title: str, sec: Optional[Json]) -> bool:
        lines.append("")
        lines.append(title)
        if sec is None:
            return False
        msg = na(sec)
        if msg:
            lines.append(msg)
            return False
        return True

    sec = d["versions"]
    if head("App Store versions", sec):
        vs = sec["versions"]
        if not vs:
            lines.append("  none")
        else:
            lines += table(["VERSION", "PLATFORM", "APP STORE STATE", "VERSION STATE", "RELEASE",
                            "CREATED", "FLAG"],
                           [[v["versionString"], v["platform"], v["appStoreState"],
                             v["appVersionState"], v["releaseType"], v["createdDate"],
                             v["flag"] or ""] for v in vs])
            live = [v["versionString"] for v in vs if v["flag"] == "live"]
            pending = [f"{v['versionString']} ({v['appStoreState']})" for v in vs
                       if v["flag"] == "in preparation/review"]
            lines.append(f"  Live: {', '.join(live) or 'none'}    "
                         f"In preparation/review: {', '.join(pending) or 'none'}")

    sec = d["builds"]
    if head("Builds", sec):
        bs = sec["builds"]
        if not bs:
            lines.append("  no builds uploaded")
        else:
            lines.append(f"  latest {len(bs)} of {fmt(sec['total'])}")
            lines += table(["BUILD", "VERSION", "PROCESSING", "UPLOADED", "EXPIRED",
                            "NON-EXEMPT ENC", "TF INTERNAL", "TF EXTERNAL", "ATTACHED TO"],
                           [[b["version"], b["marketingVersion"], b["processingState"],
                             b["uploadedDate"], b["expired"], b["usesNonExemptEncryption"],
                             b["internalBuildState"], b["externalBuildState"],
                             b["attachedTo"] or ""] for b in bs])
        for att in sec["attached"]:
            build = (f"build {att['build']} ({fmt(att.get('processingState'))})"
                     if att["build"] else "no build attached")
            lines.append(f"  Editable version {att['versionString']}: {build}")

    sec = d["reviewSubmissions"]
    if head("Review submissions", sec):
        latest = sec["latest"]
        lines.append(f"  count {sec['count']}" + (
            f", latest {fmt(latest['state'])} submitted {fmt(latest['submittedDate'])}"
            if latest else ""))

    sec = d["testflight"]
    if head("TestFlight", sec):
        gs = sec["groups"]
        if not gs:
            lines.append("  no beta groups")
        else:
            lines += table(["GROUP", "TYPE", "ALL BUILDS", "PUBLIC LINK", "TESTERS"],
                           [[g["name"], "internal" if g["internal"] else "external",
                             g["allBuilds"], g["publicLinkEnabled"], g["testers"]] for g in gs])
        builds = (d["builds"] or {}).get("builds") or []
        if builds:
            b = builds[0]
            lines.append(f"  Latest build {fmt(b['version'])}: internal "
                         f"{fmt(b['internalBuildState'])}, external {fmt(b['externalBuildState'])}")

    sec = d.get("testflightUsage")
    if head("TestFlight activity", sec):
        lines += render_testflight_usage(sec)

    sec = d.get("sales")
    if sec is None:
        lines += ["", "Sales and downloads", "  skipped (--no-sales)"]
    elif head("Sales and downloads" + (f" (last {sec['days']} days)" if "days" in sec else ""),
              sec):
        lines += render_sales(sec)

    sec = d["customerReviews"]
    if sec is None:
        lines += ["", "Customer reviews", "  skipped (--no-reviews)"]
    elif head("Customer reviews", sec):
        if not sec["seen"]:
            lines.append("  no reviews yet")
        else:
            total = f" (of {sec['total']}, capped at {REVIEW_CAP})" \
                if sec["total"] and sec["total"] > sec["seen"] else ""
            lines.append(f"  {sec['seen']} reviews{total}, average {fmt(sec['average'])}")
            lines.append("  " + "  ".join(f"{n}*: {c}" for n, c in sec["stars"].items()))
            for r in sec["recent"]:
                lines.append(f"  {fmt(r['rating'])}*  {fmt(r['createdDate'])}  "
                             f"{fmt(r['territory'])}  {fmt(r['title'])}")

    sec = d["purchases"]
    if head("In-app purchases", sec):
        lines.append(f"  in-app purchases {sec['inAppPurchases']}, "
                     f"subscription groups {sec['subscriptionGroups']}")

    sec = d["availability"]
    if head("Availability and price", sec):
        ts = sec["territories"]
        listing = ": " + ", ".join(ts) if 0 < len(ts) <= 10 else ""
        lines.append(f"  available in {len(ts)} of {fmt(sec.get('territoriesKnown'))} "
                     f"territories{listing}")
        lines.append(f"  available in new territories: {fmt(sec['availableInNewTerritories'])}")
    price = d["price"]
    msg = na(price)
    if msg:
        lines.append("  price" + msg[1:])
    else:
        usa = price["usa"]
        lines.append(f"  manual prices {price['manualPrices']}; USA customer price "
                     + (f"{fmt(usa['customerPrice'])} {fmt(usa['currency'])}" if usa else "-"))

    sec = d["ageRating"]
    if head("Age rating and content rights", sec):
        if sec.get("appInfo", True) is None:
            lines.append("  no appInfo")
        else:
            lines.append(f"  App Store age rating {fmt(sec['appStoreAgeRating'])} "
                         f"(appInfo {fmt(sec['appInfoState'])}), override "
                         f"{fmt(sec['ageRatingOverride'])} / v2 {fmt(sec['ageRatingOverrideV2'])}")
            lines.append(f"  declared content: {', '.join(sec['declaredContent']) or 'none'}; "
                         f"kids band {fmt(sec['kidsAgeBand'])}")
            lines.append(f"  content rights {fmt(sec['contentRightsDeclaration'])}; "
                         f"made for kids {fmt(sec['isOrEverWasMadeForKids'])}")
    return lines


def render_testflight_usage(sec: Json) -> List[str]:
    lines = []
    t = sec["totals"]
    window = f"{fmt(sec.get('start'))} to {fmt(sec.get('end'))}" if sec.get("start") \
        else "last 30 days"
    if not sec.get("hasData"):
        lines.append("  no TestFlight activity data")
    lines.append(f"  testers ({window}): sessions {t['sessions']}, crashes {t['crashes']}, "
                 f"feedback {t['feedback']}, testers with sessions {t['activeTesters']} of "
                 f"{t['testersReported']} reported")
    if sec["groups"]:
        lines += table(["GROUP", "TESTERS", "ACTIVE", "SESSIONS", "CRASHES", "FEEDBACK"],
                       [[g["name"], g.get("testers"), g.get("activeTesters"), g.get("sessions"),
                         g.get("crashes"), g.get("feedback")] if "error" not in g
                        else [g["name"], g.get("testers"), f"n/a ({g['error']})", "", "", ""]
                        for g in sec["groups"]])
    rows = []
    for b in sec["builds"]:
        if "error" in b:
            rows.append([b["version"], b["marketingVersion"], f"n/a ({b['error']})", "", "", "",
                         "", ""])
        elif b.get("noData"):
            rows.append([b["version"], b["marketingVersion"], "no data", "", "", "", "", ""])
        else:
            rows.append([b["version"], b["marketingVersion"], b["installs"], b["sessions"],
                         b["crashes"], b["invites"], b["feedback"],
                         f"{fmt(b.get('start'))}..{fmt(b.get('end'))}"])
    if rows:
        lines.append("  per build (window chosen by Apple):")
        lines += table(["BUILD", "VERSION", "INSTALLS", "SESSIONS", "CRASHES", "INVITES",
                        "FEEDBACK", "WINDOW"], rows)
    return lines


def render_sales(sec: Json) -> List[str]:
    t = sec["totals"]
    proceeds = ", ".join(f"{a} {c}" for c, a in sec["proceeds"].items()) or "0"
    lines = [f"  Pacific dates {fmt(sec['from'])} to {fmt(sec['to'])}; reports published for "
             f"{sec['daysPublished']} of {sec['days']} days, latest "
             f"{fmt(sec['latestPublished'])}"
             + (f"; not available: {', '.join(sec['missingDates'])}" if sec["missingDates"] else "")]
    if not sec["hasRows"]:
        lines.append(f"  no sales or downloads in the last {sec['days']} days")
        return lines
    lines.append(f"  first-time downloads {t['downloads']}, redownloads {t['redownloads']}, "
                 f"updates {t['updates']}, other {t['other']}; proceeds {proceeds}")
    for o in sec["otherTypes"]:
        lines.append(f"  other: {o['label']} ({o['code']}) {o['units']}")
    lines += table(["DATE", "DOWNLOADS", "REDOWNLOADS", "UPDATES", "OTHER", "PROCEEDS"],
                   [[day["date"], day["downloads"], day["redownloads"], day["updates"],
                     day["other"], ", ".join(f"{a} {c}" for c, a in day["proceeds"].items())]
                    for day in sec["daily"] if day["units"] or day["proceeds"]])
    lines.append("  countries (units, all types): "
                 + ", ".join(f"{c['code']} {c['units']}" for c in sec["countries"])
                 + (f" (top 10 of {sec['countryCount']})" if sec["countryCount"] > 10 else ""))
    lines.append("  devices (units, all types): "
                 + ", ".join(f"{x['device']} {x['units']}" for x in sec["devices"]))
    return lines


def sales_summary(report: Json) -> Optional[str]:
    """One line with downloads across apps, or None if sales were skipped."""
    secs = [a.get("sales") for a in report["apps"]]
    if report.get("salesDays") is None or not secs:
        return None
    ok = [s for s in secs if isinstance(s, dict) and "error" not in s]
    if not ok:
        first = next((s for s in secs if isinstance(s, dict)), None)
        return f"Sales and downloads: n/a ({na_text(first) if first else 'skipped'})"
    tot = {c: sum(s["totals"][c] for s in ok) for c in CATEGORIES}
    return (f"Downloads, last {report['salesDays']} days: "
            f"{tot['downloads'] + tot['redownloads']} "
            f"({tot['downloads']} first-time, {tot['redownloads']} redownloads), "
            f"updates {tot['updates']}, other units {tot['other']}")


def render_text(report: Json) -> str:
    lines = [f"App Store Connect report, generated {report['generatedAt']}, "
             f"{len(report['apps'])} app(s)"]
    summary = sales_summary(report)
    if summary:
        lines.append(summary)
    for app in report["apps"]:
        lines.append("")
        lines += render_app(app)
    return "\n".join(lines) + "\n"


# --- selftest ----------------------------------------------------------------------------------


def selftest() -> int:
    """JWT round trip with a throwaway P-256 key, client guards and HTML rendering of a
    synthetic report. No network."""
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    loaded = load_private_key(pem)
    now = int(time.time())
    issuer, kid = "00000000-0000-0000-0000-000000000000", "TESTKEY123"
    token = make_jwt(issuer, kid, loaded, now)
    header, payload = verify_jwt(token, key.public_key())
    checks = [
        ("header alg ES256", header.get("alg") == "ES256"),
        ("header kid", header.get("kid") == kid),
        ("header typ JWT", header.get("typ") == "JWT"),
        ("payload iss", payload.get("iss") == issuer),
        ("payload aud", payload.get("aud") == AUDIENCE),
        ("payload iat", payload.get("iat") == now),
        ("exp within 20 minutes", 0 < payload.get("exp", 0) - now <= 20 * 60),
        ("signature is 64 raw bytes", len(b64url_decode(token.split(".")[2])) == 64),
    ]
    head, _body, sig = token.split(".")
    forged = b64url(json.dumps(dict(payload, iss="someone-else")).encode())
    other = ec.generate_private_key(ec.SECP256R1()).public_key()
    for label, bad, pub in (("tampered payload rejected", f"{head}.{forged}.{sig}", key.public_key()),
                            ("other key rejected", token, other)):
        try:
            verify_jwt(bad, pub)
            checks.append((label, False))
        except InvalidSignature:
            checks.append((label, True))
    p384 = ec.generate_private_key(ec.SECP384R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    for bad_pem, label in (("not a key", "garbage key refused"), (p384, "P-384 key refused")):
        try:
            load_private_key(bad_pem)
            checks.append((label, False))
        except SetupError as e:
            checks.append((label, "BEGIN" not in str(e)))
    client = Client(issuer, kid, loaded)
    for method in ("POST", "PATCH", "DELETE", "PUT"):
        try:
            client._request(method, API + "/v1/apps")
            checks.append((f"{method} refused", False))
        except ValueError:
            checks.append((f"{method} refused", True))
    try:
        client.get("https://example.com/v1/apps")
        checks.append(("non-ASC URL refused", False))
    except ApiError:
        checks.append(("non-ASC URL refused", True))
    checks.append(("client repr redacted", kid not in repr(client) and issuer not in repr(client)))
    checks.append(("Retry-After seconds", retry_after_seconds("7", 1) == 7))
    checks.append(("Retry-After capped", retry_after_seconds("9999", 1) == MAX_RETRY_WAIT))
    checks.append(("Retry-After invalid uses default", retry_after_seconds("soon", 3) == 3))
    checks += html_selftest_checks()
    checks += sales_selftest_checks(client)
    checks += dotenv_selftest_checks()
    checks += credential_selftest_checks()
    failed = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    print("selftest: PASS" if not failed else f"selftest: FAIL ({len(failed)})")
    return 0 if not failed else 1


SAMPLE_TSV = "\ufeff" + "\n".join("\t".join(r) for r in [
    ["Provider", "Provider Country", "SKU", "Developer", "Title", "Version",
     "Product Type Identifier", "Units", "Developer Proceeds", "Begin Date", "End Date",
     "Customer Currency", "Country Code", "Currency of Proceeds", "Apple Identifier",
     "Customer Price", "Promo Code", "Parent Identifier", "Subscription", "Period", "Category",
     "CMB", "Device", "Supported Platforms"],
    ["APPLE", "US", "APP-A", "Dev", "<script>alert(1)</script>", "1.0", "1", "2", "0.70",
     "12/05/2026", "12/05/2026", "USD", "US", "USD", "111", "0.99", " ", " ", " ", " ",
     "Lifestyle", "", "iPhone", "iOS"],
    ["APPLE", "US", '"APP-A"', "Dev", '"Title, with ""quotes"""', "1.0", ' "3F" ', "3", "0.00",
     "12/05/2026", "12/05/2026", "EUR", "<b>DE</b>", " ", "111", "0", " ", " ", " ", " ",
     "Lifestyle", "", "iPad", "iOS"],
    ["APPLE", "US", "APP-A", "Dev", "A", "1.0", "7T", "5", "0", "12/05/2026", "12/05/2026",
     "USD", "US", "USD", "111", "0", "", "", "", "", "", "", "iPhone", "iOS"],
    ["APPLE", "US", "PRO.MONTHLY", "Dev", "Pro", "", "IAY", "1", "4.20", "12/05/2026",
     "12/05/2026", "USD", "GB", "GBP", "999", "4.99", "", "APP-A", "New", "1 Month", "", "",
     "iPhone", "iOS"],
    ["APPLE", "US", "APP-A", "Dev", "odd", "1.0", "3T", "abc", "x", "12/05/2026", "12/05/2026",
     "USD", "US", "USD", "111", "0", "", "", "", "", "", "", "Desktop", "macOS"],
    ["APPLE", "US", "OTHER-APP", "Dev", "Other", "1.0", "1", "9", "0", "12/05/2026",
     "12/05/2026", "USD", "US", "USD", "222", "0", "", "", "", "", "", "", "iPhone", "iOS"],
    [], ["   "],
]) + "\n"


class _FakeSalesClient:
    """Stands in for Client.get_bytes in the selftest: date -> bytes or ApiError."""

    def __init__(self, answers: Dict[str, Any]):
        self.answers = answers

    def get_bytes(self, path: str, params: Optional[Json] = None, accept: str = "") -> bytes:
        answer = self.answers.get((params or {}).get("filter[reportDate]"),
                                  ApiError("GET /v1/salesReports: not found", 404,
                                           "There were no sales for the date specified."))
        if isinstance(answer, ApiError):
            raise answer
        return answer


def sales_selftest_checks(client: Client) -> List[Tuple[str, bool]]:
    """TSV parsing, product types, gzip limits, per-day outcomes, aggregation. Offline."""
    checks: List[Tuple[str, bool]] = []
    cats = {code: product_category(code)[0] for code in
            ("1", "1F", "1T", "F1", "3", "3F", "7", "7F", "7T", "F7", "IA1", "IAY", "3T", "")}
    checks.append(("sales: first-time codes", all(cats[c] == "downloads" for c in ("1", "1F", "1T", "F1"))))
    checks.append(("sales: redownload codes", cats["3"] == cats["3F"] == "redownloads"))
    checks.append(("sales: update codes", all(cats[c] == "updates" for c in ("7", "7F", "7T", "F7"))))
    checks.append(("sales: unknown code labelled", cats["3T"] == "other"
                   and product_category("3T")[1] == "other (code 3T)"
                   and product_category("")[1] == "other (code ?)"))
    checks.append(("sales: in-app purchase is other", cats["IA1"] == cats["IAY"] == "other"))

    rows = parse_sales_tsv(SAMPLE_TSV)
    checks.append(("sales: TSV rows parsed (blank lines skipped)", len(rows) == 6))
    checks.append(("sales: quoted cells unwrapped", rows[1]["sku"] == "APP-A"
                   and rows[1]["productType"] == "3F"))
    checks.append(("sales: bad numbers become 0", rows[4]["units"] == 0
                   and rows[4]["proceeds"] == 0))
    try:
        parse_sales_tsv("Provider\tTitle\nAPPLE\tx\n")
        checks.append(("sales: unexpected TSV refused", False))
    except ApiError:
        checks.append(("sales: unexpected TSV refused", True))

    blob = SAMPLE_TSV.encode()
    gz = gzip_bytes(blob)
    bomb = gzip_bytes(b"\0" * (MAX_REPORT_BYTES + 1024))
    checks.append(("gzip: round trip", gunzip_capped(gz) == blob))
    checks.append(("gzip: plain and empty bodies", gunzip_capped(b"a\tb") == b"a\tb"
                   and gunzip_capped(b"") == b""))
    for label, data in (("gzip: size cap enforced", bomb), ("gzip: corrupt body refused",
                                                             gz[:12] + b"garbage" * 4)):
        try:
            gunzip_capped(data)
            checks.append((label, False))
        except ApiError:
            checks.append((label, True))
    for label, call in (("get_bytes: POST refused", lambda: client._fetch("POST", API + "/v1/x",
                                                                          "application/a-gzip")),
                        ("get_bytes: odd Accept refused",
                         lambda: client.get_bytes("/v1/salesReports", None, "text/html"))):
        try:
            call()
            checks.append((label, False))
        except ValueError:
            checks.append((label, True))
    try:
        client.get_bytes("https://example.com/v1/salesReports")
        checks.append(("get_bytes: non-ASC URL refused", False))
    except ApiError:
        checks.append(("get_bytes: non-ASC URL refused", True))

    today = dt.date(2026, 12, 7)
    not_yet = ApiError("GET /v1/salesReports: not found", 404, "Report is not available yet. "
                       "Daily reports for the Americas are available by 5 am Pacific Time.")
    fake = _FakeSalesClient({"2026-12-06": not_yet, "2026-12-05": gz,
                             "2026-12-04": gzip_bytes(SAMPLE_TSV.splitlines()[0].encode())})
    sales = collect_sales(fake, "123", 4, today)  # type: ignore[arg-type]
    status = {s["date"]: s["status"] for s in sales["dayStatus"]}
    checks.append(("sales: day outcomes", status == {"2026-12-06": "missing",
                                                     "2026-12-05": "data",
                                                     "2026-12-04": "empty",
                                                     "2026-12-03": "empty"}))
    app_a = sales_for_app(sales, {"id": "111", "sku": "APP-A"})
    t = app_a["totals"]
    checks.append(("sales: totals per type", (t["downloads"], t["redownloads"], t["updates"],
                                              t["other"]) == (2, 3, 5, 1)))
    checks.append(("sales: other types listed",
                   [o["code"] for o in app_a["otherTypes"]] == ["3T", "IAY"]))
    checks.append(("sales: proceeds = units x per-unit proceeds",
                   app_a["proceeds"] == {"GBP": "4.20", "USD": "1.40"}))
    checks.append(("sales: countries and devices", app_a["countries"][0] == {"code": "US",
                                                                             "units": 7}
                   and {d["device"] for d in app_a["devices"]} == {"iPhone", "iPad", "Desktop"}))
    checks.append(("sales: coverage", app_a["daysPublished"] == 3
                   and app_a["missingDates"] == ["2026-12-06"]
                   and app_a["latestPublished"] == "2026-12-05" and app_a["daysWithRows"] == 1))
    by_sku = sales_for_app(sales, {"id": "000", "sku": "OTHER-APP"})
    checks.append(("sales: SKU fallback, other apps ignored", by_sku["totals"]["downloads"] == 9
                   and by_sku["totals"]["units"] == 9))
    zero = sales_for_app(sales, {"id": "333", "sku": "NONE"})
    checks.append(("sales: zero-row app flagged", not zero["hasRows"]
                   and zero["totals"]["units"] == 0 and len(zero["daily"]) == 4))
    denied = _FakeSalesClient({"2026-12-06": ApiError("GET /v1/salesReports: forbidden", 403)})
    sec = section(collect_sales, denied, "123", 2, today)
    checks.append(("sales: 403 becomes n/a", sec.get("status") == 403
                   and "no access to Sales and Trends" in sec.get("error", "")))
    report = {"generatedAt": "2026-12-07T12:00:00Z", "salesDays": 4,
              "apps": [{"app": {"name": "A", "bundleId": "a", "sku": "APP-A", "id": "111",
                                "primaryLocale": "en-US"}, "sales": app_a}]}
    for key in ("versions", "builds", "reviewSubmissions", "testflight", "testflightUsage",
                "purchases", "availability", "price", "ageRating"):
        report["apps"][0][key] = {"error": "skipped in selftest", "status": None}
    report["apps"][0]["customerReviews"] = None
    text, page = render_text(report), render_html(report)
    checks.append(("sales: text block rendered", "first-time downloads 2, redownloads 3" in text
                   and "Downloads, last 4 days: 5" in text))
    checks.append(("sales: hostile values escaped in HTML", "<b>DE</b>" not in page
                   and "&lt;b&gt;DE&lt;/b&gt;" in page and "alert(1)" not in page))
    return checks


def gzip_bytes(data: bytes) -> bytes:
    comp = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return comp.compress(data) + comp.flush()


def dotenv_selftest_checks() -> List[Tuple[str, bool]]:
    import tempfile
    checks: List[Tuple[str, bool]] = []
    parsed = parse_dotenv("# comment\n\nVENDOR_NUMBER=123\nA='x y'\nexport B=\"q#1\"\n"
                          "C=plain # note\nnot a line\n=nokey\n1BAD=x\n  D = spaced  \n")
    checks.append(("dotenv: comments, quotes, export", parsed == {
        "VENDOR_NUMBER": "123", "A": "x y", "B": "q#1", "C": "plain", "D": "spaced"}))
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, ".env")
        with open(path, "w", encoding="utf-8") as f:
            f.write("VENDOR_NUMBER=555\nOTHER=1\n")
        env = {"VENDOR_NUMBER": "777"}
        added = load_dotenv(path, env)
        checks.append(("dotenv: real environment not overridden", env["VENDOR_NUMBER"] == "777"
                       and env.get("OTHER") == "1" and added == ["OTHER"]))
        checks.append(("dotenv: missing file ignored",
                       load_dotenv(os.path.join(tmp, "nope"), {}) == []))
    checks.append(("vendor: CLI beats environment",
                   resolve_vendor("42", {"VENDOR_NUMBER": "7"}) == "42"))
    checks.append(("vendor: environment used", resolve_vendor(None, {"VENDOR_NUMBER": " 7 "}) == "7"))
    checks.append(("vendor: unset is None", resolve_vendor(None, {"VENDOR_NUMBER": ""}) is None))
    for bad in ("12a4", "１２", "-5", ""):
        try:
            resolve_vendor(bad, {})
            checks.append((f"vendor: {bad!r} refused", False))
        except SetupError as e:
            checks.append((f"vendor: {bad!r} refused", not bad or bad not in str(e)))
    return checks


def credential_selftest_checks() -> List[Tuple[str, bool]]:
    """Credential sources and precedence, missing and partial sets, validation and
    redaction, with throwaway keys only. No network."""
    import tempfile
    checks: List[Tuple[str, bool]] = []
    keys = [ec.generate_private_key(ec.SECP256R1()) for _ in range(2)]
    pems = [k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode() for k in keys]
    bodies = ["".join(p.strip().splitlines()[1:-1]) for p in pems]
    one_line = [p.strip().replace("\n", "\\n") for p in pems]  # the single-line .env form
    issuers = ["11111111-2222-3333-4444-555555555555", "fake-issuer-dotenv"]
    kids = ["FAKEKEYENV1", "FAKEKEYDOT2"]
    secrets = issuers + kids + bodies

    def pub(key: ec.EllipticCurvePrivateKey) -> bytes:
        return key.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)

    def same(creds: Tuple[str, str, ec.EllipticCurvePrivateKey], n: int) -> bool:
        return creds[0] == issuers[n] and creds[1] == kids[n] and pub(creds[2]) == pub(keys[n])

    def clean(msg: str) -> bool:
        return not any(s in msg for s in secrets) and "BEGIN" not in msg

    def setup_error(call: Callable[[], Any]) -> str:
        try:
            call()
        except SetupError as e:
            return str(e) or "?"
        return ""

    full_env = {"ASC_ISSUER_ID": issuers[0], "ASC_KEY_ID": kids[0], "ASC_PRIVATE_KEY": one_line[0]}

    # .env parsing of the private key.
    text = (f'ASC_ISSUER_ID="{issuers[1]}"\nASC_KEY_ID={kids[1]}\n'
            f'ASC_PRIVATE_KEY="{one_line[1]}"\n')
    parsed = parse_dotenv(text)
    checks.append(("creds: .env double-quoted \\n key expanded",
                   parsed.get("ASC_PRIVATE_KEY") == pems[1].strip()))
    single = parse_dotenv(f"ASC_PRIVATE_KEY='{one_line[1]}' # note\n")["ASC_PRIVATE_KEY"]
    checks.append(("creds: .env single-quoted key stays literal, loader accepts it",
                   "\\n" in single and pub(load_private_key(single)) == pub(keys[1])))
    multi = parse_dotenv(f'A=1\nASC_PRIVATE_KEY="{pems[1].strip()}"\nB=2\n')
    checks.append(("creds: .env multi-line quoted key", multi.get("ASC_PRIVATE_KEY")
                   == pems[1].strip() and multi.get("A") == "1" and multi.get("B") == "2"))
    checks.append(("creds: .env unterminated quote skipped",
                   parse_dotenv('A="open\nB=2\n') == {}))
    checks.append(("creds: real newlines and \\n escapes both load",
                   pub(load_private_key(pems[0])) == pub(load_private_key(one_line[0]))
                   == pub(keys[0])))

    # Precedence: environment > .env.
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, ".env")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        env = dict(full_env)
        load_dotenv(path, env)
        checks.append(("creds: environment beats .env",
                       same(resolve_credentials(env), 0)))
        env = {}
        load_dotenv(path, env)
        checks.append(("creds: .env used when environment is empty",
                       same(resolve_credentials(env), 1)))
        partial_env = {"ASC_ISSUER_ID": issuers[0]}
        load_dotenv(path, partial_env)
        checks.append(("creds: .env does not override a real variable",
                       partial_env["ASC_ISSUER_ID"] == issuers[0]
                       and partial_env["ASC_KEY_ID"] == kids[1]))

    # Missing and partial sets, validation: errors name variables, never values.
    for label, env in (("no variable", {}), ("blank variables", dict.fromkeys(CRED_VARS, "  "))):
        msg = setup_error(lambda: resolve_credentials(env))
        checks.append((f"creds: {label} lists all names and points to .env.example",
                       msg.startswith("no App Store Connect credentials")
                       and all(n in msg for n in CRED_VARS) and ".env.example" in msg))
    partial = {"ASC_KEY_ID": kids[0]}
    msg = setup_error(lambda: resolve_credentials(partial))
    checks.append(("creds: partial set names the missing variables", "ASC_ISSUER_ID" in msg
                   and "ASC_PRIVATE_KEY" in msg and "missing ASC_KEY_ID" not in msg
                   and clean(msg)))
    bad_cases = [
        ("bad key id", dict(full_env, ASC_KEY_ID=kids[0] + "-x"), "ASC_KEY_ID"),
        ("long key id", dict(full_env, ASC_KEY_ID="A" * 33), "ASC_KEY_ID"),
        ("issuer with space", dict(full_env, ASC_ISSUER_ID="a " + issuers[0]), "ASC_ISSUER_ID"),
        ("key body only", dict(full_env, ASC_PRIVATE_KEY=bodies[0]), "ASC_PRIVATE_KEY"),
        ("truncated key", dict(full_env, ASC_PRIVATE_KEY=one_line[0][:-40]), "ASC_PRIVATE_KEY"),
    ]
    for label, env, name in bad_cases:
        msg = setup_error(lambda: resolve_credentials(env))
        checks.append((f"creds: {label} refused, value not in message",
                       name in msg and clean(msg)))
    p384 = ec.generate_private_key(ec.SECP384R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    msg = setup_error(lambda: resolve_credentials(dict(full_env, ASC_PRIVATE_KEY=p384)))
    checks.append(("creds: non-P-256 key refused", "P-256" in msg and "BEGIN" not in msg))

    # Redaction: client repr and every output format.
    creds = resolve_credentials(full_env)
    client = Client(*creds)
    report = sample_report()
    outputs = [repr(client), str(client), repr(creds[2]), json.dumps(report),
               render_text(report), render_html(report)]
    checks.append(("creds: no credential in repr, JSON, text or HTML",
                   all(clean(o) for o in outputs)))
    return checks


# --- HTML output -------------------------------------------------------------------------------


def write_html(report: Json, path: str) -> List[str]:
    """Writes the HTML report. path "" means OUTPUT_DIR/asc-report-<local time>.html plus a
    copy at OUTPUT_DIR/latest.html. Returns the written paths."""
    page = render_html(report)
    if path:
        targets = [os.path.abspath(path)]
    else:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        targets = [os.path.join(OUTPUT_DIR, f"asc-report-{stamp}.html")]
    os.makedirs(os.path.dirname(targets[0]), exist_ok=True)
    with open(targets[0], "w", encoding="utf-8") as f:
        f.write(page)
    if not path:
        latest = os.path.join(OUTPUT_DIR, "latest.html")
        shutil.copyfile(targets[0], latest + ".tmp")
        os.replace(latest + ".tmp", latest)  # never leave a half-written latest.html
        targets.append(latest)
    return targets


# --- main --------------------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    load_dotenv()
    vendor = None if args.no_sales else resolve_vendor(args.vendor_number, os.environ)
    client = Client(*resolve_credentials(os.environ))
    os.environ.pop("ASC_PRIVATE_KEY", None)  # the parsed key lives only inside the client now
    try:
        apps = list_apps(client)
    except ApiError as e:
        if e.status == 401:
            raise SetupError("App Store Connect rejected the key (HTTP 401): check that the "
                             "issuer ID and key ID (ASC_ISSUER_ID, ASC_KEY_ID) match the "
                             "key and the key is not revoked") from None
        raise
    if args.bundle_id:
        wanted = set(args.bundle_id)
        found = {(a.get("attributes") or {}).get("bundleId") for a in apps}
        for missing in sorted(wanted - found):
            print(f"asc_report: no app with bundle ID {missing}", file=sys.stderr)
        apps = [a for a in apps if (a.get("attributes") or {}).get("bundleId") in wanted]
        if not apps:
            return 1
    apps.sort(key=lambda a: ((a.get("attributes") or {}).get("name") or "").lower())
    sales: Optional[Json] = None
    if not args.no_sales:
        sales = (section(collect_sales, client, vendor, args.sales_days, pacific_today())
                 if vendor else {"error": NO_VENDOR, "status": None})
    report = {"generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "salesDays": None if args.no_sales else args.sales_days,
              "apps": [collect_app(client, a, not args.no_reviews, sales) for a in apps]}
    if args.html is not None:
        for written in write_html(report, args.html):
            print(f"asc_report: wrote {written}", file=sys.stderr)
        if not (args.json or args.out):
            return 0  # --html alone: no text report on stdout
    output = json.dumps(report, indent=2) + "\n" if args.json else render_text(report)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(output)
        print(f"asc_report: wrote {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(output)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only App Store Connect report for all apps.")
    parser.add_argument("--bundle-id", action="append", metavar="ID",
                        help="limit to this bundle ID (repeatable)")
    parser.add_argument("--json", action="store_true", help="print the collected data as JSON")
    parser.add_argument("--out", metavar="FILE", help="write the output to FILE")
    parser.add_argument("--html", nargs="?", const="", default=None, metavar="FILE",
                        help="write an HTML dashboard to FILE; without FILE to "
                             "output/asc-report-YYYYMMDD-HHMMSS.html and output/latest.html. "
                             "Alone it prints nothing on stdout; add --json or --out for those")
    parser.add_argument("--no-reviews", action="store_true", help="skip customer reviews")
    parser.add_argument("--no-sales", action="store_true",
                        help="skip the Sales and Trends reports (sales and downloads)")
    parser.add_argument("--sales-days", type=int, default=SALES_DAYS_DEFAULT, metavar="N",
                        help=f"daily sales reports to read, ending yesterday in US Pacific time "
                             f"(default {SALES_DAYS_DEFAULT}, max {SALES_DAYS_MAX})")
    parser.add_argument("--vendor-number", metavar="N",
                        help="Sales and Trends vendor number (default: VENDOR_NUMBER from the "
                             "environment, then from .env next to the script)")
    parser.add_argument("--selftest", action="store_true",
                        help="check JWT signing with a throwaway key (no network)")
    args = parser.parse_args()
    if not 1 <= args.sales_days <= SALES_DAYS_MAX:
        parser.error(f"--sales-days must be between 1 and {SALES_DAYS_MAX}")
    try:
        return selftest() if args.selftest else run(args)
    except SetupError as e:
        print(f"asc_report: {e}", file=sys.stderr)
        return 2
    except ApiError as e:
        print(f"asc_report: {e.short()}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("asc_report: interrupted", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"asc_report: {e.strerror or e} ({getattr(e, 'filename', '') or ''})",
              file=sys.stderr)
        return 1
    except Exception as e:  # one line, no traceback (tracebacks could expose local state)
        print(f"asc_report: unexpected error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
