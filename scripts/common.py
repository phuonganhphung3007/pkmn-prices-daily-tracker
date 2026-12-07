"""
Shared helpers for the pkmnprices.com daily tracker.

Handles:
- API auth (x-api-key)
- Credit-budget tracking against the plan's daily credit limit (read live
  from the x-credits-remaining / x-credits-limit response headers, since the
  JWT-only /v1/usage endpoint isn't reachable with an API key). Note:
  x-credits-charged is the cost of that one request, not a cumulative daily
  total, despite its name — don't use it for budget tracking.
- Rate-limit-aware retries (429 credit_limit_exceeded vs 429 rate_limit_exceeded)
"""

import os
import queue
import threading
import time
import json
import sys
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv is optional; env vars can also be set directly (e.g. in CI)

BASE_URL = "https://api.pkmnprices.com/v1"
API_KEY = os.environ.get("PKMNPRICES_API_KEY")

# Free plan = 500 credits/day. Leave a safety margin for the run itself
# (headers, retries, and the odd list call) rather than spending to the wire.
DAILY_CREDIT_LIMIT = int(os.environ.get("PKMNPRICES_DAILY_LIMIT", "500"))
CREDIT_SAFETY_BUFFER = int(os.environ.get("PKMNPRICES_SAFETY_BUFFER", "10"))

# The API also rate-limits independently of the credit budget (confirmed via
# x-rate-limit/x-rate-remaining/x-rate-reset response headers: 60 requests
# per 60s window, account-wide). Pausing proactively once few requests are
# left in the window avoids ever tripping a reactive 429, which costs up to
# 30s of backoff per retry (see ApiClient.get()).
RATE_LIMIT_SAFETY_MARGIN = 2

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(exist_ok=True)


class CreditBudgetExhausted(Exception):
    pass


class Deadline:
    """A wall-clock budget so a long-running loop can exit cleanly (final
    flush + sync) before GitHub Actions would kill the job outright, which
    would otherwise lose whatever progress hadn't been synced yet. Shared
    across daily_sync.py's sub-tasks so one phase can't eat the whole
    remaining time and starve the other."""

    def __init__(self, minutes: float | None):
        self.at = None if minutes is None else time.monotonic() + minutes * 60

    def expired(self) -> bool:
        return self.at is not None and time.monotonic() >= self.at

    def fraction(self, share: float) -> "Deadline":
        """A sub-deadline ending after `share` of the time still left on this
        one (never later than this one). daily_sync.py uses it to cap the
        catalog phase's wall-clock the same way it caps its credits, so the
        price-history phase always gets its turn instead of finding the
        shared deadline already expired."""
        sub = Deadline(None)
        if self.at is not None:
            now = time.monotonic()
            sub.at = now + max(0.0, self.at - now) * share
        return sub


class StopAfter(Exception):
    """Raised by a Prefetcher fetch function to hand back one last result
    and then stop (e.g. a card's TCGplayer prices came back but the credit
    budget ran out during its eBay pages)."""

    def __init__(self, result, reason: str):
        super().__init__(reason)
        self.result = result
        self.reason = reason


