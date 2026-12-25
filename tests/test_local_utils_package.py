import importlib.util
import unittest
from pathlib import Path


class LocalUtilsPackageTests(unittest.TestCase):
    def test_utils_resolves_to_repository_package(self):
        spec = importlib.util.find_spec("utils")
        self.assertIsNotNone(spec)
        expected = (Path(__file__).resolve().parents[1] / "utils" / "__init__.py").resolve()
        self.assertEqual(Path(spec.origin).resolve(), expected)

    def test_required_local_modules_exist(self):
        root = Path(__file__).resolve().parents[1]
        for module in ("logging_config.py", "config.py", "sheets.py"):
            with self.subTest(module=module):
                self.assertTrue((root / "utils" / module).is_file())


if __name__ == "__main__":
    unittest.main()
