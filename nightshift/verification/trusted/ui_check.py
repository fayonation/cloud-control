"""Trusted UI check. Read-only to the worker; frozen before the run.

This is a deterministic structural gate, not a visual review. Screenshots and
DOM checks alone never satisfy the visual gate; a verified local vision model
must review pixels separately.
"""

from __future__ import annotations

import sys
from html.parser import HTMLParser
from pathlib import Path


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.text.append(data.strip())


def check(path: str) -> list[str]:
    parser = PageParser()
    parser.feed(Path(path).read_text(encoding="utf-8"))
    problems = []
    tags = {tag: attrs for tag, attrs in parser.tags}
    if "html" not in tags or "body" not in tags:
        problems.append("missing html/body")
    if "title" not in tags:
        problems.append("missing title")
    if not any(tag == "meta" and attrs.get("name") == "viewport" for tag, attrs in parser.tags):
        problems.append("missing viewport meta")
    if "h1" not in tags:
        problems.append("missing h1")
    if "main" not in tags:
        problems.append("missing main landmark")
    if not any(tag == "a" and attrs.get("href") for tag, attrs in parser.tags):
        problems.append("missing call to action")
    if any(tag == "img" and "alt" not in attrs for tag, attrs in parser.tags):
        problems.append("image without alt")
    if "data-nightshift-broken" in Path(path).read_text(encoding="utf-8"):
        problems.append("known-bad marker present")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: ui_check.py <index.html>")
        return 64
    problems = check(argv[1])
    for problem in problems:
        print(f"FAIL: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))