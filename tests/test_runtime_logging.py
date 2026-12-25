import unittest

from utils.runtime_logging import _redact, operation_context


class RuntimeLoggingTests(unittest.TestCase):
    def test_secret_fields_are_redacted(self):
        value = {"api_key": "AIza123456789012345678901234567890", "private_key": "never-log", "status": "ok"}
        cleaned = _redact(value)
        self.assertEqual(cleaned["api_key"], "[REDACTED]")
        self.assertEqual(cleaned["private_key"], "[REDACTED]")
        self.assertEqual(cleaned["status"], "ok")

    def test_ten_digit_identifiers_are_masked(self):
        self.assertNotIn("1234567890", _redact("record 1234567890 received"))

    def test_operation_context_yields_correlation_id(self):
        with operation_context(session_id="test-session") as correlation_id:
            self.assertTrue(correlation_id)
            self.assertNotEqual(correlation_id, "-")


if __name__ == "__main__":
    unittest.main()
