"""Check the script's claim-to-source links before promotion and approval."""

import os
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

CLAIM = re.compile(r"\[(C[1-9][0-9]*)\]")
CLAIM_BOUNDARY = re.compile(
    rf"(?P<marker>{CLAIM.pattern})|(?<=[.!?])['\"’”)]*[ \t]+(?![ \t]|{CLAIM.pattern})"
)
DIGIT = re.compile(r"\d")
SOURCE = re.compile(r"- \[(C[1-9][0-9]*)\] \[([^\]\n]+)\]\((https?://[^\s()]+)\) — (.+)")


def check_numeric_claims(narration: str) -> None:
    # A marker closes the preceding claim, even when placed after sentence punctuation.
    for number, line in enumerate(narration.splitlines(), start=1):
        start = 0
        for boundary in CLAIM_BOUNDARY.finditer(line):
            if boundary.group("marker") is None and DIGIT.search(line, start, boundary.start()):
                break
            start = boundary.end()
        else:
            if not DIGIT.search(line, start):
                continue
        raise ValueError(f"Numeric claim without a claim ID on narration line {number}.")


def check_script(script: str) -> None:
    narration, separator, sources = script.strip().partition("\n## Sources\n")
    if not narration.startswith("## Narration\n") or not separator:
        raise ValueError("Expected '## Narration' and '## Sources' sections.")

    claim_counts = Counter(CLAIM.findall(narration))
    if not claim_counts:
        raise ValueError("Mark factual claims in the narration with [C1], [C2], and so on.")
    repeated = sorted(claim for claim, count in claim_counts.items() if count > 1)
    if repeated:
        raise ValueError(f"Repeated narration claim IDs: {', '.join(repeated)}.")
    claims = set(claim_counts)
    check_numeric_claims(narration.removeprefix("## Narration\n"))

    cited = set()
    for line in sources.strip().splitlines():
        if not line.strip():
            continue
        match = SOURCE.fullmatch(line)
        if match is None:
            raise ValueError("Each source needs a claim ID, title, direct URL and locator.")
        claim, title, url, locator = match.groups()
        try:
            parsed_url = urlsplit(url)
            _ = parsed_url.port  # urllib validates the port when accessed.
        except ValueError as error:
            raise ValueError(f"Source for {claim} has an invalid HTTP(S) URL.") from error
        if not title.strip() or not parsed_url.hostname or not locator.strip():
            raise ValueError(f"Source for {claim} needs a title, direct URL and locator.")
        cited.add(claim)

    if missing := claims - cited:
        raise ValueError(f"Missing sources for {', '.join(sorted(missing))}.")
    if unused := cited - claims:
        raise ValueError(f"Source entries without narration claims: {', '.join(sorted(unused))}.")


if __name__ == "__main__":
    try:
        check_script(Path(os.environ["REEL_ARTIFACT"]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
