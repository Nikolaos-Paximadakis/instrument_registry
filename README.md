# instrument_registry

`instrument_registry` is a shared reference-data service for real-world
financial instruments (ISIN, ISO 6166) and the legal entities that issue
them (LEI, ISO 17442). It exists so stock-related projects — starting
with `pothen_eshes` — can resolve "is this the same real company/stock?"
against actual reference data instead of fuzzy-matching free-text titles
against each other forever.

## Why this exists

`pothen_eshes` dedupes near-duplicate security titles by string
similarity (`difflib`). That catches spelling variants
(`"...S.A"` vs `"...S.A."`) but not two genuinely different-looking
titles for the same real company — e.g. `ΕΘΝΙΚΗ ΤΡΑΠΕΖΑ`/`NATIONAL BANK
OF GREECE`, or `TITAN CEMENT INTERNATIONAL S.A`/`TITAN S.A. (ΚΑ)`. An
ISIN identifies one specific instrument; an LEI identifies the issuing
entity independent of any one instrument — so a stock and a bond from the
same company share an LEI even though their ISINs differ. Anchoring to
these gives a standards-based way to resolve "same company, different
wording/instrument" instead of relying on string similarity forever.

## Phase 1 scope

Greek stocks, with ETFs (since 2026-08-09) and ATHEX-listed bonds (since
2026-10-10) alongside. Bonds were the hard one: ATHEX's own
`bonds_en.json` has no ISIN field at all (it's keyed by
`_productId`/`Symbol`), and matching on issuer name would bring back the
fuzzy matching this package exists to replace. The ISIN comes from ESMA's
FIRDS register instead — see `refresh_athex_bonds()` and "Data sources".
Warrants returned 0 live rows when re-checked 2026-10-10, so their
feed's shape is still unverified — nothing to fetch yet.

## What It Owns

- Fetching ATHEX's current listed-stocks, listed-ETFs and listed-bonds
  lists (ISIN, symbol, issuer name; a bond's ISIN comes from ESMA FIRDS)
- Looking up the LEI/legal entity behind an instrument's ISIN, via GLEIF's
  free live API
- Local SQLite cache of both (`entities` + `instruments`), plus local
  knowledge the upstream sources don't have (`instrument_aliases`,
  `lei_blacklist`)
- Fuzzy title matching against the cached reference data (advisory only —
  ranks candidates, decides nothing)

## Public Service API

**Identifiers.** `Isin` and `Lei` (from `instrument_registry`) are
`NewType`s over `str`, carried by `Instrument`, `Entity`, `Alias`,
`BlacklistEntry` and `TitleExclusion`. Public functions still take plain
`str`, but every function that writes or removes a learned row
(`add_alias`, `exclude_title_match`, `blacklist_lei` and their `remove_*`/
`unblacklist_*` counterparts) validates its identifiers first. It checks
the ISO 6166 shape and Luhn check digit for an ISIN, and the ISO 17442
shape and MOD 97-10 check digits for an LEI, and raises `ValueError` on a
typo'd or swapped one. No normalisation: lower case or whitespace is refused,
not fixed. The collectors apply the same checks to ATHEX, FIRDS and GLEIF
data (a `FeedShapeError` fails the refresh). Lookups don't validate: an
unknown or malformed identifier just finds nothing. `parse_isin()`/
`parse_lei()` and `is_valid_isin()`/`is_valid_lei()` are exported for
consumers that want the typed values themselves.

- `fetch_athex_stocks(timeout=30.0) -> list[AthexStock]` — ATHEX's current
  listed-stocks list straight from the exchange (`isin`, `symbol`, `issuer`,
  `issuer_full_name`, `market`). One HTTP call; it neither reads nor writes
  the cache. For a caller that needs exactly what is listed now, or the
  market segment, which the cache does not store. Nothing guards it against
  an empty or shortened payload the way `refresh_athex()` is guarded, so a
  caller that replaces its own data with the result must check that itself.
