"""`python -m pygmy` from src/, the same as `python src/pygmy/server.py`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # the modules import each other by their flat names
import server  # noqa: E402

if __name__ == "__main__":
    server.main()
