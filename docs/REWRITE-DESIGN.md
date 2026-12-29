# Pretty Book Search — consolidation rewrite

Status: **proposed**, not started. Written 2026-12-29 after the AudioBookBay
incident. Nothing here is built yet.

## 1. Why

On 2026-12-29 we found the bridge to AudioBookBay had been ~98% dead for 12
days, unnoticed, while the system issued roughly 400 queries an hour at a
free community site with no API — getting the exit IP banned repeatedly.

Tracing it produced a chain of independent, individually-reasonable decisions:

1. `requested_by` is free text, so the audience value `Everyone` is a legal
   identity.
2. A migration (`app.py:97`) backfilled `requested_by` from `requested_for`
   and documented it as "the correct backfill". 2,700 rows were stamped
   `Everyone` permanently.
3. `UNIQUE(source_id, book_type)` makes "a person wants this" and "a robot
   wants this" the *same row*.
4. That conflict was resolved last-writer-wins on the identity column, so the
   24-hourly watchlist overwrote human attribution within a day, forever.
5. `/api/follows/seed-from-ll` imported 97 LazyLibrarian authors as follows in
   one instant. Its docstring correctly predicted the danger and deliberately
   withheld the scan trigger — but the safeguard was *advisory*, and the
   scheduled pass ran 4 minutes later anyway.
6. Those 97 follows included dead authors (Conan Doyle, d. 1930 — 99 requests;
   Arthur C. Clarke, d. 2008 — 36 requests, 0 ever found) and anthology
   editors, which can never resolve and so retry forever.
7. State lived in three databases (PBS, Shelfarr, LazyLibrarian) that
   disagreed. 1,947 Shelfarr rows sat in `searching` with a NULL claim
   timestamp, which its own recovery job skips — stuck since August.
8. Because no layer had authoritative state, PBS re-asked every 6 hours, and
   each retry fanned out to 6.7 upstream queries.
9. A dead upstream returned empty-but-valid results, so every layer above read
   "no matches" rather than "broken".

**None of these is a coding error.** Every one is a data-modelling or
process decision. A faster language fixes none of them. This document is
therefore about the model first and the implementation second.

## 2. Principles

- **P1 — Closed sets, not strings.** Actor, status and source are enums. An
  unrepresentable state must be unrepresentable, not merely unexpected.
- **P2 — Attribution is immutable.** A request is an event with an author.
  Machines never acquire authorship. Later interest is recorded as additional
  interest, never by mutating the original.
- **P3 — One source of truth.** One database owns request state end to end.
- **P4 — Safeguards are structural, not advisory.** If correctness depends on
  an operator running the right thing next, it is not a safeguard. (Lesson 5.)
- **P5 — Absence is an event.** Zero results, zero grabs and zero traffic are
  monitored states, not silence. A dead upstream must *look* dead.
- **P6 — Budgets are enforced at the boundary.** Per-upstream rate limits live
  in one place that all callers must pass through, not in each caller.
- **P7 — Unknown status is inert.** Any status the code does not recognise is
  treated as "do nothing", never as "work on it". (Lesson: adding `archived`
  silently reactivated 2,288 rows.)

## 3. What we keep, drop and build

### Keep
- **The browser UI.** This is the best part of the system and the reason it
  gets used: search, discovery, covers, one-click request, per-person request
  lists. Port it as-is first; improve it after parity.
- **Prowlarr** (on the LAN). Indexer definitions, per-indexer rate
  limits, FlareSolverr, VPN proxy routing are already configured and working.
  Reimplementing this buys nothing.
- **`abb_bridge`** Torznab shim, including the 2026-12-29 fix that makes a
  dead upstream return 503 instead of an empty 200.
- **Audiobookshelf** (on the LAN) as the library of record.
- **Audible / Hardcover** as catalogue sources.

### Drop
- **LazyLibrarian.** Container state is `created`; `StartedAt 0001-01-01` — it
  has never run. `LLBackend` is ~300 lines of dead code.
- **Shelfarr.** 1,947 permanently-stuck rows, an API capped at 100 rows that
  ignores paging, no release-date handling, and `cancel` implemented as a
  destructive DELETE. It is a second source of truth that disagrees with ours.

### Build
Direct path: **request → Prowlarr search → release selection → qBittorrent →
import/organise → trigger ABS scan.** Three of those are near-free API calls.
The real work is release selection and import/organise.

## 4. Data model