- `refresh_athex(db_path=None, allow_drop=False) -> int` — fetch + upsert
  ATHEX's current stock list. Safe to re-run. Stamps
  `instruments.last_seen_in_feed` on every stock in the feed and never
  deletes one that is missing, so a delisted company keeps its row, its
  ISIN and the date it was last listed (#24). That date matters because
  this cache is the only free source of a delisted security's ISIN: the
  Euronext delisted-issuers archive has almost none, and once a company
  leaves the feed nothing else serves its code. **It cannot recover the
  past** — tracking began 2026-10-03, so a row that left before then has
  `last_seen_in_feed` NULL and only `updated_at` to bound when (the
  first tracked refresh found ALPHA TRUST HOLDINGS, `GRS504003021`,
  already gone since the 2026-08-30 refresh).
  Membership is inferred from absence, so a truncated or empty response
  would read as a mass delisting. The refresh therefore raises
  `FeedShrinkError`, writing nothing, on an empty payload or one
  missing more than `MAX_DROPPED_FRACTION` (20%) of the stocks the
  previous run saw; `allow_drop=True` (`--allow-drop`) accepts it once
  confirmed against ATHEX. The baseline is the previous run's set, so a
  delisting is counted once, by the run that first misses it.
- `refresh_athex_etfs(db_path=None) -> int` — fetch + upsert ATHEX's
  current ETF list (`instrument_type='etf'`). Same safe-to-re-run
  upsert semantics as `refresh_athex()`, kept as a separate function
  and a separate upstream feed (`etfs_en.json`) rather than folded into
  `refresh_athex()`, so one failing/being skipped doesn't affect the
  other and `refresh_athex()`'s return value keeps meaning "stocks
  upserted" for existing callers. Populates `symbol` like
  `refresh_athex()` does — it originally didn't (fixed 2026-08-16), so an
  ETF ticker couldn't be resolved via `lookup_by_symbol()` at all even
  though `collector/athex.py` had parsed it into `other_names` all along.
  Re-running the refresh backfills the column on rows written before the
  fix; the single live ETF row was backfilled the same day.
  Feed membership is tracked and guarded the same way, for ETFs only:
  neither refresh judges the other's rows, since it never saw that feed.
  With one ETF listed, its delisting is an empty payload, which always
  needs `allow_drop`.
- `refresh_athex_bonds(db_path=None, allow_drop=False) -> BondRefreshResult` —
  fetch ATHEX's listed bonds and upsert them (`instrument_type='bond'`,
  `source='athex+esma_firds'`). ATHEX gives no ISIN, so each bond is
  resolved against ESMA FIRDS by exact ticker (`gnr_full_name` there *is*
  the ATHEX `Symbol`), and the maturity date must agree. A bond with no
  match, or with more than one candidate ISIN, is **not written** and is
  returned in `.unresolved` (the CLI prints it to stderr) — never
  guessed. An ISIN already cached under another type (say a stock) is also
  skipped and reported there, rather than relabelled a bond. Also fills `cfi_code` and `currency` from FIRDS. It does *not*
  write `lei`: FIRDS carries one, but `refresh_gleif()` owns linking, the
  blacklist and the `entities` row, so bonds get theirs from the same
  place as stocks. Same feed-membership stamp and shrink guard as the
  others, for bonds only; a run where FIRDS resolves nothing is an empty
  payload and trips the guard rather than reading as a mass delisting.
  **Bonds are excluded from `fuzzy_match_title*()` unless
  `instrument_type='bond'` is passed.** A bond carries its issuer's name,
  so it would tie that issuer's stock at ratio 1.0 for every company-name
  title and crowd the real match out of a caller's top N — and the
  consumer (`pothen_eshes`) calls with no type filter. `lookup_by_isin()`
  and `lookup_by_symbol()` return bonds normally.
- `refresh_gleif(db_path=None) -> GleifRefreshResult` — look up and link the
  LEI for any cached instrument that doesn't have one yet. Returns
  `.linked` and `.skipped_blacklisted`; the second exists because `linked`
  alone can't tell a run that found no LEI from one that suppressed a
  known-bad link (see `blacklist_lei()`), and those want different
  reactions. The CLI prints the skipped line only when it's non-zero.
- `lookup_by_isin(isin, db_path=None) -> Instrument | None`
- `lookup_by_lei(lei, db_path=None) -> Entity | None`
- `lookup_by_symbol(symbol, db_path=None) -> Instrument | None` — indexed
  exact-match lookup by ATHEX ticker (e.g. `"ETE"`), populated by
  `refresh_athex()` and `refresh_athex_etfs()`. The symbol also stays in `other_names` as before
  (fuzzy-matching a bare ticker is unaffected); this is an additive,
  exact-lookup path, unlike going through `fuzzy_match_title*()` to
  resolve a ticker.
