import ctypes as c
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vwt_api import etw_write_probe as probe
from vwt_api.etw_consumer import _Record
from vwt_api.etw_match import Event
from vwt_api.etw_preflight import PROVIDER


class WriteProbeTests(unittest.TestCase):
    def test_explorer_uses_inherited_directory_even_if_window_launch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "original.mp4"
            source.write_bytes(b"sample")
            with (patch.object(probe, "_shell_pid", return_value=321),
                  patch.object(probe.tempfile, "mkdtemp", side_effect=AssertionError),
                  patch.object(probe.os, "startfile", side_effect=PermissionError, create=True) as launch,
                  patch("builtins.print"), patch("builtins.input", side_effect=EOFError),
                  self.assertRaises(EOFError)):
                probe._explorer_probe(None, source)
            self.assertEqual(launch.call_count, 2)
            origin, dest = (Path(call.args[0]) for call in launch.call_args_list)
            self.assertEqual((origin / "sample.mp4").read_bytes(), b"sample")
            self.assertEqual(list(dest.iterdir()), [])

    def explorer_copy(self, *, early=False, other=False, timeout=False, changed=False, records=None,
                      move=False, edit_source=False, lost=0, usb=False, unplug=False, identity="consistent"):
        folders = []
        data = b"synthetic sample"

        def paste():
            target = folders[1] / "sample.mp4"
            if move:
                (folders[0] / "sample.mp4").rename(target)
            else:
                target.write_bytes(data)
                if edit_source:
                    (folders[0] / "sample.mp4").write_bytes(b"x" * len(data))

        def decode(event_id, version, payload, **header):
            if event_id == 14:
                return Event(task="Close", fields={"FileObject": payload[0]}, **header)
            if event_id in (10, 11):
                name = str(folders[1] / "sample.mp4")
                return Event(task="NameCreate" if event_id == 10 else "NameDelete",
                             fields={"FileKey": 91, "FileName": name}, **header)
            if event_id in (12, 30):
                name = str(folders[1] / "sample.mp4") if payload[0] == 1 else "unrelated"
                task = "Create" if event_id == 12 else "CreateNewFile"
                return Event(task=task, fields={"FileObject": payload[0], "FileName": name}, **header)
            return Event(task="Write", fields={"FileObject": payload[0], "FileKey": 92 if payload[0] == 3 else 91,
                                               "ByteOffset": 0, "IOSize": len(data)}, **header)

        def session(consumer, *, enable, action):
            self.assertEqual(consumer.write_pid, 321)
            self.assertEqual(enable(17), 0)
            native.assert_called_once_with(17, paths=True, worker_pid=321, new_file=True)
            if not timeout:
                paste()
            state = action(17)
            for event_id, obj in [(12, 0)] * 520 + (records or [(12, 1), (16, 1)]):
                value = c.c_ubyte(obj)
                record = _Record(Id=event_id, ProcessId=322 if other else 321,
                                 UserDataLength=1, UserData=c.addressof(value))
                record.ProviderId[:] = PROVIDER.bytes_le
                consumer.log.EventRecordCallback(c.pointer(record))
            return dict(state, status="session_stopped", consumer_ok=not consumer.failed,
                        thread_exited=True, events_lost=lost, buffers_lost=0, capture_verified=False)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(probe.os, "startfile", lambda p: folders.append(Path(p)), create=True),
              patch.object(probe, "_shell_pid", side_effect=[321, 321, 322 if changed else 321]),
              patch.object(probe.process_identity, "_read", side_effect=[
                  probe.process_identity.Snapshot(321, 1, b"private-shell"),
                  probe.process_identity.Snapshot(os.getpid(), 2, b"private-observer")]),
              patch.object(probe.process_identity, "recheck", return_value=identity),
              patch.object(probe.audit_reader, "_mapping", return_value=None),
              patch.object(probe.etw_session, "probe", side_effect=session) as controller,
              patch.object(probe, "_enable", return_value=0) as native,
              patch("builtins.print"), patch("builtins.input", side_effect=lambda _: paste() if early else ""),
              patch.object(probe.time, "monotonic", side_effect=[0, 0, 31 if timeout else 1, 32]),
              patch.object(probe.time, "sleep")):
            # Match the probe's resolved paths even when Windows supplies a short TEMP alias.
            root = Path(tmp).resolve()
            source = root / "original.mp4"
            source.write_bytes(data)
            if usb:
                drive = root / "usb"
                drive.mkdir()

                def volume(path):
                    if path == root:
                        return 3, "fixed"
                    if unplug and len(folders) == 2 and (folders[1] / "sample.mp4").exists():
                        return None
                    return 2, "removable"

                with (patch.object(probe, "_usb_root", return_value=drive),
                      patch.object(probe, "_volume", side_effect=volume),
                      patch("builtins.input", side_effect=["F", "Y", ""])):
                    result = probe._explorer_probe(decode, source, usb=True)
                self.assertEqual(len(folders), 2, result.get("status"))
                self.assertEqual(folders[1].parent, drive)
            else:
                result = probe._explorer_probe(decode, source)
            if early:
                controller.assert_not_called()
            self.assertNotIn(str(root), str(result))
            self.assertNotIn(tmp, str(result))
            return result

    def test_shell_account_does_not_establish_writer(self):
        result = self.explorer_copy(usb=True, records=[(30, 1)])
        self.assertEqual(result["shell_identity"], "consistent")
        self.assertIs(result["same_account"], False)
        self.assertNotIn("private", str(result))
        self.assertTrue(result["copy_verified"])
        self.assertFalse(result["capture_verified"])
        self.assertFalse(result["attribution_verified"])

    def test_missing_initial_snapshot_cannot_be_reconstructed(self):
        with patch.object(probe.process_identity, "recheck") as recheck:
            self.assertEqual(probe._compare_user(None), ("unavailable", None))
            recheck.assert_not_called()

    def test_shell_identity_changes_and_unavailable_token(self):
        for status in ("instance_changed", "account_changed", "unavailable"):
            result = self.explorer_copy(identity=status)
            self.assertEqual(result["shell_identity"], status)
            self.assertIsNone(result["same_account"])
            self.assertFalse(result["attribution_verified"])
            self.assertTrue(result["copy_verified"])
            if status == "instance_changed":
                self.assertFalse(result["capture_verified"])
        self.assertEqual(self.explorer_copy(changed=True)["shell_identity"], "shell_changed")
        self.assertEqual(self.explorer_copy(timeout=True)["shell_identity"], "not_checked")

    def test_usb_copy_and_missing_writes(self):
        result = self.explorer_copy(usb=True)
        self.assertTrue(result["cross_volume"])
        self.assertIsNone(result["same_file_id"])
        self.assertTrue(result["copy_verified"])
        self.assertTrue(result["capture_verified"])
        omitted = self.explorer_copy(usb=True, records=[(30, 1)])
        self.assertTrue(omitted["copy_verified"])
        self.assertFalse(omitted["capture_verified"])

    def test_usb_unplug_during_transfer(self):
        result = self.explorer_copy(usb=True, unplug=True)
        self.assertEqual(result["write_probe"], "volume_changed")
        self.assertFalse(result["capture_verified"])

    def test_usb_refuses_invalid_target_swap_and_cancellation(self):
        fixed, removable = (3, "local"), (2, "stick")
        for volumes, answers, status in [
            ([fixed], ["F:/folder"], "no_drive_selected"),
            ([fixed, fixed], ["C"], "expected_fixed_source_and_removable_target"),
            ([fixed, removable], ["F", "n"], "cancelled"),
            ([fixed, removable, (2, "another")], ["F", "y"], "volume_changed"),
        ]:
            with (tempfile.TemporaryDirectory() as tmp,
                  patch.object(probe, "_shell_pid", return_value=321),
                  patch.object(probe, "_volume", side_effect=volumes),
                  patch("builtins.input", side_effect=answers),
                  patch.object(probe.etw_session, "probe") as session):
                source = Path(tmp) / "sample.mp4"
                source.write_bytes(b"sample")
                self.assertEqual(probe._explorer_probe(None, source, usb=True)["status"], status)
                self.assertEqual(list(Path(tmp).iterdir()), [source])
                session.assert_not_called()

    def test_explorer_scopes_pid_and_drops_unrelated_creates(self):
        result = self.explorer_copy()
        self.assertTrue(result["copy_verified"])
        self.assertEqual(result["write_evidence"], "exact_coverage")
        self.assertEqual(result["file_observation"], "copy_candidate")
        self.assertTrue(result["capture_verified"])
        self.assertEqual(result["create_records"], 1)
        other = self.explorer_copy(other=True)
        self.assertTrue(other["sha256_matched"])
        self.assertFalse(other["capture_verified"])

    def test_verified_copy_without_target_write_events(self):
        records = [(30, 1), (10, 1), (12, 3)] + [(16, 3)] * 276
        result = self.explorer_copy(records=records)
        self.assertEqual(result["shell_ambiguous_writes"], 0)
        self.assertEqual(result["shell_unknown_writes"], 0)
        self.assertEqual(result["filtered_writes"], 276)
        self.assertTrue(result["copy_verified"])
        self.assertEqual(result["write_evidence"], "no_target_writes")
        self.assertFalse(result["capture_verified"])

    def test_in_place_source_change_or_trace_loss_prevents_full_verification(self):
        changed = self.explorer_copy(edit_source=True)
        self.assertFalse(changed["copy_verified"])
        self.assertFalse(changed["capture_verified"])
        lost = self.explorer_copy(lost=1)
        self.assertTrue(lost["copy_verified"])
        self.assertEqual(lost["write_evidence"], "incomplete_trace")
        self.assertFalse(lost["capture_verified"])

    def test_move_preserves_identity_without_proving_a_write(self):
        result = self.explorer_copy(move=True, records=[(12, 1)])
        self.assertFalse(result["copy_verified"])
        self.assertEqual(result["file_observation"], "move_candidate")
        self.assertTrue(result["same_file_id"])
        self.assertFalse(result["source_present"])
        self.assertTrue(result["sha256_matched"])
        self.assertFalse(result["capture_verified"])

    def test_explorer_key_binding_can_match_another_file_object(self):
        result = self.explorer_copy(records=[(12, 1), (10, 1), (16, 2)])
        self.assertEqual(result["target_name_bindings"], 1)
        self.assertTrue(result["capture_verified"])

    def test_explorer_never_uses_a_retired_or_future_binding(self):
        for records in [[(10, 1), (11, 1), (16, 2)], [(16, 2), (10, 1)]]:
            result = self.explorer_copy(records=records)
            self.assertEqual(result["shell_unknown_writes"], 1)
            self.assertFalse(result["capture_verified"])

    def test_filtered_identifiers_before_and_after_target_lifetime(self):
        for bind, retire, obj in [(10, 11, 2), (12, 14, 1), (30, 14, 1)]:
            with self.subTest(bind=bind):
                records = [(16, obj), (bind, 1), (retire, 1), (16, obj), (16, 3)]
                result = self.explorer_copy(records=records)
                self.assertEqual(result["filtered_identifier_timing"], {
                    "before_first_binding": 1, "after_retirement": 1,
                    "other_overlap": 0, "no_overlap": 1,
                })
                self.assertEqual(result["target_requests"], 0)
                self.assertFalse(result["capture_verified"])

    def test_filtered_conflict_is_counted_once_without_changing_verdict(self):
        result = self.explorer_copy(records=[(12, 2), (10, 1), (16, 2)])
        self.assertEqual(result["filtered_identifier_timing"]["other_overlap"], 1)
        self.assertEqual(sum(result["filtered_identifier_timing"].values()), result["filtered_writes"])
        self.assertFalse(result["capture_verified"])

    def test_mixed_timing_and_equal_numeric_ids_remain_distinct(self):
        mixed = self.explorer_copy(records=[(12, 1), (14, 1), (16, 1), (10, 1)])
        self.assertEqual(mixed["filtered_identifier_timing"]["other_overlap"], 1)
        self.assertEqual(mixed["target_requests"], 0)
        # FileObject 91 is unrelated to FileKey 91. This write uses FileKey 92.
        events = [
            Event(1, 1, "NameCreate", {"FileKey": 91, "FileName": "target"}),
            Event(2, 2, "Write", {"FileObject": 91, "FileKey": 92, "ByteOffset": 0, "IOSize": 1}),
        ]
        rows = probe.etw_match.correlate(events)
        self.assertEqual(probe._filtered_timing(events, rows)["no_overlap"], 1)

    def test_verified_writes_do_not_enter_filtered_timing(self):
        result = self.explorer_copy(records=[(10, 1), (12, 1), (16, 1)])
        self.assertEqual(sum(result["filtered_identifier_timing"].values()), 0)
        self.assertTrue(result["capture_verified"])

    def test_close_retires_target_and_allows_object_reuse(self):
        retired = self.explorer_copy(records=[(12, 1), (14, 1), (16, 1)])
        self.assertEqual(retired["shell_events"]["Close"], 1)
        self.assertEqual(retired["shell_unknown_writes"], 1)
        self.assertFalse(retired["capture_verified"])
        reused = self.explorer_copy(records=[(12, 1), (14, 1), (12, 1), (16, 1)])
        self.assertTrue(reused["capture_verified"])

    def test_close_does_not_retire_independent_file_key(self):
        result = self.explorer_copy(records=[(10, 1), (12, 1), (14, 1), (16, 1)])
        self.assertEqual(result["shell_events"]["Close"], 1)
        self.assertTrue(result["capture_verified"])

    def test_filter_totals_separate_other_unknown_and_conflict(self):
        result = self.explorer_copy(records=[(16, 3), (12, 2), (16, 2), (10, 1), (16, 2), (16, 1)])
        self.assertEqual(result["shell_other_writes"], 1)
        self.assertEqual(result["shell_unknown_writes"], 1)
        self.assertEqual(result["shell_ambiguous_writes"], 1)
        self.assertEqual(result["filtered_writes"], 3)
        self.assertEqual(result["write_records"], 1)

    def test_explorer_rejects_conflicting_key_and_object(self):
        result = self.explorer_copy(records=[(12, 2), (10, 1), (16, 2)])
        self.assertEqual(result["shell_ambiguous_writes"], 1)
        self.assertFalse(result["capture_verified"])

    def test_explorer_distinguishes_filtered_writes_from_absent_writes(self):
        for records, expected in [([(12, 1)], 0), ([(12, 1), (16, 2)], 1)]:
            result = self.explorer_copy(records=records)
            self.assertEqual(result["shell_events"]["Write"], expected)
            self.assertEqual(result["filtered_writes"], expected)
            self.assertEqual(result["write_records"], 0)
            self.assertTrue(result["sha256_matched"])
            self.assertFalse(result["capture_verified"])

    def test_explorer_binds_new_file_to_its_own_writes(self):
        result = self.explorer_copy(records=[(30, 1), (16, 2), (16, 1)])
        self.assertEqual(result["target_new_files"], 1)
        self.assertEqual(result["filtered_writes"], 1)
        self.assertEqual(result["target_requests"], 1)
        self.assertTrue(result["capture_verified"])

    def test_explorer_rejects_early_paste_timeout_and_shell_change(self):
        self.assertFalse(self.explorer_copy(early=True)["capture_verified"])
        self.assertEqual(self.explorer_copy(timeout=True)["write_probe"], "copy_timeout")
        self.assertFalse(self.explorer_copy(changed=True)["capture_verified"])

    def child_copy(self, *, denied=False, wrong_pid=False):
        def decode(event_id, version, payload, **header):
            if event_id == 12:
                return Event(task="Create", fields={"FileObject": 7, "FileName": str(target)}, **header)
            return Event(task="Write", fields={"FileObject": 7, "ByteOffset": 0, "IOSize": len(data)}, **header)

        def session(consumer, *, enable, action):
            self.assertNotEqual(consumer.write_pid, os.getpid())
            self.assertFalse(target.exists())
            code = enable(17)
            native.assert_called_once_with(17, paths=True, worker_pid=consumer.write_pid, new_file=False)
            if code:
                return dict(status="session_stopped", provider_error=code, capture_verified=False)
            result = action(17)
            self.assertEqual(target.read_bytes(), data)
            for i in (12, 16):
                record = _Record(Id=i, ProcessId=os.getpid() if wrong_pid else consumer.write_pid)
                record.ProviderId[:] = PROVIDER.bytes_le
                consumer.log.EventRecordCallback(c.pointer(record))
            return dict(result, status="session_stopped", consumer_ok=not consumer.failed,
                        thread_exited=True, events_lost=0, buffers_lost=0)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(probe.audit_reader, "_mapping", return_value=None),
              patch.object(probe.etw_session, "probe", session),
              patch.object(probe, "_enable", return_value=5 if denied else 0) as native,
              patch.object(probe.time, "sleep")):
            source = Path(tmp) / "合成 sample.mp4"
            target = Path(tmp) / "copy.mp4"
            data = bytes(probe.COPY_BLOCK) + b"tail"
            source.write_bytes(data)
            result = probe._copy_probe(decode, Path(tmp), source, child=True)
            self.assertIsNotNone(result["worker_exit"])
            self.assertEqual(target.exists(), not denied)
            self.assertNotIn(tmp, str(result))
            return result

    def test_real_worker_only_counts_its_own_events(self):
        result = self.child_copy()
        self.assertTrue(result["capture_verified"])
        self.assertFalse(result["attribution_verified"])
        if os.name == "nt":
            self.assertEqual(result["worker_identity"], "consistent")
            self.assertTrue(result["same_account"])
        self.assertEqual(result["worker_exit"], 0)
        other = self.child_copy(wrong_pid=True)
        self.assertTrue(other["sha256_matched"])
        self.assertFalse(other["capture_verified"])
        self.assertFalse(other["attribution_verified"])

    def test_worker_identity_is_independent_of_file_coverage(self):
        with patch.object(probe.process_identity, "_read", side_effect=PermissionError()):
            result = self.child_copy()
        self.assertTrue(result["capture_verified"])
        self.assertEqual(result["worker_identity"], "unavailable")
        self.assertIsNone(result["same_account"])
        snapshot = probe.process_identity.Snapshot(42, 1, b"private-sid")
        for change in ("account_changed", "instance_changed", "unavailable"):
            with (patch.object(probe.process_identity, "_read", return_value=snapshot),
                  patch.object(probe.process_identity, "recheck", return_value=change)):
                result = self.child_copy()
            self.assertEqual(result["worker_identity"], change)
            self.assertIsNone(result["same_account"])
            self.assertNotIn("private-sid", str(result))
            self.assertFalse(result["attribution_verified"])

    def test_worker_cannot_copy_before_enable(self):
        result = self.child_copy(denied=True)
        self.assertEqual(result["write_probe"], "enable_failed")
        self.assertEqual(result["worker_identity"], "not_checked")
        self.assertIsNone(result["same_account"])
        self.assertFalse(result["capture_verified"])

    def copy_sample(self, *, shifted=False, corrupt=False, clean=True):
        def capture(decode, paths, write):
            with paths["target"].open("xb", buffering=0) as stream:
                state = write({"target": stream})
            self.assertEqual(paths["target"].read_bytes(), payload)
            if corrupt:
                with paths["target"].open("r+b") as stream:
                    stream.write(b"!")
            events = [Event(0, 0, "Create", {"FileObject": 1, "FileName": "target"})]
            for i, (offset, size) in enumerate([(0, probe.COPY_BLOCK), (0, 8),
                                                 (probe.COPY_BLOCK + int(shifted), 9)], 1):
                events.append(Event(i, i, "Write", {"FileObject": 1, "ByteOffset": offset, "IOSize": size}))
            return dict(state, capture_clean=clean), probe.etw_match.correlate(events)

        with tempfile.TemporaryDirectory() as tmp, patch.object(probe, "_capture_paths", capture):
            source = Path(tmp) / "source.mp4"
            payload = bytes(probe.COPY_BLOCK) + b"tail-data"
            source.write_bytes(payload)
            result = probe._copy_probe(None, Path(tmp), source)
            self.assertEqual(source.read_bytes(), payload)
            self.assertNotIn(tmp, str(result))
            return result

    def test_copy_deduplicates_overlapping_requests(self):
        result = self.copy_sample()
        self.assertTrue(result["capture_verified"])
        self.assertEqual(result["requested_bytes"], result["source_bytes"] + 8)
        self.assertEqual(result["unique_requested_bytes"], result["source_bytes"])

    def test_copy_requires_coverage_and_readback_and_clean_trace(self):
        for options, exact, matched in [({"shifted": True}, False, True),
                                        ({"corrupt": True}, True, False),
                                        ({"clean": False}, True, True)]:
            result = self.copy_sample(**options)
            self.assertEqual((result["coverage_exact"], result["sha256_matched"]), (exact, matched))
            self.assertFalse(result["capture_verified"])

    def test_bad_copy_source_never_starts_trace(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(probe, "MAX_COPY", 8),
              patch.object(probe, "_capture_paths") as capture):
            for name, size in [("empty.mp4", 0), ("large.mp4", 9), ("other.txt", 4)]:
                source = Path(tmp) / name
                source.write_bytes(bytes(size))
                self.assertEqual(probe._copy_probe(None, Path(tmp), source)["status"], "invalid_mp4_input")
            capture.assert_not_called()

    def simulate_paths(self, *, mix=False, lost=0, omit=False):
        records = []
        def decode(event_id, version, payload, **header):
            task, fields = records[payload[0]]
            return Event(task=task, fields=fields, **header)

        def session(consumer, *, enable, action):
            self.assertEqual(enable(17), 0)
            state = action(17)
            self.assertEqual((directory / "target.bin").stat().st_size, 14323)
            self.assertEqual((directory / "control.bin").stat().st_size, 7172)
            for obj, label, pattern in [(1, "target", probe.PATTERN), (2, "control", probe.CONTROL)]:
                name = str(directory / (label + ".bin"))
                if obj == 2:
                    name = "device" + name[len(directory.drive):]
                if not omit or obj != 2:
                    records.append(("Create", dict(FileObject=obj, FileName=name)))
                for offset, size in pattern:
                    records.append(("Write", dict(FileObject=obj, ByteOffset=offset, IOSize=size)))
            if mix:
                records.append(("Write", dict(FileObject=1, ByteOffset=4093, IOSize=3079)))
            for i, (task, _) in enumerate(records):
                data = c.c_ubyte(i)
                record = _Record(Id=12 if task == "Create" else 16, ProcessId=os.getpid(),
                                 TimeStamp=i, UserDataLength=1, UserData=c.addressof(data))
                record.ProviderId[:] = PROVIDER.bytes_le
                consumer.log.EventRecordCallback(c.pointer(record))
            return dict(state, status="session_stopped", consumer_ok=not consumer.failed,
                        events_lost=lost, buffers_lost=0, thread_exited=True)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(probe.audit_reader, "_mapping", return_value="device"),
              patch.object(probe.etw_session, "probe", session),
              patch.object(probe, "_enable", return_value=0) as enable,
              patch.object(probe.time, "sleep")):
            directory = Path(tmp)
            result = probe._path_probe(decode, directory)
            enable.assert_called_once_with(17, paths=True, worker_pid=None, new_file=False)
            self.assertNotIn(str(directory), str(result))
            return result

    def test_path_probe_separates_overlapping_writes(self):
        result = self.simulate_paths()
        self.assertTrue(result["capture_verified"])
        self.assertEqual((result["target_matches"], result["control_matches"]), (3, 2))
        self.assertEqual(result["unexpected_ranges"], 0)

    def test_path_probe_rejects_crossed_missing_or_lost_events(self):
        mixed = self.simulate_paths(mix=True)
        self.assertEqual(mixed["unexpected_ranges"], 1)
        for result in [mixed, self.simulate_paths(omit=True), self.simulate_paths(lost=1)]:
            self.assertFalse(result["capture_verified"])

    def test_fileio_only_enabled_for_shell_probes(self):
        dll = Mock()
        with patch.object(c, "WinDLL", return_value=dll, create=True):
            for shell in (False, True):
                probe._enable(17, paths=True, worker_pid=321, new_file=shell)
                mask = dll.EnableTraceEx2.call_args.args[4]
                self.assertEqual(bool(mask & 0x20), shell)

    def test_shell_requires_compatible_fileio_keyword(self):
        metadata = {"keywords": {"WRITE": "0x200", "CREATE": "0x80", "FILEIO": "0x40"}}
        with (patch.object(probe.sys, "platform", "win32"),
              patch.object(probe, "snapshot", return_value=metadata),
              patch.object(probe.etw_schema, "_read_manifest"),
              patch.object(probe.etw_schema, "payload_decoder"),
              patch.object(probe, "_explorer_probe") as shell):
            self.assertEqual(probe.run(explorer=Path("sample.mp4"))["status"], "fileio_keyword_unavailable")
            shell.assert_not_called()

    def test_pid_descriptor_and_no_unfiltered_retry(self):
        dll = Mock()
        def enable(handle, guid, command, level, keyword, all_keywords, timeout, params):
            self.assertEqual((handle, guid.raw, command), (17, PROVIDER.bytes_le, 1))
            self.assertEqual((keyword, all_keywords), (0x200, 0))
            self.assertGreater(timeout, 0)
            self.assertEqual((params.contents.Version, params.contents.FilterDescCount), (2, 1))
            desc = params.contents.EnableFilterDesc.contents
            self.assertEqual((desc.Type, desc.Size), (0x80000004, 4))
            self.assertEqual(c.c_uint32.from_address(desc.Ptr).value, os.getpid())
            return 87

        dll.EnableTraceEx2.side_effect = enable
        with patch.object(c, "WinDLL", return_value=dll, create=True):
            self.assertEqual(probe._enable(17), 87)
        dll.EnableTraceEx2.assert_called_once()

    def test_denied_provider_stops_session_without_starting_reader(self):
        stream = io.BytesIO()
        stop = Mock(return_value=0)
        with (patch.object(probe.sys, "platform", "win32"),
              patch.object(probe.etw_session, "_api", return_value=(Mock(return_value=0), stop)),
              patch.object(probe, "_enable", return_value=5),
              patch.object(probe.Consumer, "start") as start):
            result = probe._run(Mock(), stream)
        start.assert_not_called()
        stop.assert_called_once()
        self.assertEqual(result["write_probe"], "enable_failed")
        self.assertEqual(result["winerror"], 5)
        self.assertNotIn("process_code", result)
        self.assertFalse(result["capture_verified"])
        self.assertFalse(stream.getvalue())

    def test_elevation_hint_distinguishes_denial_from_non_elevation(self):
        for elevated, hint in [(True, "despite elevation"), (False, "not elevated"),
                               (None, "Unable to determine")]:
            with (patch.object(probe.sys, "platform", "win32"),
                  patch.object(probe, "snapshot", return_value={"keywords": {"WRITE": "0x200"}}),
                  patch.object(probe.etw_schema, "_read_manifest"),
                  patch.object(probe.etw_schema, "payload_decoder"),
                  patch.object(probe, "_run", return_value={"winerror": 5}),
                  patch.object(probe, "_peak_bytes"),
                  patch.object(probe, "_elevated", return_value=elevated)):
                result = probe.run()
            self.assertIs(result["process_elevated"], elevated)
            self.assertIn(hint, result["hint"])

    def simulate(self, indices, lost=0):
        def decode(event_id, version, payload, **header):
            offset, size = probe.PATTERN[payload[0]]
            return Event(task="Write", fields={"ByteOffset": offset, "IOSize": size}, **header)

        def session(consumer, *, enable, action):
            self.assertEqual(enable(17), 0)
            result = action(17)
            for index in indices:
                data = c.c_ubyte(index)
                record = _Record(Id=16, ProcessId=os.getpid(), UserDataLength=1, UserData=c.addressof(data))
                record.ProviderId[:] = PROVIDER.bytes_le
                consumer.log.EventRecordCallback(c.pointer(record))
            return dict(result, status="session_stopped", consumer_ok=not consumer.failed,
                        events_lost=lost, buffers_lost=0)

        with (patch.object(probe.etw_session, "probe", session),
              patch.object(probe, "_enable", return_value=0),
              patch.object(probe.threading.Event, "wait", return_value=False)):
            stream = io.BytesIO()
            result = probe._run(decode, stream)
            self.assertEqual(len(stream.getvalue()), 14323)
            return result

    def test_distinct_ranges_required_without_loss(self):
        self.assertTrue(self.simulate([2, 1, 0])["capture_verified"])
        for result in [self.simulate([0, 0, 1]), self.simulate([0, 1, 2], lost=1),
                       self.simulate([0, 1, 2, 99])]:
            self.assertFalse(result["capture_verified"])

    def test_filter_before_payload_copy(self):
        consumer = probe.Consumer(Mock(), write_pid=123)
        for pid, event_id in [(124, 16), (123, 12)]:
            record = _Record(Id=event_id, ProcessId=pid, UserDataLength=128)
            record.ProviderId[:] = PROVIDER.bytes_le
            consumer.log.EventRecordCallback(c.pointer(record))
        consumer.sink.assert_not_called()
        self.assertFalse(consumer.failed)
