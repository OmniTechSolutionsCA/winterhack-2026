"""Public testnet market checks only. No wallet or order endpoint."""

import asyncio
import json
import re
import time
from decimal import Decimal, InvalidOperation

import httpx

RIVER = "https://pre-api.riverbit.io/info"
EX = "https://api-testnet-stable.1024ex.com/api/v1/perp/markets"
MAX_GAP_BPS = 50


def evaluate(symbol, leverage, meta, mids, ticker, now):
    market = next(m for m in meta["universe"] if m["name"] == symbol)
    cap = market["maxLeverage"]
    quote = ticker["data"]
    age = now - ticker["meta"]["timestamp"]
    if (
        market.get("status") != "active"
        or market.get("isDelisted")
        or type(cap) is not int
        or cap <= 0
        or ticker["success"] is not True
        or quote["market"] != symbol + "-USDC"
        or not -5000 <= age <= 30000
    ):
        raise ValueError("inactive or stale")
    mid, mark = Decimal(mids[symbol]), Decimal(quote["markPrice"])
    if not all(p.is_finite() and 0 < p < 10**15 for p in (mid, mark)):
        raise ValueError("invalid price")
    gap = abs(mid - mark) * 10000 / mark
    reasons = []
    if leverage > cap:
        reasons.append("above Riverbit market leverage limit")
    if gap > MAX_GAP_BPS:
        reasons.append("price gap above 50 bps")
    status = "hold" if reasons else "within_limits"
    return {
        "status": status,
        "symbol": symbol,
        "leverage": leverage,
        "max_leverage": cap,
        "riverbit_mid": str(mid),
        "1024ex_mark": str(mark),
        "gap_bps": str(round(gap, 2)),
        "observed_ms": now,
        "reasons": reasons,
        "message": f"Testnet {symbol} {leverage}x | Riverbit mid {mid}, max {cap}x | "
        f"1024EX mark {mark} | gap {gap:.2f} bps | {status}. "
        + ", ".join(reasons)
        + " No order placed.",
    }


async def risk_command(text, transport=None):
    parts = text.split()
    if parts and parts[0].lower() == "risk":
        parts = parts[1:]
    elif text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(data, dict) or data.get("action") != "risk":
            return None
        parts = [str(data.get("symbol")), str(data.get("leverage"))]
    else:
        return None
    if (
        len(parts) != 2
        or not re.fullmatch("[a-zA-Z0-9]{1,12}", parts[0])
        or not re.fullmatch("[1-9][0-9]{0,2}", parts[1])
    ):
        return {
            "status": "unknown",
            "message": "Use risk BTC 3 for a read-only 3x testnet check.",
        }
    symbol = parts[0].upper()
    try:
        async with httpx.AsyncClient(timeout=5, transport=transport) as client:
            responses = await asyncio.gather(
                client.post(RIVER, json={"type": "meta"}),
                client.post(RIVER, json={"type": "allMids"}),
                client.get(f"{EX}/{symbol}-USDC/ticker"),
            )
            return evaluate(
                symbol,
                int(parts[1]),
                *(r.raise_for_status().json() for r in responses),
                int(time.time() * 1000),
            )
    except (
        ValueError,
        KeyError,
        TypeError,
        InvalidOperation,
        StopIteration,
        httpx.HTTPError,
    ):
        return {
            "status": "unknown",
            "message": "Hold. Testnet market data unavailable, stale or unsupported. No order placed.",
        }
