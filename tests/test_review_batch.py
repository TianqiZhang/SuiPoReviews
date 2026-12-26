import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import analyze_reviews as analysis
import review_batch as batch
from generate_readme_table import build_rows


class ReviewBatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.row = dict(restaurant_name="甲", city="广州", start_seconds=0,
                        rating="好评", spoons=2, review_summary="鱼肉鲜嫩。")
        self.packet = dict(confirmed={"restaurant_name": "甲", "city": "广州"},
                           duration_total=300, digest="abc")

    def test_multi_store_identity_timestamps_and_spoons(self):
        second = dict(self.row, restaurant_name="乙", start_seconds=247, spoons=1)
        video = batch.normalize([self.row, second], self.packet)
        corrected = analysis.apply_manual_override(video, {"restaurant_name": "甲店"})
        rows = build_rows({"BV1": corrected}, {}, False)
        self.assertEqual([row["restaurant_name"] for row in rows], ["甲店", "乙"])
        self.assertEqual([row["spoons"] for row in rows], [2, 1])
        self.assertTrue(rows[1]["url"].endswith("?t=247"))
        for bad in (dict(second, start_seconds=0), dict(second, start_seconds=301),
                    dict(second, spoons=True), dict(second, rating=None)):
            with self.assertRaises(ValueError):
                batch.normalize([self.row, bad], self.packet)

    def test_stale_batch_cannot_partially_replace_reviews(self):
        old = {key: {"summary_status": "pending"} for key in ("A", "B")}
        batch.save_json(self.data / "videos.json", old)
        batch.save_json(self.data / "video_reviews.json", old)
        results = {b: dict(digest=token, reviews=[self.row]) for b, token in (("A", "abc"), ("B", "expired"))}
        with patch.object(batch, "packets", return_value=dict.fromkeys(old, self.packet)):
            with self.assertRaises(ValueError):
                batch.ingest(self.data, results)
            self.assertEqual(batch.load_json(self.data / "video_reviews.json", {}), old)
            results["B"]["digest"] = "abc"
            batch.ingest(self.data, results)
            self.assertEqual(list(batch.pending(self.data)), [])
            with self.assertRaises(ValueError):
                batch.ingest(self.data, results)
        with patch.object(batch.bili, "main") as acquire:
            self.assertEqual(batch.prepare(self.data, [], True), 0)
            acquire.assert_not_called()

    def test_gap_and_short_ending_block_analysis(self):
        video = {"pages": [{"cid": 1, "duration": 200}]}
        for start, end in ((0, 45), (80, 200)):
            item = {"subtitle_segments": [{"cid": 1, "from": start, "to": end}]}
            self.assertTrue(batch.check_timing(video, item))

    def test_pending_only_ignores_stale_api_cache(self):
        batch.save_json(self.data / "videos_summary.json", {"A": {"subtitle_text": "菜好吃"}})
        batch.save_json(self.data / "video_reviews.json", {"A": {"is_food_review": False}})
        client = Mock()
        self.assertEqual(analysis.main(["--data-dir", str(self.data), "--pending-only"], client), 0)
        client.chat.completions.create.assert_not_called()
