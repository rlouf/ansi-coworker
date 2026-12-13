"""Print one packing-list item per line."""

import sys


def main(items: list[str]) -> None:
    for item in items:
        print(f"- {item}")


if __name__ == "__main__":
    main(sys.argv[1:])
