"""Post-only GTD limit order example using Polymarket US Orders v2."""

import argparse
import inspect
import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Literal

import httpx

from polymarket_us import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PolymarketUS,
)
from polymarket_us.auth import create_auth_headers
from polymarket_us.client import CORRELATION_ID_HEADER


def find_fighter_market(
    client: PolymarketUS,
    fighter_name: str,
    limit: int = 50,
    max_pages: int = 5,
) -> dict[str, Any] | None:
    """Find the active MMA fight market slug and YES/NO side for a specific fighter.

    Searches `/v2/sports/mma/events` (public, no auth required) and matches `fighter_name`
    against each market's `marketSides[*].description`.
    """
    needle = fighter_name.strip().lower()
    if not needle:
        raise ValueError("fighter_name must not be empty.")

    for page in range(max_pages):
        resp = client.get(
            "/v2/sports/mma/events",
            query={"limit": limit, "offset": page * limit, "type": "sport"},
        )
        events = resp.get("events", [])
        for event in events:
            for market in event.get("markets", []):
                slug = market.get("slug")
                if not slug:
                    continue
                for ms in market.get("marketSides", []):
                    desc = ms.get("description", "")
                    if needle in desc.lower():
                        return {
                            "event_title": event.get("title"),
                            "event_slug": event.get("slug"),
                            "start_time": event.get("startTime"),
                            "market_slug": slug,
                            "fighter": desc,
                            "is_yes_side": bool(ms.get("long")),
                        }
        if len(events) < limit:
            break

    return None


def to_yes_book_order(
    fighter_limit_price: str,
    is_yes_side: bool,
) -> tuple[Literal["BID", "ASK"], str]:
    """Convert a desired price for a fighter into an Orders v2 YES-book `(side, price)`.

    Orders v2 prices are always denominated in YES:
    - Backing the `long=True` (YES) fighter at `p` -> `BID` at `p`.
    - Backing the `long=False` (NO) fighter at `p` -> `ASK` at `1 - p`.
    """
    price = Decimal(fighter_limit_price)
    if is_yes_side:
        return "BID", str(price)

    yes_price = (Decimal("1") - price).quantize(price)
    return "ASK", str(yes_price)


def get_best_post_only_price(
    client: PolymarketUS,
    market_slug: str,
    is_yes_side: bool,
    max_fighter_price: str | None = None,
    *,
    improve_by_one_tick: bool = True,
    tick_size: str = "0.01",
) -> dict[str, Any]:
    """Compute the best non-crossing (post-only) YES-book `(side, price)` from live BBO.

    - `improve_by_one_tick=True`: steps 1 tick inside the spread when the spread is >= 2 ticks,
      otherwise joins top-of-book without crossing.
    - `improve_by_one_tick=False`: joins the current top-of-book.
    - If `max_fighter_price` is provided, never exceeds that price for the target fighter.
    """
    tick = Decimal(tick_size)
    min_px = tick
    max_px = Decimal("1") - tick
    cap = Decimal(max_fighter_price) if max_fighter_price is not None else None

    bbo = client.markets.bbo(market_slug)["marketData"]
    best_bid_obj = bbo.get("bestBid")
    best_ask_obj = bbo.get("bestAsk")
    best_bid = Decimal(best_bid_obj["value"]) if best_bid_obj and best_bid_obj.get("value") else None
    best_ask = Decimal(best_ask_obj["value"]) if best_ask_obj and best_ask_obj.get("value") else None

    side: Literal["BID", "ASK"]
    if is_yes_side:
        side = "BID"
        if best_bid is not None:
            candidate = best_bid + tick if improve_by_one_tick else best_bid
        elif cap is not None:
            candidate = cap
        elif best_ask is not None:
            candidate = best_ask - tick
        else:
            raise ValueError("Order book is empty and no max_fighter_price was provided.")
        if best_ask is not None:
            candidate = min(candidate, best_ask - tick)
        if cap is not None:
            candidate = min(candidate, cap)
        candidate = candidate.quantize(tick, rounding=ROUND_DOWN)
        if candidate < min_px or candidate > max_px:
            raise ValueError(
                f"No valid non-crossing post-only BID (best_bid={best_bid}, best_ask={best_ask}, cap={cap})."
            )
        effective_fighter_price = candidate
    else:
        side = "ASK"
        yes_floor = (Decimal("1") - cap) if cap is not None else None
        if best_ask is not None:
            candidate = best_ask - tick if improve_by_one_tick else best_ask
        elif yes_floor is not None:
            candidate = yes_floor
        elif best_bid is not None:
            candidate = best_bid + tick
        else:
            raise ValueError("Order book is empty and no max_fighter_price was provided.")
        if best_bid is not None:
            candidate = max(candidate, best_bid + tick)
        if yes_floor is not None:
            candidate = max(candidate, yes_floor)
        candidate = candidate.quantize(tick, rounding=ROUND_UP)
        if candidate < min_px or candidate > max_px:
            raise ValueError(
                f"No valid non-crossing post-only ASK (best_bid={best_bid}, best_ask={best_ask}, cap={cap})."
            )
        effective_fighter_price = (Decimal("1") - candidate).quantize(tick)

    return {
        "side": side,
        "yes_limit_price": str(candidate),
        "fighter_price": str(effective_fighter_price),
        "best_bid": str(best_bid) if best_bid is not None else None,
        "best_ask": str(best_ask) if best_ask is not None else None,
    }


