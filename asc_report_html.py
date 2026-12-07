"""asc_report_html.py -- self-contained HTML dashboard for the App Store Connect report.

render_html(report) turns the dict built by asc_report.py (see collect_app) into one HTML
page: inline CSS, inline SVG charts and icons, a tiny optional theme-toggle script, no
external requests. Every value that comes from the report is HTML-escaped; review titles
are untrusted user input.

Checks ("Attention") are derived only from the collected data. Nothing here talks to the
network, reads credentials or imports asc_report (so it needs only the standard library).

sample_report() and selftest_checks() back the HTML part of `asc_report.py --selftest`.
"""

from __future__ import annotations

import datetime as dt
import html
import math
import re
import zlib
from html.parser import HTMLParser
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

Json = Dict[str, Any]

TOTAL_TERRITORIES = 175  # fallback when the report has no territoriesKnown
STUCK_DAYS = 14  # a version in PREPARE_FOR_SUBMISSION for this long gets a warning
LOW_RATING = 3.0  # average below this gets a warning
USAGE_DAYS = 30  # TestFlight tester usage period requested by asc_report.py (P30D)
SALES_STALE_DAYS = 4  # newest published daily sales report older than this gets a warning
SALES_CATS = (("downloads", "First-time downloads", "dl"), ("redownloads", "Redownloads", "re"),
              ("updates", "Updates", "up"), ("other", "Other", "ot"))

LEVELS = ("problem", "warn", "info", "ok")  # severity order, most severe first
LEVEL_LABEL = {"problem": "Problem", "warn": "Warning", "info": "Info", "ok": "OK"}
LEVEL_COUNT = {"problem": ("problem", "problems"), "warn": ("warning", "warnings"),
               "info": ("info", "info"), "ok": ("ok", "ok")}
PLATFORM_LABEL = {"IOS": "iOS", "MAC_OS": "macOS", "TV_OS": "tvOS", "VISION_OS": "visionOS"}
LEVEL_ICON = {"problem": "x", "warn": "alert", "info": "info", "ok": "check", "neutral": "dot"}

# appStoreState groups.
REVIEW_STATES = {"WAITING_FOR_REVIEW", "IN_REVIEW", "READY_FOR_REVIEW",
                 "PENDING_DEVELOPER_RELEASE", "PENDING_APPLE_RELEASE",
                 "PROCESSING_FOR_APP_STORE", "ACCEPTED"}
