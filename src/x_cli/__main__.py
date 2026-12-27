"""Allow running via `python -m x_cli`."""

from x_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
