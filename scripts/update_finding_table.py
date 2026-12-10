"""Update or check the generated finding table in the documentation."""

import argparse
from pathlib import Path

from gw_delta_vocab.findings import markdown_table

START = "<!-- finding-table -->"
END = "<!-- end-finding-table -->"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    page = Path(__file__).resolve().parents[1] / "docs" / "reference" / "findings.md"
    content = page.read_text(encoding="utf-8")
    before, remainder = content.split(START, 1)
    _, after = remainder.split(END, 1)
    current = f"{before}{START}\n\n{markdown_table()}\n\n{END}{after}"
    if args.check:
        return 0 if current == content else 1
    page.write_text(current, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
