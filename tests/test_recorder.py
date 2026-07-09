from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gnss_rtk_recorder.config import AppConfig, EdgeConfig, RuntimeConfig, StorageConfig
from gnss_rtk_recorder.framer import LineFramer
from gnss_rtk_recorder.nmea import parse_nmea
from gnss_rtk_recorder.storage import EventStore, StoragePolicy


class RecorderTests(unittest.TestCase):
    def test_parse_no_fix_gga(self) -> None:
        parsed = parse_nmea("$GNGGA,023414.00,,,,,0,04,9999.0,,,,,,*4C")
        self.assertEqual(parsed["sentence_type"], "GGA")
        self.assertEqual(parsed["fix_state"], "no_fix")
        self.assertEqual(parsed["satellites_used"], 4)
        self.assertIsNone(parsed["latitude"])

    def test_parse_valid_gga_position(self) -> None:
        parsed = parse_nmea("$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47")
        self.assertEqual(parsed["sentence_type"], "GGA")
        self.assertEqual(parsed["fix_state"], "valid")
        self.assertAlmostEqual(parsed["latitude"], 48.1173, places=4)
        self.assertAlmostEqual(parsed["longitude"], 11.5166667, places=4)
        self.assertTrue(parsed["checksum_valid"])

    def test_framer_splits_embedded_sentence_start(self) -> None:
        framer = LineFramer(max_line_length=256)
        lines = framer.feed(b"noise$GNGGA,1,,,,,0,00,99.9,,,,,,*00\r\n$GNGGA,2,,,,,0,00,99.9,,,,,,*00\r\n")
        self.assertEqual(lines[0], "noise")
        self.assertTrue(lines[1].startswith("$GNGGA,1"))
        self.assertTrue(lines[2].startswith("$GNGGA,2"))

    def test_storage_writes_raw_and_position(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = AppConfig(
                edge=EdgeConfig(),
                storage=StorageConfig(root=Path(tmp), warning_free_mb=0, raw_pause_free_mb=0, write_pause_free_mb=0),
                runtime=RuntimeConfig(),
            )
            policy = StoragePolicy(config)
            policy.ensure()
            store = EventStore(config, policy)
            try:
                line = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
                store.ingest_many([(line, parse_nmea(line))])
                self.assertTrue(store.raw_path.exists())
                self.assertIn(line, store.raw_path.read_text(encoding="ascii"))
                latest = store.latest_position()
                self.assertIsNotNone(latest)
                self.assertAlmostEqual(latest["latitude"], 48.1173, places=4)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