- `fuzzy_match_title(title, instrument_type=None, threshold=0.75, db_path=None) -> list[Instrument]`
- `fuzzy_match_title_scored(title, instrument_type=None, threshold=0.75, db_path=None) -> list[tuple[float, str, Instrument]]`
  — same matching, also returns each match's actual best ratio and *which
  candidate string* (name, `other_names`, a linked entity's name, or a
  learned alias) produced it — a caller showing the reviewer that string,
  not just the ratio, makes a boilerplate-driven false positive visible
  at a glance instead of an unexplained confidence percentage.
- `blacklist_lei(isin, lei, reason=None, db_path=None) -> None` — records that
  GLEIF's `isin`→`lei` link is known-wrong, and clears it if already
  written. `refresh_gleif()` then looks the ISIN up but won't re-apply
  that pair, so a hand-corrected linkage stays corrected instead of
  silently reappearing (it re-queries exactly the rows with `lei IS
  NULL`, i.e. the ones you just nulled). Keyed on the pair, not the ISIN
  — if GLEIF later returns a *different*, correct LEI for that ISIN, it
  links normally. Stored in its own `lei_blacklist` table, same
  can't-be-wiped-by-a-refresh reasoning as aliases. See the known GLEIF
  data-quality note at the bottom for the case that motivated it.
