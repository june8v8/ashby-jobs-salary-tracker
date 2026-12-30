"""Offline checks. No Actor runs or real tokens."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import jobs


class MonitorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "snapshot.json"
        self.settings = {"boards": ["example", "other"], "query": "", "limit": 5,
                         "remote": False, "salaryOnly": True}
        self.a = jobs.demo_job()
        self.b = dict(self.a, job_id="b")
        self.c = dict(self.a, board="other")
        fetch = patch("jobs.fetch")
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        self.fetch.return_value = [self.a, self.b, self.c]
        report = jobs.watch(self.settings, self.path)
        self.assertEqual(report["events"], [])
        self.assertEqual(report["boards"]["example"]["status"], "baseline")
        self.initial = self.path.read_bytes()

    def test_changes(self):
        self.fetch.return_value = [dict(self.a, title="Lead Analyst", salary_max=110000),
                                   dict(self.a, job_id="d"), self.c]
        events = jobs.watch(self.settings, self.path)["events"]
        self.assertEqual([event["event"] for event in events],
                         ["changed", "new_match", "possibly_no_longer_matching"])
        self.assertEqual(events[0]["fields"]["salary_max"], {"before": 100000, "after": 110000})
        self.assertIn("title", events[0]["fields"])
        self.assertEqual(jobs.watch(self.settings, self.path)["events"], [])

    def test_order_only(self):
        row = dict(self.a, secondary_locations=["London", "Paris"])
        self.fetch.return_value = [row, self.b, self.c]
        jobs.watch(self.settings, self.path)
        self.fetch.return_value = [self.c, self.b, dict(row, secondary_locations=["Paris", "London"])]
        self.assertEqual(jobs.watch(self.settings, self.path)["events"], [])

    def test_empty_board_retains_its_own_baseline(self):
        self.fetch.return_value = [self.c]
        report = jobs.watch(self.settings, self.path)
        self.assertEqual(report["events"], [])
        self.assertEqual(report["boards"]["example"]["status"], "empty")
        self.fetch.return_value = [self.a, self.c]
        events = jobs.watch(self.settings, self.path)["events"]
        self.assertEqual(events[0]["job"]["job_id"], "b")

    def test_incomplete_checks_keep_snapshot(self):
        full_page = [dict(self.a, job_id=str(i)) for i in range(5)]
        for rows, status in [([], "empty"), (full_page, "limit_reached")]:
            self.fetch.return_value = rows
            report = jobs.watch(self.settings, self.path)
            self.assertEqual(report["status"], status)
            self.assertEqual(report["events"], [])
            self.assertEqual(self.initial, self.path.read_bytes())
        for rows in [[self.a, self.a], [dict(self.a, board="unknown")], [{}]]:
            self.fetch.return_value = rows
            with self.assertRaises(ValueError):
                jobs.watch(self.settings, self.path)
            self.assertEqual(self.initial, self.path.read_bytes())
        self.fetch.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            jobs.watch(self.settings, self.path)
        self.assertEqual(self.initial, self.path.read_bytes())

    def test_changed_search_stops_before_fetch(self):
        self.fetch.reset_mock()
        with self.assertRaisesRegex(ValueError, "Search changed"):
            jobs.watch(dict(self.settings, remote=True), self.path)
        self.fetch.assert_not_called()
        self.assertEqual(self.initial, self.path.read_bytes())

    def test_failed_replace_keeps_old_file(self):
        self.fetch.return_value = [self.a]
        with patch("jobs.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                jobs.watch(self.settings, self.path)
        self.assertEqual(self.initial, self.path.read_bytes())


class ApiTests(unittest.TestCase):
    def setUp(self):
        token = patch.dict(os.environ, APIFY_TOKEN="dummy")
        token.start()
        self.addCleanup(token.stop)
        opener = patch("jobs.build_opener")
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)
        self.settings = {"boards": ["example"], "limit": 5}

    def response(self, total=1):
        response = io.BytesIO(json.dumps([jobs.demo_job()]).encode())
        response.status = 201
        response.headers = {"X-Apify-Pagination-Offset": "0", "X-Apify-Pagination-Count": "1",
                            "X-Apify-Pagination-Total": str(total)}
        self.open.return_value = response

    def test_post_and_budget(self):
        self.response()
        self.assertEqual(jobs.fetch(self.settings), [jobs.demo_job()])
        request = self.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer dummy")
        self.assertEqual(json.loads(request.data), self.settings)
        self.assertEqual(request.full_url, jobs.ENDPOINT + "?format=json&maxTotalChargeUsd=0.010")
        self.assertNotIn("dummy", request.full_url)

    def test_partial_page_and_http_error(self):
        self.response(total=2)
        with self.assertRaisesRegex(ValueError, "complete dataset"):
            jobs.fetch(self.settings)
        self.open.side_effect = HTTPError(jobs.ENDPOINT, 408, "timeout", {}, None)
        with self.assertRaisesRegex(ValueError, "408"):
            jobs.fetch(self.settings)
        self.assertEqual(self.open.call_count, 2)

    def test_missing_token_stops_before_request(self):
        with patch.dict(os.environ, APIFY_TOKEN=""):
            with self.assertRaisesRegex(ValueError, "APIFY_TOKEN"):
                jobs.fetch(self.settings)
        self.open.assert_not_called()

    def test_json_and_redirect(self):
        self.open.return_value = io.BytesIO(b"[")
        self.open.return_value.status = 201
        self.open.return_value.headers = {}
        with self.assertRaisesRegex(ValueError, "response"):
            jobs.fetch(self.settings)
        self.assertIsNone(jobs.NoRedirects().redirect_request(None, None, 302, "", {}, "https://example.org"))


if __name__ == "__main__":
    unittest.main()