```
Actor        = Person(UserId) | Watchlist(FollowId) | Maintenance(JobId)
Audience     = Everyone | Person(UserId)          -- deliberately separate type
RequestState = Requested | Searching | Found | Downloading | Imported
             | NotFound | Retired | Archived
```

- `UserId` is an **Audiobookshelf user id**, not a display name — stable across
  renames. ABS already holds the household's accounts, so there are no new
  accounts and no new passwords; PBS authenticates against `POST /login` and
  stores no credentials of its own.
- `Follow { owner: UserId (NOT NULL), subject: Author|Series, created_at }`.
  No sentinel owner. The August bulk seed would have been **impossible to
  write** — there was no user to attribute 97 follows to, so the insert fails
  instead of silently stamping `Everyone`.
- A watchlist-generated request carries `Watchlist(FollowId)`; the follow
  carries `owner: UserId`. Every machine request therefore resolves to the
  human who caused it in one join. This is the two-tier model: humans
  attributed directly, machines attributed transitively.
- `requested_for` (audience) is a separate column of a separate type. It is
  legitimately `Everyone` sometimes; that is a valid answer to "who is this
  for" and never a valid answer to "who asked".

## 5. Rules that encode today's lessons

- **R1 Existence gate.** A title must be confirmed to exist and to be released
  (Audible or Hardcover) before it may enter the search loop. `audible_missing`
  exists today and has never once incremented — the check is dead in practice.
- **R2 Author liveness.** A follow on a deceased author or an anthology editor
  is a logic error, not a data-quality nit. Check at subscribe time; reject or
  warn.
- **R3 Follow retirement.** A follow producing requests with zero successful
  grabs for N cycles retires itself. Clarke's 36-for-36 failure should have
  tripped this months ago.
- **R4 Per-upstream budget.** ABB is a free community resource with no API and
  is the only source for much of this library; it gets deliberately gentle
  treatment, enforced centrally (P6), not per caller.
- **R5 Absence alarms.** Alert on *no* successful grabs in a window and on a
  collapse in search success rate — not only on errors. This is the specific
  gap that hid a 12-day outage.
- **R6 No silent empties.** Upstream failure propagates as failure (503), never
  as an empty result set.

## 6. Implementation

**Backend: Rust** (axum + sqlx + SQLite). Justified not by speed — nothing here
is slow — but because the failures were type-modelling failures, and enums plus
newtypes make them unrepresentable at compile time rather than by discipline.
Secondary benefits: one static binary, small image, low memory, no runtime
dependency drift.

**Frontend: keep the existing HTML/JS**, served by the Rust binary. It is the
feature with the most value and the least wrong with it. Rewriting it adds risk
and no benefit.

> Considered and rejected: **Blood** (github.com/anomalyco/blood). Genuinely
> interesting — compile-time ownership with no GC and no lifetime annotations —
> but its README states it is early pre-alpha with no backward compatibility
> before 1.0, it is on v0.0.23, its TLS/crypto are explicitly unaudited and not
> for production, and it does not accept outside pull requests. Wrong choice for
> an unattended household service with one maintainer.

### Endpoints to preserve (from the current app)
search, languages, genres, new-releases, ebook-genres, ebook-discover,
audiobook-bestsellers (NYT), cover proxy, users, request, my-requests,
all-requests, follows CRUD, follows/check-now, settings/config.
`follows/seed-from-ll` is **not** ported.

## 6b. Configuration UI

The settings surface should follow the conventions of the *arr applications, so
that anyone who has configured Sonarr, Radarr or Prowlarr already knows how to
drive this. Concretely:

- Left-hand settings nav with the familiar sections: **Media Management,
  Profiles, Indexers, Download Clients, Import Lists, Connect, General**.
- Indexers and Download Clients as **lists of cards**, each with Edit / Test /
  Delete, an explicit **Test** that reports a real round-trip result, and an
  add dialog that asks only for that implementation's fields.
- Quality/format profiles as first-class objects (preferred format, e.g. m4b
  over mp3; minimum seeders; size bounds) rather than scattered settings rows.
- Every setting that today lives only as a row in `settings` gets a typed
  field, a default, a help string and validation.
- Unsaved-changes guard and a visible save action, as the *arr apps have.

This replaces the current single flat config page.

## 6c. Indexer adapters are a public, pluggable interface

The repository stays public. Rather than hiding site-specific code, the
adapter boundary becomes a documented feature: the application ships the
generic machinery, and each site is an adapter that anyone can write.

### What the application ships
- The **adapter contract** (below), documented and versioned.
- The shared machinery every adapter needs and none should reimplement:
  rate limiting, the circuit breaker, caching, retry policy, and the
  per-upstream **budget gate** (P6/R4).
