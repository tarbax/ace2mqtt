import json
import unittest
from unittest.mock import Mock, patch

from test_app import app, CFG

# Shape documented by alfenctl logs.py: <id>_<ISO-8601>Z:<TYPE>:<file>:<line>:<text>
SAMPLE = (
    "2187040_2026-11-30T09:59:58.120Z:INFO:main.c:10:Boot completed\n"
    "2187024_2026-11-30T10:00:01.001Z:ERROR:p1meter.c:211:\x1b[31mP1 telegram timeout\x1b[0m\n"
    "2187008_2026-11-30T10:00:02.500Z:WARNING:socket.c:88:Charging session suspended by EV\n"
    "  continued detail\n"
    "2186992_2026-11-30T10:00:03.000Z:INFO:ocpp.c:40:Websocket connected\n"
    "2186976_2026-11-30T10:00:04.000Z:INFO:eds.c:12:Parameter 2129_0 changed\n"
)


class ChargerLogParseTests(unittest.TestCase):
    def test_parses_fields_strips_ansi_and_joins_continuations(self):
        lines = app.parse_charger_log(SAMPLE)
        self.assertEqual([line["id"] for line in lines], [2187040, 2187024, 2187008, 2186992, 2186976])
        error = lines[1]
        self.assertEqual((error["kind"], error["source"], error["message"], error["time"]),
                         ("ERROR", "p1meter.c:211", "P1 telegram timeout", "2026-11-30T10:00:01+00:00"))
        self.assertEqual(lines[2]["message"], "Charging session suspended by EV continued detail")

    def test_categories(self):
        categories = [line["category"] for line in app.parse_charger_log(SAMPLE)]
        self.assertEqual(categories, ["other", "meter", "charging", "network", "other"])
        for text in ("DSMR read error", "Modbus TCP meter not responding", "SmartMeter lost", "HomeWizard P1"):
            self.assertEqual(app.charger_log_category(text), "meter", text)
        self.assertEqual(app.charger_log_category("Parameter changed"), "other")

    def test_line_without_kind_is_kept(self):
        [line] = app.parse_charger_log("12_2026-11-30T10:00:00.000Z:free text")
        self.assertEqual((line["kind"], line["source"], line["message"]), ("", "", "free text"))


