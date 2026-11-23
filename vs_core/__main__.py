"""Package entry point: delegate to the CLI so every subcommand is reachable."""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
