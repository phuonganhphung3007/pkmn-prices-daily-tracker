"""
Daily price collection job.

For every card already in pokemon.db's `cards` table (the full catalogue, not
a hand-picked watchlist), calls GET /v1/cards/:id (1 credit each) and stores
one price_history row per TCGplayer price entry returned (a card with 5
condition/variant rows produces 5 rows). It then also calls
GET /v1/cards/:id/listings/ebay (1 credit per listing returned, Pro+ only)
and stores every eBay sold comp — including PSA/BGS/CGC graded sales — into
the same table.

Writes to:
  data/pokemon.db - SQLite cards + price_history tables; see db.py

(This used to read config/watchlist.csv and also append to
data/master_prices.csv / data/snapshots/YYYY-MM-DD.csv. Both dropped: the
watchlist was a small hand-picked subset of cards, but the `cards` table —
filled by sync_all_cards.py — is now the actual source of what's trackable,
so refreshing prices for it directly covers everything the watchlist did and
far more, with one fewer file to keep in sync. The CSVs were pure-append and
git-committed; an unbounded one eventually produced a 100MB+ blob in this
repo's history and broke the daily workflow's push. The DB doesn't have
either problem: it's upserted/deduplicated, not appended, and it's the only
thing committed now.)

Resume support: a single persistent cursor (db.Store.get/set_price_cursor,
stored in pokemon.db itself so it survives a fresh CI checkout) remembers the
last card_id attempted, across days — not just within one day. Each run
continues right after that card, so a run that only gets partway through the
catalogue today picks up tomorrow exactly where it stopped instead of
restarting from the first card_id in `cards` (which would otherwise mean the
back of the catalogue never gets reached at all). Once the cursor reaches the
last card_id, the next card wraps back around to the first one — so once
every card has been priced at least once, this naturally becomes a rolling
daily refresh of the whole catalogue instead of a one-time backfill. eBay
fetches resume separately and incrementally within that: each card's `since`
is the newest ingested_at already stored for it, so a later pass over the
same card only pays for listings added since the last time it was visited.

Writes (and the cursor) are batched instead of per-card — flushed every
BATCH_CARDS cards or BATCH_SECONDS seconds, whichever comes first — and each
flush packs many rows into each INSERT (see db.py), so a run costs a handful
of database round trips instead of thousands. API calls run on a background
thread (common.Prefetcher) so they keep going while a batch is written. A crash
between flushes re-fetches at most one batch's worth of cards next run
(their rows were never persisted, so nothing is duplicated); that's the
tradeoff for not paying a round trip per card. `--max-minutes` bounds how
long a run goes before it flushes and exits cleanly on its own, so GitHub
Actions never has to kill it mid-write.
"""

import argparse
import time
from datetime import date

import db
from common import ApiClient, CreditBudgetExhausted, Deadline, Prefetcher, StopAfter

EBAY_PAGE_LIMIT = 20
# Safety caps so one card with an unexpectedly long eBay sales history can't
# loop forever / blow a run's whole credit or time budget on its own; a card
# past either cap just picks up the rest via `since` on a later run. Found
# the hard way (Step 0 of the Nov 2026 timeout investigation): a single card
# cost 1,225 credits and ~50 sequential requests before the per-task budget
# check caught it — the budget check only looks at what's left *before* a
# call, so it can't stop one abnormally expensive card from blowing straight
# through an allocation mid-card. EBAY_CARD_CREDIT_CAP is a second,
# independent guard that bails out of *this card's* pagination specifically,
# regardless of how much task/daily budget remains.
EBAY_MAX_PAGES = 10
EBAY_CARD_CREDIT_CAP = 100

# Batch writes instead of one round trip per card: rows pile up in memory
# and get flushed together, whichever comes first.
BATCH_CARDS = 250
BATCH_SECONDS = 60


