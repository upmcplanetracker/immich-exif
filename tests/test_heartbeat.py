import logging
import unittest

from src.heartbeat import Heartbeat, format_remaining


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.beat = Heartbeat(interval=3600, clock=lambda: self.now,
                              monotonic=lambda: self.now)

    def test_quiet_for_an_hour_logs_next_run(self):
        self.beat.waiting(21600)
        self.now = 3600
        with self.assertLogs("src.heartbeat", "INFO") as logs:
            self.assertEqual(self.beat.check(), 3600)
        self.assertIn("Still active at", logs.output[0])
        self.assertIn("(in 5h 0m)", logs.output[0])

    def test_other_log_record_restarts_quiet_period(self):
        self.now = 3000
        self.beat.emit(logging.makeLogRecord({}))
        self.now = 3600
        self.assertEqual(self.beat.check(), 3000)

    def test_running_cycle(self):
        self.beat.waiting(100)
        self.beat.running(4)
        self.assertIn("sync cycle #4 is running", self.beat.message())

    def test_format_remaining(self):
        self.assertEqual(format_remaining(61), "2m")
        self.assertEqual(format_remaining(3600), "1h 0m")
        self.assertEqual(format_remaining(-5), "0m")


if __name__ == "__main__":
    unittest.main()