- An **example adapter** that runs against a fake endpoint, used by the test
  suite. No real site is bundled.

### What an adapter is
An adapter is an **out-of-process HTTP service** speaking a small Torznab-shaped
contract. This is deliberate:

- It is language-agnostic. An adapter can be written in Python, Go, TypeScript
  or anything else, which is the point of an open adapter ecosystem.
- It is already how the existing ABB bridge works, so this formalises what is
  there rather than inventing a new mechanism.
- It isolates failure. A wedged or slow adapter cannot take the host down, and
  the host can mark it unhealthy independently.

```
GET  /manifest       -> id, name, version, config schema (typed fields)
GET  /search?q=&limit=  -> releases (title, size, seeders, grab url, published)
GET  /grab?id=       -> magnet or .torrent
GET  /health         -> ok | degraded | down, with a reason
GET  /source-status  -> live upstream check, for the UI's Test button
```

Rules on the contract:
- An adapter **declares** its upstream cost (how many upstream calls one search
  makes). The host enforces the ceiling on calls *to* the adapter; an adapter
  that lies about its cost is a bug in that adapter.
- An adapter **must not** return an empty success for an upstream failure
  (R6). Failures are failures; `/health` and `/source-status` exist so the UI
  can show the truth.
- An adapter **does not** implement its own rate limiting. The host owns the
  budget, in one place (P6).

### Registration and configuration
- Adapters are registered by URL in Settings → Indexers, exactly like any other
  indexer, with Edit / **Test** / Delete.
- The add dialog renders fields from the adapter's own `/manifest`, so the host
  needs no knowledge of any particular site.
- A default install ships with no adapters configured and shows no
  site-specific settings.

### ABB
AudioBookBay becomes the first adapter, running as its own small service from
its own repository. The `ABB_*` settings keys move into that adapter's config.
`abb_bridge.py` leaves this repository's working tree.

Scope note, recorded for honesty: removing the file changes what the repository
distributes from that point on. It does not rewrite git history and does not
reach the fork that already exists. Keeping the repo public is a deliberate
choice made with that understood.

Future option, not now: WebAssembly adapters would allow in-process sandboxed
plugins. Out-of-process HTTP is chosen first because it is simpler, already
proven here, and imposes no language on adapter authors.

## 7. Phases

- **Phase 0 — stop the bleeding.** DONE 2026-12-29: ABB indexer disabled,
  rotation cron paused, 2,655 unattributable requests archived, 97 unsubscribed
  follows removed, `archived` made inert, attribution protected from machine
  overwrite.
- **Phase 1 — identity.** ABS-backed login; `UserId` on requests and follows.
  Backfill is impossible for the archived pool and will not be faked.
- **Phase 2 — direct pipeline behind a flag.** Prowlarr → qBittorrent → import
  → ABS scan, running on the ~28 live requests alongside Shelfarr.
- **Phase 3 — parity verification.** See §8. No cutover before it passes.
- **Phase 4 — cutover and removal** of Shelfarr and LazyLibrarian.
- **Phase 5 — restore the queue deliberately.** Archived-requests review UI so
  the household un-archives what is genuinely wanted; curated favourite-authors
  follow list rebuilt by hand, owned by real users. Re-enable Prowlarr
  indexer 38.

## 8. Verification

The rewrite is not trusted because it compiles.

- **Shadow mode.** New pipeline runs read-only against live requests, logging
  the release it *would* have grabbed. Compare against what Shelfarr actually
  grabbed. No writes until agreement is demonstrated.
- **Upstream budget proof.** Count real outbound queries per upstream per hour
  under synthetic load, and assert the ABB ceiling holds. The old system's
  6.7x retry amplification must be measurably absent.
- **Attribution property test.** No sequence of machine writes may ever change
  a named author. (Six cases already written and passing against the current
  SQL fix.)
- **State-machine exhaustiveness.** Every `RequestState` is handled explicitly;
  unknown states are inert by construction (P7).
- **Import correctness** against the library hygiene rules: one book per
  folder, series nesting, correct naming — verified on a scratch library.
- **Restore drill.** Prove the DB backup/restore path before Phase 4.

## 9. Known open items

- 2,655 archived requests of genuinely unknown origin. Some are real human
  requests whose attribution was overwritten (§1.4). Resolution is human
  review (Phase 5), not inference.
- The Tailscale key on this container expires ~2027-01-18.
- Prowlarr indexer 38 (AudioBookBay) is currently disabled.
