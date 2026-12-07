"""Live UFC order book and trade streaming example.

Uses `/v2/sports/mma/events` for market discovery and the Markets WebSocket
(`wss://api.polymarket.us/v1/ws/markets` — Polymarket US WebSocket endpoints remain on `/v1/`).
"""

import asyncio
import os
from decimal import Decimal
from typing import Any

from polymarket_us import AsyncPolymarketUS


async def fetch_active_ufc_slugs(
    client: AsyncPolymarketUS,
    limit: int = 50,
    max_pages: int = 5,
    fighter_name: str | None = None,
) -> list[str]:
    """Discover active UFC market slugs via `/v2/sports/mma/events`."""
    needle = fighter_name.strip().lower() if fighter_name else None
    seen: set[str] = set()
    slugs: list[str] = []

    for page in range(max_pages):
        resp = await client.get(
            "/v2/sports/mma/events",
            query={"limit": limit, "offset": page * limit, "type": "sport"},
        )
        events = resp.get("events", [])
        for event in events:
            for market in event.get("markets", []):
                slug = market.get("slug", "")
                if not slug or slug in seen or "ufc" not in slug.lower():
                    continue
                if needle is not None:
                    sides = market.get("marketSides", [])
                    matches_fighter = any(
                        needle in side.get("description", "").lower() for side in sides
                    ) or needle in event.get("title", "").lower()
                    if not matches_fighter:
                        continue
                seen.add(slug)
                slugs.append(slug)

        if len(events) < limit:
            break

    return slugs


def _level_price(level: dict[str, Any]) -> Decimal:
    """Extract the Decimal price from an order book level."""
    return Decimal(level["px"]["value"])


def handle_market_data(payload: dict[str, Any]) -> None:
    """Process full L2 order book snapshots/updates from SUBSCRIPTION_TYPE_MARKET_DATA."""
    data = payload.get("marketData", {})
    slug = data.get("marketSlug") or payload.get("marketSlug", "unknown")
    state = data.get("state")

    bids = [b for b in data.get("bids", []) if b.get("px", {}).get("value") is not None]
    offers = [o for o in data.get("offers", []) if o.get("px", {}).get("value") is not None]

    top_bid = max(bids, key=_level_price) if bids else None
    top_ask = min(offers, key=_level_price) if offers else None

    best_bid = _level_price(top_bid) if top_bid else None
    best_ask = _level_price(top_ask) if top_ask else None
    bid_qty = top_bid.get("qty", "0") if top_bid else "0"
    ask_qty = top_ask.get("qty", "0") if top_ask else "0"

    spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None

    print(
        f"[BOOK] {slug} | state={state} | "
        f"Bid: ${best_bid} ({bid_qty}) | Ask: ${best_ask} ({ask_qty}) | Spread: ${spread}"
    )


def handle_trade(payload: dict[str, Any]) -> None:
    """Process live trade executions from SUBSCRIPTION_TYPE_TRADE."""
    trade = payload.get("trade", {})
    slug = trade.get("marketSlug", "unknown")
    px = trade.get("price", {}).get("value")
    raw_qty = trade.get("quantity")
    qty = raw_qty.get("value") if isinstance(raw_qty, dict) else raw_qty
    print(f"[TRADE] {slug} | Filled {qty} @ ${px}")


async def stream_ufc_books(client: AsyncPolymarketUS, market_slugs: list[str]) -> None:
    """Stream live order book and trade updates with automatic exponential backoff."""
    if not market_slugs:
        print("No active UFC market slugs found.")
        return

    # Polymarket US enforces a maximum of 100 market slugs per subscription
    target_slugs = market_slugs[:100]
    backoff = 1.0

    while True:
        markets_ws = client.ws.markets()
        disconnected = asyncio.Event()

        # Register event listeners before calling connect()
        markets_ws.on("market_data", handle_market_data)
        markets_ws.on("trade", handle_trade)
        markets_ws.on("error", lambda err: print(f"[WS ERROR] {err}"))
        markets_ws.on("close", lambda *_, ev=disconnected: ev.set())

        try:
            await markets_ws.connect()
            backoff = 1.0  # Reset backoff upon successful handshake

            # Subscribe to full book depth + trade executions using unique request IDs
            await markets_ws.subscribe(
                "ufc-book-sub-1",
                "SUBSCRIPTION_TYPE_MARKET_DATA",
                target_slugs,
            )
            await markets_ws.subscribe(
                "ufc-trade-sub-1",
                "SUBSCRIPTION_TYPE_TRADE",
                target_slugs,
            )

            print(f"Subscribed to {len(target_slugs)} UFC markets. Streaming...")
            await disconnected.wait()

        except asyncio.CancelledError:
            await markets_ws.close()
            raise
        except Exception as exc:
            print(f"WebSocket connection interrupted: {exc}")
        finally:
            await markets_ws.close()

        print(f"Reconnecting in {backoff:.1f}s...")
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 30.0)


async def main() -> None:
    """Discover active UFC markets and stream live order book and trade data."""
    fighter_filter = os.environ.get("UFC_FIGHTER_NAME")

    async with AsyncPolymarketUS(
        key_id=os.environ["POLYMARKET_KEY_ID"],
        secret_key=os.environ["POLYMARKET_SECRET_KEY"],
    ) as client:
        ufc_slugs = await fetch_active_ufc_slugs(client, fighter_name=fighter_filter)
        print("Discovered UFC slugs:", ufc_slugs)
        await stream_ufc_books(client, ufc_slugs)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stream stopped.")
