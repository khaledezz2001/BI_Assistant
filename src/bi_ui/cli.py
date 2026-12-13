"""`bi-ui` entry point: launches the Streamlit app."""

import os
import sys
from pathlib import Path


def main() -> int:
    os.environ.setdefault("STREAMLIT_THEME_BASE", "light")
    from streamlit.web import cli as stcli

    app = Path(__file__).with_name("app.py")
    sys.argv = ["streamlit", "run", str(app), *sys.argv[1:]]
    return stcli.main()


if __name__ == "__main__":
    sys.exit(main())
