"""
Fill the database with every card the API knows about, then keep it priced.

Phase 1 (get all): page through GET /v1/cards and upsert every card into the
  `cards` table. If a list item already carries a `prices` array, its rows go
  straight into `price_history` for today. If it has no prices, the card id
  is queued for phase 2.
Phase 2 (one by one): for each queued card, GET /v1/cards/:id and load its
  prices, same as fetch_prices.py does.
Phase 3 (once the catalogue's fully discovered): once phase 1 has paged every
  list page and phase 2's queue is empty — i.e. every card the API knows
  about is in `cards` — there's no more discovery work left for this script
  to do, but there's often still credit budget for the run. Rather than stop,
  it hands off to fetch_prices.run(), which refreshes prices for every card
  in `cards` (itself resumable/skip-if-already-done-today), so a run that
  finishes catalogue discovery early still spends the rest of its budget
  usefully instead of going idle.

Both list/detail endpoints bill 1 credit per item returned, and the full
catalogue is far bigger than one day's credit budget, so phases 1-2 are built
to run over many days: the next list page/done flag and the detail queue are
both derived from pokemon.db itself (sync_state for the former,
`undetailed_card_ids()` for the latter — see db.py) instead of a separate
JSON file, so progress survives a fresh CI checkout without needing its own
git commit. Cards already priced today in data/pokemon.db are skipped. Just
re-run it (e.g. once a day) until phase 1-2 reports it's finished — after
that, every run is phase 3 only.

Usage:
  python scripts/sync_all_cards.py                  # continue where it left off
  python scripts/sync_all_cards.py --max-pages 5    # cap list pages this run
  python scripts/sync_all_cards.py --list-only      # phase 1 only, no detail/price calls
  python scripts/sync_all_cards.py --restart        # forget progress, start at page 1
  python scripts/sync_all_cards.py --max-minutes 60 # wall-clock budget; exit cleanly when up
"""

import argparse
import time
from datetime import date

import db
import fetch_prices
from common import ApiClient, CreditBudgetExhausted, Deadline, Prefetcher

PER_PAGE = 100
# Batch detail-phase writes instead of one round trip per card.
BATCH_CARDS = 250


class Writer:
    """Writes card + price rows to pokemon.db."""

    def __init__(self, store: db.Store, today: str):
        self.store = store
        self.today = today
        self.card_rows: list[dict] = []
        self.priced_rows: list[dict] = []

    def add_card_only(self, flat_row: dict):
        self.card_rows.append(db.to_card_row(flat_row))

    def add_priced(self, flat_rows: list[dict]):
        # Buffered and written once per page in flush(), instead of a
        # separate set of round trips per priced list item.
        self.priced_rows.extend(flat_rows)

    def flush(self):
        self.store.upsert_cards(self.card_rows)
        self.store.save_flat_rows(self.priced_rows)
        self.card_rows.clear()
        self.priced_rows.clear()


def list_phase(client, writer, done_ids, max_pages, next_page, list_done, deadline=None):
    """Returns (next_page, list_done, keep_going) — keep_going is False if
    the run should stop (credits gone, deadline hit, or --max-pages hit)."""
    pages_this_run = 0
    while not list_done:
        if max_pages is not None and pages_this_run >= max_pages:
            print(f"Reached --max-pages {max_pages}.")
            return next_page, list_done, False
        if deadline and deadline.expired():
            print("Wall-clock limit reached; stopping list phase cleanly.")
            return next_page, list_done, False
        page = next_page
        try:
            resp = client.get("/cards", params={"page": page, "per_page": PER_PAGE})
        except CreditBudgetExhausted as e:
            print(f"Stopping list phase at page {page} — {e}")
            return next_page, list_done, False
        except RuntimeError as e:
            # Transient (rate limiting that outlasted the backoff, a 5xx
            # streak, a network blip) — stop without advancing next_page, so
            # the next run retries this same page instead of losing it.
            print(f"Stopping list phase at page {page} — transient error: {e}")
            return next_page, list_done, False

        priced, queued = 0, 0
        for item in resp["data"]:
            card_id = int(item["id"])
            if item.get("prices"):
                if card_id not in done_ids:
                    writer.add_priced(fetch_prices.flatten_card(item, writer.today))
                    done_ids.add(card_id)
                    priced += 1
                else:
                    writer.add_card_only(fetch_prices.flatten_card({**item, "prices": None}, writer.today)[0])
            else:
                writer.add_card_only(fetch_prices.flatten_card(item, writer.today)[0])
                queued += 1
        writer.flush()  # writes go straight to the Turso primary; no sync() needed for durability

        total_pages = resp["pagination"]["total_pages"]
        next_page = page + 1
        list_done = page >= total_pages or not resp["data"]
        writer.store.set_catalog_progress(next_page, list_done)
        pages_this_run += 1
        print(
            f"  page {page}/{total_pages}: {len(resp['data'])} card(s), "
            f"{priced} priced from list, {queued} queued for detail"
        )
    return next_page, list_done, True


