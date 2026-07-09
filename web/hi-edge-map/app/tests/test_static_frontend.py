import shutil
import subprocess
from pathlib import Path

import pytest


def test_frontend_speed_formatter_does_not_turn_null_into_zero():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for static frontend formatter regression")

    app_js = Path(__file__).resolve().parents[1] / "hi_edge_map" / "static" / "app.js"
    source = app_js.read_text(encoding="utf-8")
    start = source.find("  function isBlankValue")
    if start == -1:
        start = source.index("  function fmtNumber")
    end = source.index("  function fmtKst", start)
    helpers = source[start:end]
    script = (
        helpers
        + """
const cases = [
  [null, "unknown"],
  [undefined, "unknown"],
  ["", "unknown"],
  [0, "0.0 km/h"],
  [21.143, "21.1 km/h"],
];
for (const [input, expected] of cases) {
  const actual = fmtSpeed(input);
  if (actual !== expected) {
    throw new Error(`${JSON.stringify(input)} -> ${actual}, expected ${expected}`);
  }
}
"""
    )

    subprocess.run([node, "-e", script], check=True)
