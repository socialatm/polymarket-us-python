"""Post-only GTD limit order example using Polymarket US Orders v2."""

import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from polymarket_us import APIError, BadRequestError, NotFoundError, PolymarketUS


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
        response: dict[str, Any] = client.post(
            "/v2/orders",
            body=payload,
            headers={"Idempotency-Key": idempotency_key},
            authenticated=True,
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


def main() -> None:
    """Look up a fighter's MMA market and submit a post-only GTD limit order via Orders v2."""
    fighter_name = os.environ.get("UFC_FIGHTER_NAME", "Charles Oliveira")
    desired_fighter_price = "0.01"

    with PolymarketUS(
        key_id=os.environ["POLYMARKET_KEY_ID"],  # UUID from polymarket.us/developer
        secret_key=os.environ["POLYMARKET_SECRET_KEY"],  # Base64-encoded Ed25519 private key
    ) as client:
        # 1. Look up the fighter's active fight market slug and YES/NO side
        match = find_fighter_market(client, fighter_name)
        if not match:
            raise LookupError(f"No active MMA market found for fighter matching {fighter_name!r}.")

        side, yes_limit_price = to_yes_book_order(
            fighter_limit_price=desired_fighter_price,
            is_yes_side=match["is_yes_side"],
        )
        print(
            f"Matched: {match['event_title']} | Fighter: {match['fighter']} | "
            f"Slug: {match['market_slug']} | YES-book: {side} @ ${yes_limit_price}"
        )

        # 2. Set expiration 30 minutes before Friday official weigh-ins (16:00 UTC / 11:00 AM ET)
        weigh_in_utc = datetime(2026, 12, 11, 16, 0, 0, tzinfo=timezone.utc)
        exp_ms = compute_gtd_expiration_ms(weigh_in_utc, buffer_minutes=30)

        # 3. Place a passive maker order for 50 contracts
        order = place_post_only_gtd_order(
            client=client,
            market_slug=match["market_slug"],
            limit_price=yes_limit_price,
            quantity=5,
            expiration_ms=exp_ms,
            side=side,
        )

        # 4. Check current order status via Orders v2
        if order and order.get("id"):
            status = retrieve_order(client, order["id"])
            print("Current state:", status.get("state"), "| Filled:", status.get("cumQuantity"))


if __name__ == "__main__":
    main()
