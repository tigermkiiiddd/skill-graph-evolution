"""Run stress test by importing plugin as a package."""
import sys
from pathlib import Path

# Add parent of plugin dir so `from plugin.store` works
sys.path.insert(0, str(Path(__file__).parent))

# Now import test and run
import importlib
spec = importlib.util.spec_from_file_location("test_stress", __file__.replace("run_test.py", "test_stress.py"))
