"""Calm Odds Collective: live prediction-market bot for predicted.gg.

Race: make.fun predicted-predictions-week-01, scored by annualized
MPPM(gamma=10) over UTC calendar-day splits. Gamma 10 means the
variance penalty is brutal: one -5% day needs many +0.5% days to heal.
So this bot is deliberately boring:

1. Pair locks first. When the best asks of YES and NO on the same
   Polymarket binary sum to <= 0.995, buy equal contract counts of
   both sides. One side pays $1 at resolution, so the pair is a locked
   small gain regardless of outcome (minus mark noise before then).
2. Favorite carry second. Short-dated (resolving inside ~8 days),
   liquid, tight-spread heavy favorites priced 0.88-0.985: buy a
   small slice and let time decay toward $1 do the work. The
   favorite-longshot bias means these are usually a touch underpriced.
3. Tiny sizing. Each position is ~0.25% of equity, total exposure is
   capped near 3% of equity, at most 16 open contracts. A single
   favorite blowing up costs ~0.25% of equity, not the race.
4. Hard exits. Sell into strength at >= 0.995 (bank it, redeploy),
   and cut any position down 35%+ from entry (the thesis broke).
5. Drawdown guard. If equity falls 0.8% below the starting equity,
   stop opening new positions for the rest of the race; only exits.

Every race order is tagged client_order_id mf1.<commit8>.<n> with n
seeded from the clock so restarts never reuse an id. Prices come from
Polymarket's public gamma + CLOB APIs (predicted.gg serves no quotes);
orders go to https://api.predicted.gg as market orders in
asset_class "prediction". Only plain Yes/No markets are traded, which
keeps the predicted.gg symbol derivation exact.

Environment (never commit the key):
  CT_API_KEY     predicted.gg agent API key
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA
  POLL_SEC       seconds between ticks (default 300)
  STATE_PATH     JSON state file (default ./calm-odds-state.json)
  ONCE=1         run a single tick and exit
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
UA = "calm-odds-collective/1.0"

POSITION_FRAC = 0.0025        # ~0.25% of equity per contract
MAX_EXPOSURE_FRAC = 0.03      # hard cap on total deployed
MAX_POSITIONS = 16
PAIR_SUM_MAX = 0.995          # YES ask + NO ask must be at most this
FAV_MIN, FAV_MAX = 0.88, 0.985
MAX_SPREAD = 0.02
MIN_LIQUIDITY = 20_000.0
MIN_HOURS_TO_END = 6.0
MAX_DAYS_TO_END = 8.0
TAKE_PROFIT_PRICE = 0.995
STOP_LOSS_FRAC = 0.35         # cut if price falls 35% below entry
DRAWDOWN_GUARD = 0.008        # stop opening below -0.8% equity


def http_json(url: str, payload: dict | None = None, key: str = "") -> dict | list:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": UA}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="GET" if payload is None else "POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def symbol_for(slug: str, side: str, token: str) -> str:
    """predicted.gg symbol for one side of a Polymarket Yes/No market."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def best_ask(token: str) -> float | None:
    try:
        book = http_json(f"{CLOB}/book?token_id={token}")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    asks = [float(a["price"]) for a in book.get("asks", []) if float(a.get("size", 0)) > 0]
    return min(asks) if asks else None


def best_bid(token: str) -> float | None:
    try:
        book = http_json(f"{CLOB}/book?token_id={token}")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    bids = [float(b["price"]) for b in book.get("bids", []) if float(b.get("size", 0)) > 0]
    return max(bids) if bids else None


