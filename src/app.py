"""STAR-HERD Node 2 application entry point."""

import sys

from agrarian_app.cds_runtime import main


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv.append("serve")

    raise SystemExit(main())
