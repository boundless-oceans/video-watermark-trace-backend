import unittest
from unittest.mock import MagicMock, patch

from vwt_api import windows_preflight as check


class WindowsPreflightTests(unittest.TestCase):
    def test_registry_states(self):
        reg = MagicMock()
        reg.REG_DWORD = 4
        reg.QueryValueEx.side_effect = [FileNotFoundError(), PermissionError(), (1, 4), (0, 4), (1, 1), (2, 4)]
        self.assertEqual(check._policies(reg, 1), {"deny_all": "not_configured", "deny_disk_write": "unknown"})
        self.assertEqual(check._policies(reg, 1), {"deny_all": "enabled", "deny_disk_write": "disabled"})
        self.assertEqual(check._policies(reg, 1), {"deny_all": "unknown", "deny_disk_write": "unknown"})

    def test_machine_restriction_cannot_be_treated_as_user_only(self):
        restricted = {"deny_disk_write": "enabled"}
        self.assertEqual(check._assessment("Professional", restricted, restricted),
                         "machine_policy_may_block_service")
        self.assertEqual(check._assessment("Professional", {}, restricted), "requires_two_identity_test")
        self.assertEqual(check._assessment("CoreCountrySpecific", {}, restricted),
                         "home_policy_support_unconfirmed")
        self.assertEqual(check._assessment("Professional", {"deny_all": "unknown"}, restricted),
                         "policy_unknown")
        self.assertEqual(check._assessment("Professional", {}, {}), "no_user_restriction_detected")

    def test_read_only_snapshot_never_certifies_isolation(self):
        self.assertFalse(check.snapshot()["isolation_verified"])

    @patch.object(check.sys, "platform", "linux")
    def test_other_platform(self):
        self.assertEqual(check.snapshot()["assessment"], "unsupported_platform")
