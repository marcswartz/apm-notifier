from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from apm_notifier.workday_cursor import WorkdayCursor, identify_incomplete_rows


class WorkdayCursorTests(unittest.TestCase):
    def test_only_exact_verified_card_can_be_recovered_and_evidence_expires(self):
        for company, day, restored in (("visa", 17, True), ("visa", 24, False), ("nvidia", 17, False)):
            rows = [{"bulletFields": ["REF090878W"]}]
            errors = []
            identify_incomplete_rows(rows, company, errors, datetime(2026, 12, day, tzinfo=timezone.utc))
            self.assertEqual(not errors, restored)
            self.assertEqual(rows[0].get("title") == "Product Manager", restored)
        changed = [{"title": "New Grad Growth", "bulletFields": ["REF090878W"]}]
        errors = []
        identify_incomplete_rows(changed, "visa", errors, datetime(2026, 12, 17, tzinfo=timezone.utc))
        self.assertTrue(errors)
        self.assertEqual(changed[0]["title"], "New Grad Growth")

    def setUp(self):
        cache = TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.path = Path(cache.name) / "visa.json"

    def scan(self, ids, query="visa", success=True):
        cursor = WorkdayCursor(self.path, query)
        offsets = []
        offset = 0
        while offset is not None:
            offsets.append(offset)
            posts = [{"externalPath": f"/job/{i}"} for i in ids[offset:offset + 2]]
            offset = cursor.advance(posts, offset, len(ids))
        if success:
            cursor.save()
        return offsets

    def test_reads_all_then_checks_latest_and_rotates_older_pages(self):
        ids = list(range(18))
        self.assertEqual(self.scan(ids), list(range(0, 18, 2)))
        self.assertEqual(self.scan(ids), [0, 2, 4, 6, 8])
        self.assertEqual(self.scan(ids), [0, 2, 10, 12, 14])
        self.assertEqual(self.scan(ids), [0, 2, 16])
        self.assertEqual(self.scan(ids), [0, 2, 4, 6, 8])

    def test_burst_of_new_roles_and_failed_detail_retry(self):
        self.scan(list(range(12)))
        ids = list(range(-8, 12))
        expected = self.scan(ids, success=False)
        self.assertEqual(expected[:5], [0, 2, 4, 6, 8])
        self.assertEqual(self.scan(ids), expected)
        self.assertEqual(self.scan(ids, query="changed"), list(range(0, 20, 2)))

    def test_interrupted_baseline_resumes_with_overlap_and_checks_newest_first(self):
        cursor = WorkdayCursor(self.path, "visa")
        for offset in range(0, 10, 2):
            cursor.advance([{"externalPath": f"/job/{offset + i}"} for i in (0, 1)], offset, 18)
        cursor.checkpoint()
        self.assertEqual(self.scan(list(range(18))), [0, 2, 8, 10, 12, 14, 16])
        self.assertEqual(self.scan(list(range(18))), [0, 2, 4, 6, 8])

    def test_bad_cache_or_missing_overlap_forces_full_scan(self):
        self.path.write_text("broken")
        self.assertEqual(self.scan(list(range(14))), list(range(0, 14, 2)))
        self.assertEqual(self.scan(list(range(14, 28))), list(range(0, 14, 2)))
        with self.assertRaises(ValueError):
            self.scan([1, 2, 3, 2])

    def test_overlapping_page_must_account_for_missing_ids(self):
        def page(start, end):
            return [{"externalPath": f"/job/{i}"} for i in range(start, end)]

        cursor = WorkdayCursor(self.path, "visa")
        cursor.advance(page(0, 20), 0, 40)
        rows = page(19, 20) + page(21, 40)
        self.assertEqual(cursor.boundary(rows, 20), 10)
        with self.assertRaisesRegex(ValueError, "could not be reconciled"):
            cursor.advance(rows, 20, 40, page(10, 20))
        self.assertIsNone(cursor.advance(rows, 20, 40, page(10, 30)))
        self.assertEqual(len(cursor.seen), 40)