class ChargerLogPublishTests(unittest.TestCase):
    def published(self, client):
        return {call.args[0]: call.args[1] for call in client.publish.call_args_list}

    @patch("app.run_alfen")
    def test_first_read_seeds_sensors_without_events(self, run):
        run.return_value = SAMPLE
        client, state = Mock(), app.ChargerLog()
        self.assertTrue(app.publish_charger_log(client, CFG, state))
        run.assert_called_once_with(CFG, "log", "-", "--since", app.CHARGER_LOG_WINDOW, timeout=60)
        sent = self.published(client)
        self.assertEqual(sent["ace2mqtt/state/log_last_error"], "P1 telegram timeout")
        self.assertEqual(sent["ace2mqtt/state/log_last_meter_event"], "P1 telegram timeout")
        self.assertEqual(sent["ace2mqtt/state/log_last_warning"],
                         "Charging session suspended by EV continued detail")
        self.assertEqual(json.loads(sent["ace2mqtt/state/log_last_error/attributes"])["source"], "p1meter.c:211")
        self.assertNotIn("ace2mqtt/event/charger_log", sent)

    @patch("app.run_alfen")
    def test_only_new_lines_raise_events_and_add_on_log(self, run):
        client, state = Mock(), app.ChargerLog()
        run.return_value = SAMPLE
        app.publish_charger_log(client, CFG, state)
        client.reset_mock()
        run.return_value = SAMPLE + "2186960_2026-11-30T10:01:00.000Z:ERROR:dsmr.c:5:DSMR CRC error\n"
        with self.assertLogs("ace2mqtt", "WARNING") as logs:
            app.publish_charger_log(client, CFG, state)
        events = [json.loads(c.args[1]) for c in client.publish.call_args_list
                  if c.args[0] == "ace2mqtt/event/charger_log"]
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["event_type"], events[0]["category"]), ("error", "meter"))
        self.assertIn("DSMR CRC error", logs.output[0])
        client.reset_mock()
        app.publish_charger_log(client, CFG, state)
        self.assertFalse(any(c.args[0] == "ace2mqtt/event/charger_log" for c in client.publish.call_args_list))

    @patch("app.run_alfen", side_effect=RuntimeError("timeout"))
    def test_failed_read_is_logged_not_raised(self, _run):
        with self.assertLogs("ace2mqtt", "WARNING"):
            self.assertFalse(app.publish_charger_log(Mock(), CFG, app.ChargerLog()))

    @patch("app.run_alfen", side_effect=RuntimeError("timeout"))
    def test_repeated_read_failures_warn_once(self, run):
        state = app.ChargerLog()
        with self.assertLogs("ace2mqtt", "DEBUG") as logs:
            app.publish_charger_log(Mock(), CFG, state)
            app.publish_charger_log(Mock(), CFG, state)
        self.assertEqual([r.levelname for r in logs.records], ["WARNING", "DEBUG"])
        run.side_effect, run.return_value = None, ""
        app.publish_charger_log(Mock(), CFG, state)
        run.side_effect = RuntimeError("timeout")
        with self.assertLogs("ace2mqtt", "WARNING"):
            app.publish_charger_log(Mock(), CFG, state)

    def test_lines_hidden_by_a_stale_clock_are_not_reported_again(self):
        state, lines = app.ChargerLog(), app.parse_charger_log(SAMPLE)
        self.assertEqual(state.new_lines(lines), (lines, True))
        self.assertEqual(state.new_lines([]), ([], False))
        self.assertEqual(state.new_lines(lines), ([], False))

    def test_reused_record_id_is_new_and_memory_is_bounded(self):
        state, line = app.ChargerLog(), app.parse_charger_log(SAMPLE)[0]
        state.new_lines([line])
        reused = {**line, "time": "2026-12-01T00:00:00+00:00"}
        self.assertEqual(state.new_lines([reused]), ([reused], False))
        with patch("app.CHARGER_LOG_REMEMBER", 3):
            for number in range(20):
                state.new_lines([{**line, "id": number}])
        self.assertEqual(len(state.seen), 4)
        self.assertEqual(state.new_lines([{**line, "id": 19}]), ([], False))

    def test_identical_errors_raise_one_event_per_period(self):
        def read(client, ids):
            output = "\n".join(f"{i}_2026-11-30T10:00:00.000Z:ERROR:p1.c:1:P1 timeout" for i in ids)
            with patch("app.run_alfen", return_value=output):
                app.publish_charger_log(client, CFG, state)
            return sum(c.args[0] == "ace2mqtt/event/charger_log" for c in client.publish.call_args_list)
        state = app.ChargerLog()
        state.new_lines([])
        with patch("app.time.monotonic", return_value=1000.0) as clock:
            self.assertEqual(read(Mock(), [1, 2]), 1)
            client = Mock()
            self.assertEqual(read(client, [1, 2, 3]), 0)
            self.assertIn("ace2mqtt/state/log_last_error", self.published(client))
            clock.return_value += app.CHARGER_LOG_REPEAT_SECONDS
            self.assertEqual(read(Mock(), [1, 2, 3, 4]), 1)

    def test_state_is_truncated_to_home_assistant_limit(self):
        client = Mock()
        with patch("app.run_alfen", return_value=f"1_2026-11-30T10:00:00.000Z:ERROR:a.c:1:{'x' * 400}"):
            app.publish_charger_log(client, CFG, app.ChargerLog())
        self.assertEqual(len(self.published(client)["ace2mqtt/state/log_last_error"]), 255)


class ChargerLogDiscoveryTests(unittest.TestCase):
    def test_discovery_and_removal(self):
        client = Mock()
        app.publish_charger_log_discovery(client, CFG, "dev", {"identifiers": ["dev"]})
        configs = {c.args[0]: json.loads(c.args[1]) for c in client.publish.call_args_list}
        event = configs["homeassistant/event/dev/charger_log/config"]
        self.assertEqual(event["event_types"], ["error", "warning"])
        self.assertIn("homeassistant/sensor/dev/log_last_meter_event/config", configs)
        client.reset_mock()
        app.publish_charger_log_discovery(client, {**CFG, "charger_log": False}, "dev", {})
        self.assertTrue(client.publish.call_args_list)
        self.assertTrue(all(c.args[1] == "" for c in client.publish.call_args_list))

    @patch("app.publish_charger_log")
    @patch("app.publish_switch_readback")
    @patch("app.publish_current_readback")
    @patch("app.read_transaction_offset", return_value=-1)
    @patch("app.run_status", return_value={})
    def test_poll_reads_log_every_nth_poll_and_respects_option(self, _status, _offset, _cur, _sw, log):
        client, poll = Mock(), app.PollState()
        cfg = {**CFG, "solar_controls": False}
        log_polls, control_polls = [], []
        for number in range(2 * app.CHARGER_LOG_POLL_EVERY):
            before = (log.call_count, _cur.call_count)
            app.poll_once(client, cfg, poll)
            if log.call_count > before[0]:
                log_polls.append(number)
            if _cur.call_count > before[1]:
                control_polls.append(number)
        self.assertEqual(log_polls, [1, 7])
        self.assertFalse(set(log_polls) & set(control_polls))
        log.reset_mock()
        poll = app.PollState()
        for _ in range(app.CHARGER_LOG_POLL_EVERY):
            app.poll_once(client, {**cfg, "charger_log": False}, poll)
        log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
