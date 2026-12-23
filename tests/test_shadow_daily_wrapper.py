import re
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[1] / "scripts" / "llm_extract_shadow_daily.sh"


def test_daily_wrapper_reads_the_full_daily_plan():
    text = WRAPPER.read_text(encoding="utf-8")
    m = re.search(r"^LIMIT=\$\{PB_SHADOW_LIMIT:-(\d+)\}$", text, re.M)
    assert m, "LIMIT default line missing"
    assert int(m.group(1)) >= 200


def test_daily_wrapper_still_passes_limit_to_batch():
    text = WRAPPER.read_text(encoding="utf-8")
    assert '--limit "$LIMIT"' in text
