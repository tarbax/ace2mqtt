import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_app import app, CFG

POLL_CFG = {**CFG, "charger_log": False, "solar_controls": False}


def status(mode3):
    return {"sockets": [{"socket": CFG["socket_number"], "mode3": mode3}]}


class BaselineRetryTests(unittest.TestCase):
    def test_card_is_recognised_after_a_failed_baseline_read(self):
        # Alfen's transaction times are naive, so only the baseline can select the card.
        transactions = json.dumps([{"socket": CFG["socket_number"], "offset": 50, "start_tag": "04AA",
                                    "start_time": "2026-12-28T10:00:00"}])
        client, poll = Mock(), app.PollState()
        with patch("app.run_status") as run_status, patch("app.run_alfen") as run, \
                patch("app.publish_discovery"), patch("app.publish_current_readback"), \
                patch("app.publish_switch_readback"), patch("app.publish_rfid_id_pulse"), \
                patch("app.assign_evcc_vehicle") as assign, \
                patch("app.time.monotonic", return_value=1000.0) as clock:
            run_status.return_value = status("A")
            run.side_effect = RuntimeError("TLS timeout")
            app.poll_once(client, POLL_CFG, poll)
            app.poll_once(client, POLL_CFG, poll)
            self.assertEqual(run.call_count, 1)  # backs off between attempts
            clock.return_value += app.BASELINE_RETRY_SECONDS
            run.side_effect, run.return_value = None, "[]"
            app.poll_once(client, POLL_CFG, poll)
            app.poll_once(client, POLL_CFG, poll)
            self.assertEqual((run.call_count, poll.baseline_offset), (2, -1))
            run_status.return_value, run.return_value = status("C2"), transactions
            app.poll_once(client, POLL_CFG, poll)
            assign.assert_called_once_with(POLL_CFG, "04AA")


class MqttConnectTests(unittest.TestCase):
    CFG = {**CFG, "mqtt_host": "broker", "mqtt_port": 1883}

    def test_refused_login_is_logged_and_does_not_subscribe(self):
        client = Mock()
        with self.assertLogs("ace2mqtt", "ERROR") as logs:
            app.on_connect(client, self.CFG, SimpleNamespace(is_failure=True))
        self.assertIn("refused the connection", logs.output[0])
        client.subscribe.assert_not_called()

    def test_accepted_login_subscribes_and_resets_the_cache(self):
        client = Mock()
        app.on_connect(client, self.CFG, SimpleNamespace(is_failure=False))
        self.assertTrue(client.subscribe.called)
        client.ace_cache.reset.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
