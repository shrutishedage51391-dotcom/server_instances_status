import unittest
from datetime import datetime
from urllib.error import HTTPError, URLError
from unittest.mock import patch
from zoneinfo import ZoneInfo

from engine_status_monitor import (
    ClarityUrlUnavailable,
    MonitorError,
    check_clarity_url,
    color_to_status,
    fetch_engine_status,
    identify_status,
    normalize_status,
    scheduled_slot,
    select_required_engines,
    should_send_alert,
)


class UrlAvailabilityTests(unittest.TestCase):
    class FakeResponse:
        def __init__(self, status_code):
            self.status_code = status_code

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def getcode(self):
            return self.status_code

    class FakeOpener:
        def __init__(self, result):
            self.result = result

        def open(self, request, timeout):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    def _check_with_result(self, result):
        with patch("engine_status_monitor.BASE_URL", "https://clarity.example/niku"):
            with patch(
                "engine_status_monitor.build_opener",
                return_value=self.FakeOpener(result),
            ):
                return check_clarity_url()

    def test_http_success_and_login_redirect_mean_url_is_reachable(self):
        self.assertEqual(self._check_with_result(self.FakeResponse(200)), 200)
        self.assertEqual(
            self._check_with_result(
                HTTPError("https://clarity.example/niku", 302, "Redirect", {}, None)
            ),
            302,
        )
        self.assertEqual(
            self._check_with_result(
                HTTPError("https://clarity.example/niku", 401, "Login required", {}, None)
            ),
            401,
        )

    def test_server_error_and_network_failure_mean_url_unavailable(self):
        with self.assertRaises(ClarityUrlUnavailable):
            self._check_with_result(
                HTTPError("https://clarity.example/niku", 503, "Unavailable", {}, None)
            )
        with self.assertRaises(ClarityUrlUnavailable):
            self._check_with_result(URLError("DNS lookup failed"))


class StatusMappingTests(unittest.TestCase):
    def test_running_maps_to_ok(self):
        self.assertEqual(normalize_status("Running"), "OK")

    def test_stopped_and_cannot_determine_map_to_alert(self):
        self.assertEqual(normalize_status("Stopped"), "Alert")
        self.assertEqual(normalize_status("Cannot Determine"), "Alert")

    def test_dashboard_indicator_colors_map_to_statuses(self):
        self.assertEqual(color_to_status("rgb(255, 255, 0)"), "Running")
        self.assertEqual(color_to_status("#ff0000"), "Stopped")
        self.assertEqual(color_to_status("#999999"), "Cannot Determine")
        self.assertEqual(normalize_status(identify_status("", ["#ffff00"])), "OK")
        self.assertEqual(normalize_status(identify_status("", ["#ff0000"])), "Alert")
        self.assertEqual(normalize_status(identify_status("", ["#999999"])), "Alert")

    def test_ambiguous_or_unrecognized_indicator_fails_closed(self):
        with self.assertRaises(MonitorError):
            identify_status("", ["#ff0000", "#ffff00"])
        with self.assertRaises(MonitorError):
            identify_status("", ["#0000ff"])

    def test_unknown_status_fails_closed(self):
        with self.assertRaises(MonitorError):
            normalize_status("Starting")

    def test_alert_is_sent_once_until_recovery(self):
        self.assertTrue(should_send_alert("Alert", None))
        self.assertFalse(should_send_alert("Alert", "Alert"))
        self.assertTrue(should_send_alert("Alert", "OK"))
        self.assertFalse(should_send_alert("OK", "Alert"))

    def test_http_is_rejected_without_explicit_approval(self):
        with patch("engine_status_monitor.BASE_URL", "http://example.invalid/niku"):
            with patch.dict("os.environ", {}, clear=True):
                with self.assertRaises(MonitorError):
                    fetch_engine_status()


class EngineSelectionTests(unittest.TestCase):
    def test_selects_only_exact_configured_engines(self):
        rows = [
            {
                "Host/Name": "host-a",
                "Last Heart Beat": "09:00",
                "Start Date": "today",
                "End Date": "",
                "Status": "Running",
                "_identity_values": ["host-a"],
            },
            {
                "Host/Name": "host-b",
                "Last Heart Beat": "09:01",
                "Start Date": "today",
                "End Date": "",
                "Status": "Stopped",
                "_identity_values": ["host-b"],
            },
            {
                "Host/Name": "unconfigured",
                "Last Heart Beat": "09:02",
                "Start Date": "today",
                "End Date": "",
                "Status": "Running",
                "_identity_values": ["unconfigured"],
            },
        ]

        selected = select_required_engines(rows, ("host-a", "host-b"))

        self.assertEqual([row["Host/Name"] for row in selected], ["host-a", "host-b"])
        self.assertEqual([row["Outcome"] for row in selected], ["OK", "Alert"])

    def test_missing_or_duplicate_engine_match_fails(self):
        row = {
            "Host/Name": "host-a",
            "Last Heart Beat": "09:00",
            "Start Date": "today",
            "End Date": "",
            "Status": "Running",
            "_identity_values": ["host-a"],
        }
        with self.assertRaises(MonitorError):
            select_required_engines([row], ("host-a", "host-b"))
        with self.assertRaises(MonitorError):
            select_required_engines([row, row], ("host-a", "host-b"))


class ScheduleTests(unittest.TestCase):
    def test_schedule_slots_are_in_configured_timezone(self):
        timezone = ZoneInfo("Asia/Kolkata")
        self.assertEqual(scheduled_slot(datetime(2026, 12, 2, 9, 0, tzinfo=timezone)), "09:00")
        self.assertEqual(scheduled_slot(datetime(2026, 12, 2, 13, 30, tzinfo=timezone)), "13:30")
        self.assertIsNone(scheduled_slot(datetime(2026, 12, 2, 9, 1, tzinfo=timezone)))


if __name__ == "__main__":
    unittest.main()