- `add_alias(isin, alias_text, source, confidence=None, db_path=None) -> None` — records a
  locally-learned alternate spelling of an instrument (e.g. a consuming
  project's own confirmed human/AI title-merge decision). Stored
  separately from `instruments`/`entities` (`refresh_athex()`/
  `refresh_gleif()` never touch it, so a refresh can't wipe a learned
  alias) and consulted by both `fuzzy_match_title*()` functions as an
  extra candidate string per instrument — an exact alias hit naturally
  scores ratio 1.0. The payoff: once a consuming project has reconciled
  two spelling variants as the same instrument, a *future* occurrence of
  that exact string resolves immediately, without needing to re-run
  fuzzy-matching/LLM review to rediscover the same match again.
- **Re-recording an existing learned row keeps its `created_at`.**
  `add_alias()`, `blacklist_lei()` and `exclude_title_match()` all upsert,
  so calling one again for an existing key refreshes `source`/
  `confidence`/`reason`, but `created_at` stays "when this was first
  learned". Until 2026-10-04 all three restamped it with now(), which
  wiped the evidence in a real incident: four aliases re-added on
  2026-08-16 came out looking brand new, and a timestamp safeguard for
  `--merge-learned` fired on 0 of those 4 rows (#22).
- **Foreign keys are enforced** (#33): `connect()` turns on `PRAGMA
  foreign_keys`, which SQLite leaves off by default, so until then the
  schema's `REFERENCES` clauses were decorative. `add_alias()` and
  `exclude_title_match()` now raise `ValueError("unknown isin ...")`
  for an isin not in `instruments` instead of storing an alias no
  lookup can reach. `blacklist_lei()` has no FK on purpose and still
  accepts any isin. Only writes are checked: a row orphaned earlier
  stays put, and `--status` reports it.
- `exclude_title_match(isin, title_text, reason=None, db_path=None) -> None`
  — the inverse of `add_alias()`: records that `title_text` must never
  fuzzy-match `isin` again, even if its computed ratio would otherwise
  clear a caller's threshold. Exists because generic corporate-
  boilerplate overlap (e.g. a shared "ΣΥΜΜΕΤΟΧΩΝ Α.Ε."/"Holding S.A."
  suffix) can produce a plausible-looking ratio between two genuinely
  unrelated companies — confirmed live: "QUEST ΣΥΜΜΕΤΟΧΩΝ Α.Ε." scored
  73% against the unrelated "ADMIE (IPTO) HOLDING S.A.", ahead of its
  real match, "QUEST HOLDINGS S.A.", at 72%. Stored in its own
  `title_isin_exclusions` table (same can't-be-wiped-by-a-refresh
  reasoning as aliases/the blacklist) and consulted by both
  `fuzzy_match_title*()` functions, which drop an excluded `(title,
  isin)` pair from the candidate list entirely before ranking — not just
  scored low — so the confirmed-wrong candidate can't keep outranking
  the real one. `title_text` is stored normalized (stripped + casefolded)
  to match how matching itself normalizes before comparing.
- `remove_alias(isin, alias_text, reason=None, db_path=None) -> None` —
  undoes `add_alias()`: deletes the `(isin, alias_text)` row, e.g. to
  correct a mistaken title-merge decision, **and records the deletion as
  a tombstone** in `learned_tombstones` (see `--merge-learned` below for
  why). The tombstone is written even if there was no such row, which is
  how to record a cleanup another copy of the cache hasn't had yet.
  Re-adding the same key with `add_alias()` clears it.
- `unblacklist_lei(isin, lei, reason=None, db_path=None) -> None` —
  undoes `blacklist_lei()`: deletes the `(isin, lei)` row and records a
  tombstone, as `remove_alias()` does. Does not itself relink the LEI —
  the next `refresh_gleif()` run does that naturally, since it only
  re-queries instruments with `lei IS NULL`.
- `remove_title_exclusion(isin, title_text, reason=None, db_path=None) -> None` —
  undoes `exclude_title_match()`: deletes the `(isin, title_text)` row
  (`title_text` normalized the same way `exclude_title_match()` stores
  it) and records a tombstone, as `remove_alias()` does.
- `list_aliases(isin, db_path=None) -> list[Alias]`,
  `list_blacklisted(isin=None, db_path=None) -> list[BlacklistEntry]`,
  `list_title_exclusions(isin, db_path=None) -> list[TitleExclusion]` —
  read counterparts to `add_alias()`/`blacklist_lei()`/
  `exclude_title_match()`. Without these, what's been locally learned
  about an instrument was only visible via raw SQLite; a caller building
  a review/audit UI can now show it through the public API instead.
  `list_blacklisted()` returns every blacklisted pair if `isin` is
  omitted, or just one instrument's if given.
- `export_snapshot(db_path=None) -> bytes` — a transactionally-consistent
  snapshot of the whole cache DB, serialized to bytes (`sqlite3.
  Connection.backup()` + `serialize()`, not a raw file read, so a
  concurrent write can't be caught mid-transaction). For a consumer
  running this package against a long-lived deployed cache — where
  `add_alias()`/`exclude_title_match()` get called live, e.g. from a
  web route — to pull the learned state back down; the `instruments`/
  `entities` tables are re-fetchable from ATHEX/GLEIF, but the three
  learned tables are not recoverable from anywhere else.
- `import_snapshot(data, db_path=None, overwrite=False) -> None` — the
  restore counterpart to `export_snapshot()`: writes a snapshot into
  `db_path` via `deserialize()` + `backup()`, same primitives in
  reverse. Refuses to touch a `db_path` that already holds any data
  unless `overwrite=True` — a snapshot import is a destructive
  operation CLAUDE.md's "back it up first" rule applies to, and the
  three learned tables can't be recovered if it clobbers them by
  accident. The page copy is not FK-checked: foreign-key enforcement
  neither blocks the import nor validates it, so an orphan in the
  snapshot arrives as-is. Run `--status` afterwards.

## Installation

```bash
cd instrument_registry
uv venv
uv sync
```

## Database

By default, the local cache lives in the user's XDG data directory:

```text
${XDG_DATA_HOME:-~/.local/share}/instrument_registry/instrument_registry.db
```

Deliberately *outside* the package source tree, so that reinstalling,
cleaning or re-cloning the package can't destroy it. That matters mainly
for `instrument_aliases`: the ATHEX/GLEIF rows are re-fetchable at any
time by `refresh_athex()`/`refresh_gleif()`, but locally-learned aliases
are not recoverable from any external source. (Moved here 2026-07-24;
it previously sat at `src/instrument_registry/db/instrument_registry.db`,
inside the package.)

Schema changes to an existing table (as opposed to a brand-new one)
need an explicit migration, since `CREATE TABLE IF NOT EXISTS` only
handles a table that doesn't exist yet — `db/models.py`'s `_migrate()`
runs on every `connect()`, guarded by checking `PRAGMA table_info`
first, so it's a no-op on a DB that's already current. This is how
`instruments.symbol` was added without requiring every already-deployed
cache to be manually altered.

**Back it up**: `uv run python -m instrument_registry --backup` — see
BACKUP.md for what's backed up, where, and how to restore. It runs
against a *deployed* cache too (`--root` a path on the persistent
volume); the manifest's `git_head` is best-effort and comes back null
where there's no `git` binary, rather than aborting the backup, which is
what it did until 2026-08-17.

## CLI

```bash
python -m instrument_registry --refresh-athex          # [--allow-drop], see refresh_athex()
python -m instrument_registry --refresh-athex-etfs
python -m instrument_registry --refresh-athex-bonds    # [--allow-drop]; prints unresolved symbols
python -m instrument_registry --refresh-gleif
python -m instrument_registry --backup
python -m instrument_registry --status
python -m instrument_registry --merge-learned <snapshot.db>
```

### `--merge-learned`

Copies locally-learned rows (`instrument_aliases`, `lei_blacklist`,
`title_isin_exclusions`), and the tombstones recording deletions from
them, from a snapshot into a cache. Exists because
there is more than one live copy of this database — this machine's, and
`pothen_eshes`'s deployed one — and only these three tables can drift
in a way no refresh can repair. (The deployed copy's Fly volume has been
frozen since 2026-11-28, while `pothen_eshes` moves to a Contabo VPS
(#42). A content comparison that day found local equal or ahead on every
learned table, so the VPS copy is seeded from local.)

`export_snapshot()`/`import_snapshot()` already move a *whole* database,
which is the wrong tool for reconciling two live copies: importing to
carry four aliases across also discards everything the destination
learned in the meantime. So this is deliberately narrow:

- **never loses a row silently** — inserts, never updates; the only
  deletion is a destination row the source holds a *newer tombstone*
  for (below), which is listed in the preview and kept inside the
  tombstone so it can be put back
- **learned tables only** — `instruments`/`entities` are left alone even
  where the source has more of them; those come from a refresh, and
  seeding them from a stale snapshot plants rows upstream no longer agrees
  with
- **idempotent**, on each table's natural key
- **provenance preserved** — `created_at` is carried across verbatim, not
  restamped. A restore that rewrites it destroys the only evidence that
  dates a loss, which is precisely what made the 2026-08-16 alias loss so
  hard to place

Rows whose ISIN the destination doesn't have are skipped and reported
rather than inserted: both alias and exclusion tables reference
`instruments(isin)`, so such a row would be unreachable by every lookup
here. Refresh the destination, then merge again. `--db-path` picks the
destination.

**It previews by default and writes only under `--apply`**, because an
additive merge cannot carry a deletion. A row present in the source and
missing from the destination has two readings that look identical from
here — the destination never received it, or the destination
*deliberately deleted* it — and merging is right for the first and
destructive for the second.

That is not hypothetical. On 2026-08-16 four aliases were "restored"
into the local cache from an old backup after a count comparison read
99→95 as silent loss. They were corrupted strings: an unbounded
boilerplate regex had stripped `ΚΟ`/`ΑΕ` without word boundaries, so
ΑΕΡΟΛΙΜΕΝΑΣ became `ΡΟΛΙΜΕΝΑΣ` and ΧΑΛΚΟΥ became `ΧΑΛ Υ`, and they had
been deliberately deleted from both copies a week earlier. Merging in
that direction would have put all four back into production.

A timestamp heuristic for this was tried and **rejected**: flagging
source rows older than the destination's newest row fires on 0 of the 4
rows it exists for, because `add_alias()` stamps `now()` rather than
preserving origin — the act that creates the hazard erases the evidence.
A guard that stays silent while looking like protection is worse than
none, so the tool reports and lets a human decide instead of inferring
intent.

What actually settles such a case is **reachability**: whether the
stored string appears in, or derives from, any real title in the
consumer's corpus. A string reachable from nothing can never be matched,
so its absence is a fix, not a loss. That corpus lives in the consumer,
so this package can raise the question but not answer it.

**Reachability has a precondition, and it fails destructively.**
Normalize whitespace *before* stripping boilerplate — `" ".join(
title.split())` first, never after. Consumer titles come from PDFs and a
line break can land anywhere, including mid-word or mid-phrase:
`MIG ΑΝΩΝΥΜΟΣ\nΕΤΑΙΡΕΙΑ\nΣΥΜΜΕΤΟΧΩΝ (KO)` is a real title. A stripper
run over the raw string never sees `ΑΝΩΝΥΜΟΣ ΕΤΑΙΡΕΙΑ` as a phrase and
leaves it in, while the harvest path works from normalized text and
removes it — same title, two different cores, and a good alias is
reported unreachable. Normalized first, the same corpus gives 183
aliases and 0 orphans.

Note the direction of that failure: the check reports corruption that
isn't there, and whoever trusts it deletes a legitimate row. A check
whose false positives are destructive must state its preconditions.

The same trap catches naive substring tests, and it has a specific fix.
`LIKE '%ΡΟΛΙΜΕΝΑΣ%'` matches the intact `ΑΕΡΟΛΙΜΕΝΑΣ` it was meant to
tell apart from the corrupted form; `LIKE '%ΡΙΝΘΟΥ%'` returns three good
`ΚΟΡΙΝΘΟΥ` rows. **The corruption's signature is the space** — the eaten
`ΚΟ`/`ΑΕ` leaves one where the intact word has a letter — so anchor on
it: `'% ΡΟΛΙΜΕΝΑΣ%'` and `'% ΡΙΝΘΟΥ%'` both return 0 on the same
183-row cache.

Better still, **don't pattern-match for corruption when you can test for
it**: equality against the known-bad strings returns 0, and a
reachability sweep returns 0 orphans. Both are immune to this class of
error; no `LIKE` is. Use a pattern to explore, never to conclude.

**Tombstones (#23, 2026-10-04) make deletion an additive fact.**
`remove_alias()`/`unblacklist_lei()`/`remove_title_exclusion()` write a
row to `learned_tombstones` as well as deleting, and `--merge-learned`
carries those across like any other learned row. When a key has both a
tombstone and a live row, **the newer timestamp wins**: the tombstone's
`deleted_at` against the row's `created_at`.

- A stale copy's row predates the deletion, so the tombstone wins. A
  source row is shown as `x … deleted here` and not reinstated; a
  destination row is shown as `-` and, under `--apply`, deleted.
- A deliberate re-add after the deletion creates a fresh row stamped
  now(), so the row wins and the older tombstone is dropped.

This depends on `created_at` meaning "first learned", which only became
true with #22. Rows restamped before that carry later dates than they
should, but every tombstone postdates the fix, so none can outrank one.
For the same reason, **a tombstone recorded now for an older cleanup
must carry today's date** (which is what calling `remove_alias()` now
does), with the real date in `reason`. Back-dating one to 2026-08-09
would lose to the four corrupted aliases restamped on 2026-08-16.

Tombstones only cover deletions made through those three functions. A
row deleted by hand, or before 2026-10-04, is still just missing, which
is why the preview stays the default.

### `--status`

Reports what a cache actually contains and what's missing from it.
Read-only — it never fetches and never writes, so it's safe to point at a
deployed cache (`--db-path` to pick one, `--json` for machine-readable
output). Exits non-zero when something needs a human, so it works as a
cron or post-deploy check rather than only as something to read.

It exists because *shipping code is not the same as updating the cache*,
and this package has now hit that twice, in two different shapes:
`instruments.symbol` sat NULL for weeks because nobody re-ran
`refresh_athex()`; `refresh_athex_etfs()` shipped and was simply never
run anywhere, so the cache held zero ETFs and no migration notice could
have fired. Both were invisible until someone happened to look. So
`--status` asks, of any cache on any machine, without needing its
history:

- **has each refresh ever run here?** — answered from the
  `instrument_type` rows it owns, not from a run-history table, which a
  restored or copied-down cache would carry over staler than the data
- **is what it owns complete?** — a row of its type with a NULL column
  that refresh backfills means the row predates a change and only a
  re-run fixes it (exactly the `symbol` case)
- **has feed membership ever been recorded?** — a type whose rows all
  have `last_seen_in_feed` NULL is a problem until a refresh stamps
  them, since every run without it loses the date of whatever delists
  meanwhile. Rows no longer in the latest feed are counted
  (`not_in_latest_feed`) but are never a problem: that is the column
  doing its job. It is deliberately not a backfill column, because a row
  that left before tracking began stays NULL for good. A cache that
  predates the column is read without migrating it.
- **has a learned table shrunk since the last backup?** — compared
  against the `row_counts` `--backup` already writes into each
  snapshot's `MANIFEST.json`. Only the learned tables alarm: `instruments`
  shrinking is just ATHEX delisting something, while
  `instrument_aliases`/`lei_blacklist`/`title_isin_exclusions` are
  recoverable from nowhere. Added after four learned aliases went missing
  between two backups (restored 2026-08-16) with nothing watching the count.
  It reads backups from `--backup-root`, else
  `$INSTRUMENT_REGISTRY_BACKUP_ROOT`, else the developer-machine default —
  the same resolution `--backup` uses, so set the env var once in an
  environment whose disk doesn't look like this machine's. Until
  2026-10-04 there was no env var, and a deployed container always failed
  this check against a path it could never have (#21). A missing backup
  stays a problem wherever the root points: the env var relocates the
  check, it doesn't silence it.
- **does every reference resolve?** — `PRAGMA foreign_key_check`, one
  problem per table with orphaned rows (`foreign_key_violations` in
  `--json`). Writes have been FK-checked only since #33, so this is how
  an older or imported cache gets checked.

A NULL `lei` is reported but never counted as a problem — plenty of
smaller Greek issuers have no registered LEI at all, and `refresh_gleif()`
re-queries those every run by design.

## Data sources

- **ATHEX**: `https://athens.euronext.com/sites/default/files/
  json_data_files/{stocks,etfs}_en.json` — static JSON files (no auth),
  one per product type. The site sits behind Cloudflare bot protection
  that blocks a plain/generic HTTP client; `collector/athex.py` uses a
  browser-header + HTTP/2 client to get through (confirmed live
  2026-07-19), the same trick `pothen_eshes.http_client` uses for
  hellenicparliament.gr's Akamai protection. `bonds_en.json` is fetched
  too but has no ISIN field (59 rows, re-confirmed 2026-10-10); it
  carries `Maturity`, which is what makes the FIRDS join checkable.
  `warrants_en.json` is a sibling feed that returned 0 rows on the same
  date, so isn't fetched.
- **ESMA FIRDS**: `https://registers.esma.europa.eu/solr/esma_registers_firds/select`
  — the EU register of every instrument admitted to an EU venue, used
  only for bond ISINs (`collector/esma.py`). It is the register's own
  web-UI Solr endpoint, not a documented API, so it can change without
  notice; the live test (`tests/test_esma_collector.py`) is what would
  notice. No Cloudflare problem — plain HTTP works. Gotchas, all hit
  live 2026-10-10: a bond on ENAX (EN.A. Growth, e.g. `ROENB1`) is not
  on mic `XATH`, so filtering on XATH alone silently loses it; one
  instrument can have several FIRDS records with the same ISIN; terminated
  instruments stay in the register (`status` `TERM`); and `sort=id asc`
  timed out (504) on 1 of 4 calls where the unsorted query never did, so
  the fetch doesn't sort and retries a 5xx.
- **GLEIF**: `https://api.gleif.org/api/v1/lei-records?filter[isin]=...`
  — GLEIF's free, no-auth, live search API, queried per-ISIN rather than
  bulk-downloading their full global "Golden Copy" file (Phase 1 only
  needs the ~150 entities behind ATHEX's own stock list, not GLEIF's
  entire global dataset).

## Testing

```bash
uv run pytest
```

Most tests run against small hand-seeded SQLite fixtures. A separate,
explicitly-run live test actually hits the real ATHEX/GLEIF sources to
confirm the collectors still work against them:

```bash
INSTRUMENT_REGISTRY_LIVE_TESTS=1 uv run pytest
```

Static checks, which gate a merge alongside the tests:

```bash
uv run ruff check src tests
uv run pyright
```

pyright runs in `strict` mode over all of `src/` and `standard` mode over `tests/`. pytest turns warnings
into errors. The package ships `py.typed`, so a consumer's
type checker sees these annotations.

The collectors read every feed field through `collector/_json.py`, which
checks its type as it reads it. A feed that changes shape, for example a
field that turns into a number, an object or null, fails the refresh with a
`FeedShapeError` naming the feed, row and field, instead of storing a
wrong-typed value in the cache. `FeedShapeError` subclasses `KeyError`, so a
missing field raises the same kind of error as before.

## Notes

- Used in-process by consumers (e.g. `pothen_eshes`); not an HTTP
  service itself.
- `instrument_type` is hardcoded to `'stock'` for every ATHEX-sourced row
  — that source is stocks-only, not a guess.
- `cfi_code`/`currency` are NULL for every ATHEX-sourced row today —
  ATHEX's own stock-list JSON doesn't carry either field. Left as an open
  choice for whenever a source that does is added.
- `fuzzy_match_title()` matches against both the instrument's own
  name/other_names (ATHEX, English-only) *and*, when linked, the
  entity's legal_name/other_names (GLEIF, often Greek) — found and fixed
  same session (2026-07-19) after a live smoke test showed a Greek-script
  query for National Bank of Greece matching nothing, since ATHEX's own
  data never has a Greek name.
- **Known GLEIF data-quality issue (found live 2026-07-19, worked around
  locally):** GLEIF's own `filter[isin]=...` API currently returns
  Piraeus Bank's LEI (`213800OYHR1MPQ5VJL60`) for ISIN `GRK014011008`
  (ATHEX-listed as `MERMEREN KOMBINAT A.D. PRILEP`, an unrelated North
  Macedonian company) — confirmed this isn't a bug in `collector/
  gleif.py` (it correctly reflects records[0] from GLEIF's response, and
  a raw live query returns exactly one record, the wrong one). Piraeus
  Bank's own correct ATHEX entry (`GRS831003009`) is separately, and
  correctly, linked to the same LEI, so this is a genuine duplicate/wrong
  linkage on GLEIF's end, not this package's. Found by a consumer
  (`pothen_eshes`) auditing its own confirmed title merges against this
  package's data — several unrelated Greek bank-related titles were
  scoring falsely high against Mermeren Kombinat's (wrongly) Piraeus-Bank
  entity names. Corrected locally by nulling `instruments.lei` for that
  one ISIN; **note this will silently recur** on a future `refresh_gleif()`
  run (it only re-queries instruments with `lei IS NULL`, and GLEIF's
  live data hasn't changed) unless GLEIF's own registry is fixed
  upstream or this package grows a way to blacklist a known-bad
  ISIN→LEI link — not built, since one confirmed bad case wasn't enough
  to justify the added mechanism yet.
  **It did recur, exactly as predicted, on a `refresh_gleif()` run
  2026-07-24** — that run's entire output was "linked 1 instruments", and
  the 1 was this. A second occurrence was enough to justify the
  mechanism, so `blacklist_lei()` (above) now exists and this pair is
  recorded in it; a live `refresh_gleif()` on 2026-07-24 confirmed the
  link no longer comes back.
- **Known fuzzy-matching false positive (found live 2026-07-29, fixed via
  `exclude_title_match()`):** "QUEST ΣΥΜΜΕΤΟΧΩΝ Α.Ε." (Quest Holdings)
  scored 73% against the unrelated "ADMIE (IPTO) HOLDING S.A.", ahead of
  its real match, "QUEST HOLDINGS S.A.", at 72% — both wrong candidates
  share the generic "ΣΥΜΜΕΤΟΧΩΝ Α.Ε." ("Holding Company S.A.") suffix,
  which `SequenceMatcher`'s whole-string ratio can't tell apart from a
  genuine name match. Unlike the GLEIF case above, this isn't bad
  upstream data — the string similarity really is that high — so the fix
  is a title-level exclusion, not a blacklisted ISIN→LEI pair.
  `exclude_title_match()` (consumer-facing: `pothen_eshes`'s
  `/securities/top-titles/isin-duplicates` review page, "not a match —
  exclude" button next to a listed candidate) drops the excluded `(title,
  isin)` pair from the ranking outright, letting the real candidate take
  its place. Live-verified the same session: after excluding, a fresh
  `fuzzy_match_title_scored("QUEST ΣΥΜΜΕΤΟΧΩΝ Α.Ε")` call no longer lists
  ADMIE at all, and correctly ranks QUEST HOLDINGS S.A. first.
