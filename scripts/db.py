"""
SQLite-compatible storage for card prices, with two tables based on
data/pokemon.sql plus a small sync_state table (see below). Backed by
libsql, in one of two modes depending on whether TURSO_DATABASE_URL /
TURSO_AUTH_TOKEN are set:

  - Both set: an embedded replica. Reads/writes still hit a local file
    (PKMNPRICES_DB_PATH, default data/pokemon.db) at full local speed, but
    it's synced with a Turso-hosted database via Store.sync() — called once
    on connect (pull), once more after schema setup (push, for a brand-new
    database), at the start of each task (so it sees what the previous task
    wrote), and on close. NOT after every write batch any more: in an
    embedded replica every write is already sent straight to the remote
    primary, so sync() adds no durability — it only pulls those same rows
    back into the local file, and doing that per batch was a large share of
    each run's wall-clock. The *remote* database is the real
    source of truth; the local file is a fast, disposable cache of it — in
    particular it is gitignored and no longer committed, which is what
    actually fixes the "pokemon.db keeps growing past GitHub's file-size
    warnings" problem (a committed SQLite file doesn't delta-compress well
    in git, so it was growing roughly by its own size every day).
  - Neither set: a plain local file, no networking — for local dev/testing
    without a Turso account. Store.sync() is then a no-op.

Tables:

  cards         - one row per card_id, latest known metadata. Upserted, so it
                  never grows past one row per card. Never holds grade/price
                  fields — a card can have zero, one, or many price_history
                  rows, graded or not, and that cardinality lives entirely in
                  price_history, not here.
  price_history - two different grains sharing one table, distinguished by
                  price_source:
                    'tcgplayer' - one row per (card_id, price_date, condition,
                      variant): a daily aggregate market_price. Re-loading the
                      same day replaces the row instead of duplicating it.
                    'ebay'      - one row per individual sold listing
                      (external_id = the API's own listing id is the real
                      dedup key). A card can have many eBay rows for the same
                      day, or even the same grade, because each is a distinct
                      sale — e.g. three separate PSA 10 sales at different
                      prices. grader/grade/grade_qualifier/sale_type/
                      listing_url are only ever populated on these rows.

data/pokemon.sql's price_history has one row per (card_id, price_date) with
aggregated price/price_min/price_max. We keep the finer grain instead (one row
per condition/variant, e.g. "Near Mint Holofoil" vs "Lightly Played Reverse
Holofoil", or per individual eBay sale) so nothing from the API response is
collapsed away.
"""

import os
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

import libsql

from common import DATA_DIR

DB_PATH = Path(os.environ.get("PKMNPRICES_DB_PATH", DATA_DIR / "pokemon.db"))
TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN")

# Rows per multi-row INSERT. Each statement is one network round trip to
# the Turso primary, so packing many rows into one statement (instead of
# executemany's one-statement-per-row) is the main write speed-up. Sized so
# rows * columns stays under 999 bound parameters — the most conservative
# SQLite limit — whatever libsql build is installed.
MAX_SQL_PARAMS = 999
# Card ids per local lookup when filtering out unchanged card rows.
READ_CHUNK = 500

# Retries for a transient Hrana/network failure against the Turso primary —
# seen in practice as a plain ValueError ("Hrana: http error: connection
# closed before message completed") several hours into a run, apparently
# from Turso dropping a long-lived embedded-replica connection mid-write.
# Without a retry, that one flaky request crashed the whole job and lost the
# exit-code-0 for an otherwise fully successful multi-hour run.
DB_RETRY_ATTEMPTS = 5
DB_RETRY_BACKOFF = 2  # seconds, doubles each attempt, capped below

# Substrings of the lower-cased error message that mark it as transient
# (network/connection-level) rather than a real data or SQL bug. Only these
# get retried — anything else is retried would just hide a genuine bug.
_TRANSIENT_DB_ERROR_MARKERS = (
    "connection closed",
    "http error",
    "connection reset",
    "broken pipe",
    "timed out",
    "timeout",
)


def _is_transient_db_error(exc: Exception) -> bool:
    if not isinstance(exc, ValueError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_DB_ERROR_MARKERS)

CARD_COLUMNS = ["card_id", "tcg_player_id", "set_id", "name", "card_number", "rarity", "card_type"]
PRICE_COLUMNS = [
    "card_id",
    "price_date",
    "price_source",
    "price_currency",
    "price_condition",
    "price_variant",
    "price",
    "price_created_at",
    "sale_type",
    "grader",
    "grade",
    "grade_qualifier",
    "listing_url",
    "external_id",
]

