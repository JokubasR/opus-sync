"""One portable report with no remote assets, cookies or credentials."""

import json
from pathlib import Path


def render(runs: list[dict], *, demo: bool, comparison: dict | None = None) -> str:
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    payload = json.dumps(
        {"runs": runs, "demo": demo, "comparison": comparison},
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    return template.replace("<!--OPUS_DATA-->", payload)
