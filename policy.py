"""Caching rules from RFC 9111, for a shared cache.

Every function here is pure: it looks at messages and a time and returns a
decision. There is no networking and no storage in this file.
"""

import re
from email.utils import formatdate, parsedate_to_datetime
from datetime import timezone

# Statuses that may be cached without explicit freshness (RFC 9110, 15.1).
# 206 is left out because this proxy does not store partial content.
HEURISTIC_STATUSES = {200, 203, 204, 300, 301, 308, 404, 405, 410, 414, 501}
HEURISTIC_FRACTION = 0.1
HEURISTIC_MAX = 24 * 3600

SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}

_DIRECTIVE = re.compile(r'([^\s,=]+)(?:=("(?:[^"\\]|\\.)*"|[^\s,]*))?')


def cache_control(headers):
    """'max-age=60, public' -> {'max-age': '60', 'public': None}"""
    result = {}
    for name, value in _DIRECTIVE.findall(headers.get("Cache-Control", "")):
        result.setdefault(name.lower(), value.strip('"') or None)
    return result


def seconds(value):
    """Parse delta-seconds. An invalid value counts as 0, meaning stale."""
    return int(value) if value and value.isascii() and value.isdigit() else 0


def parse_date(text):
    """HTTP date -> Unix time, or None if it is missing or invalid."""
    try:
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    except (TypeError, ValueError, OverflowError, IndexError):
        return None


def http_date(timestamp):
    return formatdate(timestamp, usegmt=True)


# --- Section 3: may the response be stored? -------------------------------

def is_storable(request, response):
    asked = cache_control(request.headers)
    cc = cache_control(response.headers)
    if request.method != "GET" or response.status in (206, 304):
        return False
    if "no-store" in asked or "no-store" in cc or "private" in cc:
        return False
    # 3.5: responses to authenticated requests need explicit permission.
    if "Authorization" in request.headers and not (
            cc.keys() & {"public", "must-revalidate", "s-maxage"}):
        return False
    # 4.1: "Vary: *" never matches a later request, so storing is pointless.
    if "*" in vary_names(response.headers):
        return False
    explicit = cc.keys() & {"public", "max-age", "s-maxage"} or "Expires" in response.headers
    # Stricter than the RFC: a cookie is probably meant for one user, so
    # require the origin to say explicitly that the response is cacheable.
    if "Set-Cookie" in response.headers and not explicit:
        return False
    return bool(explicit) or response.status in HEURISTIC_STATUSES


# --- Section 4.1: Vary ----------------------------------------------------

def vary_names(headers):
    names = (n.strip().lower() for n in headers.get("Vary", "").split(","))
    return tuple(sorted({n for n in names if n}))


def vary_values(names, request_headers):
    """The request header values that selected this variant."""
    return tuple(
        None if (v := request_headers.get(n)) is None else " ".join(v.split())
        for n in names)


# --- Section 4.2: freshness and age ---------------------------------------

def freshness_lifetime(status, headers):
    """Seconds a response stays fresh (4.2.1, first match wins)."""
    cc = cache_control(headers)
    if "s-maxage" in cc:
        return seconds(cc["s-maxage"])
    if "max-age" in cc:
        return seconds(cc["max-age"])
    date = parse_date(headers.get("Date"))
    if "Expires" in headers:
        expires = parse_date(headers.get("Expires"))
        # An invalid Expires, such as "0", means already expired (5.3).
        return 0 if None in (expires, date) else max(0, expires - date)
    # 4.2.2 heuristic: 10% of the time since the last modification.
    modified = parse_date(headers.get("Last-Modified"))
    if None not in (modified, date) and (status in HEURISTIC_STATUSES or "public" in cc):
        return min(max(0, date - modified) * HEURISTIC_FRACTION, HEURISTIC_MAX)
    return 0


def current_age(entry, now):
    """Estimated seconds since the origin generated the response (4.2.3)."""
    date = parse_date(entry.headers.get("Date"))
    if date is None:
        date = entry.response_time
    apparent_age = max(0, entry.response_time - date)
    response_delay = entry.response_time - entry.request_time
    corrected_age = seconds(entry.headers.get("Age")) + response_delay
    resident_time = now - entry.response_time
    return max(apparent_age, corrected_age) + resident_time


# --- Section 4: may a stored response be used right now? --------------------

def stale_forbidden(entry):
    """Directives that prohibit serving a stale response (4.2.4)."""
    return bool(cache_control(entry.headers).keys() & {
        "no-cache", "must-revalidate", "proxy-revalidate", "s-maxage"})


def usable_without_origin(entry, request, now):
    """Return 'HIT', 'STALE' (client allows it), or None: ask the origin."""
    cc = cache_control(entry.headers)
    asked = cache_control(request.headers)
    if "no-cache" in cc or "no-cache" in asked:
        return None
    # 5.4: Pragma counts only when the request has no Cache-Control.
    if not asked and "no-cache" in request.headers.get("Pragma", "").lower():
        return None
    age = current_age(entry, now)
    if "max-age" in asked and age > seconds(asked["max-age"]):
        return None
    remaining = freshness_lifetime(entry.status, entry.headers) - age
    if remaining > 0:
        if "min-fresh" in asked and remaining < seconds(asked["min-fresh"]):
            return None
        return "HIT"
    if "max-stale" in asked and not stale_forbidden(entry):
        limit = asked["max-stale"]
        if limit is None or -remaining <= seconds(limit):
            return "STALE"
    return None


# --- Section 4.3: validation ----------------------------------------------

def validators(entry):
    """Conditional headers that ask the origin 'has this changed?' (4.3.1)"""
    result = []
    if "ETag" in entry.headers:
        result.append(("If-None-Match", entry.headers.get("ETag")))
    if "Last-Modified" in entry.headers:
        result.append(("If-Modified-Since", entry.headers.get("Last-Modified")))
    return result


def _opaque(etag):
    return etag.strip().removeprefix("W/")


def confirms(not_modified, entry):
    """Does this 304 refer to the version that we have stored? (4.3.4)"""
    new, old = not_modified.headers.get("ETag"), entry.headers.get("ETag")
    return new is None or old is None or _opaque(new) == _opaque(old)


def client_copy_is_current(request, headers):
    """Answer the client's own conditional request from the cache (4.3.2)."""
    wanted = request.headers.get("If-None-Match")
    if wanted is not None:  # takes priority over If-Modified-Since
        etag = headers.get("ETag")
        tags = re.findall(r'(?:W/)?"[^"]*"', wanted)
        return wanted.strip() == "*" or (
            etag is not None and _opaque(etag) in map(_opaque, tags))
    since = parse_date(request.headers.get("If-Modified-Since"))
    modified = parse_date(headers.get("Last-Modified"))
    return since is not None and modified is not None and modified <= since


# --- Section 4.4: invalidation --------------------------------------------

def invalidates(method, status):
    """A successful unsafe request (POST, PUT, ...) makes our copy outdated."""
    return method not in SAFE_METHODS and 200 <= status < 400