# Columns added after the table's first release. A card with a tcgplayer row
# already in the committed data/pokemon.db needs these added in place via
# ALTER TABLE — CREATE TABLE IF NOT EXISTS only matters for a brand-new file.
PRICE_HISTORY_NEW_COLUMNS = [
    "sale_type",
    "grader",
    "grade",
    "grade_qualifier",
    "listing_url",
    "external_id",
]

# eBay comps are individual sales, not one aggregate-per-day like tcgplayer's
# market_price: the same card/date/condition/variant can have several sales
# (different grades, or even the same grade twice at different prices), so
# tcgplayer rows (external_id always NULL) keep their old grain, and eBay
# rows (external_id = the listing's own id, always present) are deduplicated
# by that id instead.
PRICE_HISTORY_GRAIN_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS price_history_grain ON price_history (
    card_id, price_date,
    IFNULL(price_source, ''), IFNULL(price_condition, ''), IFNULL(price_variant, ''),
    IFNULL(external_id, '')
);
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS cards (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id       INTEGER NOT NULL UNIQUE,
    tcg_player_id INTEGER,
    set_id        INTEGER,
    name          TEXT,
    card_number   TEXT,
    rarity        TEXT,
    card_type     TEXT,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS price_history (
    card_id          INTEGER NOT NULL REFERENCES cards(card_id),
    price_date       TEXT NOT NULL,      -- YYYY-MM-DD; tcgplayer's snapshot date, eBay's sold_at
    price_source     TEXT,               -- 'tcgplayer' or 'ebay'
    price_currency   TEXT,
    price_condition  TEXT,
    price_variant    TEXT,
    price            REAL,               -- tcgplayer's market_price, or an eBay sale price
    price_created_at TEXT,               -- tcgplayer's price_created_at, or eBay's ingested_at
    sale_type        TEXT,               -- eBay only: auction | fixed_price | best_offer_accepted
    grader           TEXT,               -- eBay only: PSA | BGS | CGC | ...
    grade            TEXT,               -- eBay only, e.g. '10', '9.5'
    grade_qualifier  TEXT,               -- eBay only: Pristine | Black Label | null
    listing_url      TEXT,               -- eBay only
    external_id      TEXT,               -- eBay only: the listing's own id, for dedup/resume
    created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- IFNULL because SQLite treats NULLs as distinct in a unique index, and a
-- card with no prices still gets one all-NULL row per day.
{PRICE_HISTORY_GRAIN_SQL}
CREATE INDEX IF NOT EXISTS price_history_date ON price_history (price_date);

-- A tiny durable key/value store for cross-day cursors, committed to git
-- along with the rest of pokemon.db — unlike a gitignored progress file,
-- this actually survives a fresh GitHub Actions checkout. Currently holds
-- just 'price_cursor' (see fetch_prices.run()).
CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _values_clause(n_cols: int, n_rows: int) -> str:
    row = "(" + ", ".join("?" for _ in range(n_cols)) + ")"
    return ", ".join(row for _ in range(n_rows))


def _blank(v):
    return v is None or (isinstance(v, str) and v.strip() == "")


def _int(v):
    return None if _blank(v) else int(float(v))


def _str(v):
    return None if _blank(v) else str(v)


def _num(v):
    if _blank(v):
        return None
    try:
        return float(Decimal(str(v)))
    except InvalidOperation:
        return None


def to_card_row(flat_row: dict) -> dict:
    """flat_row is one row as produced by fetch_prices.flatten_card (or a line
    from master_prices.csv, same shape): card metadata + one price entry."""
    return {
        "card_id": _int(flat_row.get("id")),
        "tcg_player_id": _int(flat_row.get("tcg_player_id")),
        "set_id": _int(flat_row.get("set_id")),
        "name": _str(flat_row.get("name")),
        "card_number": _str(flat_row.get("number")),
        "rarity": _str(flat_row.get("rarity")),
        "card_type": _str(flat_row.get("card_type")),
    }


def to_price_history_row(flat_row: dict) -> dict:
    """flat_row is a tcgplayer row (flatten_card output, price_date defaults
    to snapshot_date) or an eBay row (flatten_ebay_listings output, which sets
    price_date to the listing's own sold_at)."""
    return {
        "card_id": _int(flat_row.get("id")),
        "price_date": _str(flat_row.get("price_date") or flat_row.get("snapshot_date")),
        "price_source": _str(flat_row.get("price_source")),
        "price_currency": _str(flat_row.get("price_currency")),
        "price_condition": _str(flat_row.get("price_condition")),
        "price_variant": _str(flat_row.get("price_variant")),
        "price": _num(flat_row.get("market_price")),
        "price_created_at": _str(flat_row.get("price_created_at")),
        "sale_type": _str(flat_row.get("sale_type")),
        "grader": _str(flat_row.get("grader")),
        "grade": _str(flat_row.get("grade")),
        "grade_qualifier": _str(flat_row.get("grade_qualifier")),
        "listing_url": _str(flat_row.get("listing_url")),
        "external_id": _str(flat_row.get("external_id")),
    }


class Store:
    def __init__(self, path: Path = DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.replica = bool(TURSO_DATABASE_URL and TURSO_AUTH_TOKEN)
        if self.replica:
            self._drop_orphaned_sync_metadata()
            self.conn = libsql.connect(
                str(self.path), sync_url=TURSO_DATABASE_URL, auth_token=TURSO_AUTH_TOKEN
            )
            self.sync()  # pull whatever's already on the remote before touching schema
        else:
            self.conn = libsql.connect(str(self.path))
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.sync()  # push schema (no-op unless this is a brand-new remote database)

    def _drop_orphaned_sync_metadata(self):
        """libsql refuses to open an embedded replica when its sync-state
        sidecar (<db>-info) exists but the db file itself doesn't ("invalid
        local state: metadata file exists but db file does not"). That happens
        after a fresh checkout that still carries stale sidecars, or after the
        .db was deleted by hand. The remote Turso DB is the source of truth,
        so just drop the orphans and let connect() + sync() re-pull."""
        if self.path.exists():
            return
        for suffix in ("-info", "-shm", "-wal"):
            orphan = self.path.with_name(self.path.name + suffix)
            if orphan.exists():
                orphan.unlink()

    def sync(self):
        """Reconcile the local replica with the remote Turso database (both
        directions). A no-op when there's no TURSO_DATABASE_URL/AUTH_TOKEN —
        callers never need to check self.replica themselves."""
        if self.replica:
            self._retrying(lambda: self.conn.sync(), in_transaction=False)

    def _reconnect(self):
        """Drop and reopen the libsql connection after a transient network
        failure, so the next retry isn't handed back the same broken
        connection. Only meaningful for an embedded replica — a local-only
        Store has no network to recover from."""
        try:
            self.conn.close()
        except Exception:
            pass
        if self.replica:
            self.conn = libsql.connect(
                str(self.path), sync_url=TURSO_DATABASE_URL, auth_token=TURSO_AUTH_TOKEN
            )
        else:
            self.conn = libsql.connect(str(self.path))

    def _retrying(self, fn, *, in_transaction: bool):
        """Runs fn() (wrapped in `with self.conn:` i.e. BEGIN/COMMIT, if
        in_transaction), retrying with backoff + reconnect on a transient
        Hrana/network error instead of letting one flaky request after hours
        of otherwise-successful work crash the whole run. fn must re-read
        self.conn itself (e.g. via a lambda) rather than closing over it,
        since a retry may run against a freshly reconnected connection."""
        backoff = DB_RETRY_BACKOFF
        for attempt in range(1, DB_RETRY_ATTEMPTS + 1):
            try:
                if in_transaction:
                    with self.conn:
                        fn()
                else:
                    fn()
                return
            except Exception as e:
                if not _is_transient_db_error(e) or attempt == DB_RETRY_ATTEMPTS:
                    raise
                print(
                    f"  transient database error (attempt {attempt}/{DB_RETRY_ATTEMPTS}): {e} "
                    f"— reconnecting and retrying in {backoff}s."
                )
                self._reconnect()
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def _migrate(self):
        """Add columns introduced after a pre-existing data/pokemon.db was
        first created (CREATE TABLE IF NOT EXISTS above only applies to a
        brand-new file), then rebuild the unique index to match."""
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(price_history)").fetchall()}
        missing = [c for c in PRICE_HISTORY_NEW_COLUMNS if c not in existing]
        if not missing:
            return
        with self.conn:
            for col in missing:
                self.conn.execute(f"ALTER TABLE price_history ADD COLUMN {col} TEXT")
            self.conn.execute("DROP INDEX IF EXISTS price_history_grain")
            self.conn.executescript(PRICE_HISTORY_GRAIN_SQL)

    def close(self):
        self.sync()  # push anything a caller forgot to sync before closing
        self.conn.close()

    def done_card_ids(self, price_date: str) -> set[int]:
        """Card IDs that already have price rows for a day, so a re-run
        resumes instead of re-spending credits."""
        cur = self.conn.execute(
            "SELECT DISTINCT card_id FROM price_history WHERE price_date = ?", (price_date,)
        )
        return {r[0] for r in cur.fetchall()}

    def all_card_ids(self) -> list[int]:
        """Every card_id already known in `cards`, ascending — the catalogue
        that fetch_prices.py refreshes prices for daily (no more watchlist)."""
        cur = self.conn.execute("SELECT card_id FROM cards ORDER BY card_id")
        return [r[0] for r in cur.fetchall()]

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str):
        with self.conn:
            self.conn.execute(
                "INSERT INTO sync_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_price_cursor(self) -> int | None:
        """The last card_id fetch_prices.py attempted, across all days —
        None if it has never run. Lets a new day continue right after where
        the previous one stopped instead of restarting from the first card
        in `cards` (which would otherwise never get past the first chunk of
        the catalogue, day after day)."""
        value = self.get_state("price_cursor")
        return int(value) if value is not None else None

    def set_price_cursor(self, card_id: int):
        self.set_state("price_cursor", str(card_id))

    def get_catalog_progress(self) -> tuple[int, bool]:
        """(next_page, list_done) for sync_all_cards.py's list phase,
        persisted in Turso (sync_state) instead of a JSON file so it survives
        a fresh CI checkout without needing a git commit — and so it never
        grows into a multi-hundred-KB blob that itself has to be committed
        and diffed every run (data/.progress-sync-all.json did, at 900KB+)."""
        next_page = self.get_state("catalog_next_page")
        list_done = self.get_state("catalog_list_done")
        return (int(next_page) if next_page is not None else 1, list_done == "1")

    def set_catalog_progress(self, next_page: int, list_done: bool):
        self.set_state("catalog_next_page", str(next_page))
        self.set_state("catalog_list_done", "1" if list_done else "0")

    def undetailed_card_ids(self) -> list[int]:
        """card_ids in `cards` with no price_history row at all yet — the
        detail-fetch queue for sync_all_cards.py's detail phase, computed
        from the database instead of a separately maintained JSON queue.
        Every card that's ever been priced (even with zero prices) already
        has at least one price_history row (see flatten_card), so this is
        exactly the cards phase 1/2 haven't reached yet."""
        cur = self.conn.execute(
            "SELECT card_id FROM cards WHERE card_id NOT IN "
            "(SELECT DISTINCT card_id FROM price_history) ORDER BY card_id"
        )
        return [r[0] for r in cur.fetchall()]

    def last_ebay_ingested_at(self, card_id: int) -> str | None:
        """The most recent eBay ingested_at already stored for this card, so
        the next fetch asks the API for just the listings added since then
        instead of re-paying for ones we already have."""
        row = self.conn.execute(
            "SELECT MAX(price_created_at) FROM price_history "
            "WHERE card_id = ? AND price_source = 'ebay'",
            (card_id,),
        ).fetchone()
        return row[0] if row and row[0] else None

    def last_ebay_ingested_at_bulk(self) -> dict[int, str]:
        """Same as last_ebay_ingested_at(), but for every card_id with at
        least one eBay row, in one query — read once at the start of a run
        instead of once per card."""
        cur = self.conn.execute(
            "SELECT card_id, MAX(price_created_at) FROM price_history "
            "WHERE price_source = 'ebay' GROUP BY card_id"
        )
        return {r[0]: r[1] for r in cur.fetchall() if r[1]}

    def _changed_card_values(self, card_rows: list[dict]) -> list[tuple]:
        """Collapse card_rows to one tuple per card_id (a later non-NULL
        value wins over an earlier one; a NULL never wins), then drop any
        card whose stored row would come out of the upsert unchanged.

        That lookup is a local read (microseconds on the replica file) and
        saves a remote write per card on the daily price refresh, where the
        metadata almost never changes — fewer round trips, and fewer rows
        written against the Turso plan's quota. A card the local replica
        doesn't show yet (e.g. written earlier this run, before the next
        sync) is simply upserted, which is harmless. Note this means
        cards.updated_at now marks the last real change, not the last visit."""
        merged: dict[int, list] = {}
        for r in card_rows:
            cid = r.get("card_id")
            if cid is None:
                continue
            new = [r.get(c) for c in CARD_COLUMNS]
            cur = merged.get(cid)
            if cur is None:
                merged[cid] = new
            else:
                merged[cid] = [n if n is not None else o for n, o in zip(new, cur)]
        if not merged:
            return []

        stored: dict[int, tuple] = {}
        ids = list(merged)
        cols = ", ".join(CARD_COLUMNS)
        for chunk in _chunks(ids, READ_CHUNK):
            q = f"SELECT {cols} FROM cards WHERE card_id IN ({', '.join('?' for _ in chunk)})"
            for row in self.conn.execute(q, tuple(chunk)).fetchall():
                stored[row[0]] = tuple(row)

        out = []
        for cid, new in merged.items():
            old = stored.get(cid)
            if old is not None:
                after = tuple(n if n is not None else o for n, o in zip(new, old))
                if after == old:
                    continue
            out.append(tuple(new))
        return out

    def _write_cards(self, values: list[tuple]):
        """Multi-row upsert, a few hundred cards per statement/round trip.
        A NULL in the incoming row never overwrites a known value (e.g. a
        GET /v1/cards list item has no card_type, but an earlier detail
        fetch may have stored it)."""
        cols = ", ".join(CARD_COLUMNS)
        updates = ", ".join(
            f"{c} = COALESCE(excluded.{c}, cards.{c})" for c in CARD_COLUMNS if c != "card_id"
        )
        per_stmt = MAX_SQL_PARAMS // len(CARD_COLUMNS)
        for chunk in _chunks(values, per_stmt):
            # libsql wants positional (?) params as one flat tuple.
            params = tuple(v for row in chunk for v in row)
            self.conn.execute(
                f"""INSERT INTO cards ({cols}) VALUES {_values_clause(len(CARD_COLUMNS), len(chunk))}
                    ON CONFLICT(card_id) DO UPDATE SET {updates},
                        updated_at = CURRENT_TIMESTAMP""",
                params,
            )

    def _write_prices(self, values: list[tuple]):
        """Multi-row INSERT OR REPLACE: a row with the same (card, date,
        source, condition, variant, external_id) replaces the old one, so
        re-loads stay idempotent. Within one statement rows apply in order,
        so a later duplicate wins exactly as it did with executemany."""
        cols = ", ".join(PRICE_COLUMNS)
        per_stmt = MAX_SQL_PARAMS // len(PRICE_COLUMNS)
        for chunk in _chunks(values, per_stmt):
            params = tuple(v for row in chunk for v in row)
            self.conn.execute(
                f"INSERT OR REPLACE INTO price_history ({cols}) VALUES "
                f"{_values_clause(len(PRICE_COLUMNS), len(chunk))}",
                params,
            )

    @staticmethod
    def _price_values(price_rows: list[dict]) -> list[tuple]:
        return [
            tuple(r.get(c) for c in PRICE_COLUMNS)
            for r in price_rows
            if r.get("card_id") is not None and r.get("price_date")
        ]

    def upsert_cards(self, card_rows: list[dict]):
        """Insert new cards, update changed ones by card_id (unchanged ones
        are skipped — see _changed_card_values)."""
        values = self._changed_card_values(card_rows)
        if not values:
            return
        self._retrying(lambda: self._write_cards(values), in_transaction=True)

    def save_prices(self, price_rows: list[dict]):
        """Insert price rows; a row with the same (card, date, source,
        condition, variant) replaces the old one, so re-loads are idempotent."""
        values = self._price_values(price_rows)
        if not values:
            return
        self._retrying(lambda: self._write_prices(values), in_transaction=True)

    def save_flat_rows(self, flat_rows: list[dict]):
        """Convenience: card upsert + price rows from flatten_card() output."""
        self.upsert_cards([to_card_row(r) for r in flat_rows])
        self.save_prices([to_price_history_row(r) for r in flat_rows])

    def save_batch(self, flat_rows: list[dict], cursor_card_id: int | None = None):
        """Like save_flat_rows, plus (optionally) advancing the price
        cursor, meant to be called once per batch of many cards' rows
        instead of once per card. Cards first, then prices, then the cursor,
        so the cursor never moves past rows that weren't saved. flat_rows may mix flatten_card() and
        flatten_ebay_listings() shapes; running an eBay-only row (no name/
        number/rarity) through to_card_row is harmless since upsert_cards'
        COALESCE never lets a NULL overwrite metadata already on file."""
        if flat_rows:
            self.save_flat_rows(flat_rows)
        if cursor_card_id is not None:
            self.set_price_cursor(cursor_card_id)
