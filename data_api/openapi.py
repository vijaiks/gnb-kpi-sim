"""Write the data API's OpenAPI document to data_api/openapi.json (committed), or check it.

python -m data_api.openapi           # regenerate after changing the API
python -m data_api.openapi --check   # exit 1 if the committed file is out of date (CI)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "openapi.json"


def render() -> str:
    from data_api.app import create_app

    doc = create_app(lambda: None).openapi()  # type: ignore[arg-type, return-value]
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--check", action="store_true", help="exit 1 if openapi.json is out of date")
    p.add_argument("--out", type=Path, default=OUT)
    args = p.parse_args(argv)
    text = render()
    if args.check:
        if not args.out.exists() or args.out.read_text(encoding="utf-8") != text:
            print(f"{args.out} is out of date: run python -m data_api.openapi", file=sys.stderr)
            return 1
        print(f"{args.out.name} is up to date")
        return 0
    args.out.write_text(text, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
