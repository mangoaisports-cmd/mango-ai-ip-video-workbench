import unittest
from unittest.mock import patch

from app.main import run_account_monitor_cycle
from app.platform_accounts import default_account_state


class AccountSessionSupervisorTests(unittest.TestCase):
    def test_expired_session_starts_opted_in_recovery_flow(self):
        state = default_account_state()
        recovery = [{"platform": "douyin", "account": "sample-account"}]
        with (
            patch("app.main.sau_available", return_value=True),
            patch("app.main.sau_command", return_value="sau"),
            patch("app.main.load_account_state", return_value=state),
            patch("app.main.save_account_state") as save,
            patch(
                "app.main.run_session_maintenance_cycle",
                return_value=(state, [{"platform": "douyin", "valid": False}], recovery),
            ),
            patch(
                "app.main.start_platform_login_task",
                return_value={"started": True, "already_running": False},
            ) as start,
        ):
            result = run_account_monitor_cycle()

        save.assert_called_once_with(state)
        start.assert_called_once_with("douyin", "sample-account", automatic=True)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["recovery_started"], 1)

    def test_supervisor_does_not_touch_accounts_without_sau(self):
        with patch("app.main.sau_available", return_value=False):
            result = run_account_monitor_cycle()

        self.assertEqual(result["checked"], 0)
        self.assertEqual(result["recovery_started"], 0)


if __name__ == "__main__":
    unittest.main()
