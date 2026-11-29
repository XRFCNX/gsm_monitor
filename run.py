#!/usr/bin/env python3
import sys
from gsm_monitor.cli import main

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        import traceback, os
        traceback.print_exc()
        os._exit(1)