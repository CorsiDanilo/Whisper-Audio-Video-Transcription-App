import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from security_utils import SecurityError, validate_local_config_path


class SecurityUtilsTests(unittest.TestCase):
    def test_validate_local_config_path_checks_extension_and_size(self):
        with TemporaryDirectory() as tmp:
            valid = Path(tmp, "config.yaml")
            valid.write_text("device: cpu\n", encoding="utf-8")
            self.assertEqual(validate_local_config_path(str(valid)), valid.resolve())

            empty = Path(tmp, "empty.yml")
            empty.write_text("", encoding="utf-8")
            with self.assertRaises(SecurityError):
                validate_local_config_path(str(empty))

            oversized = Path(tmp, "big.yaml")
            oversized.write_text("x" * 64, encoding="utf-8")
            with patch.dict(os.environ, {"WHISPER_MAX_CONFIG_BYTES": "16"}):
                with self.assertRaises(SecurityError):
                    validate_local_config_path(str(oversized))

            wrong_ext = Path(tmp, "config.txt")
            wrong_ext.write_text("device: cpu\n", encoding="utf-8")
            with self.assertRaises(SecurityError):
                validate_local_config_path(str(wrong_ext))


if __name__ == "__main__":
    unittest.main()
