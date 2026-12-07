"""Post-only GTD limit order example using Polymarket US Orders v2."""

import json
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from polymarket_us import APIError, BadRequestError, PolymarketUS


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


def retrieve_order(client: PolymarketUS, order_id: str) -> dict[str, Any]:
    """Fetch an order by ID via Orders v2 (`GET /v2/order/{id}`)."""
    response: dict[str, Any] = client.get(f"/v2/order/{order_id}", authenticated=True)
    order = response.get("order")
    return order if isinstance(order, dict) else response


def main() -> None:
    """Discover MMA markets and submit a post-only GTD limit order via Orders v2."""
    with PolymarketUS(
        key_id=os.environ["POLYMARKET_KEY_ID"],  # UUID from polymarket.us/developer
        secret_key=os.environ["POLYMARKET_SECRET_KEY"],  # Base64-encoded Ed25519 private key
    ) as client:
        # 1. Discover active MMA/UFC market slugs via the v2 sports events endpoint
        mma_resp = client.get("/v2/sports/mma/events", query={"limit": 15, "type": "sport"})
        for event in mma_resp.get("events", []):
            for market in event.get("markets", []):
                print(market.get("slug"), "-", market.get("title") or event.get("title"))

        # 2. Set expiration 30 minutes before Friday official weigh-ins (16:00 UTC / 11:00 AM ET)
        weigh_in_utc = datetime(2026, 12, 11, 16, 0, 0, tzinfo=timezone.utc)
        exp_ms = compute_gtd_expiration_ms(weigh_in_utc, buffer_minutes=30)

        # 3. Place a passive maker BID for 50 contracts at $0.54 (YES-denominated)
        ufc_market_slug = "ufc-fight-night-example-fighter-a"
        order = place_post_only_gtd_order(
            client=client,
            market_slug=ufc_market_slug,
            limit_price="0.54",
            quantity=50,
            expiration_ms=exp_ms,
            side="BID",
        )

        # 4. Check current order status via Orders v2
        if order and order.get("id"):
            status = retrieve_order(client, order["id"])
            print("Current state:", status.get("state"), "| Filled:", status.get("cumQuantity"))


if __name__ == "__main__":
    main()