def detail_phase(client, writer, done_ids, deadline=None):
    queue = writer.store.undetailed_card_ids()
    todo = [cid for cid in queue if cid not in done_ids]
    print(f"{len(queue)} card(s) queued for detail.")

    fetched = failed = 0
    buffer: list[dict] = []
    t_api = t_db = 0.0
    t_start = time.perf_counter()

    def flush():
        nonlocal buffer, t_db
        t0 = time.perf_counter()
        writer.store.save_batch(buffer)
        t_db += time.perf_counter() - t0
        buffer = []

    def rate():
        mins = (time.perf_counter() - t_start) / 60
        return fetched / mins if mins > 0 else 0.0

    # API calls run on a background thread (see common.Prefetcher) so they
    # keep going while a batch is being written here.
    pf = Prefetcher(todo, lambda cid: client.get(f"/cards/{cid}"), deadline=deadline)
    try:
        for card_id, card, err, secs in pf:
            t_api += secs
            if err is not None:
                if not isinstance(err, RuntimeError):
                    raise err
                print(f"Skipping card {card_id}: {err}")
                failed += 1
                continue

            buffer.extend(fetch_prices.flatten_card(card, writer.today))
            done_ids.add(card_id)
            fetched += 1

            if fetched % BATCH_CARDS == 0:
                flush()
                print(
                    f"  {fetched} card(s) priced one by one ({rate():.0f} cards/min; "
                    f"avg {t_api / fetched * 1000:.0f}ms/card api, {t_db / fetched * 1000:.0f}ms/card db write; "
                    f"credits used: {client.credits_charged_today}/{client.credits_limit})"
                )
    finally:
        pf.close()

    flush()
    if pf.stop_reason:
        print(f"Stopping detail phase — {pf.stop_reason.rstrip('.')}; flushed cleanly.")
    avg = (
        f", {rate():.0f} cards/min, avg {t_api / fetched * 1000:.0f}ms/card api, "
        f"{t_db / fetched * 1000:.0f}ms/card db write"
        if fetched
        else ""
    )
    print(f"Detail phase: {fetched} fetched, {failed} failed{avg}.")


def run(
    client: ApiClient,
    store: db.Store,
    max_pages: int | None = None,
    list_only: bool = False,
    restart: bool = False,
    deadline: Deadline | None = None,
) -> dict:
    """The catalog-growth task: page the full card list into `cards`, then
    (unless list_only) fetch + store prices one by one for cards the list
    didn't already include prices for. Once that's fully caught up (unless
    list_only), hands any leftover budget to fetch_prices.run() for a price
    refresh pass over the whole `cards` table — see the module docstring's
    phase 3. Stops early (without raising) if `client` runs out of credits —
    either the real daily limit, or a soft per-task allocation set via
    client.set_allocation() by an orchestrator sharing today's budget across
    multiple tasks — or if `deadline` expires first. Caller owns the Store's
    lifecycle."""
    if restart:
        store.set_catalog_progress(1, False)
    next_page, list_done = store.get_catalog_progress()
    today = date.today().isoformat()
    done_ids = store.done_card_ids(today)

    print(
        f"List phase {'done' if list_done else 'resuming at page ' + str(next_page)}; "
        f"{len(done_ids)} already priced today."
    )

    writer = Writer(store, today)
    next_page, list_done, keep_going = list_phase(
        client, writer, done_ids, max_pages, next_page, list_done, deadline=deadline
    )
    if keep_going and not list_only:
        detail_phase(client, writer, done_ids, deadline=deadline)

    store.sync()  # pull this run's writes into the local replica so the queue count below is current
    remaining = store.undetailed_card_ids()
    finished = list_done and not remaining
    if finished:
        print("All cards synced.")

    price_stats = None
    if finished and not list_only:
        print("Catalogue fully discovered — continuing with a price refresh over all cards.")
        price_stats = fetch_prices.run(client, store, deadline=deadline)

    return {
        "list_done": list_done,
        "detail_queue_len": len(remaining),
        "finished": finished,
        "price_stats": price_stats,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--max-pages", type=int, default=None, help="cap list pages fetched this run")
    ap.add_argument(
        "--list-only", action="store_true", help="skip the detail phase and the price refresh pass"
    )
    ap.add_argument("--restart", action="store_true", help="discard saved progress first")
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
        stats = run(
            client,
            store,
            max_pages=args.max_pages,
            list_only=args.list_only,
            restart=args.restart,
            deadline=Deadline(args.max_minutes),
        )
    finally:
        store.close()

    if stats["price_stats"]:
        p = stats["price_stats"]
        print(
            f"Price refresh: fetched {p['fetched']} card(s), {p['failed']} failed/skipped, "
            f"{p['remaining']} left in this lap."
        )

    print(f"Credits used today: {client.credits_charged_today}/{client.credits_limit}.")


if __name__ == "__main__":
    main()