def flatten_card(card: dict, today: str) -> list[dict]:
    """One row per price entry. A card with no prices yet still gets one
    row (with price fields blank) so db.upsert_cards still records it."""
    set_info = card.get("set") or {}
    base = {
        "snapshot_date": today,
        "id": card.get("id"),
        "tcg_player_id": card.get("tcg_player_id"),
        "name": card.get("name"),
        "number": card.get("number"),
        "rarity": card.get("rarity"),
        "set_id": set_info.get("id"),
        "card_type": card.get("card_type"),
    }

    prices = card.get("prices") or []
    if not prices:
        row = dict(base)
        row.update(
            price_source=None,
            price_currency=None,
            price_condition=None,
            price_variant=None,
            market_price=None,
            price_created_at=None,
        )
        return [row]

    rows = []
    for p in prices:
        row = dict(base)
        row.update(
            price_source=p.get("source"),
            price_currency=p.get("currency"),
            price_condition=p.get("condition"),
            price_variant=p.get("variant"),
            market_price=p.get("market_price"),
            price_created_at=p.get("created_at"),
        )
        rows.append(row)
    return rows


def fetch_ebay_listings(client: ApiClient, card_id: int, since: str | None = None) -> list[dict]:
    """Pages GET /cards/:id/listings/ebay (1 credit per listing returned).
    `since` filters on the API's own ingested_at, so passing the newest
    ingested_at we already have in the DB fetches only what's new.

    Bails out early — independent of the task/daily credit budget — once
    this card alone has cost EBAY_CARD_CREDIT_CAP credits, so one card with
    an unusually long sale history can't eat an entire run's budget or time
    by itself. Whatever wasn't fetched is picked up on a later run via
    `since` once the rest of the catalogue has had its turn."""
    params = {"sort": "date_desc", "limit": EBAY_PAGE_LIMIT}
    if since:
        params["since"] = since

    start_charged = client.credits_charged_today
    listings: list[dict] = []
    cursor = None
    for page_num in range(EBAY_MAX_PAGES):
        if client.credits_charged_today - start_charged >= EBAY_CARD_CREDIT_CAP:
            print(
                f"    card {card_id}: eBay fetch capped at {EBAY_CARD_CREDIT_CAP} credits "
                f"for this card ({len(listings)} listing(s) so far, {page_num} page(s)) — "
                "rest picked up via `since` on a later run."
            )
            break
        page_params = dict(params)
        if cursor:
            page_params["cursor"] = cursor
        resp = client.get(f"/cards/{card_id}/listings/ebay", params=page_params)
        listings.extend(resp.get("data") or [])
        pagination = resp.get("pagination") or {}
        if not pagination.get("has_more"):
            break
        cursor = pagination.get("next_cursor")
        if not cursor:
            break
    return listings


def flatten_ebay_listings(card_id: int, listings: list[dict]) -> list[dict]:
    """One row per eBay sold listing, in the same flat-row shape fetch_card
    rows use, ready for db.to_price_history_row. price_date is the listing's
    own sold_at (not today) since these are historical individual sales, not
    a daily aggregate like tcgplayer's market_price."""
    rows = []
    for item in listings:
        rows.append(
            {
                "id": card_id,
                "price_date": item.get("sold_at"),
                "price_source": "ebay",
                "price_currency": item.get("currency"),
                "price_condition": None,
                "price_variant": item.get("variant"),
                "market_price": item.get("price"),
                "price_created_at": item.get("ingested_at"),
                "sale_type": item.get("sale_type"),
                "grader": item.get("grader"),
                "grade": item.get("grade"),
                "grade_qualifier": item.get("grade_qualifier"),
                "listing_url": item.get("listing_url"),
                "external_id": item.get("id"),
            }
        )
    return rows


