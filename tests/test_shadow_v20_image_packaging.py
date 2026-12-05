from pathlib import Path
import unittest


class ShadowV20ImagePackagingTests(unittest.TestCase):
    def test_railway_image_copies_complete_amt_engine_package(self):
        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
        content = dockerfile.read_text(encoding="utf-8")
        self.assertIn("COPY amt_engine ./amt_engine", content)
        self.assertTrue((Path(__file__).resolve().parents[1] / "amt_engine" / "playbook_v20_shadow_logger.py").is_file())


if __name__ == "__main__":
    unittest.main()
