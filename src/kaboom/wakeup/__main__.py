"""Package execution entry point (`python -m kaboom.wakeup`)."""

import sys
from kaboom.wakeup.main import main

if __name__ == "__main__":
    sys.exit(main())
