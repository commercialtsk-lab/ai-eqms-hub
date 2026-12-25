import ast
import json
import logging
import unittest
from pathlib import Path

from utils.logging_config import _JsonFormatter


class RuntimeLoggingTests(unittest.TestCase):
    def test_structured_event_has_correlation_and_safe_fields(self):
        record = logging.LogRecord("eqms.test", logging.INFO, __file__, 1, "USER_QUERY_RECEIVED", (), None)
        record.event = "USER_QUERY_RECEIVED"
        record.session_id = "session-test"
        record.request_id = "request-test"
        record.query_length = 18
        payload = json.loads(_JsonFormatter().format(record))
        self.assertEqual(payload["event"], "USER_QUERY_RECEIVED")
        self.assertEqual(payload["session_id"], "session-test")
        self.assertEqual(payload["request_id"], "request-test")
        self.assertEqual(payload["query_length"], 18)
        self.assertNotIn("query", payload)

    def test_traceback_is_serialized(self):
        try:
            raise RuntimeError("synthetic failure")
        except RuntimeError:
            record = logging.LogRecord("eqms.test", logging.ERROR, __file__, 1, "FAILED", (), None)
            record.event = "WORKSHEET_READ_FAILED"
            record.exc_info = __import__("sys").exc_info()
        payload = json.loads(_JsonFormatter().format(record))
        self.assertIn("RuntimeError", payload["exception"])


class WorksheetLayoutTests(unittest.TestCase):
    def test_documented_worksheet_offsets_and_indexes(self):
        source = Path("utils/sheets.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        assignment = next(
            node for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "SHEET_CONFIG" for target in node.targets)
        )
        config = ast.literal_eval(assignment.value)
        expected = {
            "EQ": (5, 1, 5, 7),
            "DATA": (3, 1, 5, 7),
            "FINAL": (6, 7, 1, 12),
            "DATA2": (4, 7, 1, 12),
        }
        for sheet, values in expected.items():
            actual = config[sheet]
            self.assertEqual(
                (actual["start_row"], actual["pnr_col"], actual["train_col"], actual["doj_col"]),
                values,
            )


if __name__ == "__main__":
    unittest.main()