def run(client: ApiClient, store: db.Store, deadline: Deadline | None = None) -> dict:
    """The price-history task: TCGplayer + eBay listings for cards in
    `cards`, continuing from the persistent price_cursor (see module
    docstring) rather than restarting from the first card_id every run.
    Stops early (without raising) if `client` runs out of credits — either
    the real daily limit, or a soft per-task allocation set via
    client.set_allocation() by an orchestrator sharing today's budget across
    multiple tasks — or if `deadline` expires first, so a run inside GitHub
    Actions exits with a final flush instead of getting killed mid-write.
    Caller owns the Store's lifecycle."""
    today = date.today().isoformat()
    store.sync()  # pull anything the catalog phase wrote this run (new cards, cursor)
    card_ids = store.all_card_ids()
    n = len(card_ids)
    if n == 0:
        print("No cards in `cards` yet — nothing to price.")
        return {"fetched": 0, "failed": 0, "remaining": 0, "stopped_early": False}

    cursor = store.get_price_cursor()
    if cursor is None:
        start = 0
        print(f"Catalogue has {n} card(s); no price_cursor yet — starting from the top.")
    else:
        # First card_id strictly after the cursor; wraps to 0 if the cursor
        # was the last (or past the last) card_id in the catalogue.
        start = next((i for i, cid in enumerate(card_ids) if cid > cursor), 0)
        print(f"Catalogue has {n} card(s); resuming after card_id {cursor}.")

    # Read once at the start instead of once per card.
    ebay_since = store.last_ebay_ingested_at_bulk()

    buffer: list[dict] = []
    last_cursor_id: int | None = None
    last_flush = time.monotonic()
    t_api = t_db = 0.0
    t_start = time.perf_counter()

    def flush():
        nonlocal buffer, last_flush, t_db
        t0 = time.perf_counter()
        store.save_batch(buffer, last_cursor_id)  # writes go straight to the Turso primary
        t_db += time.perf_counter() - t0
        buffer = []
        last_flush = time.monotonic()

    def fetch(card_id):
        """Runs on the Prefetcher thread. Returns (card, listings, ebay_error).
        A RuntimeError on the card itself is handed back as a skip; running
        out of credits on the card stops before it; running out during its
        eBay pages still keeps its TCGplayer prices, then stops."""
        card = client.get(f"/cards/{card_id}")
        try:
            listings = fetch_ebay_listings(client, card_id, since=ebay_since.get(card_id))
        except CreditBudgetExhausted as e:
            raise StopAfter((card, None, None), str(e))
        except RuntimeError as e:
            return card, None, e
        return card, listings, None

    order = [card_ids[(start + offset) % n] for offset in range(n)]  # at most one full lap per run
    fetched, failed = 0, 0
    pf = Prefetcher(order, fetch, deadline=deadline)
    try:
        for card_id, res, err, secs in pf:
            t_api += secs
            if err is not None:
                if not isinstance(err, RuntimeError):
                    raise err
                print(f"Skipping card {card_id}: {err}")
                failed += 1
                last_cursor_id = card_id  # move past it either way — don't retry a dead card all day
                continue

            card, listings, ebay_err = res
            buffer.extend(flatten_card(card, today))
            if ebay_err is not None:
                print(f"Skipping eBay listings for card {card_id}: {ebay_err}")
            elif listings:
                buffer.extend(flatten_ebay_listings(card_id, listings))

            last_cursor_id = card_id
            fetched += 1

            if fetched % BATCH_CARDS == 0 or time.monotonic() - last_flush >= BATCH_SECONDS:
                flush()

            if fetched % 50 == 0:
                mins = (time.perf_counter() - t_start) / 60
                print(
                    f"  {fetched} cards fetched ({fetched / mins:.0f} cards/min; "
                    f"avg {t_api / fetched * 1000:.0f}ms/card api, "
                    f"{t_db / fetched * 1000:.0f}ms/card db write; "
                    f"credits used: {client.credits_charged_today}/{client.credits_limit})"
                )
    finally:
        pf.close()

    flush()  # always flush whatever's left, however the loop ended
    stopped_early = pf.stop_reason is not None
    if stopped_early:
        print(f"Stopping price history — {pf.stop_reason.rstrip('.')}; flushed cleanly.")

    if fetched:
        print(
            f"Final: {fetched} card(s) this run, avg {t_api / fetched * 1000:.0f}ms/card api, "
            f"{t_db / fetched * 1000:.0f}ms/card db write"
        )

    return {
        "fetched": fetched,
        "failed": failed,
        "remaining": max(0, n - fetched - failed),
        "stopped_early": stopped_early,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--max-minutes",
        type=float,
        default=None,
        help="wall-clock budget; exit cleanly (final flush) instead of running unbounded",
    )
    args = ap.parse_args()

    store = db.Store()
    client = ApiClient()
    try:
        stats = run(client, store, deadline=Deadline(args.max_minutes))
    finally:
        store.close()

    print(
        f"Done. Fetched {stats['fetched']} card(s), {stats['failed']} failed/skipped, "
        f"{stats['remaining']} left in this lap around the catalogue. "
        f"Credits used today: {client.credits_charged_today}/{client.credits_limit}."
    )


if __name__ == "__main__":
    main()
