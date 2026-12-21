"""Test setup: import the panel in demo mode, without login checks and with a temporary data folder."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("SDR_DEMO", "1")
os.environ.setdefault("SDR_ONLY", "demo")  # never touch a real SDR plugged into the test machine
os.environ.setdefault("SDR_DEV_NOAUTH", "1")
os.environ.setdefault("SDR_DATA_DIR", tempfile.mkdtemp(prefix="aetherdeck-test-"))
sys.path.insert(0, str(ROOT))
