from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from vwt_api import exports, package_issuance
from vwt_api.errors import ApiError
from vwt_api.storage import open_database


class PackageIssuanceTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.expiry = self.now + timedelta(days=1)
        self.source = exports.export_path(self.data, "job")
        self.source.parent.mkdir()
        self.source.write_bytes(b"verified-export fixture")
        with open_database(self.data) as db, db:
            db.execute(exports.CREATE_EXPORTS)
            db.execute(
                """INSERT INTO export_records
                   (job_id, artifact_id, trace_id, asset_id, account_id, permissions_json, issued_at,
                    artifact_ready_at, artifact_expires_at)
                   VALUES ('job', 'artifact', '12345678', 'asset', 'owner', '[]', ?, ?, ?)""",
                (self.now.isoformat(), self.now.isoformat(), (self.now + timedelta(hours=2)).isoformat()),
            )
        package_issuance.initialize_package_issues(self.data)

    def register(self, **changes):
        args = {"owner": "owner", "artifact_id": "artifact", "recipient": "外单位甲", "purpose": "事件核验",
                "expires_at": self.expiry, "now": self.now}
        return package_issuance.register_package_issue(self.data, **(args | changes))

    def test_same_request_reuses_record_and_trace_can_find_it_after_source_cleanup(self):
        first = self.register(recipient=" 外单位甲 ")
        self.assertEqual(self.register(), first)
        self.assertEqual(first.trace_id, "12345678")
        self.assertEqual(first.account_id, "owner")
        self.source.unlink()
        package_issuance.initialize_package_issues(self.data)
        self.assertEqual(package_issuance.find_package_issue(self.data, first.trace_id), first)
        self.assertIsNone(package_issuance.find_package_issue(self.data, "00000000"))

    def test_cannot_reassign_watermark_to_another_recipient(self):
        self.register()
        with self.assertRaises(ApiError) as raised:
            self.register(recipient="外单位乙")
        self.assertEqual(raised.exception.status, 409)

    def test_concurrent_identical_requests_share_one_package_id(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.register)
            second = pool.submit(self.register)
        self.assertEqual(first.result(), second.result())
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM package_issues").fetchone()[0], 1)

    def test_wrong_owner_missing_file_expired_source_and_invalid_expiry(self):
        for changes in (
            {"owner": "stranger"}, {"artifact_id": "missing"}, {"now": self.now + timedelta(hours=2)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ApiError) as raised:
                self.register(**changes)
            self.assertEqual(raised.exception.status, 404)
        for expires_at in (self.now, self.expiry.replace(tzinfo=None)):
            with self.subTest(expires_at=expires_at), self.assertRaises(ValueError):
                self.register(expires_at=expires_at)
        self.source.unlink()
        with self.assertRaises(ApiError) as raised:
            self.register()
        self.assertEqual(raised.exception.status, 404)
        self.assertIsNone(package_issuance.find_package_issue(self.data, "12345678"))
