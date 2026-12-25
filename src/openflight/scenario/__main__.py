"""``python -m openflight.scenario <directory>`` writes every scenario fixture."""

import sys
from pathlib import Path

from .player import write_all


def main() -> None:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("tests/fixtures/scenario_player")
    for path in write_all(target):
        print(path)


if __name__ == "__main__":
    main()
