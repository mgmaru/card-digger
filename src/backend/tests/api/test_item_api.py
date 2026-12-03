"""The endpoint that reads one listing by its identifier.

Kept apart from `test_api.py`: no screen calls this. The caller is a tool that
already holds the identifiers and asks how each listing stands now. What is
checked here that no layer below can check:

- **That one look is one request**, through the same pacing and the same stop
  as everything else.
- **That a deleted listing and a sold one are told apart.** The first is a
  404, the second is a 200 that says `sold_out`.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from conftest import FrozenClock, RecordingSleeper, ScriptedPort, make_item
from fastapi.testclient import TestClient

from card_digger.adapters.seller_lists import InMemorySellerLists
from card_digger.api.main import create_app
from card_digger.domain.errors import ErrorCode, MarketplaceError, Operation
from card_digger.domain.models import ItemCondition, ListingStatus, SaleFormat


ITEM_ID = "m00000000001"
URL = f"/api/items/{ITEM_ID}"
AT = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)


def client(port, *, clock: FrozenClock | None = None) -> TestClient:
    moment = clock if clock is not None else FrozenClock(AT)
    return TestClient(
        create_app(
            marketplace=port,
            clock=moment,
            sleeper=RecordingSleeper(clock=moment),
            seller_lists=InMemorySellerLists(),
        )
    )


def refusing(code: ErrorCode) -> ScriptedPort:
    return ScriptedPort(item=[MarketplaceError(code, Operation.ITEM)])


class TestOneItem:
    def test_it_spends_one_request_and_it_is_the_item_detail(self):
        port = ScriptedPort(item=make_item(ITEM_ID))

        response = client(port).get(URL)

        assert response.status_code == 200
        assert [(call.method, call.args) for call in port.calls] == [
            ("item", (ITEM_ID,))
        ]

    def test_it_is_one_entry_of_a_search_result(self):
        port = ScriptedPort(
            item=make_item(
                ITEM_ID,
                created_at=datetime(2026, 11, 20, 1, 2, 3, tzinfo=timezone.utc),
                updated_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
                price_yen=24750,
                item_condition=ItemCondition(id="2", name="未使用に近い"),
            )
        )

        body = client(port).get(URL).json()

        assert body == {
            "id": ITEM_ID,
            "title": f"sample-{ITEM_ID}",
            "priceYen": 24750,
            "url": f"https://jp.mercari.com/item/{ITEM_ID}",
            "imageUrls": [f"https://example.test/{ITEM_ID}.webp"],
            "createdAt": "2026-11-20T01:02:03Z",
            "updatedAt": "2026-12-01T10:00:00Z",
            "listingStatus": "on_sale",
            "saleFormat": "fixed_price",
            "sellerId": "100000001",
            "itemCondition": {"id": "2", "name": "未使用に近い"},
        }

    @pytest.mark.parametrize(
        "status",
        [
            ListingStatus.ON_SALE,
            ListingStatus.TRADING,
            ListingStatus.SOLD_OUT,
            ListingStatus.UNKNOWN,
        ],
    )
    def test_the_status_is_what_the_marketplace_said(self, status):
        """A sold listing is an answer. So is one in a status nobody mapped."""
        port = ScriptedPort(item=make_item(ITEM_ID, status=status))

        response = client(port).get(URL)

        assert response.status_code == 200
        assert response.json()["listingStatus"] == status.value

    def test_an_auction_says_so(self):
        """Its price is the current bid, and the caller decides what that is worth."""
        port = ScriptedPort(item=make_item(ITEM_ID, sale_format=SaleFormat.AUCTION))

        assert client(port).get(URL).json()["saleFormat"] == "auction"


class TestAnItemThatCouldNotBeRead:
    def test_a_listing_that_is_gone_is_not_found_and_not_sold(self):
        response = client(refusing(ErrorCode.NOT_FOUND_404)).get(URL)

        assert response.status_code == 404
        assert response.json() == {
            "detail": {"code": "not_found_404", "operation": "item"}
        }

    @pytest.mark.parametrize(
        ("code", "status"),
        [
            (ErrorCode.RATE_LIMITED_429, 503),
            (ErrorCode.TIMEOUT, 504),
            (ErrorCode.FORBIDDEN_403, 502),
            (ErrorCode.PARSE_ERROR, 502),
        ],
    )
    def test_the_status_follows_the_same_rule_as_a_profile(self, code, status):
        response = client(refusing(code)).get(URL)

        assert response.status_code == status
        assert response.json() == {
            "detail": {"code": code.value, "operation": "item"}
        }

    @pytest.mark.parametrize("item_id", ["%20", "m1%202", "x" * 65])
    def test_an_id_that_is_not_one_is_the_callers_mistake(self, item_id):
        port = ScriptedPort(item=make_item(ITEM_ID))

        response = client(port).get(f"/api/items/{item_id}")

        assert response.status_code == 422
        assert response.json() == {
            "detail": {"code": "invalid_input", "field": "itemId"}
        }
        assert port.calls == []


class TestTheSharedPromises:
    def test_refusals_count_toward_the_same_stop_as_everything_else(self):
        """Three in a row, across listings, and the fourth is not sent."""
        port = refusing(ErrorCode.RATE_LIMITED_429)
        http = client(port)

        for item_id in ("m1", "m2", "m3"):
            http.get(f"/api/items/{item_id}")
        fourth = http.get("/api/items/m4")

        assert len(port.calls) == 3
        assert fourth.status_code == 503
        assert fourth.json() == {"detail": {"code": "safety_stop"}}
        assert int(fourth.headers["Retry-After"]) > 0

    def test_a_search_refused_three_times_stops_this_too(self):
        port = ScriptedPort(
            search=[MarketplaceError(ErrorCode.FORBIDDEN_403, Operation.SEARCH)],
            item=make_item(ITEM_ID),
        )
        http = client(port)
        for _ in range(3):
            http.post("/api/search", json={"keyword": "sample"})

        response = http.get(URL)

        assert response.status_code == 503
        assert port.calls_to("item") == []

    def test_two_looks_in_a_row_are_two_seconds_apart(self):
        clock = FrozenClock(AT)
        sleeper = RecordingSleeper(clock=clock)
        port = ScriptedPort(item=make_item(ITEM_ID))
        http = TestClient(
            create_app(
                marketplace=port,
                clock=clock,
                sleeper=sleeper,
                seller_lists=InMemorySellerLists(),
            )
        )

        http.get("/api/items/m1")
        http.get("/api/items/m2")

        assert sum(sleeper.slept) == pytest.approx(2.0)