def compute_gtd_expiration_ms(catalyst_dt_utc: datetime, buffer_minutes: int = 30) -> int:
    """Compute a whole Unix millisecond timestamp before a UFC catalyst (e.g., weigh-ins).

    Polymarket US Orders v2 requires whole integer milliseconds (fractional values return HTTP 400).
    """
    now_ms = int(time.time() * 1000)
    target_ms = int((catalyst_dt_utc.timestamp() - (buffer_minutes * 60)) * 1000)

    if target_ms <= now_ms:
        raise ValueError("Target catalyst window has already passed.")

    return target_ms


def _is_post_only_would_cross(err: APIError) -> bool:
    """Return True if the API error indicates a post-only order would cross the book."""
    if "POST_ONLY_WOULD_CROSS" in err.message:
        return True

    if isinstance(err.body, dict):
        details = err.body.get("details")
        if isinstance(details, list):
            for entry in details:
                if isinstance(entry, dict) and entry.get("reason") == "POST_ONLY_WOULD_CROSS":
                    return True
        return "POST_ONLY_WOULD_CROSS" in json.dumps(err.body)

    return err.body is not None and "POST_ONLY_WOULD_CROSS" in str(err.body)


def _post_with_headers(
    client: PolymarketUS,
    path: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    """Send an authenticated POST with custom headers, compatible with stock PyPI `polymarket-us`."""
    if "headers" in inspect.signature(client.post).parameters:
        result: dict[str, Any] = client.post(
            path,
            body=body,
            headers=headers,
            authenticated=True,
        )
        return result

    # Fallback for stock PyPI `polymarket-us` builds whose `client.post()` lacks `headers=`
    url = f"{client.api_base_url}{path}"
    if not client.key_id or not client.secret_key:
        raise AuthenticationError(
            "API key credentials required for authenticated endpoints. "
            "Provide key_id and secret_key when initializing the client.",
            response=httpx.Response(401, request=httpx.Request("POST", url)),
        )

    correlation_id = str(uuid.uuid4())
    request_headers = {
        "Content-Type": "application/json",
        "User-Agent": client._user_agent,
        CORRELATION_ID_HEADER: correlation_id,
        **headers,
        **create_auth_headers(client.key_id, client.secret_key, "POST", path),
    }
    try:
        response = client._http.request("POST", url, json=body, headers=request_headers)
    except httpx.TimeoutException as exc:
        raise APITimeoutError(
            request=getattr(exc, "_request", None), request_id=correlation_id
        ) from exc
    except httpx.TransportError as exc:
        raise APIConnectionError(
            message=str(exc), request=getattr(exc, "_request", None), request_id=correlation_id
        ) from exc

    if response.is_success:
        return response.json() if response.text else {}

    client._handle_error_response(response, correlation_id)


def place_post_only_gtd_order(
    client: PolymarketUS,
    market_slug: str,
    limit_price: str,
    quantity: int | float | str,
    expiration_ms: int,
    side: Literal["BID", "ASK"] = "BID",
) -> dict[str, Any] | None:
    """Submit a maker-only GTD limit order via Orders v2 (`POST /v2/orders`).

    Prices are denominated in YES for both BID and ASK. Catches POST_ONLY_WOULD_CROSS
    rejections cleanly if the order would cross the spread.
    """
    # Generate a unique Idempotency-Key per placement intent (reuse only on network retries)
    idempotency_key = str(uuid.uuid4())

    payload: dict[str, Any] = {
        "marketSlug": market_slug,
        "side": side,
        "price": {
            "value": limit_price,  # YES price between 0.01 and 0.99 on the market's tick size
            "currency": "USD",
        },
        "quantity": str(quantity),
        "time_in_force": "TIME_IN_FORCE_GOOD_TILL_DATE",
        "expiration_time_ms": expiration_ms,
        "post_only": True,
    }

    try:
        response = _post_with_headers(
            client,
            "/v2/orders",
            body=payload,
            headers={"Idempotency-Key": idempotency_key},
        )
        executions = response.get("executions") or []
        latest_state = (
            executions[-1].get("order", {}).get("state")
            if executions and isinstance(executions[-1], dict)
            else response.get("state")
        )
        print(f"Order accepted | ID: {response.get('id')} | State: {latest_state}")
        return response

    except BadRequestError as e:
        if _is_post_only_would_cross(e):
            print(
                f"Post-only rejected at ${limit_price}: order would cross the book. "
                "Re-fetch top-of-book and step back 1 tick."
            )
            return None
        raise


def modify_gtd_order(
    client: PolymarketUS,
    order_id: str,
    market_slug: str,
    new_price: str,
    quantity: int | float | str,
    expiration_ms: int,
) -> dict[str, Any]:
    """Modify an existing resting order in place via Orders v2 (`POST /v2/order/{id}/modify`).

    You must re-specify `time_in_force` and `good_till_time_ms` on every GTD modify call.
    """
    payload: dict[str, Any] = {
        "marketSlug": market_slug,
        "price": {"value": new_price, "currency": "USD"},
        "quantity": str(quantity),
        "time_in_force": "TIME_IN_FORCE_GOOD_TILL_DATE",
        "good_till_time_ms": expiration_ms,
        "post_only": True,
    }
    modified: dict[str, Any] = client.post(
        f"/v2/order/{order_id}/modify",
        body=payload,
        authenticated=True,
    )
    print(f"Modify submitted for order {order_id}: {modified}")
    return modified


def retrieve_order(
    client: PolymarketUS,
    order_id: str,
    retries: int = 5,
    retry_delay: float = 0.5,
) -> dict[str, Any]:
    """Fetch an order by ID via Orders v2 (`GET /v2/order/{id}`).

    Retries briefly on `NotFoundError` to handle read-after-write propagation lag
    immediately after `POST /v2/orders`.
    """
    if retries < 1:
        raise ValueError("retries must be at least 1")

    for attempt in range(retries):
        try:
            response: dict[str, Any] = client.get(f"/v2/order/{order_id}", authenticated=True)
            order = response.get("order")
            return order if isinstance(order, dict) else response
        except NotFoundError:
            if attempt == retries - 1:
                raise
            time.sleep(retry_delay * (attempt + 1))

    raise AssertionError("unreachable")


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments (falling back to environment variables where set)."""
    parser = argparse.ArgumentParser(
        description="Place a post-only GTD limit order on Polymarket US (Orders v2)."
    )
    parser.add_argument(
        "--fighter",
        default=os.environ.get("UFC_FIGHTER_NAME", "Charles Oliveira"),
        help="Fighter name to look up in /v2/sports/mma/events (default: Charles Oliveira).",
    )
    parser.add_argument(
        "--qty",
        default="5",
        help="Order quantity in contracts (default: 5).",
    )
    parser.add_argument(
        "--max-price",
        default=os.environ.get("UFC_MAX_PRICE"),
        help="Optional max price cap for the fighter, e.g. 0.55 (default: none, follow BBO).",
    )
    parser.add_argument(
        "--join",
        action="store_true",
        help="Join current best bid/ask instead of improving by 1 tick inside the spread.",
    )
    parser.add_argument(
        "--tick-size",
        default="0.01",
        help="Market tick size (default: 0.01).",
    )
    parser.add_argument(
        "--catalyst-utc",
        default=None,
        help="Optional ISO-8601 UTC cutoff timestamp (default: use the event's startTime).",
    )
    parser.add_argument(
        "--buffer-minutes",
        type=int,
        default=30,
        help="Minutes before startTime/catalyst when the GTD order expires (default: 30).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Submit a live order (default is dry-run unless --live or UFC_DRY_RUN=0).",
    )
    return parser.parse_args()


def _parse_utc_timestamp(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp string as a UTC-aware datetime."""
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def main() -> None:
    """Look up a fighter's MMA market and submit a post-only GTD limit order via Orders v2."""
    args = parse_args()
    env_live = os.environ.get("UFC_DRY_RUN", "1").lower() in {"0", "false", "no"}
    dry_run = not (args.live or env_live)
    improve_by_one_tick = not args.join

    with PolymarketUS(
        key_id=os.environ.get("POLYMARKET_KEY_ID"),  # UUID from polymarket.us/developer
        secret_key=os.environ.get("POLYMARKET_SECRET_KEY"),  # Base64-encoded Ed25519 private key
    ) as client:
        # 1. Look up the fighter's active fight market slug and YES/NO side
        match = find_fighter_market(client, args.fighter)
        if not match:
            raise LookupError(f"No active MMA market found for fighter matching {args.fighter!r}.")

        # 2. Set expiration before event startTime (or custom --catalyst-utc override)
        catalyst_raw = args.catalyst_utc or match.get("start_time")
        if not catalyst_raw:
            raise ValueError(
                "Event has no startTime; pass --catalyst-utc explicitly (e.g. 2026-12-12T22:00:00Z)."
            )
        catalyst_dt = _parse_utc_timestamp(catalyst_raw)
        exp_ms = compute_gtd_expiration_ms(catalyst_dt, buffer_minutes=args.buffer_minutes)
        exp_utc = datetime.fromtimestamp(exp_ms / 1000, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        # 3. Compute the best passive (post-only) price from live BBO, retrying if the book moves
        order: dict[str, Any] | None = None
        cap_label = f"${args.max_price}" if args.max_price is not None else "none"
        for attempt in range(1, 4):
            pricing = get_best_post_only_price(
                client=client,
                market_slug=match["market_slug"],
                is_yes_side=match["is_yes_side"],
                max_fighter_price=args.max_price,
                improve_by_one_tick=improve_by_one_tick,
                tick_size=args.tick_size,
            )
            print(
                f"[Attempt {attempt}] {match['event_title']} | Fighter: {match['fighter']} | "
                f"Slug: {match['market_slug']} | BBO (YES): {pricing['best_bid']}/{pricing['best_ask']} | "
                f"Order: {pricing['side']} @ ${pricing['yes_limit_price']} "
                f"(fighter=${pricing['fighter_price']}, qty={args.qty}, cap={cap_label}, gtd={exp_utc})"
            )

            if dry_run:
                print("[DRY RUN] Skipping order placement. Pass --live to submit.")
                return

            order = place_post_only_gtd_order(
                client=client,
                market_slug=match["market_slug"],
                limit_price=pricing["yes_limit_price"],
                quantity=args.qty,
                expiration_ms=exp_ms,
                side=pricing["side"],
            )
            if order is not None:
                break
            time.sleep(0.25)

        # 4. Check current order status via Orders v2
        if order and order.get("id"):
            status = retrieve_order(client, order["id"])
            print("Current state:", status.get("state"), "| Filled:", status.get("cumQuantity"))


if __name__ == "__main__":
    main()
