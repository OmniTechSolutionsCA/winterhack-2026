import asyncio
import json
import time

import httpx
import pytest

from decision_card.markets import risk_command


@pytest.mark.parametrize(
    "bid,mid,age,expected",
    [
        (3, "100", 0, "within_limits"),
        (41, "100", 0, "hold"),
        (3, "101", 0, "hold"),
        (3, "NaN", 0, "unknown"),
        (3, "100", 60000, "unknown"),
    ],
)
def test_testnet_guard(bid, mid, age, expected):
    def respond(req):
        if req.url.host == "pre-api.riverbit.io":
            assert req.url.path == "/info" and req.method == "POST"
            op = json.loads(req.content)["type"]
            assert op in ("meta", "allMids")
            return httpx.Response(
                200,
                json={
                    "universe": [{"name": "BTC", "status": "active", "maxLeverage": 40}]
                }
                if op == "meta"
                else {"BTC": mid},
            )
        assert req.method == "GET" and req.url.host == "api-testnet-stable.1024ex.com"
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"market": "BTC-USDC", "markPrice": "100"},
                "meta": {"timestamp": int(time.time() * 1000) - age},
            },
        )

    loop = asyncio.new_event_loop()
    try:
        for text in [
            f"risk BTC {bid}",
            json.dumps({"action": "risk", "symbol": "BTC", "leverage": bid}),
        ]:
            result = loop.run_until_complete(
                risk_command(text, httpx.MockTransport(respond))
            )
            assert result["status"] == expected
    finally:
        loop.close()
