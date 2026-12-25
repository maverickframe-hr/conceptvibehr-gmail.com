import os
import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from main import app

EMPLOYER = "9990001"
RABOTA_COUNTERS_IDS = ("900001", "900002", "900003")
ARCHIVE = RABOTA_COUNTERS_IDS[2]
KEY = "synthetic-test-secret-only-000000000000"
PATH = "/rabota/crm/vacancy-counters"
HEADERS = {"X-Rabota-Counters-Key": KEY}


def vacancy(external_id, **changes):
    return {
        "id": external_id, "employer": {"id": EMPLOYER},
        "alternate_url": f"https://rabota.by/vacancy/{external_id}",
        "counters": {"views": 100, "responses": 10},
        "archived": external_id == ARCHIVE, **changes,
    }


class CountersTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.env = patch.dict(os.environ, {
            "RABOTA_COUNTERS_KEY": KEY,
            "RABOTA_COUNTERS_SCOPE": json.dumps({
                "employerId": EMPLOYER, "vacancyIds": list(RABOTA_COUNTERS_IDS), "archiveId": ARCHIVE,
            }),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def results(self, items=None):
        return [{"is_employer": True, "employer": {"id": EMPLOYER}},
                *(items or [vacancy(id) for id in RABOTA_COUNTERS_IDS])]

    def test_denied_before_any_upstream_call(self):
        with patch("main.api_request", new_callable=AsyncMock) as read:
            self.assertEqual(self.client.get(PATH).status_code, 403)
            self.assertEqual(self.client.get(PATH, headers={"X-Rabota-Counters-Key": "wrong"}).status_code, 403)
            read.assert_not_awaited()

    def test_missing_or_invalid_scope_never_reads_upstream(self):
        for scope in ("", "{}", json.dumps({"employerId": EMPLOYER, "vacancyIds": ["1", "1", "2"], "archiveId": "2"})):
            with patch.dict(os.environ, {"RABOTA_COUNTERS_SCOPE": scope}):
                with patch("main.api_request", new_callable=AsyncMock) as read:
                    self.assertEqual(self.client.get(PATH, headers=HEADERS).status_code, 503)
                    read.assert_not_awaited()

    def test_exact_read_only_calls_and_minimal_payload(self):
        with patch("main.api_request", new_callable=AsyncMock, side_effect=self.results()) as read:
            result = self.client.get(PATH + "?vacancy_id=999", headers=HEADERS)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertEqual([call.args for call in read.await_args_list],
                         [("rabota", "GET", "/me"), *[("rabota", "GET", f"/vacancies/{id}") for id in RABOTA_COUNTERS_IDS]])
        self.assertTrue(all(call.kwargs == {"params": {"host": "rabota.by"}} for call in read.await_args_list))
        self.assertEqual(set(result.json()["vacancies"][0]), {"externalId", "views", "responses"})

    def test_archive_missing_preserves_active_results(self):
        items = [vacancy(id) for id in RABOTA_COUNTERS_IDS]
        items[-1]["counters"] = {"responses": 4}
        with patch("main.api_request", new_callable=AsyncMock, side_effect=self.results(items)):
            result = self.client.get(PATH, headers=HEADERS)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["unavailable"], [{"externalId": ARCHIVE, "reason": "missing_archived_counters"}])

    def test_identity_invalid_values_and_missing_active_fail_closed(self):
        for changes in [
            {"id": "1"}, {"employer": {"id": "1"}}, {"alternate_url": "https://hh.ru/vacancy/900001"},
            {"counters": {"views": True, "responses": 3}}, {"counters": {"views": 3}},
            {"counters": {"views": -1, "responses": 3}}, {"counters": {"views": 2147483648, "responses": 3}},
        ]:
            with self.subTest(changes=changes):
                items = [vacancy(id) for id in RABOTA_COUNTERS_IDS]
                items[0].update(changes)
                with patch("main.api_request", new_callable=AsyncMock, side_effect=self.results(items)):
                    self.assertEqual(self.client.get(PATH, headers=HEADERS).status_code, 502)

    def test_wrong_employer_and_upstream_error_are_sanitized(self):
        with patch("main.api_request", new_callable=AsyncMock, return_value={"is_employer": True, "employer": {"id": "1"}}) as read:
            self.assertEqual(self.client.get(PATH, headers=HEADERS).status_code, 502)
            self.assertEqual(read.await_count, 1)
        with patch("main.api_request", new_callable=AsyncMock, side_effect=HTTPException(401, "private upstream detail")):
            result = self.client.get(PATH, headers=HEADERS)
            self.assertEqual(result.status_code, 502)
            self.assertNotIn("private upstream detail", result.text)


if __name__ == "__main__":
    unittest.main()
