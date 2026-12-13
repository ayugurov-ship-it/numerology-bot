import json
import unittest
from palmistry_engine import _normalise_analysis

class PalmistryParsingTests(unittest.TestCase):
    def test_rejects_non_palm(self):
        result = _normalise_analysis('{"is_open_palm": false, "reason": "not a palm"}')
        self.assertFalse(result["is_open_palm"])

    def test_keeps_only_confident_valid_line_points(self):
        raw = {"is_open_palm": True, "lines": {
            "heart": {"visible": True, "confidence": 0.9, "points": [[100, 200], [300, 400], [1200, 500], ["x", 3]]},
            "head": {"visible": True, "confidence": 0.2, "points": [[100, 200], [300, 400]]},
        }}
        result = _normalise_analysis(json.dumps(raw))
        self.assertTrue(result["lines"]["heart"]["visible"])
        self.assertEqual(result["lines"]["heart"]["points"], [[100, 200], [300, 400]])
        self.assertFalse(result["lines"]["head"]["visible"])

if __name__ == "__main__":
    unittest.main()
