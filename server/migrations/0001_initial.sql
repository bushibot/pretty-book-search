-- Phase 1 schema. The constraints here are not belt-and-braces; they are the
-- structural half of the rules the Rust types enforce (P4: a safeguard that
-- depends on the caller doing the right thing is not a safeguard).

CREATE TABLE IF NOT EXISTS users (
    -- Audiobookshelf user id. Stable across renames, unlike a display name.
    id            TEXT PRIMARY KEY NOT NULL,
    username      TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    -- 'Everyone' is an audience, never an identity. Belongs here too, so a
    -- future migration or a hand-run UPDATE cannot reintroduce it.
    CHECK (lower(id) <> 'everyone'),
    CHECK (length(trim(id)) > 0)
) STRICT;

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY NOT NULL,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS follows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    -- NOT NULL with no sentinel. The August 2026 bulk seed wrote 97 follows
    -- with owner 'Everyone' because the column allowed it; here that insert
    -- fails instead.
    owner_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('author','series')),
    subject    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_checked_at TEXT,
    -- R3: a follow that produces requests and never a grab retires itself.
    consecutive_barren_cycles INTEGER NOT NULL DEFAULT 0,
    retired_at TEXT,
    UNIQUE(owner_id, kind, subject),
    CHECK (length(trim(subject)) > 0)
) STRICT;

CREATE TABLE IF NOT EXISTS requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id   TEXT NOT NULL,              -- Audible ASIN or equivalent
    book_type   TEXT NOT NULL CHECK (book_type IN ('audiobook','ebook')),
    title       TEXT NOT NULL,
    author      TEXT NOT NULL,
    release_date TEXT,

    -- WHO ASKED. Exactly one of the three id columns is set, enforced below.
    -- This replaces a single free-text column that at various times held a
    -- person, an audience, a job label and an author's name.
    actor_kind       TEXT NOT NULL CHECK (actor_kind IN ('person','watchlist','maintenance')),
    actor_user_id    TEXT REFERENCES users(id),
    actor_follow_id  INTEGER REFERENCES follows(id),
    actor_job        TEXT,

    -- WHO IT IS FOR. A different question with a different answer set.
    audience_kind    TEXT NOT NULL CHECK (audience_kind IN ('everyone','person')),
    audience_user_id TEXT REFERENCES users(id),

    state       TEXT NOT NULL CHECK (state IN (
                   'requested','searching','found','downloading',
                   'imported','not_found','retired','archived')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    archived_at TEXT,

    UNIQUE(source_id, book_type),

    -- Exactly one actor id, matching the declared kind.
    CHECK (
      (actor_kind = 'person'      AND actor_user_id IS NOT NULL AND actor_follow_id IS NULL AND actor_job IS NULL) OR
      (actor_kind = 'watchlist'   AND actor_user_id IS NULL AND actor_follow_id IS NOT NULL AND actor_job IS NULL) OR
      (actor_kind = 'maintenance' AND actor_user_id IS NULL AND actor_follow_id IS NULL AND actor_job IS NOT NULL)
    ),
    CHECK (
      (audience_kind = 'everyone' AND audience_user_id IS NULL) OR
      (audience_kind = 'person'   AND audience_user_id IS NOT NULL)
    )
) STRICT;

CREATE INDEX IF NOT EXISTS idx_requests_state  ON requests(state);
CREATE INDEX IF NOT EXISTS idx_requests_actor  ON requests(actor_kind, actor_user_id, actor_follow_id);

-- Append-only record of who asked for what, including the asks that did not
-- win the row. P2: later interest is recorded, never substituted. The old
-- system had nowhere to put a second asker, so it overwrote the first.
CREATE TABLE IF NOT EXISTS request_interest (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    actor_kind TEXT NOT NULL CHECK (actor_kind IN ('person','watchlist','maintenance')),
    actor_user_id   TEXT REFERENCES users(id),
    actor_follow_id INTEGER REFERENCES follows(id),
    actor_job       TEXT,
    noted_at   TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_interest_request ON request_interest(request_id);
