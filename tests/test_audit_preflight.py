import ctypes as c
import sys
import unittest
from unittest.mock import Mock, patch

from vwt_api import audit_preflight as probe


class AuditPreflightTests(unittest.TestCase):
    def test_policy_flags_and_free(self):
        api = Mock()
        guid = probe.SUBCATEGORIES["removable_storage"]
        row = probe._Policy()

        def query(request, count, output):
            self.assertEqual(count, 1)
            self.assertEqual(bytes(request._obj), guid.bytes_le)
            c.cast(output, c.POINTER(c.POINTER(probe._Policy)))[0] = c.pointer(row)
            return 1

        api.AuditQuerySystemPolicy.side_effect = query
        row.subcategory = probe.GUID.from_buffer_copy(guid.bytes_le)
        for flags, success, failure in [(1, True, False), (2, False, True), (3, True, True),
                                        (4, False, False), (0, False, False)]:
            row.flags = flags
            self.assertEqual(probe._policy(api, guid),
                             {"status": "queried", "success": success, "failure": failure})
        row.flags = 8
        self.assertEqual(probe._policy(api, guid), {"status": "unknown"})
        self.assertEqual(api.AuditFree.call_count, 6)

    @patch.object(c, "get_last_error", return_value=1314, create=True)
    def test_denied_is_not_disabled(self, error):
        api = Mock()
        api.AuditQuerySystemPolicy.return_value = 0
        result = probe._policy(api, probe.SUBCATEGORIES["file_system"])
        self.assertEqual(result, {"status": "access_denied", "winerror": 1314})
        api.AuditFree.assert_not_called()
        api.EvtQuery.return_value = None
        error.return_value = 5
        self.assertEqual(probe._security_query(api), {"status": "access_denied", "winerror": 5})
        api.EvtClose.assert_not_called()

    def test_query_closes_without_fetching(self):
        api = Mock()
        api.EvtQuery.return_value = 123
        self.assertEqual(probe._security_query(api), {"status": "opened"})
        api.EvtClose.assert_called_once_with(123)
        api.EvtNext.assert_not_called()
        api.EvtRender.assert_not_called()

    @patch.object(probe.sys, "platform", "linux")
    def test_unsupported_platform(self):
        self.assertEqual(probe.snapshot(), {"status": "unsupported_platform"})

    @unittest.skipUnless(sys.platform == "win32", "Windows audit APIs")
    def test_live_probe_never_claims_attribution(self):
        self.assertFalse(probe.snapshot()["attribution_verified"])