REJECTED_STATES = {"REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
# reviewSubmission states that mean "Apple has it".
SUBMISSION_REVIEW_STATES = {"WAITING_FOR_REVIEW", "IN_REVIEW"}
# Legacy ageRatingOverride -> the matching ageRatingOverrideV2 value.
AGE_OVERRIDE_V2 = {"NONE": "NONE", "SEVENTEEN_PLUS": "EIGHTEEN_PLUS", "UNRATED": "UNRATED"}
AGE_LABEL = {"FOUR_PLUS": "4+", "NINE_PLUS": "9+", "TWELVE_PLUS": "12+", "THIRTEEN_PLUS": "13+",
             "SIXTEEN_PLUS": "16+", "SEVENTEEN_PLUS": "17+", "EIGHTEEN_PLUS": "18+",
             "NONE": "None", "UNRATED": "Unrated"}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class Check(NamedTuple):
    level: str  # one of LEVELS
    title: str
    detail: str


class Status(NamedTuple):
    label: str  # LIVE / IN REVIEW / IN PREPARATION / NO VERSION / STATUS N/A
    level: str  # ok / info / warn / neutral
    note: str  # one short line under the badge


# --- small formatting helpers ------------------------------------------------------------------


def esc(value: Any) -> str:
    """HTML-escapes any value (quotes included). Use for every report-derived string."""
    return html.escape("" if value is None else str(value), quote=True)


def fmt(value: Any) -> str:
    """Display form of a scalar: None -> em dash, bools -> yes/no."""
    if value is None:
        return "\u2014"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def human(enum: Optional[str]) -> str:
    """READY_FOR_SALE -> 'Ready for sale'."""
    if not enum:
        return "\u2014"
    text = str(enum).replace("_", " ").lower()
    return text[:1].upper() + text[1:]


def parse_date(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def fmt_day(value: Optional[dt.datetime], year: bool = True) -> str:
    if value is None:
        return "\u2014"
    local = value.astimezone()
    text = f"{MONTHS[local.month - 1]} {local.day}"
    return f"{text}, {local.year}" if year else text


def fmt_when(value: Optional[str]) -> str:
    """ISO timestamp -> 'Dec 6, 2026 01:36' in local time (or the raw value if unparsable)."""
    parsed = parse_date(value)
    if parsed is None:
        return fmt(value)
    return f"{fmt_day(parsed)} {parsed.astimezone():%H:%M}"


def fmt_iso_day(value: Optional[str], year: bool = True) -> str:
    """'2026-12-05' -> 'Dec 5, 2026' (a calendar date, no timezone shift)."""
    try:
        day = dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return fmt(value)
    text = f"{MONTHS[day.month - 1]} {day.day}"
    return f"{text}, {day.year}" if year else text


def plural(n: int, word: str, many: Optional[str] = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def usable(sec: Any) -> bool:
    """True if a section holds data (not skipped, not an n/a error marker)."""
    return isinstance(sec, dict) and "error" not in sec


def na_reason(sec: Json) -> str:
    status = sec.get("status")
    return f"{sec.get('error')}, HTTP {status}" if status else str(sec.get("error"))


def slug(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(text or ""))[:40] or "x"


def hue(text: Any) -> int:
    """Stable 0-359 hue for the app icon tile."""
    return zlib.crc32(str(text or "").encode()) % 360


def initials(name: Any) -> str:
    words = [w for w in re.split(r"\s+", str(name or "")) if w and w[0].isalnum()]
    return "".join(w[0] for w in words[:2]).upper() or "?"


def format_price(price: Any) -> str:
    if not usable(price):
        return "price n/a"
    usa = price.get("usa")
    if not usa:
        return "no USA price"
    try:
        amount = float(usa.get("customerPrice"))
    except (TypeError, ValueError):
        return fmt(usa.get("customerPrice"))
    return "Free" if amount == 0 else f"{amount:.2f} {fmt(usa.get('currency'))}"


def level_count(level: str, n: int) -> str:
    one, many = LEVEL_COUNT[level]
    return f"{n} {one if n == 1 else many}"


def platform_label(value: Optional[str]) -> str:
    return PLATFORM_LABEL.get(value or "", human(value))


def age_label(value: Optional[str]) -> str:
    return AGE_LABEL.get(value or "", human(value))


# --- components --------------------------------------------------------------------------------


def icon(name: str, cls: str = "") -> str:
    """Decorative icon from the inline sprite (hidden from assistive tech)."""
    return (f'<svg class="icon {cls}" aria-hidden="true" focusable="false">'
            f'<use href="#i-{name}"></use></svg>')


def chip(text: Any, level: str = "neutral", title: Optional[str] = None,
         with_icon: bool = False) -> str:
    """Small rounded label. Level colours are always paired with text (and optionally an icon)."""
    title_attr = f' title="{esc(title)}"' if title else ""
    ico = icon(LEVEL_ICON.get(level, "dot")) if with_icon else ""
    return f'<span class="chip lvl-{level}"{title_attr}>{ico}{esc(text)}</span>'


def status_badge(status: Status, big: bool = True) -> str:
    cls = "badge badge-big" if big else "badge"
    return (f'<span class="{cls} lvl-{status.level}">{icon(LEVEL_ICON.get(status.level, "dot"))}'
            f'{esc(status.label)}</span>')


def kv(label: str, value_html: str, mono: bool = False) -> str:
    cls = ' class="mono"' if mono else ""
    return f"<div><dt>{esc(label)}</dt><dd{cls}>{value_html}</dd></div>"


def stat(label: str, value: Any, sub: str = "") -> str:
    sub_html = f'<span class="stat-sub">{esc(sub)}</span>' if sub else ""
    return (f'<div class="stat"><span class="stat-value num">{esc(value)}</span>'
            f'<span class="stat-label">{esc(label)}</span>{sub_html}</div>')


def muted(text: str, ico: str = "dot") -> str:
    return f'<p class="empty">{icon(ico)}<span>{esc(text)}</span></p>'


def na_block(sec: Optional[Json], skipped: str = "skipped") -> str:
    """Muted state for an n/a or skipped section."""
    if sec is None:
        return muted(skipped, "minus")
    return muted(f"Not available ({na_reason(sec)})", "minus")


def panel(uid: str, title: str, ico: str, body: str, wide: bool = False, aside: str = "") -> str:
    cls = "panel wide" if wide else "panel"
    aside_html = f'<span class="panel-aside">{aside}</span>' if aside else ""
    return (f'<section class="{cls}" aria-labelledby="{uid}"><div class="panel-head">'
            f'<h3 id="{uid}">{icon(ico, "panel-icon")}{esc(title)}</h3>{aside_html}</div>'
            f'<div class="panel-body">{body}</div></section>')


def table(headers: List[str], rows: List[List[str]], caption: str, num_cols: Tuple[int, ...] = ()
          ) -> str:
    """Rows hold ready-made (already escaped) cell HTML."""
    head = "".join(f'<th scope="col"{" class=num" if i in num_cols else ""}>{esc(h)}</th>'
                   for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f'<td{" class=num" if i in num_cols else ""}>{c}</td>'
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    return (f'<div class="table-wrap"><table><caption class="sr-only">{esc(caption)}</caption>'
            f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>")


# --- derived status and checks -----------------------------------------------------------------


def split_versions(d: Json) -> Tuple[List[Json], List[Json]]:
    sec = d.get("versions")
    if not usable(sec):
        return [], []
    vs = sec.get("versions") or []
    return ([v for v in vs if v.get("flag") == "live"],
            [v for v in vs if v.get("flag") == "in preparation/review"])


def app_status(d: Json) -> Status:
    """LIVE / IN REVIEW / IN PREPARATION / NO VERSION, from versions and review submissions."""
    if not usable(d.get("versions")):
        return Status("STATUS N/A", "neutral", "versions not available")
    live, editable = split_versions(d)
    subs = d.get("reviewSubmissions")
    latest_sub = (subs.get("latest") or {}) if usable(subs) else {}
    in_review = (any(v.get("appStoreState") in REVIEW_STATES for v in editable)
                 or latest_sub.get("state") in SUBMISSION_REVIEW_STATES)
    pending = ", ".join(f"{fmt(v.get('versionString'))} {human(v.get('appStoreState')).lower()}"
                        for v in editable)
    if live:
        note = f"{fmt(live[0].get('versionString'))} on the App Store"
        if editable:
            note += f"; next {pending}"
        return Status("LIVE", "ok", note)
    if in_review:
        return Status("IN REVIEW", "info", pending or f"submission {human(latest_sub.get('state'))}")
    if editable:
        return Status("IN PREPARATION", "warn", pending)
    return Status("NO VERSION", "neutral", "no live or editable version")


def total_testers(d: Json) -> Optional[int]:
    tf = d.get("testflight")
    if not usable(tf):
        return None
    return sum(g.get("testers") or 0 for g in tf.get("groups") or [])


def derive_checks(d: Json, now: dt.datetime) -> List[Check]:
    """Plain-English checks from the collected data only, sorted most severe first."""
    out: List[Check] = []
    unavailable: Dict[str, List[str]] = {}  # reason -> section labels, in report order
    for key, label in (("versions", "versions"), ("builds", "builds"),
                       ("reviewSubmissions", "review submissions"), ("testflight", "TestFlight"),
                       ("customerReviews", "customer reviews"), ("purchases", "in-app purchases"),
                       ("availability", "availability"), ("price", "price"),
                       ("ageRating", "age rating"), ("testflightUsage", "TestFlight activity"),
                       ("sales", "sales and downloads")):
        sec = d.get(key)
        if isinstance(sec, dict) and "error" in sec:
            unavailable.setdefault(na_reason(sec), []).append(label)
    if unavailable:
        n = sum(len(v) for v in unavailable.values())
        out.append(Check("info", f"{plural(n, 'section')} not available",
                         "Could not read " + "; ".join(f"{', '.join(labels)} ({reason})"
                                                       for reason, labels in unavailable.items())
                         + ". Checks that need them were skipped."))

    live, editable = split_versions(d)
    versions_ok = usable(d.get("versions"))
    if versions_ok:
        if live:
            out.append(Check("ok", f"Live: version {fmt(live[0].get('versionString'))}",
                             "A version is ready for sale on the App Store."))
        elif editable:
            out.append(Check("warn", "No live version",
                             "No version is ready for sale yet, so customers cannot download "
                             "the app."))
        else:
            out.append(Check("warn", "No App Store version",
                             "There is no live and no editable version for this app."))
        for v in editable:
            name, state = fmt(v.get("versionString")), v.get("appStoreState")
            created = parse_date(v.get("createdDate"))
            age = (now - created).days if created else None
            if state in REJECTED_STATES:
                out.append(Check("problem", f"Version {name} rejected ({human(state)})",
                                 "Apple did not accept this version; fix the issues and resubmit."))
            elif state in REVIEW_STATES:
                out.append(Check("info", f"Version {name}: {human(state)}",
                                 "The version is with App Review or waiting for release."))
            elif state == "PREPARE_FOR_SUBMISSION" and age is not None and age >= STUCK_DAYS:
                out.append(Check("warn", f"Version {name} in preparation for {age} days",
                                 f"Created {fmt_day(created)} and not submitted for review yet."))
            else:
                since = f", created {plural(age, 'day')} ago" if age is not None else ""
                out.append(Check("info", f"Version {name}: {human(state)}",
                                 f"Editable version{since}."))

    builds = d.get("builds")
    if usable(builds):
        bs = builds.get("builds") or []
        if not bs:
            out.append(Check("warn", "No builds uploaded",
                             "Upload a build before a version can be submitted or tested."))
        else:
            latest = bs[0]
            num, ps = fmt(latest.get("version")), latest.get("processingState")
            if ps == "VALID":
                out.append(Check("ok", f"Latest build {num} is valid",
                                 "The newest upload finished processing."))
            elif ps == "PROCESSING":
                out.append(Check("info", f"Latest build {num} is still processing",
                                 "Apple is still processing the newest upload."))
            else:
                out.append(Check("problem", f"Latest build {num}: {human(ps)}",
                                 "The newest upload did not pass processing and cannot be used."))
            expired = [fmt(b.get("version")) for b in bs if b.get("expired")]
            if expired:
                out.append(Check("warn", f"{plural(len(expired), 'expired build')}",
                                 f"Build {', '.join(expired)} of the latest {len(bs)} expired; "
                                 "testers can no longer install them."))
            else:
                out.append(Check("ok", "No expired builds",
                                 f"None of the latest {len(bs)} builds has expired."))
            by_id = {b.get("id"): b for b in bs}
            for att in builds.get("attached") or []:
                ver = fmt(att.get("versionString"))
                if not att.get("build"):
                    out.append(Check("problem", f"No build attached to {ver}",
                                     "Select a build for this version before submitting it."))
                    continue
                attached_build = by_id.get(att.get("buildId")) or {}
                if attached_build.get("expired"):
                    out.append(Check("problem", f"Attached build {fmt(att['build'])} expired",
                                     f"Version {ver} uses an expired build; attach a newer one."))
                if att.get("processingState") not in (None, "VALID"):
                    out.append(Check("problem", f"Attached build {fmt(att['build'])}: "
                                     f"{human(att.get('processingState'))}",
                                     f"Version {ver} uses a build that is not valid."))
                if att.get("buildId") == latest.get("id"):
                    out.append(Check("ok", f"Latest build attached to {ver}",
                                     f"Build {num} is the build of version {ver}."))
                elif latest.get("marketingVersion") == att.get("versionString"):
                    out.append(Check("warn", f"Latest build not attached to {ver}",
                                     f"Version {ver} uses build {fmt(att['build'])}, but build "
                                     f"{num} is newer."))
                else:
                    out.append(Check("info", f"Newest build is for {fmt(latest.get('marketingVersion'))}",
                                     f"Version {ver} uses build {fmt(att['build'])}; build {num} "
                                     "belongs to another version."))
            known = {v.get("versionString") for v in (d.get("versions") or {}).get("versions") or []}
            mv = latest.get("marketingVersion")
            if versions_ok and not builds.get("attached") and mv and mv not in known:
                out.append(Check("info", f"Build {num} ({fmt(mv)}) has no App Store version",
                                 f"Create version {fmt(mv)} in App Store Connect to submit "
                                 "this build."))
            if latest.get("internalBuildState") == "MISSING_EXPORT_COMPLIANCE":
                out.append(Check("warn", f"Build {num} is missing export compliance",
                                 "Testers cannot install it until the encryption questions are "
                                 "answered."))

    tf = d.get("testflight")
    if usable(tf):
        groups = tf.get("groups") or []
        testers = total_testers(d) or 0
        if not groups:
            out.append(Check("warn", "No TestFlight groups", "Nobody can test builds yet."))
        elif testers == 0:
            out.append(Check("warn", "No TestFlight testers",
                             f"{plural(len(groups), 'group')} but no testers in any of them."))
        else:
            out.append(Check("ok", f"{plural(testers, 'TestFlight tester')}",
                             f"Across {plural(len(groups), 'group')} (a tester in two groups "
                             "counts twice)."))
        latest = ((builds or {}).get("builds") or [{}])[0] if usable(builds) else {}
        ext_state = latest.get("externalBuildState")
        if groups and not any(not g.get("internal") for g in groups):
            out.append(Check("info", "External testing not set up",
                             "There are only internal groups; external state of the latest "
                             f"build: {human(ext_state)}."))
        elif groups and ext_state:
            if ext_state in ("IN_BETA_TESTING", "BETA_APPROVED"):
                out.append(Check("ok", "Latest build available to external testers",
                                 f"External state: {human(ext_state)}."))
            elif ext_state in ("WAITING_FOR_BETA_REVIEW", "IN_BETA_REVIEW"):
                out.append(Check("info", "Latest build in beta review",
                                 f"External state: {human(ext_state)}."))
            elif ext_state == "BETA_REJECTED":
                out.append(Check("problem", "Latest build rejected in beta review",
                                 "External testers cannot get this build."))
            else:
                out.append(Check("warn", "Latest build not submitted to external testers",
                                 f"External state: {human(ext_state)}."))

    subs = d.get("reviewSubmissions")
    if usable(subs):
        state = (subs.get("latest") or {}).get("state")
        if not subs.get("count"):
            out.append(Check("info", "No review submissions yet",
                             "Nothing has been sent to App Review."))
        elif state == "UNRESOLVED_ISSUES":
            out.append(Check("problem", "Review submission has unresolved issues",
                             "App Review reported issues that still need an answer."))
        elif state in SUBMISSION_REVIEW_STATES:
            out.append(Check("info", f"Review submission {human(state).lower()}",
                             "App Review has the latest submission."))
        elif state == "COMPLETE":
            out.append(Check("ok", "Last review submission complete",
                             f"{plural(subs['count'], 'submission')} in total."))
        else:
            out.append(Check("info", f"Latest review submission: {human(state)}",
                             f"{plural(subs['count'], 'submission')} in total."))

    reviews = d.get("customerReviews")
    if usable(reviews) and reviews.get("average") is not None:
        avg = reviews["average"]
        if avg < LOW_RATING:
            out.append(Check("warn", f"Low average rating ({avg:.1f})",
                             f"Average of {plural(reviews.get('seen') or 0, 'review')} is below "
                             f"{LOW_RATING:.0f} stars."))
        else:
            out.append(Check("ok", f"Average rating {avg:.1f}",
                             f"From {plural(reviews.get('seen') or 0, 'review')}."))

    avail = d.get("availability")
    if usable(avail):
        n = len(avail.get("territories") or [])
        total = avail.get("territoriesKnown") or TOTAL_TERRITORIES
        if n == 0:
            out.append(Check("warn", "Not available in any territory",
                             "Customers cannot download the app anywhere."))
        else:
            out.append(Check("info", f"Available in {n} of {total} territories",
                             "This reflects the chosen availability; it is not an error."))

    age = d.get("ageRating")
    if usable(age):
        if age.get("appInfo", True) is None:
            out.append(Check("warn", "No app info", "The app has no appInfo record."))
        else:
            legacy, v2 = age.get("ageRatingOverride"), age.get("ageRatingOverrideV2")
            if legacy and v2 and AGE_OVERRIDE_V2.get(legacy, legacy) != v2:
                out.append(Check("warn", "Age rating overrides disagree",
                                 f"Legacy override {age_label(legacy)} does not match the v2 "
                                 f"override {age_label(v2)}."))
            elif legacy or v2:
                out.append(Check("ok", "Age rating overrides consistent",
                                 f"Legacy {age_label(legacy)} matches v2 {age_label(v2)}."))
    out += sales_checks(d)
    out += testflight_usage_checks(d)
    order = {lvl: i for i, lvl in enumerate(LEVELS)}
    return sorted(out, key=lambda c: order[c.level])


def days_between(a: Optional[str], b: Optional[str]) -> Optional[int]:
    """b - a in days for two ISO dates (YYYY-MM-DD), None if either is unusable."""
    try:
        return (dt.date.fromisoformat(str(b)[:10]) - dt.date.fromisoformat(str(a)[:10])).days
    except ValueError:
        return None


def sales_checks(d: Json) -> List[Check]:
    sec = d.get("sales")
    if not usable(sec):
        return []
    out: List[Check] = []
    n, t = sec.get("days") or 0, sec.get("totals") or {}
    published = f"{sec.get('daysPublished', 0)} of {n} daily reports published"
    if not sec.get("hasRows"):
        out.append(Check("info", f"No downloads in the last {n} days",
                         f"The Sales and Trends reports have no rows for this app between "
                         f"{fmt_iso_day(sec.get('from'))} and {fmt_iso_day(sec.get('to'))} "
                         f"({published})."))
    else:
        dl = (t.get("downloads") or 0) + (t.get("redownloads") or 0)
        detail = (f"{t.get('downloads', 0)} first-time, {t.get('redownloads', 0)} redownloads, "
                  f"{t.get('updates', 0)} updates, {t.get('other', 0)} other units ({published}).")
        out.append(Check("ok" if dl else "info", f"{plural(dl, 'download')} in the last {n} days",
                         detail))
    latest = sec.get("latestPublished")
    age = days_between(latest, sec.get("asOf"))
    if latest is None:
        out.append(Check("warn", f"No sales report published in the last {n} days",
                         "Apple returned no daily report for any day in the range."))
    elif age is not None and age > SALES_STALE_DAYS:
        out.append(Check("warn", f"Latest sales report is {plural(age, 'day')} old",
                         f"The newest published daily report is for {fmt_iso_day(latest)}; "
                         "Apple usually publishes the previous day by 5 am Pacific Time."))
    return out


def testflight_usage_checks(d: Json) -> List[Check]:
    sec = d.get("testflightUsage")
    if not usable(sec):
        return []
    if not sec.get("hasData"):
        return [Check("info", "No TestFlight activity data",
                      "Apple returned no tester or build usage metrics for this app.")]
    builds = [b for b in sec.get("builds") or [] if "installs" in b]
    latest = (sec.get("builds") or [{}])[0]
    out: List[Check] = []
    if "installs" in latest:
        crashes = latest.get("crashes") or 0
        window = f"{fmt_iso_day(latest.get('start'))} to {fmt_iso_day(latest.get('end'))}"
        if crashes > 0:
            out.append(Check("warn", f"Latest build {fmt(latest.get('version'))}: "
                             f"{plural(crashes, 'TestFlight crash', 'TestFlight crashes')}",
                             f"Crashes reported by testers between {window}."))
        else:
            out.append(Check("ok", f"No TestFlight crashes on build {fmt(latest.get('version'))}",
                             f"{plural(latest.get('installs') or 0, 'install')}, "
                             f"{plural(latest.get('sessions') or 0, 'session')} between {window}."))
    elif builds:
        reason = (f"Could not read its metrics ({latest['error']})." if latest.get("error")
                  else "Apple returned no TestFlight metrics for the newest build.")
        out.append(Check("info", "No usage data for the latest build", reason))
    return out


def count_levels(checks: List[Check]) -> Dict[str, int]:
    return {lvl: sum(1 for c in checks if c.level == lvl) for lvl in LEVELS}


# --- charts ------------------------------------------------------------------------------------


def build_state_level(state: Optional[str]) -> str:
    if state == "VALID":
        return "ok"
    if state == "PROCESSING":
        return "info"
    if state in ("FAILED", "INVALID"):
        return "problem"
    return "neutral"


def builds_chart(builds: List[Json], uid: str) -> str:
    """SVG upload timeline: x = upload time, pills in lanes so labels do not overlap."""
    pts = sorted(((parse_date(b.get("uploadedDate")), b) for b in builds
                  if parse_date(b.get("uploadedDate"))), key=lambda p: p[0])
    if not pts:
        return ""
    width, pad, lane_h, max_lanes = 1000, 34, 34, 5
    t0, t1 = pts[0][0], pts[-1][0]
    span = (t1 - t0).total_seconds()

    def x_of(t: dt.datetime) -> float:
        if span <= 0:
            return width / 2
        return pad + (width - 2 * pad) * (t - t0).total_seconds() / span

    lanes: List[float] = []
    placed = []
    for t, b in pts:
        label = fmt(b.get("version")) + (" \u2715" if b.get("expired") else "")
        w = max(30.0, 8.0 * len(label) + 18)
        true_x = x_of(t)
        x = min(max(true_x, w / 2 + 2), width - w / 2 - 2)
        lane = next((i for i, end in enumerate(lanes) if end + 6 <= x - w / 2), None)
        if lane is None:
            if len(lanes) < max_lanes:
                lanes.append(float("-inf"))
                lane = len(lanes) - 1
            else:  # all lanes busy: shift the pill right of the lane that frees up first
                lane = min(range(len(lanes)), key=lambda i: lanes[i])
                x = min(lanes[lane] + 6 + w / 2, width - w / 2 - 2)
        lanes[lane] = x + w / 2
        placed.append((x, true_x, lane, w, label, b, t))
    axis_y = 12 + len(lanes) * lane_h + 10
    height = axis_y + 30
    stems, parts = [], []  # stems first so no stem crosses a pill drawn later
    for x, true_x, lane, w, label, b, t in placed:
        level = build_state_level(b.get("processingState"))
        cy = axis_y - 14 - lane * lane_h - 12
        classes = f"pill lvl-{level}" + (" expired" if b.get("expired") else "") \
            + (" attached" if b.get("attachedTo") else "")
        tip = (f"Build {fmt(b.get('version'))} ({fmt(b.get('marketingVersion'))}), "
               f"{human(b.get('processingState'))}, uploaded {fmt_when(b.get('uploadedDate'))}"
               + (", expired" if b.get("expired") else "")
               + (f", attached to {fmt(b.get('attachedTo'))}" if b.get("attachedTo") else ""))
        ring = (f'<rect class="ring" x="{x - w / 2 - 4:.1f}" y="{cy - 4:.1f}" width="{w + 8:.1f}" '
                f'height="32" rx="16"></rect>' if b.get("attachedTo") else "")
        stems.append(f'<line class="stem" x1="{x:.1f}" y1="{cy + 24:.1f}" x2="{true_x:.1f}" '
                     f'y2="{axis_y}"></line>')
        box = f'x="{x - w / 2:.1f}" y="{cy:.1f}" width="{w:.1f}" height="24" rx="12"'
        parts.append(
            f'<g class="{classes}"><title>{esc(tip)}</title>'
            f'{ring}<rect class="base" {box}></rect><rect {box}></rect><text x="{x:.1f}" y="{cy + 16.5:.1f}" text-anchor="middle">{esc(label)}</text>'
            f'<circle class="tick-dot" cx="{true_x:.1f}" cy="{axis_y}" r="3"></circle></g>')
    ticks = []
    n_ticks = 1 if span <= 0 else 5
    last_label = None
    for i in range(n_ticks):
        t = t0 + dt.timedelta(seconds=span * i / max(n_ticks - 1, 1))
        label = fmt_day(t, year=False) if span >= 86400 or span <= 0 else \
            f"{t.astimezone():%H:%M}"
        if label == last_label:
            continue
        last_label = label
        anchor = "start" if i == 0 and n_ticks > 1 else ("end" if i == n_ticks - 1 and n_ticks > 1
                                                         else "middle")
        ticks.append(f'<text class="axis-label" x="{x_of(t):.1f}" y="{axis_y + 22}" '
                     f'text-anchor="{anchor}">{esc(label)}</text>')
    attached = [fmt(b.get("version")) for b in builds if b.get("attachedTo")]
    desc = (f"{plural(len(pts), 'build')} uploaded between {fmt_when(pts[0][1].get('uploadedDate'))}"
            f" and {fmt_when(pts[-1][1].get('uploadedDate'))}."
            + (f" Attached: build {', '.join(attached)}." if attached else " No build attached.")
            + f" Expired: {sum(1 for b in builds if b.get('expired'))}.")
    return (f'<div class="chart-scroll"><svg class="chart" viewBox="0 0 {width} {height}" '
            f'role="img" aria-labelledby="{uid}-t {uid}-d" preserveAspectRatio="xMidYMid meet">'
            f'<title id="{uid}-t">Upload timeline of the latest builds</title>'
            f'<desc id="{uid}-d">{esc(desc)}</desc>'
            f'<line class="axis" x1="{pad / 2}" y1="{axis_y}" x2="{width - pad / 2}" '
            f'y2="{axis_y}"></line>{"".join(ticks)}{"".join(stems)}{"".join(parts)}</svg></div>')


def chart_legend() -> str:
    items = [("lvl-ok", "Valid"), ("lvl-info", "Processing"), ("lvl-problem", "Failed / invalid"),
             ("attached", "Attached to editable version"), ("expired", "\u2715 Expired")]
    return ('<ul class="legend" aria-label="Chart legend">'
            + "".join(f'<li><span class="swatch {c}" aria-hidden="true"></span>{esc(t)}</li>'
                      for c, t in items) + "</ul>")


def rating_bars(stars: Json) -> str:
    """Horizontal 5..1 star distribution (HTML bars, one accessible label for the whole chart)."""
    counts = [(n, int(stars.get(str(n)) or 0)) for n in range(5, 0, -1)]
    top = max([c for _, c in counts] + [1])
    label = "Rating distribution: " + ", ".join(f"{n} stars {c}" for n, c in counts)
    rows = "".join(
        f'<div class="bar-row"><span class="bar-label num">{n}{icon("star", "star-sm")}</span>'
        f'<span class="bar-track"><span class="bar-fill s{n}" style="width:{100 * c / top:.1f}%">'
        f'</span></span><span class="bar-num num">{c}</span></div>' for n, c in counts)
    return f'<div class="bars" role="img" aria-label="{esc(label)}">{rows}</div>'


def star_row(rating: Optional[float]) -> str:
    filled = int(round(rating or 0))
    stars = "".join(icon("star", "star on" if i < filled else "star off") for i in range(5))
    return (f'<span class="stars" role="img" aria-label="{esc(fmt(rating))} out of 5 stars">'
            f"{stars}</span>")


def territory_donut(n: int, total: int) -> str:
    r = 34
    circ = 2 * math.pi * r
    dash = 0.0 if n <= 0 else max(circ * n / max(total, 1), 2.5)
    return (f'<svg class="donut" viewBox="0 0 88 88" width="88" height="88" role="img" '
            f'aria-label="Available in {n} of {total} territories">'
            f'<circle class="donut-track" cx="44" cy="44" r="{r}"></circle>'
            f'<circle class="donut-value" cx="44" cy="44" r="{r}" '
            f'stroke-dasharray="{dash:.2f} {circ:.2f}" transform="rotate(-90 44 44)"></circle>'
            f'<text x="44" y="49" text-anchor="middle" class="donut-num">{n}</text></svg>')


# --- per-app panels ----------------------------------------------------------------------------


def checks_panel(uid: str, checks: List[Check]) -> str:
    counts = count_levels(checks)
    aside = " ".join(chip(level_count(l, counts[l]), l, with_icon=True)
                     for l in LEVELS if counts[l])
    if not checks:
        return panel(uid, "Attention / checks", "shield", muted("No checks could be derived."),
                     wide=True)
    items = "".join(
        f'<li class="check lvl-{c.level}">{icon(LEVEL_ICON[c.level], "check-icon")}'
        f'<div><p class="check-title"><span class="sr-only">{LEVEL_LABEL[c.level]}: </span>'
        f'{esc(c.title)}</p><p class="check-detail">{esc(c.detail)}</p></div></li>'
        for c in checks)
    return panel(uid, "Attention / checks", "shield", f'<ul class="checks">{items}</ul>',
                 wide=True, aside=aside)


def versions_panel(uid: str, d: Json) -> str:
    sec = d.get("versions")
    if not usable(sec):
        return panel(uid, "App Store versions", "layers", na_block(sec))
    vs = sec.get("versions") or []
    if not vs:
        return panel(uid, "App Store versions", "layers", muted("No App Store versions yet."))
    items = []
    for v in vs:
        flag = v.get("flag")
        level = "ok" if flag == "live" else ("warn" if flag else "neutral")
        if v.get("appStoreState") in REJECTED_STATES:
            level = "problem"
        tag = chip("Live", "ok", with_icon=True) if flag == "live" else (
            chip("In preparation / review", "warn", with_icon=True) if flag else "")
        items.append(
            f'<li class="tl-item lvl-{level}"><span class="tl-dot" aria-hidden="true"></span>'
            f'<div class="tl-main"><p class="tl-title"><span class="ver num">'
            f'{esc(fmt(v.get("versionString")))}</span>{tag}</p>'
            f'<p class="tl-meta">{chip(human(v.get("appStoreState")), level)}'
            f'<span>{esc(platform_label(v.get("platform")))}</span><span>release '
            f'{esc(human(v.get("releaseType")).lower())}</span><span>created '
            f'{esc(fmt_when(v.get("createdDate")))}</span></p></div></li>')
    return panel(uid, "App Store versions", "layers", f'<ol class="timeline">{"".join(items)}</ol>')


def builds_panel(uid: str, d: Json) -> str:
    sec = d.get("builds")
    if not usable(sec):
        return panel(uid, "Builds", "box", na_block(sec), wide=True)
    bs = sec.get("builds") or []
    if not bs:
        return panel(uid, "Builds", "box", muted("No builds uploaded."), wide=True)
    attached = sec.get("attached") or []
    att_html = "".join(
        f'<li>{icon("link")}Version <strong class="num">{esc(fmt(a.get("versionString")))}</strong>'
        + (f' uses build <strong class="num">{esc(fmt(a.get("build")))}</strong> '
           f'{chip(human(a.get("processingState")), build_state_level(a.get("processingState")))}'
           if a.get("build") else f' {chip("no build attached", "problem", with_icon=True)}')
        + "</li>" for a in attached)
    att_block = f'<ul class="attached-list">{att_html}</ul>' if attached else muted(
        "No editable version, so no build is attached.", "link")
    rows = []
    for b in bs:
        lvl = build_state_level(b.get("processingState"))
        rows.append([
            f'<strong>{esc(fmt(b.get("version")))}</strong>',
            esc(fmt(b.get("marketingVersion"))),
            chip(human(b.get("processingState")), lvl, with_icon=True),
            esc(fmt_when(b.get("uploadedDate"))),
            chip("expired", "warn", with_icon=True) if b.get("expired") else esc(fmt(b.get("expired"))),
            esc(fmt(b.get("usesNonExemptEncryption"))),
            esc(human(b.get("internalBuildState"))),
            esc(human(b.get("externalBuildState"))),
            chip(fmt(b.get("attachedTo")), "info", with_icon=True) if b.get("attachedTo") else "",
        ])
    total = sec.get("total")
    aside = f"latest {len(bs)} of {esc(fmt(total))}"
    body = (builds_chart(bs, uid + "-chart") + chart_legend() + att_block
            + '<details class="more" open><summary>Build details</summary>'
            + table(["Build", "Version", "Processing", "Uploaded", "Expired", "Non-exempt enc.",
                     "TF internal", "TF external", "Attached to"], rows, "Latest builds",
                    num_cols=(0, 1)) + "</details>")
    return panel(uid, "Builds", "box", body, wide=True, aside=aside)


def testflight_panel(uid: str, d: Json) -> str:
    sec = d.get("testflight")
    if not usable(sec):
        return panel(uid, "TestFlight", "plane", na_block(sec))
    groups = sec.get("groups") or []
    testers = total_testers(d) or 0
    head = (f'<div class="stats">{stat("testers", testers)}'
            f'{stat("groups", len(groups))}'
            f'{stat("external groups", sum(1 for g in groups if not g.get("internal")))}</div>')
    if groups:
        rows = [[esc(fmt(g.get("name"))),
                 chip("internal" if g.get("internal") else "external",
                      "neutral" if g.get("internal") else "info"),
                 esc(fmt(g.get("allBuilds"))), esc(fmt(g.get("publicLinkEnabled"))),
                 f'<span class="num">{esc(fmt(g.get("testers")))}</span>'] for g in groups]
        body = head + table(["Group", "Type", "All builds", "Public link", "Testers"], rows,
                            "TestFlight groups", num_cols=(4,))
    else:
        body = head + muted("No beta groups.")
    builds = d.get("builds")
    bs = (builds.get("builds") or []) if usable(builds) else []
    if bs:
        b = bs[0]
        body += (f'<p class="beta-states">Latest build <strong class="num">'
                 f'{esc(fmt(b.get("version")))}</strong> internal '
                 f'{chip(human(b.get("internalBuildState")), "neutral")} external '
                 f'{chip(human(b.get("externalBuildState")), "neutral")}</p>')
    return panel(uid, "TestFlight", "plane", body)


def submissions_panel(uid: str, d: Json) -> str:
    sec = d.get("reviewSubmissions")
    if not usable(sec):
        return panel(uid, "Review submissions", "send", na_block(sec))
    subs = sec.get("submissions") or []
    if not subs:
        return panel(uid, "Review submissions", "send",
                     muted("Nothing has been submitted to App Review yet."))

    def level(state: Optional[str]) -> str:
        return {"COMPLETE": "ok", "UNRESOLVED_ISSUES": "problem", "WAITING_FOR_REVIEW": "info",
                "IN_REVIEW": "info"}.get(state or "", "neutral")

    items = "".join(f'<li>{chip(human(s.get("state")), level(s.get("state")), with_icon=True)}'
                    f'<span>{esc(platform_label(s.get("platform")))}</span><span class="muted">'
                    f'{esc(fmt_when(s.get("submittedDate")))}</span></li>' for s in subs[:6])
    more = f'<p class="muted small">and {len(subs) - 6} more</p>' if len(subs) > 6 else ""
    return panel(uid, "Review submissions", "send",
                 f'<div class="stats">{stat("submissions", sec.get("count", len(subs)))}</div>'
                 f'<ul class="sub-list">{items}</ul>{more}')


def reviews_panel(uid: str, d: Json) -> str:
    sec = d.get("customerReviews")
    if not usable(sec):
        return panel(uid, "Ratings and reviews", "star", na_block(sec, "Skipped (--no-reviews)."))
    seen = sec.get("seen") or 0
    if not seen:
        return panel(uid, "Ratings and reviews", "star",
                     muted("No ratings or reviews yet.", "star") + rating_bars(sec.get("stars") or {}))
    avg = sec.get("average")
    total = sec.get("total")
    of = f" of {total}" if isinstance(total, int) and total > seen else ""
    summary = (f'<div class="rating-summary"><span class="rating-big num">{esc(fmt(avg))}</span>'
               f'<div>{star_row(avg)}<p class="muted small">{esc(plural(seen, "review"))}{esc(of)}'
               f"</p></div></div>")
    recent = "".join(
        f'<li><div class="review-head">{star_row(r.get("rating"))}<span class="muted small">'
        f'{esc(fmt_when(r.get("createdDate")))} \u00b7 {esc(fmt(r.get("territory")))}</span></div>'
        f'<p class="review-title">{esc(fmt(r.get("title")))}</p></li>'
        for r in sec.get("recent") or [])
    recent_html = (f'<h4 class="sub-head">Latest reviews</h4><ul class="reviews">{recent}</ul>'
                   if recent else "")
    return panel(uid, "Ratings and reviews", "star",
                 f'<div class="rating-grid">{summary}{rating_bars(sec.get("stars") or {})}</div>'
                 + recent_html)


def purchases_panel(uid: str, d: Json) -> str:
    sec = d.get("purchases")
    if not usable(sec):
        return panel(uid, "In-app purchases", "bag", na_block(sec))
    return panel(uid, "In-app purchases", "bag",
                 f'<div class="stats">{stat("in-app purchases", fmt(sec.get("inAppPurchases")))}'
                 f'{stat("subscription groups", fmt(sec.get("subscriptionGroups")))}</div>')


def availability_panel(uid: str, d: Json) -> str:
    avail, price = d.get("availability"), d.get("price")
    parts = []
    if usable(avail):
        ts = avail.get("territories") or []
        total = avail.get("territoriesKnown") or TOTAL_TERRITORIES
        new_terr = avail.get("availableInNewTerritories")
        chips = "".join(f'<li class="code">{esc(t)}</li>' for t in ts)
        listing = (f'<details class="more"{" open" if len(ts) <= 24 else ""}><summary>'
                   f'{esc(plural(len(ts), "territory", "territories"))}</summary>'
                   f'<ul class="codes">{chips}</ul></details>' if ts else muted("No territories."))
        parts.append(
            f'<div class="avail">{territory_donut(len(ts), total)}<div><p class="avail-big">'
            f'<span class="num">{len(ts)}</span> of <span class="num">{total}</span> territories'
            f'</p><p>New territories: {chip(fmt(new_terr), "ok" if new_terr else "neutral", with_icon=True)}'
            f"</p></div></div>{listing}")
    else:
        parts.append(f'<h4 class="sub-head">Availability</h4>{na_block(avail)}')
    if usable(price):
        usa = price.get("usa") or {}
        parts.append(
            f'<h4 class="sub-head">Price (USA)</h4><div class="stats">'
            + (stat("customer price", format_price(price)) if usa
               else stat("customer price", "\u2014", "no current USA price"))
            + f'{stat("proceeds", fmt(usa.get("proceeds")), fmt(usa.get("currency")) if usa else "")}'
            f'{stat("manual prices", fmt(price.get("manualPrices")))}</div>')
    else:
        parts.append(f'<h4 class="sub-head">Price</h4>{na_block(price)}')
    return panel(uid, "Availability and price", "globe", "".join(parts))


def age_panel(uid: str, d: Json) -> str:
    sec = d.get("ageRating")
    if not usable(sec):
        return panel(uid, "Age rating and content rights", "badge", na_block(sec))
    if sec.get("appInfo", True) is None:
        return panel(uid, "Age rating and content rights", "badge", muted("No app info record."))
    declared = sec.get("declaredContent") or []
    rows = [
        ("App Store age rating", chip(age_label(sec.get("appStoreAgeRating")), "info")),
        ("App info state", chip(human(sec.get("appInfoState")))),
        ("Override (legacy)", chip(age_label(sec.get("ageRatingOverride")))),
        ("Override (v2)", chip(age_label(sec.get("ageRatingOverrideV2")))),
        ("Kids age band", chip(human(sec.get("kidsAgeBand")))),
        ("Made for kids", chip(fmt(sec.get("isOrEverWasMadeForKids")))),
        ("Content rights", chip(human(sec.get("contentRightsDeclaration")))),
        ("Declared content", "".join(chip(human(c), "warn") for c in declared)
         or chip("none declared")),
    ]
    body = '<dl class="kv labelled">' + "".join(kv(k, v) for k, v in rows) + "</dl>"
    return panel(uid, "Age rating and content rights", "badge", body)


# --- sales and TestFlight activity -------------------------------------------------------------


def format_proceeds(proceeds: Any) -> str:
    """{'USD': '1.40', 'EUR': '0.70'} -> '1.40 USD · 0.70 EUR' ('0' when empty)."""
    if not isinstance(proceeds, dict) or not proceeds:
        return "0"
    return " \u00b7 ".join(f"{fmt(a)} {fmt(c)}" for c, a in proceeds.items())


def day_units(day: Json) -> int:
    return sum(int(day.get(k) or 0) for k, _, _ in SALES_CATS)


def nice_max(value: int) -> int:
    """Smallest 'nice' axis maximum (1, 2, 5 x 10^k) that is >= value (at least 2)."""
    value = max(value, 2)
    mag = 10 ** int(math.floor(math.log10(value)))
    return next(m * mag for m in (1, 2, 5, 10) if m * mag >= value)


def sales_chart(daily: List[Json], uid: str) -> str:
    """Stacked daily bars (inline SVG). Unpublished days are hatched columns, published days
    without units a short muted tick."""
    if not daily:
        return ""
    width, height, pad_l, pad_r, pad_t, pad_b = 1000, 230, 44, 12, 14, 34
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b
    base = pad_t + plot_h
    slot = plot_w / len(daily)
    bar_w = min(28.0, slot * 0.7)
    top = nice_max(max(day_units(d) for d in daily))
    grid = []
    for frac in ((0, 0.5, 1) if top % 2 == 0 else (0, 1)):
        y = base - plot_h * frac
        grid.append(f'<line class="grid-line" x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" '
                    f'y2="{y:.1f}"></line><text class="axis-label" x="{pad_l - 8}" '
                    f'y="{y + 4:.1f}" text-anchor="end">{esc(fmt_axis(top * frac))}</text>')
    bars, labels = [], []
    step = max(1, math.ceil(len(daily) / 8))
    for i, d in enumerate(daily):
        cx = pad_l + slot * (i + 0.5)
        x = cx - bar_w / 2
        date_text = fmt_iso_day(d.get("date"))
        status = d.get("status")
        if status == "missing":
            bars.append(f'<g class="day missing"><title>{esc(date_text)}: report not published '
                        f'yet or not available</title><rect x="{x:.1f}" y="{pad_t}" '
                        f'width="{bar_w:.1f}" height="{plot_h}" fill="url(#{uid}-hatch)">'
                        f'</rect></g>')
        elif day_units(d) == 0:
            bars.append(f'<g class="day zero"><title>{esc(date_text)}: no units</title>'
                        f'<rect x="{x:.1f}" y="{base - 2}" width="{bar_w:.1f}" height="2">'
                        f'</rect></g>')
        else:
            y = base
            segs = []
            for key, label, cls in SALES_CATS:
                units = int(d.get(key) or 0)
                if units <= 0:
                    continue
                h = plot_h * units / top
                y -= h
                segs.append(f'<rect class="seg-{cls}" x="{x:.1f}" y="{y:.1f}" '
                            f'width="{bar_w:.1f}" height="{h:.1f}"></rect>')
            tip = f"{date_text}: " + ", ".join(f"{label.lower()} {int(d.get(key) or 0)}"
                                               for key, label, _ in SALES_CATS
                                               if int(d.get(key) or 0))
            if d.get("proceeds"):
                tip += f", proceeds {format_proceeds(d.get('proceeds'))}"
            bars.append(f'<g class="day"><title>{esc(tip)}</title>{"".join(segs)}</g>')
        if i % step == 0 or i == len(daily) - 1:
            if i == len(daily) - 1 and i % step and i - (i // step) * step < step / 2:
                labels.pop()  # keep the last date readable instead of crowding the previous
            labels.append(f'<text class="axis-label" x="{cx:.1f}" y="{base + 22}" '
                          f'text-anchor="middle">{esc(fmt_iso_day(d.get("date"), year=False))}'
                          f'</text>')
    total = sum(day_units(d) for d in daily)
    missing = sum(1 for d in daily if d.get("status") == "missing")
    desc = (f"{plural(total, 'unit')} over {plural(len(daily), 'day')} from "
            f"{fmt_iso_day(daily[0].get('date'))} to {fmt_iso_day(daily[-1].get('date'))}; "
            f"{plural(missing, 'day')} without a published report. "
            + "; ".join(f"{fmt_iso_day(d.get('date'))}: {day_units(d)}"
                        for d in daily if day_units(d)))
    hatch = (f'<defs><pattern id="{uid}-hatch" width="8" height="8" patternUnits="userSpaceOnUse" '
             f'patternTransform="rotate(45)"><rect class="hatch-bg" width="8" height="8"></rect>'
             f'<line class="hatch-line" x1="0" y1="0" x2="0" y2="8"></line></pattern></defs>')
    return (f'<div class="chart-scroll"><svg class="chart sales-chart" viewBox="0 0 {width} '
            f'{height}" role="img" aria-labelledby="{uid}-t {uid}-d" '
            f'preserveAspectRatio="xMidYMid meet">'
            f'<title id="{uid}-t">Daily units by type</title><desc id="{uid}-d">{esc(desc)}</desc>'
            f'{hatch}{"".join(grid)}{"".join(bars)}{"".join(labels)}</svg></div>')


def fmt_axis(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


def sales_legend() -> str:
    items = [(f"seg-{cls}", label) for _, label, cls in SALES_CATS]
    items += [("missing", "Report not published"), ("zero", "Published, no units")]
    return ('<ul class="legend" aria-label="Chart legend">'
            + "".join(f'<li><span class="swatch {c}" aria-hidden="true"></span>{esc(t)}</li>'
                      for c, t in items) + "</ul>")


def sales_table(daily: List[Json]) -> str:
    status_label = {"data": "published", "empty": "published, no sales",
                    "missing": "not published"}
    rows = [[esc(fmt_iso_day(d.get("date"))),
             esc(status_label.get(d.get("status") or "", fmt(d.get("status")))),
             *[esc(fmt(d.get(k))) if d.get("status") != "missing" else "\u2014"
               for k, _, _ in SALES_CATS],
             esc(format_proceeds(d.get("proceeds"))) if d.get("proceeds") else ""]
            for d in reversed(daily)]
    return ('<details class="more"><summary>Daily data table</summary>'
            + table(["Date (Pacific)", "Report", "First-time", "Redownloads", "Updates", "Other",
                     "Proceeds"], rows, "Daily units by type", num_cols=(2, 3, 4, 5))
            + "</details>")


def unit_bars(items: List[Tuple[str, int]], label: str) -> str:
    top = max([u for _, u in items] + [1])
    rows = "".join(
        f'<div class="bar-row wide-label"><span class="bar-label code">{esc(name)}</span>'
        f'<span class="bar-track"><span class="bar-fill plain" '
        f'style="width:{100 * max(u, 0) / top:.1f}%"></span></span>'
        f'<span class="bar-num num">{esc(u)}</span></div>' for name, u in items)
    aria = f"{label}: " + ", ".join(f"{name} {u}" for name, u in items)
    return f'<div class="bars" role="img" aria-label="{esc(aria)}">{rows}</div>'


def sales_panel(uid: str, d: Json) -> str:
    title = "Downloads and sales"
    sec = d.get("sales")
    if not usable(sec):
        return panel(uid, title, "chart", na_block(sec, "Skipped (--no-sales)."), wide=True)
    n = sec.get("days") or 0
    aside = (f"Pacific dates {esc(fmt_iso_day(sec.get('from'), year=False))} \u2013 "
             f"{esc(fmt_iso_day(sec.get('to')))} \u00b7 {esc(sec.get('daysPublished'))} of "
             f"{esc(n)} daily reports published")
    latest = (f"Latest published report: {fmt_iso_day(sec.get('latestPublished'))}."
              if sec.get("latestPublished") else "No daily report was published in this range.")
    missing = sec.get("missingDates") or []
    if missing:
        latest += (" Not published yet or not available: "
                   + ", ".join(fmt_iso_day(m, year=False) for m in missing) + ".")
    note = f'<p class="muted small">{esc(latest)}</p>'
    if not sec.get("hasRows"):
        live, _ = split_versions(d)
        extra = (" This app has no live App Store version."
                 if usable(d.get("versions")) and not live else "")
        return panel(uid, title, "chart",
                     muted(f"No sales or downloads in the last {n} days.{extra}", "chart") + note,
                     wide=True, aside=aside)
    t = sec.get("totals") or {}
    proceeds = sec.get("proceeds") or {}
    tiles = (f'<div class="stats kpis">{stat("first-time downloads", fmt(t.get("downloads")))}'
             f'{stat("redownloads", fmt(t.get("redownloads")))}'
             f'{stat("updates", fmt(t.get("updates")))}'
             f'{stat("proceeds", format_proceeds(proceeds), "" if proceeds else "no proceeds")}'
             f"</div>")
    other = ""
    other_types = sec.get("otherTypes") or []
    if other_types:
        other = ('<p class="small">Other units: ' + "".join(
            chip(f"{fmt(o.get('label'))} ({fmt(o.get('code'))}): {fmt(o.get('units'))}")
            for o in other_types) + "</p>")
    countries = [(fmt(c.get("code")), int(c.get("units") or 0)) for c in sec.get("countries") or []]
    more = sec.get("countryCount") or 0
    country_head = "Top countries" + (f" (10 of {more})" if more > 10 else "")
    devices = "".join(chip(f"{fmt(x.get('device'))}: {fmt(x.get('units'))}", "info")
                      for x in sec.get("devices") or [])
    split = (f'<div class="sales-split"><div><h4 class="sub-head">{esc(country_head)}, units</h4>'
             f'{unit_bars(countries, "Units by country")}</div><div><h4 class="sub-head">'
             f'Devices, units</h4><p class="chips">{devices or esc("none")}</p>'
             f'<p class="muted small">Country and device counts include every product type '
             f'(also updates).</p></div></div>')
    body = (tiles + other + sales_chart(sec.get("daily") or [], uid + "-chart") + sales_legend()
            + note + split + sales_table(sec.get("daily") or []))
    return panel(uid, title, "chart", body, wide=True, aside=aside)


def tf_usage_panel(uid: str, d: Json) -> str:
    title = "TestFlight activity"
    sec = d.get("testflightUsage")
    if not usable(sec):
        return panel(uid, title, "pulse", na_block(sec))
    if not sec.get("hasData"):
        return panel(uid, title, "pulse", muted("No TestFlight activity data."))
    t = sec.get("totals") or {}
    window = (f"{fmt_iso_day(sec.get('start'), year=False)} \u2013 {fmt_iso_day(sec.get('end'))}"
              if sec.get("start") else "last 30 days")
    reported = f"of {fmt(t.get('testersReported'))} reported"
    tiles = (f'<div class="stats quad">{stat("sessions", fmt(t.get("sessions")))}'
             f'{stat("crashes", fmt(t.get("crashes")))}'
             f'{stat("feedback", fmt(t.get("feedback")))}'
             f'{stat("active testers", fmt(t.get("activeTesters")), reported)}</div>')
    body = f'<p class="muted small">Testers, {esc(window)}</p>' + tiles
    groups = sec.get("groups") or []
    if groups:
        rows = [[esc(fmt(g.get("name"))),
                 *([f'<span class="muted">n/a</span>', "", ""] if "error" in g else
                   [esc(fmt(g.get("activeTesters"))), esc(fmt(g.get("sessions"))),
                    esc(fmt(g.get("crashes")))])] for g in groups]
        body += table(["Group", "Active", "Sessions", "Crashes"], rows,
                      "TestFlight activity per group", num_cols=(1, 2, 3))
    builds = sec.get("builds") or []
    if builds:
        rows = []
        windows = set()
        for b in builds:
            name = (f'<strong>{esc(fmt(b.get("version")))}</strong> <span class="muted small">'
                    f'{esc(fmt(b.get("marketingVersion")))}</span>')
            if "installs" not in b:
                rows.append([name, '<span class="muted">' + ("n/a" if b.get("error")
                                                             else "no data") + "</span>", "", ""])
                continue
            windows.add((b.get("start"), b.get("end")))
            crash = (chip(fmt(b.get("crashes")), "warn") if (b.get("crashes") or 0) > 0
                     else esc(fmt(b.get("crashes"))))
            rows.append([name, esc(fmt(b.get("installs"))),
                         esc(fmt(b.get("sessions"))), crash])
        if len(windows) == 1:
            start, end = next(iter(windows))
            span = (f"Per-build counts cover {fmt_iso_day(start)} \u2013 {fmt_iso_day(end)} "
                    "(window chosen by Apple).")
        else:
            span = "Per-build counts use the window Apple reports for each build."
        is_open = " open" if len(rows) <= 4 else ""
        body += (f'<details class="more"{is_open}><summary>Usage per build '
                 f'({esc(plural(len(rows), "build"))})</summary>'
                 + table(["Build", "Installs", "Sessions", "Crashes"], rows,
                         "TestFlight usage per build", num_cols=(1, 2, 3))
                 + f'</details><p class="muted small">{esc(span)}</p>')
    body = body.replace('<div class="table-wrap">', '<div class="table-wrap compact">')
    return panel(uid, title, "pulse", body)


def sales_units(d: Json) -> Optional[Tuple[int, int]]:
    """(first-time downloads, redownloads) or None if sales are skipped or n/a."""
    sec = d.get("sales")
    if not usable(sec):
        return None
    t = sec.get("totals") or {}
    return int(t.get("downloads") or 0), int(t.get("redownloads") or 0)


def tf_sessions(d: Json) -> Optional[int]:
    sec = d.get("testflightUsage")
    if not usable(sec):
        return None
    return int((sec.get("totals") or {}).get("sessions") or 0)


# --- page assembly -----------------------------------------------------------------------------


def app_anchor(idx: int, d: Json) -> str:
    return f"app-{idx}-{slug((d.get('app') or {}).get('id'))}"


def days_label(d: Json) -> str:
    sec = d.get("sales")
    return f"{sec.get('days')} d" if usable(sec) and sec.get("days") else "sales"


def card_downloads(d: Json) -> str:
    sec = d.get("sales")
    if sec is None:
        return '<span class="muted">skipped</span>'
    units = sales_units(d)
    if units is None:
        return '<span class="muted">n/a</span>'
    first, re_dl = units
    return (f'<span class="num">{esc(first + re_dl)}</span> <span class="muted">'
            f'({esc(first)} new, {esc(re_dl)} re-)</span>')


def overview_card(idx: int, d: Json, status: Status, checks: List[Check]) -> str:
    app = d.get("app") or {}
    live, editable = split_versions(d)
    builds = d.get("builds")
    attached = ", ".join(f"{fmt(a.get('build'))} \u2192 {fmt(a.get('versionString'))}"
                         if a.get("build") else f"none \u2192 {fmt(a.get('versionString'))}"
                         for a in (builds.get("attached") or [])) if usable(builds) else "n/a"
    reviews = d.get("customerReviews")
    if not usable(reviews):
        rating = '<span class="muted">n/a</span>' if reviews else '<span class="muted">skipped</span>'
    elif reviews.get("average") is None:
        rating = '<span class="muted">no reviews yet</span>'
    else:
        rating = (f'{star_row(reviews["average"])} <span class="num">{esc(reviews["average"])}'
                  f'</span> <span class="muted">({esc(reviews.get("seen"))})</span>')
    avail = d.get("availability")
    terr = (plural(len(avail.get("territories") or []), "territory", "territories")
            if usable(avail) else "availability n/a")
    testers = total_testers(d)
    counts = count_levels(checks)
    flags = "".join(chip(level_count(l, counts[l]), l, with_icon=True)
                    for l in ("problem", "warn") if counts[l])
    if not flags:
        incomplete = any(c.title.endswith("not available") for c in checks)
        flags = (chip("data incomplete", "neutral", with_icon=True) if incomplete
                 else chip("no issues", "ok", with_icon=True))
    rows = [
        kv("Live version", esc(", ".join(fmt(v.get("versionString")) for v in live) or "\u2014")),
        kv("Next version", esc(", ".join(fmt(v.get("versionString")) for v in editable) or "\u2014")),
        kv("Attached build", esc(attached or "\u2014")),
        kv("Builds", esc(fmt(builds.get("total")) if usable(builds) else "n/a")),
        kv("Testers", esc(fmt(testers) if testers is not None else "n/a")),
        kv(f"Downloads ({days_label(d)})", card_downloads(d)),
        kv(f"TF sessions ({USAGE_DAYS} d)",
           esc(fmt(tf_sessions(d)) if tf_sessions(d) is not None else "n/a")),
        kv("Rating", rating),
        kv("Price", esc(f"{format_price(d.get('price'))} \u00b7 {terr}")),
        kv("App ID", esc(fmt(app.get("id"))), mono=True),
    ]
    return (f'<li><a class="card" href="#{app_anchor(idx, d)}">'
            f'<div class="card-top"><span class="app-icon" style="--hue:{hue(app.get("name"))}" '
            f'aria-hidden="true">{esc(initials(app.get("name")))}</span><div class="card-id">'
            f'<h3 class="card-title">{esc(fmt(app.get("name")))}</h3>'
            f'<p class="mono muted small">{esc(fmt(app.get("bundleId")))}</p></div></div>'
            f'<div class="card-status">{status_badge(status)}<p class="status-note">'
            f'{esc(status.note)}</p></div>'
            f'<dl class="kv grid2">{"".join(rows)}</dl>'
            f'<div class="card-foot"><span class="flags">{flags}</span>'
            f'<span class="card-more">Details {icon("arrow")}</span></div></a></li>')


def app_section(idx: int, d: Json, status: Status, checks: List[Check]) -> str:
    app = d.get("app") or {}
    anchor = app_anchor(idx, d)
    p = f"a{idx}"
    meta = "".join(f'<span><span class="muted">{esc(k)}</span> <span class="mono">{esc(fmt(v))}'
                   f"</span></span>" for k, v in (("Bundle ID", app.get("bundleId")),
                                                    ("App ID", app.get("id")),
                                                    ("SKU", app.get("sku")),
                                                    ("Locale", app.get("primaryLocale"))))
    panels = [checks_panel(f"{p}-checks", checks), sales_panel(f"{p}-sales", d),
              versions_panel(f"{p}-versions", d),
              submissions_panel(f"{p}-subs", d), builds_panel(f"{p}-builds", d),
              testflight_panel(f"{p}-tf", d), tf_usage_panel(f"{p}-tfuse", d),
              reviews_panel(f"{p}-reviews", d),
              availability_panel(f"{p}-avail", d), age_panel(f"{p}-age", d),
              purchases_panel(f"{p}-iap", d)]
    return (f'<section class="app" id="{anchor}" aria-labelledby="{p}-name">'
            f'<header class="app-head"><span class="app-icon lg" style="--hue:{hue(app.get("name"))}" '
            f'aria-hidden="true">{esc(initials(app.get("name")))}</span><div class="app-id">'
            f'<h2 id="{p}-name">{esc(fmt(app.get("name")))}</h2><p class="app-meta">{meta}</p></div>'
            f'<div class="app-status">{status_badge(status)}<p class="status-note">'
            f'{esc(status.note)}</p></div></header>'
            f'<div class="grid">{"".join(panels)}</div>'
            f'<p class="back"><a href="#top">{icon("up")}Back to overview</a></p></section>')


def summary_line(statuses: List[Status], all_checks: List[List[Check]]) -> str:
    labels: Dict[str, int] = {}
    for s in statuses:
        labels[s.label.lower()] = labels.get(s.label.lower(), 0) + 1
    parts = [f"{n} {label}" for label, n in labels.items()]
    totals = count_levels([c for cs in all_checks for c in cs])
    issues = []
    if totals["problem"]:
        issues.append(plural(totals["problem"], "problem"))
    if totals["warn"]:
        issues.append(plural(totals["warn"], "warning"))
    tail = ", ".join(issues) + " to look at" if issues else "no problems or warnings"
    return (", ".join(parts) + "; " if parts else "") + tail + "."


def render_html(report: Json) -> str:
    """Renders the whole report as one self-contained HTML document."""
    apps = report.get("apps") or []
    generated = parse_date(report.get("generatedAt")) or dt.datetime.now(dt.timezone.utc)
    utc_text = generated.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    local = generated.astimezone()
    local_text = f"{local:%Y-%m-%d %H:%M:%S} {local.tzname() or ''}".strip()
    statuses = [app_status(d) for d in apps]
    checks = [derive_checks(d, generated) for d in apps]
    totals = count_levels([c for cs in checks for c in cs])
    cards = "".join(overview_card(i, d, s, c) for i, (d, s, c)
                    in enumerate(zip(apps, statuses, checks)))
    sections = "".join(app_section(i, d, s, c) for i, (d, s, c)
                       in enumerate(zip(apps, statuses, checks)))
    if not apps:
        cards = f"<li>{muted('No apps in this report.')}</li>"
    tiles: List[Tuple[str, Any]] = [("Apps", len(apps)),
                                    ("Live", sum(1 for s in statuses if s.label == "LIVE"))]
    sales_days = report.get("salesDays")
    if sales_days:
        units = [u for u in (sales_units(d) for d in apps) if u is not None]
        tiles.append((f"Downloads ({sales_days} d)",
                      sum(a + b for a, b in units) if units else "n/a"))
    tiles += [("Problems", totals["problem"]), ("Warnings", totals["warn"])]
    hero_stats = "".join(
        f'<div class="hero-stat"><dt>{esc(label)}</dt><dd class="num">{esc(value)}</dd></div>'
        for label, value in tiles)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="referrer" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:">
<title>App Store Connect report \u2014 {esc(utc_text)}</title>
<style>{THEME_CSS}{CSS}</style>
<script>{SCRIPT}</script>
</head>
<body>
{ICON_SPRITE}
<a class="skip" href="#main">Skip to content</a>
<header class="hero" id="top">
<div class="wrap">
<div class="hero-bar"><span class="brand">{icon("grid")}App Store Connect</span>
<button type="button" class="theme-toggle" id="theme-toggle" hidden>{icon("moon")}<span id="theme-label">Theme: auto</span></button></div>
<h1>App Store Connect report</h1>
<p class="hero-line">{esc(summary_line(statuses, checks))}</p>
<dl class="hero-stats">{hero_stats}</dl>
<p class="hero-time">Generated <time datetime="{esc(generated.strftime('%Y-%m-%dT%H:%M:%SZ'))}">{esc(utc_text)}</time> \u00b7 local {esc(local_text)}</p>
</div>
</header>
<main id="main" class="wrap">
<section class="overview" aria-labelledby="overview-h">
<h2 id="overview-h" class="section-title">Overview</h2>
<ul class="cards">{cards}</ul>
</section>
{sections}
</main>
<footer class="foot">
<div class="wrap">
<p><strong>asc_report.py</strong> \u00b7 Data source: App Store Connect API (read-only GET requests).</p>
<p>This report contains no credentials, tokens or key material. Customer review text is shown as plain text.</p>
</div>
</footer>
</body>
</html>
"""


# --- static assets -----------------------------------------------------------------------------


LIGHT = {
    "bg": "#f5f5f7", "surface": "#ffffff", "surface-2": "#f7f7f9", "border": "#e2e2e7",
    "text": "#1d1d1f", "muted": "#5d5d64", "accent": "#0062c4", "on-accent": "#ffffff",
    "ok": "#1a7434", "ok-bg": "#e6f4ea", "warn": "#865400", "warn-bg": "#fdf2d5",
    "problem": "#b8212a", "problem-bg": "#fdeaea", "info": "#0b5cad", "info-bg": "#e7f0fb",
    "neutral": "#55555c", "neutral-bg": "#eeeef2", "track": "#ebebf0",
    "s-dl": "#0062c4", "s-re": "#7a3fc2", "s-up": "#1a7434", "s-ot": "#865400",
    "shadow": "0 1px 2px rgba(0,0,0,.05), 0 6px 20px rgba(0,0,0,.06)",
}
DARK = {
    "bg": "#0e0e11", "surface": "#1a1a1e", "surface-2": "#222227", "border": "#303037",
    "text": "#f2f2f5", "muted": "#a9a9b3", "accent": "#5aa9ff", "on-accent": "#0b0b0d",
    "ok": "#55c875", "ok-bg": "rgba(85,200,117,.15)", "warn": "#f1b743",
    "warn-bg": "rgba(241,183,67,.15)", "problem": "#ff7a7a", "problem-bg": "rgba(255,122,122,.15)",
    "info": "#74b6ff", "info-bg": "rgba(116,182,255,.15)", "neutral": "#b4b4bd",
    "neutral-bg": "rgba(180,180,189,.14)", "track": "#2b2b31",
    "s-dl": "#5aa9ff", "s-re": "#b48cff", "s-up": "#55c875", "s-ot": "#f1b743",
    "shadow": "0 1px 2px rgba(0,0,0,.5), 0 8px 24px rgba(0,0,0,.35)",
}


def _vars(theme: Dict[str, str]) -> str:
    return ";".join(f"--{k}:{v}" for k, v in theme.items())


THEME_CSS = (f":root{{{_vars(LIGHT)};color-scheme:light}}"
             f"@media (prefers-color-scheme: dark){{:root:not([data-theme=light])"
             f"{{{_vars(DARK)};color-scheme:dark}}}}"
             f":root[data-theme=dark]{{{_vars(DARK)};color-scheme:dark}}"
             f"@media print{{:root,:root[data-theme]{{{_vars(LIGHT)};color-scheme:light}}}}")

CSS = """
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--text);line-height:1.5;
 font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
h1,h2,h3,h4,p{margin:0}
.wrap{max-width:1200px;margin:0 auto;padding:0 24px}
.mono,.code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.86em}
.num{font-variant-numeric:tabular-nums}
.muted{color:var(--muted)}
.small{font-size:13px}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
a{color:var(--accent)}
:focus-visible{outline:3px solid var(--accent);outline-offset:3px;border-radius:6px}
.skip{position:absolute;left:12px;top:-60px;background:var(--surface);color:var(--text);padding:8px 14px;border-radius:10px;z-index:10;box-shadow:var(--shadow)}
.skip:focus{top:12px}
.icon{width:1em;height:1em;flex:none;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;vertical-align:-.125em}

/* hero */
.hero{color:#fff;padding:28px 0 36px;margin-bottom:32px;
 background:radial-gradient(1200px 400px at 85% -10%,rgba(255,255,255,.18),transparent 60%),
 linear-gradient(135deg,#1d3c8f 0%,#3a3bb7 45%,#6a2bb8 100%)}
.hero-bar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:22px}
.brand{display:inline-flex;align-items:center;gap:8px;font-weight:600;font-size:14px;letter-spacing:.02em;opacity:.95}
.theme-toggle{display:inline-flex;align-items:center;gap:6px;font:inherit;font-size:13px;color:#fff;background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.35);border-radius:999px;padding:6px 12px;cursor:pointer}
.theme-toggle:hover{background:rgba(255,255,255,.24)}
.theme-toggle:focus-visible{outline-color:#fff}
.hero h1{font-size:clamp(26px,4vw,38px);line-height:1.15;font-weight:700;letter-spacing:-.02em}
.hero-line{margin-top:8px;font-size:17px;opacity:.95}
.hero-stats{display:flex;flex-wrap:wrap;gap:12px;margin:22px 0 0;padding:0}
.hero-stat{background:rgba(255,255,255,.13);border:1px solid rgba(255,255,255,.22);border-radius:14px;padding:10px 16px;min-width:110px}
.hero-stat dt{font-size:12px;text-transform:uppercase;letter-spacing:.06em;opacity:.9}
.hero-stat dd{margin:0;font-size:26px;font-weight:700;line-height:1.2}
.hero-time{margin-top:18px;font-size:13px;opacity:.9}

/* sections and cards */
.section-title{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);font-weight:600;margin:0 0 14px}
.cards{list-style:none;margin:0 0 40px;padding:0;display:grid;gap:20px;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr))}
.card{display:flex;flex-direction:column;gap:16px;height:100%;padding:20px;border-radius:20px;background:var(--surface);border:1px solid var(--border);box-shadow:var(--shadow);color:inherit;text-decoration:none;transition:transform .15s ease,box-shadow .15s ease}
.card:hover{transform:translateY(-2px);box-shadow:0 2px 4px rgba(0,0,0,.06),0 14px 32px rgba(0,0,0,.12)}
.card:focus-visible{outline-offset:4px;border-radius:20px}
.card-top{display:flex;gap:14px;align-items:center}
.card-id{min-width:0}
.card-id p{overflow-wrap:anywhere}
.card-title{font-size:19px;font-weight:650;letter-spacing:-.01em}
.app-icon{flex:none;display:grid;place-items:center;width:48px;height:48px;border-radius:12px;color:#fff;font-weight:700;font-size:18px;
 background:linear-gradient(145deg,hsl(var(--hue) 70% 44%),hsl(calc(var(--hue) + 40) 70% 32%));box-shadow:inset 0 0 0 1px rgba(255,255,255,.15)}
.app-icon.lg{width:64px;height:64px;border-radius:16px;font-size:24px}
.card-status{display:flex;flex-direction:column;gap:6px;align-items:flex-start}
.status-note{font-size:13px;color:var(--muted)}
.card-foot{margin-top:auto;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding-top:12px;border-top:1px solid var(--border)}
.flags{display:flex;gap:6px;flex-wrap:wrap}
.card-more{display:inline-flex;align-items:center;gap:4px;color:var(--accent);font-weight:600;font-size:14px}

/* badges and chips */
.badge{display:inline-flex;align-items:center;gap:6px;font-weight:700;letter-spacing:.04em;border-radius:999px;padding:4px 12px;font-size:13px}
.badge-big{font-size:15px;padding:7px 16px}
.chip{display:inline-flex;align-items:center;gap:4px;border-radius:999px;padding:2px 9px;font-size:12.5px;font-weight:550;white-space:nowrap;margin:2px 4px 2px 0}
.lvl-ok.badge,.lvl-ok.chip{background:var(--ok-bg);color:var(--ok)}
.lvl-warn.badge,.lvl-warn.chip{background:var(--warn-bg);color:var(--warn)}
.lvl-problem.badge,.lvl-problem.chip{background:var(--problem-bg);color:var(--problem)}
.lvl-info.badge,.lvl-info.chip{background:var(--info-bg);color:var(--info)}
.lvl-neutral.badge,.lvl-neutral.chip{background:var(--neutral-bg);color:var(--neutral)}
.badge,.chip{box-shadow:inset 0 0 0 1px color-mix(in srgb,currentColor 22%,transparent)}

/* key/value lists */
.kv{margin:0;display:grid;gap:10px 16px}
.kv.grid2{grid-template-columns:repeat(2,minmax(0,1fr))}
.kv dt{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.kv dd{margin:2px 0 0;font-weight:550;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.kv.labelled{grid-template-columns:minmax(120px,max-content) 1fr;align-items:center}
.kv.labelled>div{display:contents}
.kv.labelled dd{margin:0}
.kv dd .chip{white-space:normal}

/* app section */
.app{margin:0 0 48px;scroll-margin-top:16px}
.app-head{display:flex;gap:18px;align-items:center;flex-wrap:wrap;padding:22px 24px;margin-bottom:20px;border-radius:22px;background:linear-gradient(135deg,var(--surface),var(--surface-2));border:1px solid var(--border);box-shadow:var(--shadow)}
.app-id{flex:1 1 200px;min-width:0}
.app-id h2{font-size:26px;letter-spacing:-.02em;line-height:1.2}
.app-meta{display:flex;flex-wrap:wrap;gap:4px 18px;margin-top:6px;font-size:13.5px}
.app-meta>span{overflow-wrap:anywhere}
.app-status{display:flex;flex-direction:column;gap:6px;align-items:flex-end;text-align:right}
.grid{display:grid;gap:20px;align-items:start;grid-template-columns:repeat(auto-fill,minmax(min(100%,340px),1fr))}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:18px;box-shadow:var(--shadow);padding:18px 20px;min-width:0}
.panel.wide{grid-column:1/-1}
.panel-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.panel-head h3{display:flex;align-items:center;gap:8px;font-size:16px;font-weight:650}
.panel-icon{color:var(--accent);width:18px;height:18px}
.panel-aside{font-size:13px;color:var(--muted);display:flex;flex-wrap:wrap;gap:4px}
.panel-body>*+*{margin-top:14px}
.sub-head{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:600}
.empty{display:flex;align-items:center;gap:8px;color:var(--muted);background:var(--surface-2);border:1px dashed var(--border);border-radius:12px;padding:12px 14px;font-size:14px}
.back{margin-top:16px;font-size:14px}
.back a{display:inline-flex;align-items:center;gap:6px;text-decoration:none;font-weight:600}

/* checks */
.checks{list-style:none;margin:0;padding:0;display:grid;gap:10px;grid-template-columns:repeat(auto-fill,minmax(min(100%,340px),1fr))}
.check{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border-radius:14px;background:var(--surface-2);border:1px solid var(--border);border-left:4px solid var(--neutral)}
.check-icon{width:20px;height:20px;margin-top:1px;padding:3px;border-radius:999px;stroke-width:3}
.check.lvl-ok{border-left-color:var(--ok)}.check.lvl-ok .check-icon{background:var(--ok-bg);color:var(--ok)}
.check.lvl-warn{border-left-color:var(--warn)}.check.lvl-warn .check-icon{background:var(--warn-bg);color:var(--warn)}
.check.lvl-problem{border-left-color:var(--problem)}.check.lvl-problem .check-icon{background:var(--problem-bg);color:var(--problem)}
.check.lvl-info{border-left-color:var(--info)}.check.lvl-info .check-icon{background:var(--info-bg);color:var(--info)}
.check-title{font-weight:600;font-size:14.5px}
.check-detail{font-size:13.5px;color:var(--muted);margin-top:2px}

/* version timeline */
.timeline{list-style:none;margin:0;padding:0;position:relative}
.tl-item{position:relative;padding:0 0 16px 26px}
.tl-item::before{content:"";position:absolute;left:6px;top:14px;bottom:-2px;width:2px;background:var(--border)}
.tl-item:last-child{padding-bottom:0}.tl-item:last-child::before{display:none}
.tl-dot{position:absolute;left:0;top:5px;width:14px;height:14px;border-radius:50%;background:var(--surface);border:3px solid var(--neutral)}
.tl-item.lvl-ok .tl-dot{border-color:var(--ok)}.tl-item.lvl-warn .tl-dot{border-color:var(--warn)}.tl-item.lvl-problem .tl-dot{border-color:var(--problem)}
.tl-title{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.ver{font-size:18px;font-weight:700}
.tl-meta{display:flex;flex-wrap:wrap;align-items:center;gap:2px 12px;font-size:13px;color:var(--muted);margin-top:4px}

/* stats */
.stats{display:flex;flex-wrap:wrap;gap:12px}
.stat{flex:1 1 100px;display:flex;flex-direction:column;padding:12px 14px;border-radius:14px;background:var(--surface-2);border:1px solid var(--border)}
.stat-value{font-size:24px;font-weight:700;line-height:1.2;overflow-wrap:anywhere}
.stat-label{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.stat-sub{font-size:12px;color:var(--muted)}

/* builds chart */
.chart-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;border-radius:14px;background:var(--surface-2);border:1px solid var(--border);padding:8px 6px}
/* rtl container: on narrow screens the scroll starts at the right, i.e. the newest builds */
.chart-scroll{direction:rtl}
.chart{direction:ltr;display:block;width:100%;min-width:720px;height:auto;font-family:inherit}
.chart .axis{stroke:var(--border);stroke-width:2}
.chart .axis-label{fill:var(--muted);font-size:12px}
.chart .stem{stroke:var(--border);stroke-width:1.5}
.chart .pill rect{stroke-width:1.5}
.chart .pill text{font-size:13px;font-weight:700;font-variant-numeric:tabular-nums}
.chart .tick-dot{fill:var(--muted)}
.chart .lvl-ok rect{fill:var(--ok-bg);stroke:var(--ok)}.chart .lvl-ok text{fill:var(--ok)}
.chart .lvl-info rect{fill:var(--info-bg);stroke:var(--info)}.chart .lvl-info text{fill:var(--info)}
.chart .lvl-problem rect{fill:var(--problem-bg);stroke:var(--problem)}.chart .lvl-problem text{fill:var(--problem)}
.chart .lvl-neutral rect{fill:var(--neutral-bg);stroke:var(--neutral)}.chart .lvl-neutral text{fill:var(--neutral)}
.chart .expired rect{stroke-dasharray:4 3;opacity:.85}
.chart .pill rect.base{fill:var(--surface-2);stroke:none}
.chart .pill rect.ring{fill:none;stroke:var(--accent);stroke-width:2.5}
.chart .attached .tick-dot{fill:var(--accent);r:5}
.legend{list-style:none;margin:10px 0 0;padding:0;display:flex;flex-wrap:wrap;gap:6px 16px;font-size:12.5px;color:var(--muted)}
.legend li{display:inline-flex;align-items:center;gap:6px}
.swatch{width:14px;height:14px;border-radius:5px;border:1.5px solid var(--neutral);background:var(--neutral-bg)}
.swatch.lvl-ok{border-color:var(--ok);background:var(--ok-bg)}
.swatch.lvl-info{border-color:var(--info);background:var(--info-bg)}
.swatch.lvl-problem{border-color:var(--problem);background:var(--problem-bg)}
.swatch.attached{border:2.5px solid var(--accent);background:transparent}
.swatch.expired{border-style:dashed}
/* sales chart */
.chart .grid-line{stroke:var(--border);stroke-width:1}
.sales-chart .day rect{stroke:var(--surface-2);stroke-width:1}
.sales-chart .seg-dl{fill:var(--s-dl)}.sales-chart .seg-re{fill:var(--s-re)}
.sales-chart .seg-up{fill:var(--s-up)}.sales-chart .seg-ot{fill:var(--s-ot)}
.sales-chart .zero rect{fill:var(--muted);stroke:none}
.sales-chart .missing rect{stroke:var(--border)}
.hatch-bg{fill:var(--surface-2)}
.hatch-line{stroke:var(--muted);stroke-width:2;opacity:.55}
.swatch.seg-dl{background:var(--s-dl);border-color:var(--s-dl)}
.swatch.seg-re{background:var(--s-re);border-color:var(--s-re)}
.swatch.seg-up{background:var(--s-up);border-color:var(--s-up)}
.swatch.seg-ot{background:var(--s-ot);border-color:var(--s-ot)}
.swatch.missing{border-color:var(--border);background:repeating-linear-gradient(45deg,var(--surface-2) 0 3px,var(--muted) 3px 5px)}
.swatch.zero{height:3px;border:0;border-radius:1px;background:var(--muted)}
.kpis .stat{flex:1 1 150px}
.stats.quad{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}
.sales-split{display:grid;gap:18px;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr))}
.sales-split .sub-head{margin-bottom:8px}
.chips{display:flex;flex-wrap:wrap;align-items:center;margin-bottom:6px}
.bar-row.wide-label{grid-template-columns:44px 1fr 40px}
.bar-fill.plain{background:var(--accent)}
.attached-list{list-style:none;margin:0;padding:0;display:grid;gap:6px}
.attached-list li{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:14px}
.attached-list .icon{color:var(--accent)}

/* tables */
.table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--border);border-radius:12px}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th,td{padding:8px 12px;text-align:left;border-bottom:1px solid var(--border);white-space:nowrap}
th{font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600;background:var(--surface-2)}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover{background:var(--surface-2)}
.table-wrap.compact th,.table-wrap.compact td{padding:8px 9px}
.table-wrap.compact th{letter-spacing:.02em}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
details.more>summary{cursor:pointer;font-weight:600;font-size:14px;color:var(--accent);margin-bottom:10px;width:max-content;max-width:100%}
.beta-states{font-size:14px;display:flex;flex-wrap:wrap;align-items:center;gap:4px}
.sub-list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.sub-list li{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:14px}

/* ratings */
.rating-grid{display:grid;gap:18px;grid-template-columns:auto 1fr;align-items:center}
.rating-summary{display:flex;align-items:center;gap:12px}
.rating-big{font-size:44px;font-weight:750;line-height:1;letter-spacing:-.03em}
.stars{display:inline-flex;gap:1px;vertical-align:-.1em}
.star{width:15px;height:15px;stroke-width:1.5}
.star.on{fill:#f5a623;stroke:#d48806}
.star.off{fill:var(--track);stroke:var(--border)}
.bars{display:grid;gap:6px;min-width:0}
.bar-row{display:grid;grid-template-columns:34px 1fr 32px;align-items:center;gap:8px;font-size:13px}
.bar-label{display:inline-flex;align-items:center;gap:3px;color:var(--muted)}
.star-sm{width:12px;height:12px;fill:var(--muted);stroke:none}
.bar-track{height:10px;border-radius:999px;background:var(--track);overflow:hidden}
.bar-fill{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,#f7b733,#f59e0b)}
.bar-fill.s2,.bar-fill.s1{background:linear-gradient(90deg,#f08a5d,#e5484d)}
.bar-num{text-align:right;color:var(--muted)}
.reviews{list-style:none;margin:0;padding:0;display:grid;gap:10px}
.reviews li{padding:10px 12px;border-radius:12px;background:var(--surface-2);border:1px solid var(--border)}
.review-head{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;align-items:center}
.review-title{margin-top:4px;font-weight:550;overflow-wrap:anywhere}

/* availability */
.avail{display:flex;align-items:center;gap:16px}
.avail-big{font-size:17px;font-weight:600;margin-bottom:4px}
.donut{flex:none}
.donut-track{fill:none;stroke:var(--track);stroke-width:10}
.donut-value{fill:none;stroke:var(--accent);stroke-width:10;stroke-linecap:round}
.donut-num{fill:var(--text);font-size:20px;font-weight:700;font-variant-numeric:tabular-nums}
.codes{list-style:none;margin:0;padding:0;display:flex;flex-wrap:wrap;gap:6px}
.codes li{padding:2px 8px;border-radius:7px;background:var(--neutral-bg);color:var(--text);border:1px solid var(--border)}

/* footer */
.foot{border-top:1px solid var(--border);padding:24px 0 40px;color:var(--muted);font-size:13px}
.foot p+p{margin-top:4px}

@media (max-width:720px){
 .wrap{padding:0 16px}
 .hero{padding:20px 0 26px;margin-bottom:24px}
 .hero-stat{min-width:0;flex:1 1 40%}
 .app-head{padding:18px}
 .app-status{align-items:flex-start;text-align:left;width:100%}
 .rating-grid{grid-template-columns:1fr}
 .kv.labelled{grid-template-columns:1fr}
 .kv.labelled dd{margin-bottom:6px}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}}
@media print{
 @page{margin:14mm}
 body{background:#fff;color:#000;font-size:11pt}
 .hero{background:none;color:#000;padding:0 0 10px;margin-bottom:16px;border-bottom:2px solid #000}
 .hero-stat{background:none;border:1px solid #999}
 .theme-toggle,.skip,.back,.card-more{display:none!important}
 .card,.panel,.app-head,.check,.stat,.reviews li{box-shadow:none!important;border-color:#bbb!important;background:#fff!important}
 .card,.panel,.check,.app-head,.tl-item,tr,.stat{break-inside:avoid}
 .app{break-before:page}
 .cards{grid-template-columns:repeat(2,1fr)}
 .card{transform:none!important}
 a{color:#000;text-decoration:none}
 .chart-scroll,.table-wrap{overflow:visible;border-color:#bbb;background:#fff}
 .chart{min-width:0}
 th,td{white-space:normal}
 .sales-chart{min-width:0}
 .badge,.chip,.bar-fill,.chart,.swatch,.app-icon,.star{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
"""

# Theme toggle: auto -> light -> dark -> auto, remembered in localStorage. The page is complete
# without it (the button stays hidden and prefers-color-scheme applies).
SCRIPT = """(function(){var k='asc-report-theme',r=document.documentElement,s=null;
try{s=localStorage.getItem(k)}catch(e){}
if(s==='light'||s==='dark'){r.setAttribute('data-theme',s)}
document.addEventListener('DOMContentLoaded',function(){
var b=document.getElementById('theme-toggle'),l=document.getElementById('theme-label');if(!b||!l)return;
function show(){var t=r.getAttribute('data-theme')||'auto';l.textContent='Theme: '+t;
b.setAttribute('aria-label','Colour theme: '+t+'. Activate to change.')}
b.hidden=false;show();
b.addEventListener('click',function(){var t=r.getAttribute('data-theme'),n=t==='light'?'dark':(t==='dark'?null:'light');
if(n){r.setAttribute('data-theme',n)}else{r.removeAttribute('data-theme')}
try{if(n){localStorage.setItem(k,n)}else{localStorage.removeItem(k)}}catch(e){}show()});});})();"""

_ICONS = {
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "x": '<path d="M6 6l12 12M18 6L6 18"/>',
    "alert": '<path d="M12 7v6"/><path d="M12 17h.01"/>',
    "info": '<path d="M12 11v6"/><path d="M12 7h.01"/>',
    "dot": '<circle cx="12" cy="12" r="3"/>',
    "minus": '<circle cx="12" cy="12" r="9"/><path d="M8 12h8"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "up": '<path d="M12 19V5M6 11l6-6 6 6"/>',
    "grid": '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/>'
            '<rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
    "moon": '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
    "shield": '<path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/><path d="M8.5 12l2.5 2.5 4.5-5"/>',
    "layers": '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/>',
    "box": '<path d="M21 8l-9-5-9 5v8l9 5 9-5z"/><path d="M3 8l9 5 9-5M12 13v8"/>',
    "plane": '<path d="M22 2L11 13"/><path d="M22 2l-7 20-4-9-9-4z"/>',
    "send": '<path d="M4 4h16v12H5.5L4 17.5z"/><path d="M8 9h8M8 12h5"/>',
    "star": '<path d="M12 2.8l2.8 5.8 6.3.9-4.6 4.4 1.1 6.3L12 17.2l-5.6 3 1.1-6.3L2.9 9.5l6.3-.9z"/>',
    "bag": '<path d="M5 8h14l-1 13H6z"/><path d="M9 8a3 3 0 0 1 6 0"/>',
    "globe": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.7 3.8 5.7 3.8 9s-1.3 6.3-3.8 9c-2.5-2.7-3.8-5.7-3.8-9S9.5 5.7 12 3z"/>',
    "badge": '<circle cx="12" cy="9" r="6"/><path d="M8.5 14L7 22l5-3 5 3-1.5-8"/>',
    "chart": '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>',
    "pulse": '<path d="M3 12h4l3-7 4 14 3-7h4"/>',
    "link": '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
}

ICON_SPRITE = ('<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false">'
               + "".join(f'<symbol id="i-{k}" viewBox="0 0 24 24">{v}</symbol>'
                         for k, v in _ICONS.items()) + "</svg>")


# --- selftest support --------------------------------------------------------------------------


def sample_sales(today: dt.date, days: int, entries: Dict[int, Json], missing: Tuple[int, ...] = (),
                 countries: Optional[List[Json]] = None, devices: Optional[List[Json]] = None,
                 other_types: Optional[List[Json]] = None) -> Json:
    """Aggregated sales section in the shape of asc_report.sales_for_app. entries and missing
    are keyed by days before today (1 = yesterday)."""
    daily = []
    for back in range(days, 0, -1):
        e = entries.get(back) or {}
        status = "missing" if back in missing else ("data" if e else "empty")
        day = {"date": (today - dt.timedelta(days=back)).isoformat(), "status": status,
               **{k: int(e.get(k) or 0) for k, _, _ in SALES_CATS},
               "proceeds": dict(e.get("proceeds") or {})}
        day["units"] = day_units(day)
        daily.append(day)
    totals = {k: sum(d[k] for d in daily) for k, _, _ in SALES_CATS}
    proceeds: Dict[str, float] = {}
    for d in daily:
        for cur, amount in d["proceeds"].items():
            proceeds[cur] = proceeds.get(cur, 0.0) + float(amount)
    published = [d["date"] for d in daily if d["status"] != "missing"]
    return {"days": days, "asOf": today.isoformat(), "from": daily[0]["date"],
            "to": daily[-1]["date"], "hasRows": any(d["units"] for d in daily),
            "totals": dict(totals, units=sum(totals.values())),
            "proceeds": {c: f"{a:.2f}" for c, a in sorted(proceeds.items())},
            "otherTypes": other_types or [], "daily": daily,
            "countries": countries or [], "countryCount": len(countries or []),
            "devices": devices or [],
            "daysPublished": len(published), "daysMissing": days - len(published),
            "missingDates": [d["date"] for d in daily if d["status"] == "missing"],
            "daysWithRows": sum(1 for d in daily if d["units"]),
            "latestPublished": published[-1] if published else None}


def sample_usage(builds: List[Json], crashes_latest: int = 0, name: str = "Team") -> Json:
    rows = [{"id": b["id"], "version": b["version"], "marketingVersion": b["marketingVersion"],
             "installs": 3 + i, "sessions": 20 - i, "crashes": crashes_latest if i == 0 else 0,
             "invites": 4, "feedback": 1 if i == 0 else 0, "start": "2025-12-07",
             "end": "2026-12-07"} for i, b in enumerate(builds)]
    return {"period": "P30D", "start": "2026-11-07", "end": "2026-12-07", "hasData": True,
            "totals": {"testersReported": 5, "activeTesters": 3, "sessions": 61,
                       "crashes": crashes_latest, "feedback": 1},
            "groups": [{"name": name, "internal": True, "testers": 4, "testersReported": 4,
                        "activeTesters": 3, "sessions": 61, "crashes": crashes_latest,
                        "feedback": 1},
                       {"name": "Broken group", "internal": False, "testers": 1,
                        "error": "GET /v1/betaGroups/x/metrics/betaTesterUsages: forbidden, HTTP 403"}],
            "builds": rows}


def sample_report() -> Json:
    """Synthetic report: a normal app, hostile review text, everything n/a, expired + stuck."""
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    today = now.date()

    def ago(days: float) -> str:
        return (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def build(num: int, mv: str, days: float, state: str = "VALID", expired: bool = False,
              attached: Optional[str] = None, ext: str = "IN_BETA_TESTING") -> Json:
        return {"id": f"b{num}", "version": str(num), "marketingVersion": mv,
                "processingState": state, "uploadedDate": ago(days), "expired": expired,
                "usesNonExemptEncryption": False, "internalBuildState": "IN_BETA_TESTING",
                "externalBuildState": ext, "attachedTo": attached}

    avail = {"availableInNewTerritories": True, "territoriesKnown": 175,
             "territories": ["AUS", "CAN", "DEU", "FRA", "GBR", "USA"]}
    price = {"manualPrices": 1, "usa": {"customerPrice": "0.0", "proceeds": "0.0",
                                        "currency": "USD"}}
    age = {"appInfoState": "READY_FOR_DISTRIBUTION", "appStoreAgeRating": "FOUR_PLUS",
           "ageRatingOverride": "NONE", "ageRatingOverrideV2": "NONE", "kidsAgeBand": None,
           "declaredContent": [], "contentRightsDeclaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
           "isOrEverWasMadeForKids": False}
    normal = {
        "app": {"name": "Sample Normal", "bundleId": "com.example.normal", "sku": "NORMAL",
                "id": "1000000001", "primaryLocale": "en-US"},
        "versions": {"versions": [
            {"id": "v2", "versionString": "2.1.0", "platform": "IOS",
             "appStoreState": "PREPARE_FOR_SUBMISSION", "appVersionState": "PREPARE_FOR_SUBMISSION",
             "releaseType": "MANUAL", "createdDate": ago(2), "flag": "in preparation/review"},
            {"id": "v1", "versionString": "2.0.0", "platform": "IOS", "appStoreState": "READY_FOR_SALE",
             "appVersionState": "READY_FOR_DISTRIBUTION", "releaseType": "AFTER_APPROVAL",
             "createdDate": ago(30), "flag": "live"}]},
        "builds": {"total": 3, "builds": [build(42, "2.1.0", 1, attached="2.1.0"),
                                          build(41, "2.1.0", 1.5), build(40, "2.0.0", 29)],
                   "attached": [{"versionString": "2.1.0", "buildId": "b42", "build": "42",
                                 "processingState": "VALID"}]},
        "reviewSubmissions": {"count": 1, "latest": {"state": "COMPLETE", "platform": "IOS",
                                                     "submittedDate": ago(28)},
                              "submissions": [{"state": "COMPLETE", "platform": "IOS",
                                               "submittedDate": ago(28)}]},
        "testflight": {"groups": [{"name": "Team", "internal": True, "allBuilds": True,
                                   "publicLinkEnabled": None, "testers": 4},
                                  {"name": "Beta", "internal": False, "allBuilds": False,
                                   "publicLinkEnabled": True, "testers": 25}]},
        "customerReviews": {"seen": 12, "total": 12, "average": 4.5,
                            "stars": {"5": 8, "4": 3, "3": 0, "2": 1, "1": 0},
                            "recent": [{"rating": 5, "title": "Great app", "createdDate": ago(3),
                                        "territory": "USA"}]},
        "purchases": {"inAppPurchases": 2, "subscriptionGroups": 1},
        "availability": avail, "price": price, "ageRating": age,
    }
    hostile = "<script>alert(1)</script>"
    evil = {
        "app": {"name": f"Reviews {hostile}", "bundleId": '"><img src=x onerror=alert(1)>',
                "sku": "EVIL", "id": '1000000002"><b>', "primaryLocale": "en-US"},
        "versions": {"versions": [
            {"id": "v1", "versionString": "1.0.0", "platform": "IOS",
             "appStoreState": "READY_FOR_SALE", "appVersionState": "READY_FOR_DISTRIBUTION",
             "releaseType": "MANUAL", "createdDate": ago(60), "flag": "live"}]},
        "builds": {"total": 1, "builds": [build(7, "1.0.0", 61)], "attached": []},
        "reviewSubmissions": {"count": 1, "latest": {"state": "UNRESOLVED_ISSUES",
                                                     "platform": "IOS", "submittedDate": ago(5)},
                              "submissions": [{"state": "UNRESOLVED_ISSUES", "platform": "IOS",
                                               "submittedDate": ago(5)}]},
        "testflight": {"groups": [{"name": hostile, "internal": True, "allBuilds": True,
                                   "publicLinkEnabled": None, "testers": 0}]},
        "customerReviews": {"seen": 3, "total": 3, "average": 1.67,
                            "stars": {"5": 0, "4": 0, "3": 1, "2": 0, "1": 2},
                            "recent": [{"rating": 1, "title": hostile, "createdDate": ago(1),
                                        "territory": "USA"},
                                       {"rating": 1, "title": '"><img src=x onerror=alert(1)>',
                                        "createdDate": ago(2), "territory": "<b>GBR</b>"},
                                       {"rating": 3, "title": "javascript:alert(1)",
                                        "createdDate": ago(4), "territory": "CAN"}]},
        "purchases": {"inAppPurchases": 0, "subscriptionGroups": 0},
        "availability": {"availableInNewTerritories": False, "territoriesKnown": 175,
                         "territories": ["USA"]},
        "price": price, "ageRating": dict(age, ageRatingOverride="SEVENTEEN_PLUS",
                                          ageRatingOverrideV2="THIRTEEN_PLUS"),
    }
    err = {"error": "GET /v1/apps/x: forbidden", "status": 403}
    all_na: Json = {"app": {"name": "Sample All N/A", "bundleId": "com.example.na", "sku": None,
                            "id": "1000000003", "primaryLocale": None}}
    for key in ("versions", "builds", "reviewSubmissions", "testflight", "customerReviews",
                "purchases", "availability", "price", "ageRating"):
        all_na[key] = dict(err)
    stuck = {
        "app": {"name": "Sample Stuck", "bundleId": "com.example.stuck", "sku": "STUCK",
                "id": "1000000004", "primaryLocale": "en-GB"},
        "versions": {"versions": [
            {"id": "v1", "versionString": "1.0.0", "platform": "IOS",
             "appStoreState": "PREPARE_FOR_SUBMISSION", "appVersionState": "PREPARE_FOR_SUBMISSION",
             "releaseType": "MANUAL", "createdDate": ago(40), "flag": "in preparation/review"}]},
        "builds": {"total": 12, "builds": [build(12, "1.0.0", 3, state="PROCESSING", ext="READY_FOR_BETA_SUBMISSION"),
                                           build(11, "1.0.0", 95, expired=True, attached="1.0.0"),
                                           build(10, "1.0.0", 97, expired=True),
                                           build(9, "1.0.0", 100, state="INVALID", expired=True)],
                   "attached": [{"versionString": "1.0.0", "buildId": "b11", "build": "11",
                                 "processingState": "VALID"}]},
        "reviewSubmissions": {"count": 0, "latest": None, "submissions": []},
        "testflight": {"groups": [{"name": "Outside", "internal": False, "allBuilds": False,
                                   "publicLinkEnabled": False, "testers": 2}]},
        "customerReviews": None,
        "purchases": {"inAppPurchases": 0, "subscriptionGroups": 0},
        "availability": {"availableInNewTerritories": False, "territoriesKnown": 175,
                         "territories": []},
        "price": {"manualPrices": 0, "usa": None},
        "ageRating": {"appInfo": None},
    }
    normal["sales"] = sample_sales(
        today, 30, {2: {"downloads": 4, "redownloads": 1, "updates": 6, "proceeds": {"USD": "2.80"}},
                    3: {"downloads": 2, "updates": 3}, 5: {"downloads": 7, "redownloads": 2},
                    9: {"downloads": 1, "other": 2, "proceeds": {"EUR": "1.40", "USD": "0.70"}},
                    15: {"updates": 12}, 22: {"downloads": 3, "redownloads": 1}},
        missing=(1,), countries=[{"code": "US", "units": 30}, {"code": "GB", "units": 8},
                                 {"code": "DE", "units": 4}, {"code": "CA", "units": 2}],
        devices=[{"device": "iPhone", "units": 38}, {"device": "iPad", "units": 6}],
        other_types=[{"code": "IA1", "label": "In-app purchase", "units": 2}])
    normal["testflightUsage"] = sample_usage(normal["builds"]["builds"])
    evil["sales"] = sample_sales(
        today, 30, {4: {"redownloads": 3, "other": 1, "proceeds": {hostile: "1.00"}}},
        missing=(1, 2), countries=[{"code": hostile, "units": 4}],
        devices=[{"device": '"><img src=x onerror=alert(1)>', "units": 4}],
        other_types=[{"code": "ZZ9", "label": f"other (code {hostile})", "units": 1}])
    evil["testflightUsage"] = sample_usage(evil["builds"]["builds"], crashes_latest=2, name=hostile)
    all_na["sales"] = {"error": "no vendor number: set VENDOR_NUMBER in .env or pass "
                                "--vendor-number", "status": None}
    all_na["testflightUsage"] = dict(err)
    stuck["sales"] = sample_sales(today, 30, {}, missing=tuple(range(1, 8)))
    stuck["testflightUsage"] = {"period": "P30D", "start": None, "end": None, "hasData": False,
                                "totals": {"testersReported": 0, "activeTesters": 0,
                                           "sessions": 0, "crashes": 0, "feedback": 0},
                                "groups": [], "builds": []}
    return {"generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "salesDays": 30,
            "apps": [normal, evil, all_na, stuck]}


class _TagBalance(HTMLParser):
    """Counts unbalanced non-void tags; used to catch broken markup in the selftest."""

    VOID = {"meta", "link", "br", "hr", "img", "input", "source", "wbr", "col", "area", "base",
            "path", "circle", "rect", "line", "use"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: List[str] = []
        self.errors = 0
        self.tags: List[Tuple[str, List[Tuple[str, Optional[str]]]]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self.tags.append((tag, attrs))
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.VOID:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.errors += 1


REMOTE_RE = re.compile(r"""(?:\b(?:src|href|action|srcset|poster|data)\s*=\s*["']?\s*(?:https?:)?//)"""
                       r"""|@import|url\(\s*["']?\s*(?:https?:)?//""", re.IGNORECASE)


def selftest_checks() -> List[Tuple[str, bool]]:
    """HTML checks for asc_report.py --selftest (no network)."""
    report = sample_report()
    page = render_html(report)
    now = parse_date(report["generatedAt"]) or dt.datetime.now(dt.timezone.utc)
    levels = [{c.level for c in derive_checks(a, now)} for a in report["apps"]]
    parser = _TagBalance()
    parser.feed(page)
    parser.close()
    scripts = [t for t, _ in parser.tags if t == "script"]
    bad_attrs = [(t, k) for t, attrs in parser.tags for k, v in attrs
                 if k.startswith("on") or (v and "javascript:" in v.lower())
                 or (k in ("href", "src") and v and not v.startswith("#"))]
    return [
        ("html: non-empty document", page.startswith("<!doctype html>") and len(page) > 5000),
        ("html: no unescaped <script>alert(1)", "<script>alert(1)" not in page),
        ("html: hostile review text escaped", "&lt;script&gt;alert(1)&lt;/script&gt;" in page
         and "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in page and "<img" not in page),
        ("html: only the theme script", len(scripts) == 1),
        ("html: no inline handlers or external links", not bad_attrs),
        ("html: no remote resources", not REMOTE_RE.search(page)),
        ("html: tags balanced", parser.errors == 0 and not parser.stack),
        ("html: n/a sections rendered", page.count("Not available (") >= 9),
        ("html: normal app only ok/info", levels[0] <= {"ok", "info"} and "ok" in levels[0]),
        ("html: hostile app has problem and warning", {"problem", "warn"} <= levels[1]),
        ("html: all-n/a app only info", levels[2] == {"info"}),
        ("html: stuck app has problem and warning", {"problem", "warn"} <= levels[3]),
        ("html: every check level rendered",
         all(f'class="check lvl-{lvl}"' in page for lvl in LEVELS)),
        ("html: status badges", all(s in page for s in ("LIVE", "IN PREPARATION", "STATUS N/A"))),
        ("html: sales panel per app", page.count(">Downloads and sales</h3>") == len(report["apps"])),
        ("html: sales KPIs, chart and table", 'class="chart sales-chart"' in page
         and "first-time downloads" in page and "Daily data table" in page),
        ("html: unpublished days hatched", 'class="day missing"' in page
         and 'fill="url(#a0-sales-chart-hatch)"' in page),
        ("html: sales empty state", "No sales or downloads in the last 30 days." in page),
        ("html: no vendor number n/a", "Not available (no vendor number" in page),
        ("html: downloads hero tile", "<dt>Downloads (30 d)</dt><dd class=\"num\">24</dd>" in page),
        ("html: TestFlight activity panel", page.count(">TestFlight activity</h3>") == 4
         and "No TestFlight activity data." in page),
        ("html: crash warning on latest build",
         any(c.title.startswith("Latest build 7: 2 TestFlight crashes")
             for c in derive_checks(report["apps"][1], now))),
        ("html: stale sales warning",
         any(c.title.startswith("Latest sales report is 8 days old")
             for c in derive_checks(report["apps"][3], now))),
        ("html: no-downloads info",
         any(c.level == "info" and c.title == "No downloads in the last 30 days"
             for c in derive_checks(report["apps"][3], now))),
    ]
