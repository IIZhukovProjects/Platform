"""Standalone mock entry point: python mock/main.py."""

from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main():
    import uvicorn

    uvicorn.run("mock.app:app", host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
