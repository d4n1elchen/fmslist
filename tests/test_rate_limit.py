from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fmslist.items import (
    FindMeStoreItemList,
    ItemDetails,
    RateLimitError,
    Variant,
    _parse_retry_after,
)


def _mock_response(status_code: int, text: str = "{}", headers: dict[str, str] | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.headers = headers or {}
    resp.json.return_value = {}
    return resp


class RateLimitTests(unittest.TestCase):
    def test_parse_retry_after_seconds(self) -> None:
        self.assertEqual(_parse_retry_after("45"), 45.0)
        self.assertEqual(_parse_retry_after("0"), 0.0)
        self.assertIsNone(_parse_retry_after(None))
        self.assertIsNone(_parse_retry_after("not-a-date"))

    @patch("fmslist.items.random.uniform", return_value=0.0)
    @patch("fmslist.items.time.sleep")
    def test_429_respects_retry_after_and_succeeds(self, mock_sleep, _mock_rand) -> None:
        fms = FindMeStoreItemList(request_interval=0.0, max_retries=3, base_retry_wait=10.0)
        fms._session.get = MagicMock(
            side_effect=[
                _mock_response(429, headers={"Retry-After": "25"}),
                _mock_response(200, text="ok"),
            ]
        )

        res = fms._get("https://example.com/test")
        self.assertEqual(res.status_code, 200)
        mock_sleep.assert_called_once_with(25.0)

    @patch("fmslist.items.random.uniform", return_value=0.0)
    @patch("fmslist.items.time.sleep")
    def test_429_exponential_backoff_and_raises_after_max_retries(
        self, mock_sleep, _mock_rand
    ) -> None:
        fms = FindMeStoreItemList(
            request_interval=0.0, max_retries=2, base_retry_wait=10.0, max_retry_wait=60.0
        )
        fms._session.get = MagicMock(return_value=_mock_response(429))

        with self.assertRaises(RateLimitError):
            fms._get("https://example.com/test")

        self.assertEqual(fms._session.get.call_count, 3)  # initial + 2 retries
        self.assertEqual([call.args[0] for call in mock_sleep.call_args_list], [10.0, 20.0])

    def test_skip_preorder_ids_avoids_refetching_known_items(self) -> None:
        fms = FindMeStoreItemList(request_interval=0.0)
        fms._fetch_preorder_period = MagicMock(return_value=None)
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        items = [
            ItemDetails(
                id=1,
                title="Known",
                vendor="KAF",
                image_urls=[],
                link="https://example.com/1",
                product_type="Goods",
                published_at=now,
                created_at=now,
                variants=[Variant(10, "", "1000", True, 9999, now)],
            ),
            ItemDetails(
                id=2,
                title="New",
                vendor="KAF",
                image_urls=[],
                link="https://example.com/2",
                product_type="Goods",
                published_at=now,
                created_at=now,
                variants=[Variant(20, "", "1000", True, 9999, now)],
            ),
        ]

        fms._fill_preorder_period(items, skip_preorder_ids={1})
        fms._fetch_preorder_period.assert_called_once_with("https://example.com/2")

    def test_get_collections_parses_and_deduplicates(self) -> None:
        fms = FindMeStoreItemList(request_interval=0.0)
        page1 = _mock_response(200)
        page1.json.return_value = {
            "collections": [
                {
                    "id": 100,
                    "handle": "asu-bema_goods_holiday-collection",
                    "title": "明透・琶舞「Holiday Collection」",
                    "published_at": "2026-12-19T18:00:00+09:00",
                    "updated_at": "2026-12-19T18:01:00+09:00",
                    "image": {"src": "https://cdn.example.com/banner.jpg"},
                    "products_count": 8,
                }
            ]
        }
        homepage = _mock_response(
            200,
            text='<a href="https://findmestore.thinkr.jp/collections/asu-bema_goods_holiday-collection" class="main-slider-link"><img src="//findmestore.thinkr.jp/cdn/shop/files/asubema_holiday_PC.jpg?v=1" class="main-slider-image-pc"></a>',
        )
        fms._session.get = MagicMock(side_effect=[page1, homepage])

        cols = fms.get_collections()
        self.assertEqual(len(cols), 1)
        self.assertEqual(cols[0].id, 100)
        self.assertEqual(
            cols[0].link,
            "https://findmestore.thinkr.jp/collections/asu-bema_goods_holiday-collection",
        )
        self.assertEqual(
            cols[0].image_url,
            "https://findmestore.thinkr.jp/cdn/shop/files/asubema_holiday_PC.jpg?v=1",
        )
        self.assertEqual(cols[0].products_count, 8)

    def test_digital_content_skipped_in_preorder_period(self) -> None:
        fms = FindMeStoreItemList(request_interval=0.0)
        fms._fetch_preorder_period = MagicMock(return_value=None)
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        items = [
            ItemDetails(
                id=1,
                title="Digital Book",
                vendor="少女革命計画",
                image_urls=[],
                link="https://example.com/digital",
                product_type="デジタルコンテンツ",
                published_at=now,
                created_at=now,
                variants=[Variant(10, "", "1000", True, 9910, now)],
            ),
            ItemDetails(
                id=2,
                title="Physical Preorder",
                vendor="KAF",
                image_urls=[],
                link="https://example.com/physical",
                product_type="アクリルスタンド・アクリルパネル",
                published_at=now,
                created_at=now,
                variants=[Variant(20, "", "2000", True, 9999, now)],
            ),
        ]

        fms._fill_preorder_period(items)
        fms._fetch_preorder_period.assert_called_once_with("https://example.com/physical")

    def test_preorder_rate_limit_skips_remaining_without_aborting(self) -> None:
        fms = FindMeStoreItemList(request_interval=0.0)
        fms._fetch_preorder_period = MagicMock(side_effect=RateLimitError("429"))
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        items = [
            ItemDetails(
                id=1,
                title="Item 1",
                vendor="KAF",
                image_urls=[],
                link="https://example.com/1",
                product_type="CD",
                published_at=now,
                created_at=now,
                variants=[Variant(10, "", "1000", True, 9999, now)],
            ),
            ItemDetails(
                id=2,
                title="Item 2",
                vendor="KAF",
                image_urls=[],
                link="https://example.com/2",
                product_type="CD",
                published_at=now,
                created_at=now,
                variants=[Variant(20, "", "1000", True, 9999, now)],
            ),
        ]

        fms._fill_preorder_period(items)
        fms._fetch_preorder_period.assert_called_once_with("https://example.com/1")

    @patch("fmslist.items.random.uniform", return_value=0.0)
    @patch("fmslist.items.time.sleep")
    def test_429_adaptively_increases_request_interval(self, _mock_sleep, _mock_rand) -> None:
        fms = FindMeStoreItemList(request_interval=2.0, max_retries=2, base_retry_wait=10.0)
        fms._session.get = MagicMock(
            side_effect=[
                _mock_response(429, headers={"Retry-After": "10"}),
                _mock_response(429, headers={"Retry-After": "10"}),
                _mock_response(200, text="ok"),
            ]
        )

        res = fms._get("https://example.com/test")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(fms._current_request_interval, 4.5)


if __name__ == "__main__":
    unittest.main()
