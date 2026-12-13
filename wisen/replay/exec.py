"""`python3 -m wisen.replay.exec <case dir> <run dir> <base64 command>`: one sealed shell call (wisen/replay/sandbox.py)."""
import sys

from wisen.replay.sandbox import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