class Prefetcher:
    """Runs fetch(item) for each item, in order, on ONE background thread,
    so API calls keep going while the main thread writes finished batches to
    the database. The API's 60 requests/min limit is use-it-or-lose-it:
    before this, every second spent in a DB flush was a second of rate
    budget thrown away.

    Deliberately a single producer thread: the rate limit is account-wide,
    so more API threads would only earn 429s. The database stays on the
    main thread (one writer, and the libsql connection is never shared
    across threads).

    Iterate it to get (item, result, error, seconds) tuples in item order.
    error is None on success, or the exception fetch raised (the caller
    decides which are skippable). The producer stops by itself — after
    queueing everything already fetched, so no paid-for result is dropped —
    when the deadline expires or fetch raises CreditBudgetExhausted /
    StopAfter; stop_reason then says why. Always close() it (try/finally)."""

    _DONE = object()

    def __init__(self, items, fetch, deadline: "Deadline | None" = None, maxsize: int = 500):
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._stop = threading.Event()
        self.stop_reason: str | None = None
        self._thread = threading.Thread(
            target=self._run, args=(list(items), fetch, deadline), daemon=True
        )
        self._thread.start()

    def _put(self, x) -> bool:
        while not self._stop.is_set():
            try:
                self._q.put(x, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _run(self, items, fetch, deadline):
        try:
            for item in items:
                if self._stop.is_set():
                    return
                if deadline and deadline.expired():
                    self.stop_reason = "Wall-clock limit reached"
                    return
                t0 = time.perf_counter()
                try:
                    result, err = fetch(item), None
                except StopAfter as s:
                    self._put((item, s.result, None, time.perf_counter() - t0))
                    self.stop_reason = s.reason
                    return
                except CreditBudgetExhausted as e:
                    self.stop_reason = str(e)
                    return
                except Exception as e:  # handed to the consumer to judge
                    result, err = None, e
                if not self._put((item, result, err, time.perf_counter() - t0)):
                    return
        finally:
            self._put(self._DONE)

    def __iter__(self):
        while True:
            x = self._q.get()
            if x is self._DONE:
                return
            yield x

    def close(self):
        self._stop.set()
        self._thread.join(timeout=120)


class ApiClient:
    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or API_KEY
        if not self.api_key:
            sys.exit(
                "ERROR: PKMNPRICES_API_KEY is not set. "
                "Copy .env.example to .env and add your key, "
                "or set it as a GitHub Actions secret."
            )
        self.session = requests.Session()
        self.session.headers.update({"x-api-key": self.api_key})
        self.credits_charged_today = 0
        self.credits_limit = DAILY_CREDIT_LIMIT
        self._allocation: int | None = None
        self._allocation_baseline = 0
        self.rate_remaining: int | None = None
        self.rate_reset: float | None = None

    def set_allocation(self, credits: int):
        """Caps how many credits this client may spend from now on, on top
        of (not instead of) the real account-wide daily limit. For an
        orchestrator (daily_sync.py) splitting one day's credit pool across
        several tasks that share a client — call again with a new figure to
        switch the cap to the next task."""
        self._allocation = max(0, credits)
        self._allocation_baseline = self.credits_charged_today

    def allocation_spent(self) -> int:
        return max(0, self.credits_charged_today - self._allocation_baseline)

    def allocation_remaining(self) -> int | None:
        if self._allocation is None:
            return None
        return max(0, self._allocation - self.allocation_spent())

    def _update_budget_from_headers(self, headers):
        # x-credits-remaining is the server's own cumulative daily counter;
        # x-credits-charged is only the cost of this one request (confirmed
        # empirically — it does not accumulate across calls), so it's not
        # usable for budget tracking despite the name.
        limit = headers.get("x-credits-limit")
        remaining = headers.get("x-credits-remaining")
        if limit is not None:
            try:
                self.credits_limit = int(limit)
            except ValueError:
                pass
        if remaining is not None:
            try:
                self.credits_charged_today = self.credits_limit - int(remaining)
            except ValueError:
                pass

        rate_remaining = headers.get("x-rate-remaining")
        rate_reset = headers.get("x-rate-reset")
        if rate_remaining is not None:
            try:
                self.rate_remaining = int(rate_remaining)
            except ValueError:
                pass
        if rate_reset is not None:
            try:
                self.rate_reset = float(rate_reset)
            except ValueError:
                pass

    def remaining_credits(self) -> int:
        real = max(0, self.credits_limit - self.credits_charged_today)
        allocated = self.allocation_remaining()
        return real if allocated is None else min(real, allocated)

    def get(self, path: str, params: dict | None = None, max_retries: int = 5):
        """
        GET request with:
        - a pre-flight budget check (refuses to spend past the safety buffer,
          or past this client's task allocation if one is set)
        - proactive pacing from the rate-limit headers, so a run almost
          never has to fall back to the reactive 429 backoff below
        - exponential backoff on 429 rate_limit_exceeded
        - a hard stop on 429 credit_limit_exceeded (no point retrying)
        """
        if self.remaining_credits() <= CREDIT_SAFETY_BUFFER:
            allocated = self.allocation_remaining()
            if allocated is not None and allocated <= CREDIT_SAFETY_BUFFER:
                raise CreditBudgetExhausted(
                    f"Task allocation reached ({self.allocation_spent()}/{self._allocation} credits spent)."
                )
            raise CreditBudgetExhausted(
                f"Only {self.remaining_credits()} credits left today "
                f"(buffer is {CREDIT_SAFETY_BUFFER}). Stopping before the next call."
            )

        if self.rate_remaining is not None and self.rate_remaining <= RATE_LIMIT_SAFETY_MARGIN:
            time.sleep(max(0.0, self.rate_reset or 0) + 0.5)

        url = f"{BASE_URL}{path}"
        backoff = 2
        for attempt in range(1, max_retries + 1):
            try:
                resp = self.session.get(url, params=params, timeout=30)
            except requests.exceptions.RequestException:
                # Connection-level failure (reset, timeout, DNS, etc.) before
                # any response came back — nothing to inspect, so retry with
                # the same backoff as an unexpected status below.
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue
            self._update_budget_from_headers(resp.headers)

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code == 429:
                body = {}
                try:
                    body = resp.json()
                except ValueError:
                    pass
                code = body.get("error", {}).get("code")
                if code == "credit_limit_exceeded":
                    raise CreditBudgetExhausted(
                        "Server reports daily credit limit reached."
                    )
                # rate_limit_exceeded: back off and retry
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue

            if resp.status_code in (401, 403, 404, 400):
                # Not retryable — surface it to the caller with context.
                try:
                    detail = resp.json()
                except ValueError:
                    detail = resp.text
                raise RuntimeError(f"{resp.status_code} on GET {path}: {detail}")

            # 5xx or unexpected — retry with backoff
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)

        raise RuntimeError(f"Exhausted retries on GET {path}")


def load_json(path: Path, default):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: Path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
