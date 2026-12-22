import os
import sqlite3

def _default_db_path():
    """Renamed from PrettyLazyLibWrapper 2026-12-01. Existing installs keep
    their old db file (data/history lives there), fresh installs get the new
    name - never two dbs side by side."""
    new, old = "/data/pretty-book-search.db", "/data/prettylazylibwrapper.db"
    return old if os.path.exists(old) and not os.path.exists(new) else new


LOCAL_DB_PATH = os.environ.get("LOCAL_DB_PATH") or _default_db_path()

# (key, label, is_secret, default) - drives both the live config lookups below
# and the /config page's rendered form. Env vars of the same name seed a fresh
# install; values saved via /config take precedence after that.
SETTING_FIELDS = [
    ("BACKEND", "Acquisition backend: lazylibrarian or shelfarr", False, "lazylibrarian"),
    ("LL_URL", "LazyLibrarian URL", False, ""),
    ("LL_API_KEY", "LazyLibrarian API key", True, ""),
    ("SHELFARR_URL", "Shelfarr URL (used when BACKEND=shelfarr)", False, ""),
    ("SHELFARR_API_KEY", "Shelfarr API token (used when BACKEND=shelfarr)", True, ""),
    ("ABS_URL", "Audiobookshelf URL, used for the already-owned check (independent of BACKEND)", False, ""),
    ("ABS_API_KEY", "Audiobookshelf API token", True, ""),
    ("ABS_AUDIOBOOK_LIBRARY_ID", "Audiobookshelf audiobook library ID", False, ""),
    ("ABS_EBOOK_LIBRARY_ID", "Audiobookshelf ebook library ID", False, ""),
    ("QBIT_URL", "qBittorrent URL", False, ""),
    ("QBIT_USER", "qBittorrent username", False, "admin"),
    ("QBIT_PASS", "qBittorrent password", True, ""),
    ("SAB_URL", "SABnzbd URL (optional)", False, ""),
    ("SAB_API_KEY", "SABnzbd API key (optional)", True, ""),
    ("ABB_BASE", "AudioBookBay URL(s), comma-separated mirrors in order of preference - the bridge fails over to the next one automatically when a domain dies", False, "http://audiobookbay.is,http://audiobookbay.fi,http://audiobookbay.se"),
    ("BRIDGE_API_KEY", "AudioBookBay bridge API key (also set this in Prowlarr's indexer)", True, ""),
    ("ABB_PROXY_URL", "HTTP proxy for reaching AudioBookBay (e.g. http://host:port) - some ISPs block it directly, leave blank to connect direct", False, ""),
    ("NYT_API_KEY", "NYT Books API key, used for the ebook New Releases browse (developer.nytimes.com)", True, ""),
    ("ABB_MIN_REQUEST_INTERVAL", "Minimum seconds between requests to AudioBookBay - a single LL search can trigger several (one per result, for detail pages), and a 15-min cron pass searches every wanted book, so bursts add up fast. Raise this if you keep getting rate-limited/blocked.", False, "3"),
    ("ABB_MAX_PER_HOUR", "Most requests sent to AudioBookBay per hour, whatever is queued. 0 = no cap.", False, "120"),
    ("WATCHLIST_CHECK_INTERVAL_HOURS", "How often the author/series watch-list re-checks Audible for new releases", False, "24"),
    ("WATCHLIST_MAX_NEW_PER_ITEM", "Safety cap: max new audiobooks auto-requested per followed author/series in a single check pass. Prevents a newly-followed author (or a big backlog) from flooding the download queue in one go - see lazylibrarian-duplicate-books-20260822.md for why this matters.", False, "5"),
    ("WATCHLIST_REQUEST_INTERVAL_SECONDS", "Minimum seconds between individual auto-requests within a single watch-list check - each request triggers a real indexer search downstream, so this paces a prolific author's whole batch instead of firing it as one instantaneous burst.", False, "5"),
    ("STALE_REQUEST_EXPIRE_DAYS", "Days a request can sit at 'wanted' with no source found (counted from its release date if that's later) before it goes dormant - off active searching, re-checked monthly instead. 0 disables.", False, "30"),
    ("DORMANT_CHECK_DAYS", "How often each dormant request gets re-checked (Audible: cancelled? release date moved? then one fresh search if it's out). Checks are spread evenly across this window.", False, "30"),
    ("DORMANT_MAX_PER_DAY", "Cap on dormant re-checks per 24h, whatever the pile size - each one that's released triggers a real indexer search.", False, "100"),
    ("REVIVE_PER_DAY", "Max queued dormant requests moved back to 'wanted' per 24h, evenly spaced, from the revive queue (filled by revive_queue.py from a reviewed CSV). Each revival triggers a real indexer search, so keep this modest. 0 pauses reviving.", False, "50"),
    ("REVIVE_EXPIRE_DAYS", "Days a revived request gets before it re-expires (it already had one full STALE_REQUEST_EXPIRE_DAYS window)", False, "7"),
    ("SMTP_HOST", "SMTP server for request-completion emails, e.g. smtp.gmail.com", False, ""),
    ("SMTP_PORT", "SMTP port (587 for STARTTLS, standard for Gmail and most providers)", False, "587"),
    ("SMTP_USER", "SMTP username / from-address", False, ""),
    ("SMTP_PASS", "SMTP password or app password", True, ""),
    ("USER_EMAILS", "Who gets emailed when their own request finishes downloading, as 'Name:email,Name:email' - only listed users get notified; requests made as 'Everyone' are never emailed to anyone", False, ""),
]


def _db():
    conn = sqlite3.connect(LOCAL_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_settings_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()


def get_setting(key, default=""):
    conn = _db()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    finally:
        conn.close()
    if row and row["value"] not in (None, ""):
        return row["value"]
    return os.environ.get(key, default)


def set_setting(key, value):
    conn = _db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def get_users():
    raw = get_setting("USERS", "")
    return [u.strip() for u in raw.split(",") if u.strip()]


def set_users(users_list):
    set_setting("USERS", ",".join(u.strip() for u in users_list if u.strip()))


def get_user_emails():
    """Parses USER_EMAILS ('Name:email,Name:email') into a dict. Only users
    with an email set here get completion notifications - this is separate
    from USERS so household members can opt out just by not being listed."""
    raw = get_setting("USER_EMAILS", "")
    result = {}
    for pair in raw.split(","):
        if ":" not in pair:
            continue
        name, email = pair.split(":", 1)
        name, email = name.strip(), email.strip()
        if name and email:
            result[name] = email
    return result


class LiveConfig:
    """Attribute access resolves fresh from the settings db (falling back to
    env vars) on every read, so changes made on /config take effect
    immediately without a container restart."""

    _DEFAULTS = {key: default for key, _label, _secret, default in SETTING_FIELDS}

    def __getattr__(self, name):
        if name not in self._DEFAULTS:
            raise AttributeError(name)
        return get_setting(name, self._DEFAULTS[name])


cfg = LiveConfig()


def get_all_settings_masked():
    """For rendering the config form - secrets come back as a fixed placeholder
    if set, never their real value, so they're not exposed over the LAN just by
    loading the page. The frontend only sends a field's value back on save if
    the admin actually changed it."""
    out = {}
    for key, label, is_secret, _default in SETTING_FIELDS:
        value = get_setting(key, "")
        out[key] = {
            "label": label,
            "secret": is_secret,
            "value": ("••••••••" if (is_secret and value) else value),
            "set": bool(value),
        }
    out["USERS"] = {"label": "Household users", "secret": False, "value": ", ".join(get_users()), "set": True}
    return out