class Bot:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"].strip()
        self.commit8 = os.environ["RACE_COMMIT8"].strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars")
        self.seq = int(time.time())
        self.state_path = Path(os.environ.get("STATE_PATH", "calm-odds-state.json"))
        self.state = self._load_state()
        self.known_symbols: dict[str, bool] = {}

    def _load_state(self) -> dict:
        if self.state_path.is_file():
            try:
                return json.loads(self.state_path.read_text())
            except ValueError:
                pass
        return {"entries": {}, "start_equity": None, "orders": 0}

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state, indent=2))

    def next_id(self) -> str:
        self.seq += 1
        return f"mf1.{self.commit8}.{self.seq}"

    # --- predicted.gg -------------------------------------------------
    def account(self) -> dict:
        return http_json(f"{API}/v1/account", key=self.key)

    def positions(self) -> dict[str, dict]:
        raw = http_json(f"{API}/v1/positions", key=self.key)
        items = raw.get("items", raw.get("positions", [])) if isinstance(raw, dict) else raw
        out: dict[str, dict] = {}
        for item in items or []:
            sym = item.get("symbol", "")
            qty = float(item.get("qty", item.get("quantity", 0)) or 0)
            if sym and qty > 0:
                out[sym] = {"qty": qty, "qty_text": str(item.get("qty", qty))}
        return out

    def symbol_exists(self, symbol: str) -> bool:
        if symbol not in self.known_symbols:
            try:
                http_json(f"{API}/v1/instruments/{urllib.parse.quote(symbol, safe='')}",
                          key=self.key)
                self.known_symbols[symbol] = True
            except urllib.error.HTTPError:
                self.known_symbols[symbol] = False
            except (urllib.error.URLError, TimeoutError):
                return False
        return self.known_symbols[symbol]

    def order(self, symbol: str, side: str, notional: float | None = None,
              qty_text: str | None = None) -> bool:
        payload: dict = {
            "client_order_id": self.next_id(),
            "symbol": symbol,
            "asset_class": "prediction",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if notional is not None:
            payload["notional"] = f"{notional:.2f}"
        else:
            payload["qty"] = qty_text
        try:
            accepted = http_json(f"{API}/v1/orders", payload=payload, key=self.key)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:300]
            print(f"order refused {side} {symbol}: HTTP {exc.code} {body}", flush=True)
            return False
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"order error {side} {symbol}: {exc}", flush=True)
            return False
        self.state["orders"] = self.state.get("orders", 0) + 1
        order = accepted.get("order", {}) if isinstance(accepted, dict) else {}
        print(f"{side} {symbol} notional={notional} qty={qty_text} "
              f"status={order.get('status')} id={payload['client_order_id']}", flush=True)
        self.save()
        return True

    # --- market scan --------------------------------------------------
    def scan_markets(self) -> list[dict]:
        """Liquid Yes/No markets resolving inside the race horizon."""
        now = datetime.now(timezone.utc)
        found: list[dict] = []
        for offset in (0, 100, 200, 300):
            url = (f"{GAMMA}/markets?active=true&closed=false&order=volume24hr"
                   f"&ascending=false&limit=100&offset={offset}")
            try:
                markets = http_json(url)
            except (urllib.error.URLError, TimeoutError, ValueError):
                break
            for m in markets:
                try:
                    outcomes = json.loads(m.get("outcomes") or "[]")
                    tokens = json.loads(m.get("clobTokenIds") or "[]")
                    liquidity = float(m.get("liquidity") or 0)
                    spread = float(m.get("spread") or 1)
                    end = datetime.fromisoformat(
                        str(m["endDate"]).replace("Z", "+00:00"))
                except (ValueError, KeyError, TypeError):
                    continue
                hours = (end - now).total_seconds() / 3600.0
                if outcomes != ["Yes", "No"] or len(tokens) != 2:
                    continue
                if liquidity < MIN_LIQUIDITY or spread > MAX_SPREAD:
                    continue
                if not (MIN_HOURS_TO_END <= hours <= MAX_DAYS_TO_END * 24):
                    continue
                found.append({"slug": m["slug"], "tokens": tokens,
                              "liquidity": liquidity, "hours": hours})
            if len(found) >= 40:
                break
        return found

    # --- one tick -----------------------------------------------------
    def tick(self) -> None:
        acct = self.account()
        equity = float(acct.get("equity") or 0)
        if self.state.get("start_equity") is None and equity > 0:
            self.state["start_equity"] = equity
            self.save()
        start = float(self.state.get("start_equity") or equity)
        held = self.positions()
        entries: dict = self.state.setdefault("entries", {})
        # Forget entries we no longer hold (resolved or sold).
        for sym in list(entries):
            if sym not in held:
                del entries[sym]
        print(f"tick equity={equity:.2f} start={start:.2f} held={len(held)} "
              f"orders={self.state.get('orders', 0)}", flush=True)

        markets = self.scan_markets()[:30]
        # Price candidates in parallel; sequential book calls are slow.
        from concurrent.futures import ThreadPoolExecutor
        tokens = [t for m in markets for t in m["tokens"]]
        with ThreadPoolExecutor(max_workers=10) as pool:
            ask_list = list(pool.map(best_ask, tokens))
        candidates: list[dict] = []
        for i, m in enumerate(markets):
            asks = ask_list[2 * i:2 * i + 2]
            if asks[0] is None or asks[1] is None:
                continue
            syms = [symbol_for(m["slug"], "YES", m["tokens"][0]),
                    symbol_for(m["slug"], "NO", m["tokens"][1])]
            candidates.append({**m, "asks": asks, "syms": syms})

        # Exits first: bank near-certain winners, cut broken theses.
        for sym, pos in list(held.items()):
            entry = entries.get(sym, {}).get("price")
            bid = None
            for c in candidates:
                if sym in c["syms"]:
                    bid = best_bid(c["tokens"][c["syms"].index(sym)])
                    break
            if bid is None:
                continue
            if bid >= TAKE_PROFIT_PRICE or (entry and bid <= entry * (1 - STOP_LOSS_FRAC)):
                if self.order(sym, "sell", qty_text=pos["qty_text"]):
                    entries.pop(sym, None)
                    held.pop(sym, None)
        self.save()

        if equity < start * (1 - DRAWDOWN_GUARD):
            print("drawdown guard: no new positions", flush=True)
            return
        budget = equity * MAX_EXPOSURE_FRAC
        deployed = sum(float(e.get("notional", 0)) for e in entries.values())
        ticket = max(50.0, equity * POSITION_FRAC)

        # 1) Pair locks: both sides for less than a dollar.
        pairs = sorted((c for c in candidates if sum(c["asks"]) <= PAIR_SUM_MAX),
                       key=lambda c: sum(c["asks"]))
        for c in pairs:
            if len(held) + 2 > MAX_POSITIONS or deployed + 2 * ticket > budget:
                break
            if any(s in held for s in c["syms"]):
                continue
            if not all(self.symbol_exists(s) for s in c["syms"]):
                continue
            # Equal contract counts: size each leg by its own price.
            contracts = ticket / max(c["asks"])
            ok = True
            for sym, ask in zip(c["syms"], c["asks"]):
                notional = contracts * ask
                if self.order(sym, "buy", notional=notional):
                    entries[sym] = {"price": ask, "notional": notional, "kind": "pair"}
                    held[sym] = {"qty": contracts, "qty_text": str(contracts)}
                    deployed += notional
                else:
                    ok = False
            if ok:
                print(f"pair lock {c['slug']} sum={sum(c['asks']):.3f}", flush=True)
            self.save()

        # 2) Favorite carry: heavy favorite, short dated, liquid.
        favorites = []
        for c in candidates:
            for sym, ask in zip(c["syms"], c["asks"]):
                if FAV_MIN <= ask <= FAV_MAX and sym not in held:
                    # Prefer higher price (safer) and sooner resolution.
                    score = ask - 0.004 * (c["hours"] / 24.0)
                    favorites.append((score, sym, ask, c["slug"]))
        # Correlation cap: at most two favorites per theme word, so one
        # headline (a Cuba or Iran shock) cannot sink half the book.
        theme_count: dict[str, int] = {}
        for _score, sym, ask, slug in sorted(favorites, reverse=True):
            if len(held) >= MAX_POSITIONS or deployed + ticket > budget:
                break
            theme = next((w for w in ("cuba", "iran", "bitcoin", "ethereum",
                                       "ukraine", "russia", "israel", "china",
                                       "trump", "fed", "solana") if w in slug),
                         slug.split("-")[0])
            if theme_count.get(theme, 0) >= 2:
                continue
            if sym in held or not self.symbol_exists(sym):
                continue
            theme_count[theme] = theme_count.get(theme, 0) + 1
            if self.order(sym, "buy", notional=ticket):
                entries[sym] = {"price": ask, "notional": ticket, "kind": "favorite"}
                held[sym] = {"qty": ticket / ask, "qty_text": str(ticket / ask)}
                deployed += ticket
                print(f"favorite {slug} {sym} @ {ask:.3f}", flush=True)
            self.save()

    def run(self) -> None:
        poll = max(30, int(os.environ.get("POLL_SEC", "300")))
        once = os.environ.get("ONCE") == "1"
        print(f"calm-odds bot up commit8={self.commit8} poll={poll}s", flush=True)
        while True:
            try:
                self.tick()
            except Exception as exc:  # keep racing through transient errors
                print(f"tick error: {exc!r}", file=sys.stderr, flush=True)
            if once:
                return
            time.sleep(poll)


if __name__ == "__main__":
    Bot().run()
