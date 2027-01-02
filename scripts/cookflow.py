#!/usr/bin/env python3
"""Call the CookFlow API from a terminal or another tool."""

import argparse
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


def read_object(path):
    """Read a request object from a UTF-8 file or stdin."""
    if path == "-":
        payload = json.load(sys.stdin)
    else:
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return payload


def call_api(base_url, path, payload=None):
    request = Request(base_url.rstrip("/") + path, headers={"Accept": "application/json"})
    if payload is not None:
        request.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request.add_header("Content-Type", "application/json")
    with urlopen(request, timeout=60) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="CookFlow backend URL")
    commands = parser.add_subparsers(dest="command", required=True)

    recipes = commands.add_parser("recipes", help="Search the official recipe catalog")
    recipes.add_argument("--query", help="Filter by recipe name")
    recipes.add_argument("--limit", type=int, help="Maximum number of recipes to return")

    parse = commands.add_parser("parse", help="Parse a recipe into tasks using local rules")
    inputs = parse.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--recipe-id", help="Official recipe ID returned by recipes")
    inputs.add_argument("--file", help="V1 recipe JSON file, or - for stdin")

    schedule = commands.add_parser("schedule", help="Generate a cooking schedule")
    schedule.add_argument("file", help="V1 schedule request JSON file, or - for stdin")

    replan = commands.add_parser("replan", help="Replan a cooking schedule after an event")
    replan.add_argument("file", help="V1 replan request JSON file, or - for stdin")

    args = parser.parse_args()
    if args.command == "recipes" and args.limit is not None and args.limit < 1:
        parser.error("--limit must be a positive integer")

    try:
        if args.command == "recipes":
            filters = {key: value for key, value in (("q", args.query), ("limit", args.limit)) if value is not None}
            result = call_api(args.base_url, "/recipes?" + urlencode(filters))
        elif args.command == "parse":
            if args.recipe_id is not None:
                recipe = call_api(args.base_url, "/recipes/" + quote(args.recipe_id, safe=""))
            else:
                recipe = read_object(args.file)
            result = call_api(args.base_url, "/recipes/parse?provider=deterministic", recipe)
        elif args.command == "schedule":
            result = call_api(args.base_url, "/v1/schedules", read_object(args.file))
        else:
            result = call_api(args.base_url, "/v1/replans", read_object(args.file))
    except HTTPError as error:
        with error:
            details = error.read().decode("utf-8", errors="replace").strip()
        print(f"CookFlow API returned HTTP {error.code}: {details or error.reason}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"CookFlow: {error}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
