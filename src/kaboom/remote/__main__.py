"""Package execution entry point (`python -m kaboom.remote`)."""

import sys
from kaboom.remote.main import main

if __name__ == "__main__":
    sys.exit(main())
