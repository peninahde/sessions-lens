"""Show the local citation test's outcome in the terminal (for the video).

    uv run python -m tools.citation_demo

It runs the prepared answer from tests/test_citations.py (fictional text, no model call) through the
same check the analysis worker uses, and prints the transcript, the item kept and the item flagged
with its reason. The pass/fail version is `uv run pytest tests/test_citations.py -v`.
"""

from services.analysis.citations import check_analysis
from tests.test_citations import PREPARED_ANSWER, ROLES, TURNS


def main() -> None:
    print("Transcript (fictional):")
    for turn in TURNS:
        print(f'  [{turn["id"]}] {ROLES[turn["speaker"]].upper():9} {turn["text"]}')
    result = check_analysis(PREPARED_ANSWER, TURNS, ROLES)
    print("\nKept:")
    for finding in result["findings"]:
        print(f'  {finding["topic"]} / {finding["feeling"]}, cites {finding["client_turn_ids"]}')
    print("\nFlagged:")
    for rejected in result["rejected"]:
        item = rejected["item"]
        print(f'  {item["topic"]} / {item["feeling"]}, cites {item["client_turn_ids"]}: {rejected["reason"]}')


if __name__ == "__main__":
    main()
