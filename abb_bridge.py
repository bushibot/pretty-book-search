import os
import collections
import re
import json
import time
import random
import logging
import threading
import urllib.parse
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query, Request
from fastapi.responses import Response, RedirectResponse
from requests.adapters import HTTPAdapter

from settings import cfg

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("abb-bridge")

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
CACHE_TTL = 600  # seconds, avoid re-hitting a detail page repeatedly across requests

app = FastAPI()

_detail_cache: dict[str, tuple[float, dict]] = {}

# LL's own cron re-searches every wanted book every 15 minutes, but a given
# audiobook only ever shows up on ABB once - checking dozens of times a day
# is pure wasted load against a scraped site with no real API. One real check
# per book per day is plenty (new releases don't appear more than once a
# week per the household's own usage), and this doubles as the on-demand
# path too: whichever request happens to be the first one for a given book
# that day (cron or a human searching) is the one that actually reaches ABB;
# everything else that day for the same book is served from this cache.
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SEARCH_CACHE_PATH = os.path.join(DATA_DIR, "abb_search_cache.json")
SEARCH_CACHE_TTL = 24 * 60 * 60
_search_cache_lock = threading.Lock()


def _load_search_cache() -> dict:
    try:
        with open(SEARCH_CACHE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_search_cache(cache: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SEARCH_CACHE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, SEARCH_CACHE_PATH)


def _book_key(q: str, author: str, title: str) -> str:
    raw = q or f"{author} {title}"
    return re.sub(r"\s+", " ", raw.strip().lower())

HEALTH_CACHE_TTL = 120  # seconds - a real connectivity check on every poll would
                        # itself look like scraping traffic against the site
_health_cache: dict = {"status": "unknown", "checked_at": None, "detail": ""}


# ABB_BASE may list several mirrors, comma-separated, in order of preference.
# ABB loses domains without warning (audiobookbay.lu went NXDOMAIN worldwide
# 2026-12-01 while the site itself kept running on .is/.fi/.se), so a single
# hardcoded domain turns into a silent all-day outage. fetch() fails over to
# the next mirror on a network-level failure and remembers whichever answered.
# Links in ABB's own pages still hardcode dead domains, so every ABB URL is
# re-pointed at the active mirror before it's used.
ABB_HOST_RE = re.compile(r"^https?://(?:www\.)?(?:the)?audiobookbay\.[a-z]{2,}", re.I)
_active = {"base": None}


# A mirror may be pinned to an IP as "https://audiobookbay.lu|176.97.124.219":
# the domain's DNS is gone (NXDOMAIN since 2026-12-01) but the server still
# serves it with a valid certificate (Sectigo, to 2027-01-13), so connecting to
# the IP with the real hostname for SNI + cert check gives proper HTTPS.
def _parse_mirrors() -> list[tuple[str, str | None]]:
    out = []
    for m in (cfg.ABB_BASE or "").split(","):
        m = m.strip()
        if not m:
            continue
        base, _, ip = m.partition("|")
        out.append((base.strip().rstrip("/"), ip.strip() or None))
    return out


def abb_mirrors() -> list[str]:
    return [b for b, _ in _parse_mirrors()]


def _pin_for(base: str) -> str | None:
    return dict(_parse_mirrors()).get(base)


class _PinnedSNIAdapter(HTTPAdapter):
    """Connects to an IP but does TLS (SNI + certificate verification) for the
    real hostname - works through the HTTP CONNECT proxy too, since the proxy
    is only ever asked for the IP."""

    def __init__(self, hostname, **kw):
        self._hostname = hostname
        super().__init__(**kw)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        pool_kwargs["server_hostname"] = self._hostname
        pool_kwargs["assert_hostname"] = self._hostname
        return host_params, pool_kwargs


_sessions: dict = {}


def _get(url: str, timeout: int):
    """requests.get, except URLs on a pinned mirror go to its IP with correct TLS."""
    for base, ip in _parse_mirrors():
        if ip and url.startswith(base):
            parsed = urllib.parse.urlsplit(base)
            key = (parsed.hostname, ip)
            if key not in _sessions:
                sess = requests.Session()
                sess.mount(f"https://{ip}", _PinnedSNIAdapter(parsed.hostname))
                _sessions[key] = sess
            ip_url = f"{parsed.scheme}://{ip}" + url[len(base):]
            r = _sessions[key].get(ip_url, headers={**HEADERS, "Host": parsed.hostname},
                                   timeout=timeout, proxies=_proxies(), allow_redirects=False)
            if r.is_redirect and r.headers.get("location", "").startswith("/"):
                r = _sessions[key].get(f"{parsed.scheme}://{ip}" + r.headers["location"],
                                       headers={**HEADERS, "Host": parsed.hostname},
                                       timeout=timeout, proxies=_proxies(), allow_redirects=False)
            r.url_display = url
            return r
    r = requests.get(url, headers=HEADERS, timeout=timeout, proxies=_proxies())
    r.url_display = r.url
    return r


def abb_base() -> str:
    mirrors = abb_mirrors()
    return _active["base"] if _active["base"] in mirrors else (mirrors[0] if mirrors else "")


def rebase(url: str) -> str:
    """Point any ABB-domain (or site-relative) URL at the active mirror."""
    if url.startswith("/"):
        return abb_base() + url
    return ABB_HOST_RE.sub(abb_base(), url, count=1)


def _mirror_failure(e: Exception) -> bool:
    """True if the failure says 'this domain is unusable' rather than 'this
    page has a problem' - only these trigger failover to the next mirror."""
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        return True  # includes DNS failure, ProxyError (proxy can't resolve/reach), SSLError
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return e.response.status_code >= 500 or e.response.status_code in (401, 403)
    return False


def _proxies():
    """Some ISPs (confirmed: Comcast) silently block audiobookbay.lu outright -
    routing through an HTTP proxy (e.g. a VPN sidecar) works around that. Empty
    setting means connect direct, same as before this existed."""
    url = cfg.ABB_PROXY_URL
    return {"http": url, "https": url} if url else None


def check_abb_health() -> dict:
    """Cached, so the frontend can poll this often without adding real load
    against the site itself."""
    now = time.time()
    if _health_cache["checked_at"] and now - _health_cache["checked_at"] < HEALTH_CACHE_TTL:
        return _health_cache
    try:
        fetch(abb_base() + "/", timeout=10)
        _health_cache.update(status="ok", detail="")
    except ABBPaused as e:
        # Cap reached is our own limit, not an outage.
        _health_cache.update(status="down" if _breaker["fails"] else "ok", detail=str(e))
    except Exception as e:
        _health_cache.update(status="down", detail=str(e))
    _health_cache["base"] = abb_base()
    _health_cache["checked_at"] = now
    return _health_cache


_rate_lock = threading.Lock()
_last_request_at = 0.0


class BudgetExceeded(Exception):
    """This request's time budget would run out waiting in the ABB queue."""


def _throttle(deadline: float | None = None):
    """Every outbound request to ABB funnels through fetch() (search pages
    and detail pages alike), so this is the one place that needs to enforce
    spacing. A single LL search can fan out into several detail-page fetches,
    and LL's cron searches every wanted book in one pass - without this,
    a household with a handful of wanted books can burst dozens of requests
    within seconds, which reads as bot/abuse traffic to ABB's own protection.

    A perfectly exact interval every time is itself a bot signature real
    traffic never has, so jitter is added on top - never subtracted, since
    the whole point is guaranteeing a floor, not averaging one."""
    global _last_request_at
    with _rate_lock:
        min_interval = float(cfg.ABB_MIN_REQUEST_INTERVAL or 3)
        jitter = random.uniform(0, min_interval * 0.5)
        wait = _last_request_at + min_interval + jitter - time.time()
        if deadline and time.time() + max(wait, 0) > deadline:
            raise BudgetExceeded()
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.time()


class ABBPaused(Exception):
    """Not sent: every mirror failed recently, or the hourly cap is used up."""


# When every mirror fails, stop asking for a while instead of retrying all of
# them for every queued search. Without this a block fed itself: ~12,000 failed
# requests/day (Dec 2026) at a server that was only refusing our VPN address.
PAUSE_FIRST = 60
PAUSE_MAX = 2 * 60 * 60
_breaker_lock = threading.Lock()
_breaker = {"fails": 0, "until": 0.0}
_sent: collections.deque = collections.deque()


def _gate() -> bool:
    """Raise ABBPaused unless this request may go out. After a pause expires
    only one caller gets through to probe; returns True for that caller."""
    now = time.time()
    with _breaker_lock:
        if now < _breaker["until"]:
            raise ABBPaused(f"AudioBookBay not answering - next try in {int(_breaker['until'] - now)}s")
        if _breaker["fails"]:
            _breaker["until"] = now + 120  # longer than one pass over the mirrors
            return True
    return False


def _count_request(probe: bool):
    cap = int(float(cfg.ABB_MAX_PER_HOUR or 0))
    now = time.time()
    with _breaker_lock:
        if not probe and now < _breaker["until"]:
            raise ABBPaused("paused while this request was queued")
        while _sent and now - _sent[0] > 3600:
            _sent.popleft()
        if cap and len(_sent) >= cap:
            raise ABBPaused(f"hourly AudioBookBay cap ({cap}) reached")
        _sent.append(now)


def _all_failed(probe: bool):
    with _breaker_lock:
        if not probe and time.time() < _breaker["until"]:
            return  # another request already started this pause
        _breaker["fails"] += 1
        pause = min(PAUSE_FIRST * 2 ** min(_breaker["fails"] - 1, 20), PAUSE_MAX)
        _breaker["until"] = time.time() + pause
    log.warning("every ABB mirror failed (%d in a row) - pausing %ds", _breaker["fails"], pause)


def _answered():
    with _breaker_lock:
        _breaker.update(fails=0, until=0.0)


def _probe_cancelled():
    """The probe never reached ABB, so let the next caller probe instead."""
    with _breaker_lock:
        if _breaker["fails"]:
            _breaker["until"] = 0.0


def fetch(url: str, timeout: int = 20, deadline: float | None = None) -> tuple[str, str]:
    """Returns (html, final_url) - final_url lets callers detect when ABB
    silently redirected a search away from the results page.

    ABB URLs are tried on the active mirror first, then each other configured
    mirror in turn if the domain itself is unusable (see _mirror_failure)."""
    path = ABB_HOST_RE.sub("", url, count=1)
    if path == url:  # not an ABB URL - no failover
        _throttle(deadline)
        r = _get(url, timeout)
        r.raise_for_status()
        return r.text, r.url_display
    probe = _gate()
    current = abb_base()
    order = [current] + [m for m in abb_mirrors() if m != current]
    last_err = None
    for base in order:
        try:
            _throttle(deadline)
            _count_request(probe)
        except (BudgetExceeded, ABBPaused):
            if probe and last_err is None:
                _probe_cancelled()
            elif last_err is not None:
                _all_failed(probe)  # ran out of time, but nothing answered
            raise
        try:
            r = _get(base + path, timeout)
            r.raise_for_status()
        except Exception as e:
            if not _mirror_failure(e):
                _answered()  # the site replied, this page is just bad
                raise
            log.warning("ABB mirror %s unusable (%s), trying next", base, type(e).__name__)
            last_err = e
            continue
        if base != _active["base"]:
            if _active["base"]:
                log.warning("ABB failed over %s -> %s", _active["base"], base)
            _active["base"] = base
        _answered()
        return r.text, r.url_display
    _all_failed(probe)
    raise last_err


_SIZE_RE = re.compile(r"File Size:\s*(?:<[^>]+>)?\s*([\d.]+)\s*(?:<[^>]+>)?\s*([KMGT])B", re.I)


def _listing_info(post) -> dict:
    """Size / language / posted date straight from a search-results entry, so a
    search never needs a detail-page fetch."""
    html = str(post)
    info = {"size_bytes": 0, "language": "", "posted": ""}
    m = _SIZE_RE.search(html)
    if m:
        info["size_bytes"] = int(float(m.group(1)) * {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[m.group(2).upper()])
    m = re.search(r"Language:\s*([A-Za-z]+)", post.get_text(" "))
    if m:
        info["language"] = m.group(1)
    m = re.search(r"Posted:\s*([0-9]{1,2} [A-Za-z]{3} [0-9]{4})", post.get_text(" "))
    if m:
        info["posted"] = m.group(1)
    m = re.search(r"Format:\s*([A-Za-z0-9]+)", post.get_text(" "))
    info["format"] = m.group(1).upper() if m else ""
    return info


# ---------- seeders: real counts from the release's HTTP trackers ----------
# ABB pages don't show seeders, and Shelfarr won't auto-grab under its
# min-seeders bar (3). Reporting a made-up number would bring back the
# zero-seed stalled downloads of 2026-08 (lazylibrarian-seeder-triage), so ask
# the trackers - HTTP(S) ones only, through the same VPN proxy (UDP can't go
# through an HTTP proxy and would expose the home IP).
SCRAPE_TTL = 6 * 60 * 60
_scrape_cache: dict = {}


def _scrape_one(announce: str, info_hash: str):
    if "/announce" not in announce:
        return None
    url = announce.replace("/announce", "/scrape") + "?info_hash=" + urllib.parse.quote(bytes.fromhex(info_hash))
    try:
        r = requests.get(url, timeout=4, proxies=_proxies(), headers=HEADERS)
        m = re.search(rb"8:completei(\d+)e", r.content)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def seeders_for(detail: dict) -> int | None:
    h = detail.get("info_hash")
    if not h:
        return None
    hit = _scrape_cache.get(h)
    if hit and time.time() - hit[0] < SCRAPE_TTL:
        return hit[1]
    from concurrent.futures import ThreadPoolExecutor
    http = [t for t in detail.get("trackers") or [] if t.startswith("http")][:6]
    if not http:
        return None
    with ThreadPoolExecutor(len(http)) as ex:
        counts = [c for c in ex.map(lambda t: _scrape_one(t, h), http) if c is not None]
    best = max(counts) if counts else None
    _scrape_cache[h] = (time.time(), best)
    return best


# ---------- background detail prefetch ----------
# Searches return immediately with what's cached; uncached detail pages are
# fetched afterwards (through the normal throttle) so the NEXT search for the
# same book has a hash, real seeders and a direct magnet.
_prefetch_q: list = []
_prefetch_lock = threading.Lock()
_prefetch_started = [False]


def _prefetch_worker():
    while True:
        with _prefetch_lock:
            url = _prefetch_q.pop(0) if _prefetch_q else None
        if not url:
            time.sleep(2)
            continue
        try:
            if not cached_detail(url):
                parse_detail(url)
        except Exception as e:
            log.warning("prefetch failed for %s: %s", url, e)


def prefetch(urls):
    with _prefetch_lock:
        for u in urls:
            if u not in _prefetch_q and len(_prefetch_q) < 200:
                _prefetch_q.append(u)
        if not _prefetch_started[0]:
            threading.Thread(target=_prefetch_worker, daemon=True).start()
            _prefetch_started[0] = True


def decorate_title(title: str, info: dict) -> str:
    """Shelfarr's release_scorer awards language (25) and format (10) points
    from words in the release title; ABB titles carry neither, so a correct
    ABB hit lost to wrong NZBs that say 'English'. Add them from the listing."""
    tags = []
    if info.get("language"):
        tags.append(info["language"])
    tags.append(("Audiobook " + info.get("format", "")).strip())
    return f"{title} [{'] ['.join(tags)}]"


def search_abb(query: str, limit: int = 25, deadline: float | None = None) -> list[dict]:
    """Search ABB and return a list of {title, url} for candidate books.
    Empty query falls back to the homepage's recent-releases listing, so
    indexer connection tests (which probe with no query) get real results."""
    is_search = bool(query.strip())
    if is_search:
        # ABB's search silently redirects to the homepage for queries
        # containing uppercase letters - lowercase everything sent to it.
        url = f"{abb_base()}/?s={urllib.parse.quote_plus(query.lower())}"
    else:
        url = abb_base() + "/"
    html, final_url = fetch(url, deadline=deadline)
    if is_search and "?s=" not in final_url:
        # ABB silently bounced the search back to the homepage instead of
        # showing (possibly empty) results - treat as zero matches rather
        # than parsing the homepage's unrelated recent-releases listing.
        log.warning("search for %r was redirected to %s, treating as no results", query, final_url)
        return []
    soup = BeautifulSoup(html, "lxml")
    results = []
    seen = set()
    posts = soup.select("div.post")
    if posts:
        for post in posts:
            a = post.select_one("div.postTitle a[href*='/abss/']")
            if not a:
                continue
            href = rebase(a.get("href", ""))
            title = a.get_text(strip=True)
            if not title or href in seen:
                continue
            seen.add(href)
            results.append({"title": title, "url": href, **_listing_info(post)})
            if len(results) >= limit:
                break
        return results
    for a in soup.select('a[href*="/abss/"]'):
        # ABB's pages mix the live mirror with dead hardcoded domains, so the
        # same book appears under several hosts - dedupe after re-pointing.
        href = rebase(a.get("href", ""))
        if not href or href in seen:
            continue
        # skip nav/pagination links that aren't real book pages
        if href.rstrip("/").split("/")[-1] == "":
            continue
        title = a.get_text(strip=True)
        if not title:
            continue
        seen.add(href)
        results.append({"title": title, "url": href})
        if len(results) >= limit:
            break
    return results


DETAIL_CACHE_PATH = os.path.join(DATA_DIR, "abb_detail_cache.json")
_detail_lock = threading.Lock()


def _detail_key(url: str) -> str:
    return ABB_HOST_RE.sub("", url, count=1)  # mirror-independent


def cached_detail(url: str) -> dict | None:
    """A torrent's hash/trackers never change, so detail pages are fetched at
    most once ever and kept on disk."""
    with _detail_lock:
        try:
            return json.load(open(DETAIL_CACHE_PATH)).get(_detail_key(url))
        except Exception:
            return None


def _store_detail(url: str, result: dict):
    with _detail_lock:
        try:
            cache = json.load(open(DETAIL_CACHE_PATH))
        except Exception:
            cache = {}
        cache[_detail_key(url)] = result
        tmp = DETAIL_CACHE_PATH + ".tmp"
        json.dump(cache, open(tmp, "w"))
        os.replace(tmp, DETAIL_CACHE_PATH)


def parse_detail(url: str, deadline: float | None = None) -> dict | None:
    """Fetch a book detail page and extract hash/trackers/size (cached forever)."""
    url = rebase(url)
    hit = cached_detail(url)
    if hit:
        return hit

    try:
        html, _ = fetch(url, deadline=deadline)
    except BudgetExceeded:
        raise
    except Exception as e:
        log.warning("failed to fetch detail page %s: %s", url, e)
        return None

    soup = BeautifulSoup(html, "lxml")

    info_hash = None
    for td in soup.find_all("td"):
        text = td.get_text(strip=True)
        if text in ("Info Hash:", "Info:"):
            nxt = td.find_next_sibling("td")
            if nxt:
                candidate = nxt.get_text(strip=True)
                if re.fullmatch(r"[a-fA-F0-9]{40}", candidate):
                    info_hash = candidate
                    break

    if not info_hash:
        return None

    trackers = sorted(set(re.findall(r'(?:udp|https?)://[a-zA-Z0-9.\-]+:\d+/announce', html)))

    title_tag = soup.find("h1") or soup.find("title")
    title = title_tag.get_text(strip=True) if title_tag else url.rstrip("/").split("/")[-1]

    size_bytes = 0
    for td in soup.find_all("td"):
        if td.get_text(strip=True) == "File Size:":
            nxt = td.find_next_sibling("td")
            if nxt:
                m = re.search(r'([\d.]+)\s*(MB|GB|KB)', nxt.get_text(strip=True), re.I)
                if m:
                    val = float(m.group(1))
                    unit = m.group(2).upper()
                    mult = {"KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[unit]
                    size_bytes = int(val * mult)
            break

    result = {
        "title": title,
        "info_hash": info_hash,
        "trackers": trackers,
        "size_bytes": size_bytes or 0,
        "url": url,
    }
    _store_detail(url, result)
    return result


STOPWORDS = {"a", "an", "the", "of", "and", "book", "novel"}


def significant_words(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9']+", text.lower())
    return {w for w in words if w not in STOPWORDS and len(w) > 1}


def filter_relevant(candidates: list[dict], query: str, min_overlap: float = 0.5) -> list[dict]:
    """Keep only search results whose title actually overlaps with the query.
    ABB's own search returns loosely-related noise; without this, junk
    results get passed upstream as if they were real matches."""
    q_words = significant_words(query)
    if not q_words:
        return candidates
    kept = []
    for c in candidates:
        t_words = significant_words(c["title"])
        overlap = len(q_words & t_words) / len(q_words)
        if overlap >= min_overlap:
            kept.append(c)
    return kept


def build_magnet(item: dict) -> str:
    # xt must stay as literal "urn:btih:<hash>" - strict magnet parsers
    # (e.g. Prowlarr/MonoTorrent) reject it if the colons get percent-encoded,
    # so this part is built by hand instead of going through urlencode().
    parts = [f"xt=urn:btih:{item['info_hash']}", f"dn={urllib.parse.quote(item['title'])}"]
    for t in item["trackers"]:
        parts.append(f"tr={urllib.parse.quote(t, safe=':/')}")
    return "magnet:?" + "&".join(parts)


CAPS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<caps>
  <server version="1.0" title="AudioBookBay Bridge" strapline="ABB Torznab bridge"/>
  <limits max="50" default="25"/>
  <searching>
    <search available="yes" supportedParams="q"/>
    <book-search available="yes" supportedParams="q,author,title"/>
  </searching>
  <categories>
    <category id="3030" name="Audio/Audiobook"/>
  </categories>
</caps>"""


def rss_item(item: dict) -> str:
    """Items with a known hash carry the magnet directly; the rest carry a
    /grab link that resolves the detail page only if this release is chosen
    (Shelfarr follows a redirect to magnet: - qbittorrent.rb resolve logic)."""
    if not item.get("info_hash"):
        return rss_item_lazy(item)
    magnet = build_magnet(item)
    title = (
        item["title"]
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    pub_date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    magnet_xml = magnet.replace("&", "&amp;")
    return f"""    <item>
      <title>{title}</title>
      <guid isPermaLink="false">abb-{item['info_hash']}</guid>
      <link>{magnet_xml}</link>
      <comments>{item['url']}</comments>
      <pubDate>{pub_date}</pubDate>
      <size>{item['size_bytes']}</size>
      <category>3030</category>
      <enclosure url="{magnet_xml}" length="{item['size_bytes']}" type="application/x-bittorrent"/>
      <torznab:attr name="category" value="3030"/>
      <torznab:attr name="size" value="{item['size_bytes']}"/>
      <torznab:attr name="infohash" value="{item['info_hash']}"/>
      <torznab:attr name="magneturl" value="{magnet_xml}"/>
      <torznab:attr name="seeders" value="{item.get('seeders') or 0}"/>
      <torznab:attr name="peers" value="{item.get('seeders') or 0}"/>
      <torznab:attr name="downloadvolumefactor" value="0"/>
      <torznab:attr name="uploadvolumefactor" value="1"/>
    </item>"""


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def rss_item_lazy(item: dict) -> str:
    pub_date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    link = _xml(item["grab_link"])
    guid = _xml("abb-" + _detail_key(item["url"]).strip("/").split("/")[-1])
    return f"""    <item>
      <title>{_xml(item["title"])}</title>
      <guid isPermaLink="false">{guid}</guid>
      <link>{link}</link>
      <comments>{_xml(item['url'])}</comments>
      <pubDate>{pub_date}</pubDate>
      <size>{item.get('size_bytes') or 0}</size>
      <category>3030</category>
      <enclosure url="{link}" length="{item.get('size_bytes') or 0}" type="application/x-bittorrent"/>
      <torznab:attr name="category" value="3030"/>
      <torznab:attr name="size" value="{item.get('size_bytes') or 0}"/>
      <torznab:attr name="seeders" value="0"/>
      <torznab:attr name="peers" value="0"/>
      <torznab:attr name="downloadvolumefactor" value="0"/>
      <torznab:attr name="uploadvolumefactor" value="1"/>
    </item>"""


def rss_wrapper(items: list[dict]) -> str:
    body = "\n".join(rss_item(i) for i in items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>AudioBookBay Bridge</title>
    <description>ABB Torznab bridge</description>
{body}
  </channel>
</rss>"""


# Prowlarr marks an indexer failed (and backs it off for up to a day) when it
# doesn't answer in time. Before 2026-12-01 every search also fetched a detail
# page per result through the shared 3s+jitter ABB queue, so a burst of
# Shelfarr searches timed out and the bridge sat in Prowlarr backoff from
# 2026-11-06 on - ABB effectively unused for a month. Now: one ABB request per
# search, a hard time budget, and detail pages only on grab.
SEARCH_BUDGET_SEC = 45
# A book AudioBookBay does not have today is overwhelmingly unlikely to appear in six
# hours, but at 6h every no-result book came back round four times a day, for ever - the
# single biggest source of the continuous load that gets our exit IP tarpitted (measured
# 2026-12-29: 136,802 of 138,831 searches since 12-05 returned nothing). 14 days still
# re-checks a missing book ~26 times a year, which is ample for a back catalogue, and the
# app's own dormant/revive trickle already handles the "did it show up yet" question on a
# deliberate schedule.
EMPTY_CACHE_TTL = 14 * 24 * 60 * 60


@app.get("/api")
def api(
    request: Request,
    apikey: str = Query(default=""),
    t: str = Query(default="search"),
    q: str = Query(default=""),
    author: str = Query(default=""),
    title: str = Query(default=""),
    limit: int = Query(default=25),
):
    if t == "caps":
        return Response(content=CAPS_XML, media_type="application/xml")

    if apikey != cfg.BRIDGE_API_KEY:
        return Response(
            content='<?xml version="1.0"?><error code="100" description="Invalid API key"/>',
            media_type="application/xml",
            status_code=401,
        )

    base = str(request.url).split("?")[0].rsplit("/", 1)[0]

    def respond(cands):
        items = []
        for c in cands:
            d = cached_detail(c["url"]) if c.get("url") else None
            if not d and c.get("info_hash"):  # pre-2026-12-01 cache entries held full details
                d = c
            info = {"language": c.get("language", ""), "format": c.get("format", "")}
            name = decorate_title(c.get("title") or (d or {}).get("title", ""), info)
            if d:
                items.append({**d, "title": name, "size_bytes": c.get("size_bytes") or d.get("size_bytes") or 0,
                              "seeders": seeders_for(d)})
            else:
                items.append({**c, "title": name, "grab_link": f"{base}/grab?" + urllib.parse.urlencode({"u": c["url"], "apikey": apikey})})
        prefetch([c["url"] for c in cands if c.get("url") and not cached_detail(c["url"])])
        log.info("q=%r -> %d results (%d with magnet)", book_key, len(items), sum(1 for i in items if i.get("info_hash")))
        return Response(content=rss_wrapper(items), media_type="application/xml")

    book_key = _book_key(q, author, title)
    with _search_cache_lock:
        cached = _load_search_cache().get(book_key)
    if cached:
        ttl = SEARCH_CACHE_TTL if cached.get("items") else EMPTY_CACHE_TTL
        if time.time() - cached["checked_at"] < ttl:
            return respond(cached["items"])

    # ABB's own search is a fussy WordPress fuzzy search - try progressively
    # narrower queries, but within the time budget.
    attempts = []
    for a in ([q] if q else []) + ([f"{author} {title}"] if author and title else []) + \
             ([title] if title else []) + ([author] if author else []):
        if a not in attempts:
            attempts.append(a)
    attempts = attempts[:3] or [""]
    search_terms = q or f"{author} {title}".strip()
    deadline = time.time() + SEARCH_BUDGET_SEC

    candidates, errored, err_reason = [], False, ""
    for attempt in attempts:
        try:
            found = search_abb(attempt, limit=min(limit, 50), deadline=deadline)
        except BudgetExceeded:
            log.warning("search budget used up before %r - returning what we have, not caching", attempt)
            errored = True
            err_reason = "AudioBookBay did not answer within the search budget"
            break
        except ABBPaused:
            errored = True
            err_reason = "AudioBookBay unreachable - bridge circuit breaker is open"
            break
        except Exception as e:
            log.error("search failed for %r: %s", attempt, e)
            errored = True
            err_reason = f"AudioBookBay request failed: {e.__class__.__name__}"
            continue
        relevant = filter_relevant(found, search_terms) if attempt else found
        if relevant:
            candidates = relevant
            break

    # Shelfarr may not search this book again for a long time, so give its first
    # look real hashes + seeders: fetch the top uncached detail pages now if the
    # budget allows (the rest are prefetched in the background).
    for c in candidates[:2]:
        if cached_detail(c["url"]):
            continue
        if deadline - time.time() < 15:
            break
        try:
            parse_detail(c["url"], deadline=deadline - 8)
        except BudgetExceeded:
            break
        except Exception as e:
            log.warning("inline detail fetch failed for %s: %s", c["url"], e)

    if candidates or not errored:
        with _search_cache_lock:
            cache = _load_search_cache()
            cache[book_key] = {"checked_at": time.time(), "items": candidates}
            _save_search_cache(cache)

    # A dead upstream has to LOOK dead. Returning an empty-but-valid feed here is exactly what
    # let a 12-day ABB outage pass unnoticed (2026-12-17..28): Prowlarr saw a healthy indexer
    # that simply found nothing, so it never entered failure backoff and raised no health
    # warning, and Sonarr/Radarr/Shelfarr could not tell "not on ABB" from "ABB is down".
    # Only 503 when we have NOTHING *and* we know why: a genuinely empty result set (ABB
    # answered, no matches) must stay a 200, or every miss would look like an outage.
    if errored and not candidates:
        log.warning("q=%r -> 503 no service: %s", book_key, err_reason)
        return Response(
            content=f'<?xml version="1.0"?><error code="900" description="{_xml(err_reason)}"/>',
            media_type="application/xml",
            status_code=503,
        )
    return respond(candidates)


@app.get("/grab")
def grab(u: str = Query(...), apikey: str = Query(default="")):
    """Resolve one ABB release to its magnet, only when it's actually chosen."""
    if apikey != cfg.BRIDGE_API_KEY:
        return Response(status_code=401)
    if not (ABB_HOST_RE.match(u) or u.startswith("/abss/")) or "/abss/" not in u:
        return Response(status_code=400)  # only ever fetch ABB book pages
    d = parse_detail(u)
    if not d:
        return Response(status_code=404)
    return RedirectResponse(build_magnet(d), status_code=302)


@app.get("/health")
def health():
    """Reports this bridge's own liveness, not the upstream site - use
    /source-status for whether AudioBookBay itself is reachable."""
    return {"status": "ok"}


@app.get("/source-status")
def source_status():
    return check_abb_health()
