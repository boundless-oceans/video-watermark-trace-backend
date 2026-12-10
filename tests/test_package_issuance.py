import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from vwt_api import accounts, export_package, exports, package_cli, package_issuance, playback_media
from vwt_api.app import create_app
from vwt_api.cleanup import clean_expired_media
from vwt_api.config import Settings
from vwt_api.errors import ApiError
from vwt_api.storage import open_database


async def send_playback_response(response, send):
    async def receive():
        await asyncio.Event().wait()

    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)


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
        accounts.initialize_accounts(self.data)

    def test_cli_registers_and_seals_with_a_real_personal_credential(self):
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(hours=1)).isoformat()
        account = accounts.create_account(self.data, "发行人", ["exporter"], actor="test")
        credential = accounts.issue_token(self.data, account.account_id, ttl_hours=1, actor="test")
        with open_database(self.data) as db, db:
            db.execute("UPDATE export_records SET account_id = ?, artifact_expires_at = ?",
                       (account.account_id, expires))
        stdout, stderr = StringIO(), StringIO()
        settings = SimpleNamespace(data_dir=self.data, auth_mode="local")
        password = "temporary test password"
        with patch.object(package_cli, "load_settings", return_value=settings), redirect_stdout(stdout), redirect_stderr(stderr):
            with patch.object(package_cli.getpass, "getpass", return_value=credential.token):
                self.assertEqual(package_cli.main(["register", "artifact", "--recipient", "外单位甲",
                                                   "--purpose", "核验", "--expires-at", expires]), 0)
            pending = json.loads(stdout.getvalue())
            self.assertIsNone(pending["ready_at"])
            stdout.seek(0)
            stdout.truncate()
            with patch.object(package_cli.getpass, "getpass", side_effect=[credential.token, password, password]):
                self.assertEqual(package_cli.main(["seal", pending["package_id"]]), 0)
        self.assertIsNotNone(json.loads(stdout.getvalue())["ready_at"])
        self.assertNotIn(password, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn(credential.token, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("filename", json.loads(stdout.getvalue()))

        receiver = accounts.create_account(self.data, "Recipient", ["investigator"], actor="test")
        viewer_token = accounts.issue_token(self.data, receiver.account_id, ttl_hours=1, actor="test").token
        viewing = StringIO()
        with patch.object(package_cli, "load_settings", return_value=settings), redirect_stdout(viewing), redirect_stderr(stderr):
            with patch.object(package_cli.getpass, "getpass", return_value=credential.token):
                self.assertEqual(package_cli.main(["bind-viewer", pending["package_id"], receiver.account_id]), 0)
                self.assertEqual(package_cli.main(["check-view", pending["package_id"]]), 1)
            with patch.object(package_cli.getpass, "getpass", return_value=viewer_token):
                self.assertEqual(package_cli.main(["check-view", pending["package_id"]]), 0)
        self.assertTrue(json.loads(viewing.getvalue().splitlines()[-1])["eligible"])

        destination = self.data / "delivery.vwtpkg"
        restored = self.data / "restored.mp4"
        args = ["copy", pending["package_id"], str(destination)]
        with patch.object(package_cli, "load_settings", return_value=settings), redirect_stdout(stdout), redirect_stderr(stderr):
            with patch.object(package_cli.getpass, "getpass", return_value=credential.token) as prompt:
                self.assertEqual(package_cli.main(args), 0)
            prompt.assert_called_once()
            with patch.object(package_cli.getpass, "getpass", return_value=credential.token):
                self.assertEqual(package_cli.main(args), 1)
        export_package.unpack(destination, restored, password.encode("utf-8"))
        self.assertEqual(restored.read_bytes(), self.source.read_bytes())
        after_revoke = StringIO()
        with patch.object(package_cli, "load_settings", return_value=settings), redirect_stdout(after_revoke), \
                redirect_stderr(stderr), patch.object(package_cli.getpass, "getpass", return_value=credential.token):
            self.assertEqual(package_cli.main(["revoke", pending["package_id"]]), 0)
            self.assertIsNotNone(json.loads(after_revoke.getvalue())["revoked_at"])
            late = self.data / "after-revocation.vwtpkg"
            self.assertEqual(package_cli.main(["copy", pending["package_id"], str(late)]), 1)
            self.assertFalse(late.exists())
        self.assertTrue(destination.exists())

    def test_interrupted_copy_never_publishes_a_partial_file(self):
        pending = self.register()
        package_issuance.seal_package(self.data, owner="owner", package_id=pending.package_id,
                                      password=b"test password", now=self.now)
        destination = self.data / "download.vwtpkg"
        before = set(self.data.iterdir())

        def interrupt(source, target, *args):
            target.write(source.read(4))
            raise OSError("simulated copy interruption")

        with patch("vwt_api.package_cli.copyfileobj", side_effect=interrupt):
            with self.assertRaises(OSError):
                package_cli.copy_package(self.data, "owner", pending.package_id, destination, now=self.now)
        self.assertEqual(set(self.data.iterdir()), before)
        self.assertFalse(destination.exists())

    def test_cli_rejects_investigator_before_asking_for_package_password(self):
        account = accounts.create_account(self.data, "调查员", ["investigator"], actor="test")
        credential = accounts.issue_token(self.data, account.account_id, ttl_hours=1, actor="test")
        settings = SimpleNamespace(data_dir=self.data, auth_mode="local")
        with patch.object(package_cli, "load_settings", return_value=settings), redirect_stderr(StringIO()), \
                patch.object(package_cli.getpass, "getpass", return_value=credential.token) as prompt:
            self.assertEqual(package_cli.main(["seal", "not-owned"]), 1)
        prompt.assert_called_once()

    def test_cli_rechecks_access_after_password_prompt(self):
        account = accounts.create_account(self.data, "发行人", ["exporter"], actor="test")
        credential = accounts.issue_token(self.data, account.account_id, ttl_hours=1, actor="test")
        settings = SimpleNamespace(data_dir=self.data, auth_mode="local")

        def prompt(label):
            if label == "个人凭证: ":
                return credential.token
            if label == "确认封包密码: ":
                accounts.set_account_enabled(self.data, account.account_id, False, actor="test")
            return "temporary test password"

        with patch.object(package_cli, "load_settings", return_value=settings), redirect_stderr(StringIO()), \
                patch.object(package_cli.getpass, "getpass", side_effect=prompt), \
                patch.object(package_cli, "seal_package") as seal:
            self.assertEqual(package_cli.main(["seal", "package-id"]), 1)
        seal.assert_not_called()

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

    def test_sealing_creates_a_verified_package_and_records_readiness(self):
        registered = self.register()
        ready = package_issuance.seal_package(self.data, owner="owner", package_id=registered.package_id,
                                              password=b"example test password", now=self.now)
        self.assertEqual(ready.ready_at, self.now.isoformat())
        self.assertEqual(package_issuance.find_package_issue(self.data, ready.trace_id), ready)
        package = self.data / "packages" / ready.filename
        restored = self.data / "restored.mp4"
        export_package.unpack(package, restored, b"example test password")
        self.assertEqual(restored.read_bytes(), self.source.read_bytes())
        with self.assertRaises(ApiError) as raised:
            package_issuance.seal_package(self.data, owner="owner", package_id=registered.package_id,
                                          password=b"different password", now=self.now)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(list(package.parent.iterdir()), [package])

    def test_failed_publication_rolls_back_and_can_retry(self):
        registered = self.register()
        options = {"owner": "owner", "package_id": registered.package_id,
                   "password": b"example test password", "now": self.now}
        original = export_package.publish_new_file

        def fail_final(staged, destination):
            if destination.parent.name == "packages":
                raise OSError("simulated final publication failure")
            return original(staged, destination)

        with patch("vwt_api.export_package.publish_new_file", side_effect=fail_final):
            with self.assertRaises(OSError):
                package_issuance.seal_package(self.data, **options)
        self.assertEqual(package_issuance.find_package_issue(self.data, registered.trace_id), registered)
        self.assertEqual(list((self.data / "packages").iterdir()), [])
        self.assertIsNotNone(package_issuance.seal_package(self.data, **options).ready_at)

    def test_concurrent_packages_do_not_replace_winning_file(self):
        issue = self.register()
        barrier = Barrier(2, timeout=10)
        pack = export_package.pack

        def synchronized_pack(*args, **kwargs):
            pack(*args, **kwargs)
            barrier.wait()

        def seal(password):
            try:
                ready = package_issuance.seal_package(self.data, owner="owner", package_id=issue.package_id,
                                                      password=password, now=self.now)
                return ready, password
            except ApiError as error:
                self.assertEqual(error.code, "package_already_ready")
                return None

        with patch("vwt_api.export_package.pack", side_effect=synchronized_pack), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(seal, (b"password one", b"password two")))
        self.assertEqual(results.count(None), 1)
        winner, password = next(result for result in results if result is not None)
        package = self.data / "packages" / winner.filename
        self.assertEqual(list(package.parent.iterdir()), [package])
        export_package.verify(package, password)

    def test_existing_registration_is_pending_after_schema_upgrade(self):
        legacy = self.data / "legacy"
        issue = self.register()
        with open_database(legacy) as db, db:
            db.execute("""CREATE TABLE package_issues (
                package_id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL UNIQUE, trace_id TEXT NOT NULL UNIQUE,
                account_id TEXT NOT NULL, recipient TEXT NOT NULL, purpose TEXT NOT NULL,
                registered_at TEXT NOT NULL, expires_at TEXT NOT NULL
            )""")
            db.execute("INSERT INTO package_issues VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (issue.package_id, issue.artifact_id, issue.trace_id, issue.account_id,
                        issue.recipient, issue.purpose, issue.registered_at, issue.expires_at))
        self.assertEqual(clean_expired_media(legacy, apply=True)["packages"], [])
        package_issuance.initialize_package_issues(legacy)
        package_issuance.initialize_package_issues(legacy)
        self.assertEqual(package_issuance.find_package_issue(legacy, issue.trace_id), issue)

    def test_revoke_during_encryption_prevents_publication_and_retains_record(self):
        pending = self.register()
        with self.assertRaises(ApiError) as denied:
            package_issuance.revoke_package(self.data, owner="another", package_id=pending.package_id, now=self.now)
        self.assertEqual(denied.exception.status, 404)
        original_pack = export_package.pack

        def pack_then_revoke(*args, **kwargs):
            original_pack(*args, **kwargs)
            package_issuance.revoke_package(self.data, owner="owner", package_id=pending.package_id, now=self.now)

        with patch.object(export_package, "pack", side_effect=pack_then_revoke), self.assertRaises(ApiError) as revoked:
            package_issuance.seal_package(self.data, owner="owner", package_id=pending.package_id,
                                          password=b"test password", now=self.now)
        self.assertEqual(revoked.exception.code, "package_revoked")
        self.assertEqual(list((self.data / "packages").iterdir()), [])
        later = package_issuance.revoke_package(self.data, owner="owner", package_id=pending.package_id,
                                                  now=self.now + timedelta(minutes=1))
        self.assertIsNone(later.ready_at)
        self.assertEqual(later.revoked_at, self.now.isoformat())
        self.assertEqual(package_issuance.find_package_issue(self.data, pending.trace_id), later)

    def test_viewing_requires_the_bound_enabled_account_and_a_live_ready_package(self):
        pending = self.register()
        receiver = accounts.create_account(self.data, "接收人", ["investigator"], actor="test")
        other = accounts.create_account(self.data, "其他账号", ["investigator"], actor="test")
        options = {"package_id": pending.package_id, "now": self.now}
        with self.assertRaises(ApiError):
            package_issuance.bind_package_viewer(self.data, owner="another", viewer=receiver.account_id, **options)
        bound = package_issuance.bind_package_viewer(self.data, owner="owner", viewer=receiver.account_id, **options)
        self.assertEqual(bound.viewer_account_id, receiver.account_id)
        self.assertEqual(package_issuance.bind_package_viewer(self.data, owner="owner",
                                                             viewer=receiver.account_id, **options), bound)
        with self.assertRaises(ApiError):
            package_issuance.bind_package_viewer(self.data, owner="owner", viewer=other.account_id, **options)
        with self.assertRaises(ApiError):
            package_issuance.check_package_view(self.data, viewer=receiver.account_id, **options)

        package_issuance.seal_package(self.data, owner="owner", password=b"test password", **options)
        self.assertEqual(package_issuance.check_package_view(self.data, viewer=receiver.account_id, **options),
                         pending.expires_at)
        with self.assertRaises(ApiError):
            package_issuance.check_package_view(self.data, viewer=other.account_id, **options)
        with self.assertRaises(ApiError):
            package_issuance.check_package_view(self.data, viewer=receiver.account_id,
                                                **(options | {"now": self.expiry}))
        accounts.set_account_enabled(self.data, receiver.account_id, False, actor="test")
        with self.assertRaises(ApiError):
            package_issuance.check_package_view(self.data, viewer=receiver.account_id, **options)
        accounts.set_account_enabled(self.data, receiver.account_id, True, actor="test")
        package_issuance.revoke_package(self.data, owner="owner", **options)
        with self.assertRaises(ApiError):
            package_issuance.check_package_view(self.data, viewer=receiver.account_id, **options)

    def test_server_managed_seal_requires_a_bound_viewer_and_records_format(self):
        pending = self.register()
        options = {"owner": "owner", "package_id": pending.package_id, "password": b"package password",
                   "server_key": b"k" * 32, "now": self.now}
        with self.assertRaises(ApiError) as unbound:
            package_issuance.seal_package(self.data, **options)
        self.assertEqual(unbound.exception.code, "package_viewer_required")
        receiver = accounts.create_account(self.data, "接收人", ["investigator"], actor="test")
        package_issuance.bind_package_viewer(self.data, owner="owner", package_id=pending.package_id,
                                             viewer=receiver.account_id, now=self.now)
        ready = package_issuance.seal_package(self.data, **options)
        self.assertEqual(ready.package_format, "server-v2")
        self.assertEqual(package_issuance.find_package_issue(self.data, pending.trace_id), ready)
        path = self.data / "packages" / ready.filename
        with self.assertRaises(export_package.PackageError):
            export_package.verify(path, options["password"])
        export_package.verify(path, options["password"], server_key=options["server_key"])

    def prepare_viewable_package(self, *, online=True):
        pending = self.register()
        receiver = accounts.create_account(self.data, "接收人", ["investigator"], actor="test")
        options = {"package_id": pending.package_id, "now": self.now}
        package_issuance.bind_package_viewer(self.data, owner="owner", viewer=receiver.account_id, **options)
        password, key = b"package password", b"k" * 32
        package_issuance.seal_package(self.data, owner="owner", password=password,
                                      server_key=key if online else None, **options)
        return dict(options, viewer=receiver.account_id, password=password, server_key=key)

    def test_online_view_returns_verified_video_and_closes_temporary_stream(self):
        options = self.prepare_viewable_package()
        with package_issuance.open_package_for_view(self.data, **options) as (video, size):
            self.assertEqual(size, self.source.stat().st_size)
            self.assertEqual(video.read(), self.source.read_bytes())
        self.assertTrue(video.closed)
        self.assertEqual(len(list((self.data / "packages").iterdir())), 1)
        for overrides in ({"password": b"wrong"}, {"server_key": b"x" * 32}, {"server_key": None}):
            with self.subTest(overrides=overrides), self.assertRaises(export_package.PackageError):
                with package_issuance.open_package_for_view(self.data, **(options | overrides)):
                    self.fail("Invalid credentials must not release any plaintext")

    def test_online_view_with_damaged_final_block_releases_no_plaintext(self):
        self.source.write_bytes(b"a" * (export_package.CHUNK_BYTES + 1))
        options = self.prepare_viewable_package()
        (package,) = (self.data / "packages").iterdir()
        with package.open("r+b") as encrypted:
            encrypted.seek(-1, 2)
            last = encrypted.read(1)[0]
            encrypted.seek(-1, 2)
            encrypted.write(bytes([last ^ 1]))
        before = set(self.data.iterdir())
        with self.assertRaises(export_package.PackageError):
            with package_issuance.open_package_for_view(self.data, **options):
                self.fail("An intact first block must not be released from a damaged package")
        self.assertEqual(set(self.data.iterdir()), before)

    def test_online_view_rejects_ineligible_requests_before_decryption(self):
        options = self.prepare_viewable_package()
        other = accounts.create_account(self.data, "其他账号", ["investigator"], actor="test")

        def assert_denied(**overrides):
            with self.assertRaises(ApiError) as error:
                with package_issuance.open_package_for_view(self.data, **(options | overrides)):
                    self.fail("An ineligible request must not receive a stream")
            self.assertEqual((error.exception.status, error.exception.code), (404, "package_not_found"))

        with patch.object(export_package, "_cipher") as cipher:
            assert_denied(viewer=other.account_id)
            assert_denied(now=self.expiry)
            accounts.set_account_enabled(self.data, options["viewer"], False, actor="test")
            assert_denied()
            accounts.set_account_enabled(self.data, options["viewer"], True, actor="test")
            package_issuance.revoke_package(self.data, owner="owner", package_id=options["package_id"], now=self.now)
            assert_denied()
            cipher.assert_not_called()

    def test_online_playback_status_checks_current_eligibility(self):
        options = self.prepare_viewable_package()
        query = {key: options[key] for key in ("package_id", "viewer", "now")}
        status = package_issuance.check_online_package_view
        self.assertEqual(status(self.data, **query), self.expiry.isoformat())
        for changes in ({"viewer": "owner"}, {"now": self.expiry}):
            with self.assertRaises(ApiError) as denied:
                status(self.data, **(query | changes))
            self.assertEqual(denied.exception.code, "package_not_found")
        accounts.set_account_enabled(self.data, query["viewer"], False, actor="test")
        with self.assertRaises(ApiError):
            status(self.data, **query)
        accounts.set_account_enabled(self.data, query["viewer"], True, actor="test")
        package_issuance.revoke_package(self.data, owner="owner", package_id=query["package_id"], now=self.now)
        with self.assertRaises(ApiError):
            status(self.data, **query)

    def test_online_view_does_not_use_the_offline_package_format(self):
        options = self.prepare_viewable_package(online=False)
        query = {key: options[key] for key in ("package_id", "viewer", "now")}
        self.assertEqual(package_issuance.check_package_view(self.data, **query), self.expiry.isoformat())
        with self.assertRaises(ApiError) as denied:
            package_issuance.check_online_package_view(self.data, **query)
        self.assertEqual(denied.exception.code, "package_not_found")
        with patch.object(export_package, "_cipher") as cipher, self.assertRaises(ApiError):
            with package_issuance.open_package_for_view(self.data, **options):
                self.fail("An offline package must not enter the online decryption path")
        cipher.assert_not_called()

    def test_online_view_rechecks_eligibility_before_releasing_plaintext(self):
        options = self.prepare_viewable_package()
        options.pop("now")
        with patch.object(package_issuance, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [self.now, self.expiry]
            with self.assertRaises(ApiError):
                with package_issuance.open_package_for_view(self.data, **options):
                    self.fail("A package that expires during decryption must not release plaintext")
        cipher = export_package._cipher

        def revoke_during_decryption(*args):
            package_issuance.revoke_package(self.data, owner="owner", package_id=options["package_id"], now=self.now)
            return cipher(*args)

        with patch.object(export_package, "_cipher", side_effect=revoke_during_decryption) as derive:
            with self.assertRaises(ApiError):
                with package_issuance.open_package_for_view(self.data, **dict(options, now=self.now)):
                    self.fail("A package revoked during decryption must not release plaintext")
            derive.assert_called_once()
        self.assertEqual(len(list((self.data / "packages").iterdir())), 1)

    def test_video_stream_stops_between_chunks_if_account_is_disabled_or_package_is_revoked(self):
        content = b"a" * (128 * 1024) + b"last"
        self.source.write_bytes(content)
        options = self.prepare_viewable_package()
        before = set(self.data.iterdir())

        def disable_account():
            accounts.set_account_enabled(self.data, options["viewer"], False, actor="test")

        def revoke_package():
            package_issuance.revoke_package(self.data, owner="owner", package_id=options["package_id"], now=self.now)

        with package_issuance.stream_package_for_view(self.data, **options) as (chunks, size):
            self.assertEqual(size, len(content))
            self.assertEqual(b"".join(chunks), content)
        for deny in (disable_account, revoke_package):
            with self.subTest(deny=deny.__name__):
                with self.assertRaises(ApiError) as denied:
                    with package_issuance.stream_package_for_view(self.data, **options) as (chunks, _):
                        self.assertEqual(next(chunks), content[:64 * 1024])
                        deny()
                        next(chunks)
                self.assertEqual(denied.exception.code, "package_not_found")
                self.assertEqual(set(self.data.iterdir()), before)
            accounts.set_account_enabled(self.data, options["viewer"], True, actor="test")

    def test_video_stream_stops_at_expiry_after_releasing_first_chunk(self):
        self.source.write_bytes(b"a" * (128 * 1024))
        options = self.prepare_viewable_package()
        options.pop("now")
        with patch.object(package_issuance, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            with package_issuance.stream_package_for_view(self.data, **options) as (chunks, _):
                self.assertEqual(len(next(chunks)), 64 * 1024)
                clock.now.return_value = self.expiry
                with self.assertRaises(ApiError) as denied:
                    next(chunks)
                self.assertEqual(denied.exception.code, "package_not_found")

    def test_online_package_http_contract(self):
        settings = Settings(data_dir=self.data, auth_mode="local")
        options = self.prepare_viewable_package()
        token = accounts.issue_token(self.data, options["viewer"], ttl_hours=1, actor="test").token
        other = accounts.create_account(self.data, "Other receiver", ["investigator"], actor="test")
        other_token = accounts.issue_token(self.data, other.account_id, ttl_hours=1, actor="test").token
        auth = {"Authorization": f"Bearer {token}"}
        base = f'/api/v1/export-packages/{options["package_id"]}'
        payload = {"password": options["password"].decode()}
        with patch.dict(os.environ, {"VWT_PACKAGE_SERVER_KEY": options["server_key"].hex()}), \
                patch("vwt_api.app.load_settings", return_value=settings), \
                patch.object(package_issuance, "datetime", wraps=datetime) as clock:
            os.environ.pop("VWT_DEV_EXPORT_TOKEN", None)
            os.environ.pop("VWT_DEV_INVESTIGATOR_TOKEN", None)
            clock.now.return_value = self.now
            with TestClient(create_app()) as client:
                status = client.get(base + "/view-status", headers=auth)
                self.assertEqual(status.status_code, 200)
                self.assertEqual(datetime.fromisoformat(status.json()["expires_at"].replace("Z", "+00:00")), self.expiry)
                self.assertEqual(status.headers["cache-control"], "private, no-store")
                whole = client.post(base + "/media", headers=auth, json=payload)
                self.assertEqual((whole.status_code, whole.content), (200, self.source.read_bytes()))
                part = client.post(base + "/media", headers=auth | {"Range": "bytes=1-3"}, json=payload)
                self.assertEqual((part.status_code, part.content), (206, self.source.read_bytes()[1:4]))
                self.assertEqual(client.post(base + "/media", headers=auth | {"Range": "bytes=999-"},
                                             json=payload).status_code, 416)
                wrong = client.post(base + "/media", headers=auth, json={"password": "wrong"})
                self.assertEqual((wrong.status_code, wrong.json()["error"]["code"]), (422, "package_decryption_failed"))
                self.assertEqual(wrong.headers["cache-control"], "private, no-store")
                self.assertEqual(client.post(base + "/media", headers=auth, json={}).json()["error"]["code"],
                                 "invalid_request")
                self.assertEqual(client.get(base + "/view-status").status_code, 401)
                invalid_id = client.get("/api/v1/export-packages/invalid/view-status", headers=auth)
                self.assertEqual((invalid_id.status_code, invalid_id.json()["error"]["code"]), (422, "invalid_request"))
                self.assertEqual(client.post(base + "/media", headers={"Authorization": f"Bearer {other_token}"},
                                             json=payload).status_code, 404)
                with patch.dict(os.environ, {"VWT_PACKAGE_SERVER_KEY": ""}):
                    unavailable = client.post(base + "/media", headers=auth, json=payload)
                self.assertEqual((unavailable.status_code, unavailable.json()["error"]["code"]),
                                 (503, "package_server_key_unavailable"))
                clock.now.return_value = self.expiry
                self.assertEqual(client.get(base + "/view-status", headers=auth).status_code, 404)
            with patch("vwt_api.app.load_settings", return_value=Settings(data_dir=self.data)), \
                    patch.dict(os.environ, {"VWT_DEV_EXPORT_TOKEN": "test-dev-token"}):
                with TestClient(create_app()) as dev:
                    denied = dev.get(base + "/view-status", headers={"Authorization": "Bearer test-dev-token"})
                    self.assertEqual((denied.status_code, denied.json()["error"]["code"]),
                                     (403, "local_account_required"))

    def test_package_playback_uses_configured_key_and_rejects_unavailable_configuration(self):
        options = self.prepare_viewable_package()
        key = options.pop("server_key")
        for invalid in ("", "z" * 64, "a" * 62 + "  "):
            with self.subTest(invalid=invalid), patch.dict(os.environ, {"VWT_PACKAGE_SERVER_KEY": invalid}):
                with self.assertRaises(ApiError) as failure:
                    playback_media.package_playback_response(self.data, None, **options)
                self.assertEqual((failure.exception.status, failure.exception.code),
                                 (503, "package_server_key_unavailable"))
                if invalid:
                    self.assertNotIn(invalid, str(failure.exception))
        with patch.dict(os.environ, {"VWT_PACKAGE_SERVER_KEY": key.hex().upper()}):
            response = playback_media.package_playback_response(self.data, "bytes=1-3", **options)
        delivered = []

        async def send(message):
            delivered.append(message)

        asyncio.run(send_playback_response(response, send))
        self.assertEqual(b"".join(item.get("body", b"") for item in delivered), self.source.read_bytes()[1:4])

    def test_package_playback_response_serves_only_requested_range_and_releases_staging(self):
        options = self.prepare_viewable_package()
        before = set(self.data.iterdir())
        response = playback_media.package_playback_response(self.data, "bytes=1-3", **options)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.headers["content-range"], f"bytes 1-3/{self.source.stat().st_size}")
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        delivered = []

        async def send(message):
            delivered.append(message)

        asyncio.run(send_playback_response(response, send))
        self.assertEqual(b"".join(item.get("body", b"") for item in delivered), self.source.read_bytes()[1:4])
        self.assertTrue(response.stream.closed)
        self.assertEqual(set(self.data.iterdir()), before)
        invalid = playback_media.package_playback_response(self.data, "bytes=100-", **options)
        self.assertEqual(invalid.status_code, 416)
        self.assertEqual(set(self.data.iterdir()), before)

    def test_package_playback_response_aborts_transfer_after_revocation(self):
        self.source.write_bytes(b"x" * (128 * 1024))
        options = self.prepare_viewable_package()
        before = set(self.data.iterdir())
        response = playback_media.package_playback_response(self.data, None, **options)
        delivered = []

        async def send(message):
            if message["type"] == "http.response.body":
                delivered.append(message)
                package_issuance.revoke_package(self.data, owner="owner", package_id=options["package_id"], now=self.now)

        with self.assertRaises(ApiError) as denied:
            asyncio.run(send_playback_response(response, send))
        self.assertEqual(denied.exception.code, "package_not_found")
        self.assertEqual([(len(item["body"]), item["more_body"]) for item in delivered], [(64 * 1024, True)])
        self.assertTrue(response.stream.closed)
        self.assertEqual(set(self.data.iterdir()), before)

    def test_cleanup_removes_only_expired_registered_package_and_retains_trace(self):
        issue = self.register()
        ready = package_issuance.seal_package(self.data, owner="owner", package_id=issue.package_id,
                                              password=b"example test password", now=self.now)
        directory = self.data / "packages"
        package = directory / ready.filename
        unrelated = directory / ("a" * 32 + ".vwtpkg")
        unrelated.write_bytes(b"unregistered")
        with open_database(self.data) as db, db:
            db.execute("UPDATE package_issues SET expires_at = ?", (
                (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            ))
        self.assertEqual(clean_expired_media(self.data, apply=True)["packages"], [])
        with open_database(self.data) as db, db:
            db.execute("UPDATE package_issues SET expires_at = ?", (self.now.replace(year=2000).isoformat(),))
        self.assertEqual(clean_expired_media(self.data, apply=False)["packages"], [package.name])
        self.assertTrue(package.exists())
        self.assertEqual(clean_expired_media(self.data, apply=True)["packages"], [package.name])
        self.assertEqual(clean_expired_media(self.data, apply=True)["packages"], [])
        self.assertFalse(package.exists())
        self.assertTrue(unrelated.exists())
        retained = package_issuance.find_package_issue(self.data, issue.trace_id)
        self.assertEqual(retained.package_id, issue.package_id)
        self.assertEqual(retained.ready_at, ready.ready_at)

        unrelated_mp4 = directory / "unrelated.mp4"
        unrelated_mp4.write_bytes(b"not a package")
        with open_database(self.data) as db, db:
            db.execute("UPDATE package_issues SET filename = ?", (unrelated_mp4.name,))
        result = clean_expired_media(self.data, apply=True)
        self.assertEqual(result["failed"], ["packages/<invalid path>"])
        self.assertTrue(unrelated_mp4.exists())

    def test_open_requires_owner_ready_file_and_valid_deadline(self):
        issue = self.register()

        def read(owner="owner", now=self.now):
            stream, size = package_issuance.open_package(self.data, owner=owner, package_id=issue.package_id, now=now)
            with stream:
                contents = stream.read()
            self.assertEqual(len(contents), size)
            return contents

        with self.assertRaisesRegex(ApiError, "找不到") as pending:
            read()
        self.assertEqual(pending.exception.status, 404)
        ready = package_issuance.seal_package(self.data, owner="owner", package_id=issue.package_id,
                                              password=b"example test password", now=self.now)
        package = self.data / "packages" / ready.filename
        self.source.unlink()
        self.assertEqual(read(), package.read_bytes())
        for options in ({"owner": "other"}, {"now": self.expiry}):
            with self.subTest(options=options), self.assertRaises(ApiError) as unavailable:
                read(**options)
            self.assertEqual(unavailable.exception.code, "package_not_found")
        package.unlink()
        with self.assertRaises(ApiError) as missing:
            read()
        self.assertEqual(missing.exception.code, "package_not_found")

        invalid_name = "../restored.vwtpkg"
        (self.data / "restored.vwtpkg").write_bytes(b"outside package directory")
        with open_database(self.data) as db, db:
            db.execute("UPDATE package_issues SET filename = ? WHERE package_id = ?",
                       (invalid_name, issue.package_id))
        with self.assertRaises(ApiError) as invalid:
            read()
        self.assertEqual(invalid.exception.code, "package_not_found")
