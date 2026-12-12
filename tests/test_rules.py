from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from carhelper.rules import (
    Ban,
    RuleError,
    ban_active,
    days_until,
    is_unparsed_area_code,
    next_ban_start,
    normalize_area_codes,
    ordinal_sv,
    parse_bans_from_text,
    parse_tid,
    rule_label,
    rule_sentence,
)

AREA_CODES = Path(__file__).resolve().parent / "fixtures" / "area_codes.json"
TZ = ZoneInfo("Europe/Stockholm")


def _at(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def test_golden_area_code_file_still_matches_the_normaliser() -> None:
    """Every raw spelling in the real dataset, with the codes we extract from it.

    The fixture is a golden file: when the normaliser changes, this fails and the
    diff is the review.
    """
    golden = json.loads(AREA_CODES.read_text(encoding="utf-8"))
    assert len(golden["variants"]) == 58, "the dataset had 58 distinct raw spellings"
    for variant in golden["variants"]:
        assert list(normalize_area_codes(variant["raw"])) == variant["codes"], variant["raw"]
    assert golden["unparsed_feature_count"] == 3


def test_area_code_edge_cases() -> None:
    assert normalize_area_codes("Ingen") == ()
    assert normalize_area_codes(None) == ()
    assert normalize_area_codes("Boende GK-Z") == ("GK-Z",)
    assert normalize_area_codes("Boende GK- Z") == ("GK-Z",)
    assert normalize_area_codes("boende gk-w") == ("GK-W",)
    assert normalize_area_codes("Boende GK-Z & Boende-03") == ("Boende-03", "GK-Z")
    assert normalize_area_codes("Boende GK-Å och GK-Ö") == ("GK-Å", "GK-Ö")
    assert normalize_area_codes("taxa E Boende GK-Å") == ("GK-Å",)
    assert normalize_area_codes("Boende 12") == ("Boende-12",)
    assert normalize_area_codes("Boende-13") == ("Boende-13",)


def test_unparsed_area_code_flags_only_real_failures() -> None:
    assert is_unparsed_area_code("Ingen") is False
    assert is_unparsed_area_code(None) is False
    assert is_unparsed_area_code("Boende GK-Z") is False
    assert is_unparsed_area_code("Boende GK-") is True
    assert is_unparsed_area_code("Boende GK-02") is True


@pytest.mark.parametrize(
    ("label", "expected"),
    [("0800 - 1200", (8, 12)), ("1200 - 1600", (12, 16)), ("1800 - 2200", (18, 22))],
)
def test_parse_tid_accepts_the_three_real_windows(label: str, expected: tuple[int, int]) -> None:
    assert parse_tid(label) == expected


@pytest.mark.parametrize("label", ["", "8-12", "0800 - 0800", "0800-1230", "0800 till 1200"])
def test_parse_tid_rejects_junk(label: str) -> None:
    with pytest.raises(RuleError):
        parse_tid(label)


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        (1, "1:a"),
        (2, "2:a"),
        (3, "3:e"),
        (4, "4:e"),
        (11, "11:e"),
        (12, "12:e"),
        (13, "13:e"),
        (21, "21:a"),
        (22, "22:a"),
        (23, "23:e"),
        (30, "30:e"),
    ],
)
def test_swedish_ordinals(number: int, expected: str) -> None:
    assert ordinal_sv(number) == expected


def test_ban_active_is_half_open_on_the_start_and_closed_at_the_end() -> None:
    assert ban_active(13, 8, 12, _at("2026-12-13 08:00")) is True
    assert ban_active(13, 8, 12, _at("2026-12-13 11:59")) is True
    assert ban_active(13, 8, 12, _at("2026-12-13 12:00")) is False
    assert ban_active(13, 8, 12, _at("2026-12-13 07:59")) is False
    assert ban_active(13, 8, 12, _at("2026-12-14 09:00")) is False


def test_next_ban_start_this_month_and_next_month() -> None:
    now = _at("2026-12-12 16:30")
    assert next_ban_start(13, 8, now) == _at("2026-12-13 08:00")
    assert next_ban_start(7, 8, now) == _at("2027-01-07 08:00")


def test_next_ban_start_is_strictly_after_now() -> None:
    now = _at("2026-12-13 08:00")
    assert next_ban_start(13, 8, now) == _at("2027-01-13 08:00")


def test_day_30_skips_february() -> None:
    assert next_ban_start(30, 8, _at("2027-02-01 10:00")) == _at("2027-03-30 08:00")


def test_next_ban_start_keeps_the_zone_across_dst() -> None:
    # Swedish DST starts 2027-03-28 at 02:00.
    assert next_ban_start(28, 8, _at("2027-03-27 22:00")) == _at("2027-03-28 08:00")


def test_day_of_month_outside_a_month_is_rejected() -> None:
    with pytest.raises(RuleError):
        next_ban_start(32, 8, _at("2026-12-12 16:30"))


def test_days_until_counts_calendar_days() -> None:
    assert days_until(_at("2026-12-13 08:00"), _at("2026-12-12 16:30")) == 1
    assert days_until(_at("2026-12-12 23:00"), _at("2026-12-12 16:30")) == 0
    assert days_until(_at("2026-12-01 08:00"), _at("2026-12-12 16:30")) == 0


def test_labels_read_like_swedish() -> None:
    assert rule_label(13, 8, 12) == "Miljöparkering 13:e, 08–12"
    assert rule_sentence(13, 8, 12).startswith("Parkering förbjuden klockan 08.00–12.00 den 13:e")


def test_parse_bans_reads_the_single_ban_sentence() -> None:
    bans, warning = parse_bans_from_text(
        "Parkering  förbjuden  klockan 12.00 - 16.00  den 7:e i månaden.",
        fallback=Ban(7, 12, 16),
    )
    assert bans == (Ban(7, 12, 16),)
    assert warning is None


def test_parse_bans_handles_the_reversed_word_order() -> None:
    bans, warning = parse_bans_from_text(
        "Parkering  förbjuden  den 11:e i månaden klockan 12.00 - 16.00.",
        fallback=Ban(11, 12, 16),
    )
    assert bans == (Ban(11, 12, 16),)
    assert warning is None


def test_parse_bans_reads_both_sides_of_the_two_ban_sentence() -> None:
    """The real gid 3929400 sentence: two bans, only the first in the columns."""
    bans, warning = parse_bans_from_text(
        "Parkering förbjuden klockan 12.00 - 16.00 den 11:e i månaden på den södra sidan "
        "markerade sträckan klockan 12.00 - 16.00 den 12:e i månaden på den norra sidan.",
        fallback=Ban(11, 12, 16),
    )
    assert bans == (Ban(11, 12, 16), Ban(12, 12, 16))
    assert warning is None


def test_parse_bans_falls_back_to_the_columns_and_says_so() -> None:
    bans, warning = parse_bans_from_text("Parkering förbjuden på tisdagar.", fallback=Ban(4, 8, 12))
    assert bans == (Ban(4, 8, 12),)
    assert warning is None  # no window in the text at all: the columns are all we have

    bans, warning = parse_bans_from_text(
        "Parkering förbjuden klockan 08.00 - 12.00 den 4:e och den 5:e i månaden.",
        fallback=Ban(4, 8, 12),
    )
    assert bans == (Ban(4, 8, 12),)
    assert warning is not None and "2 day(s)" in warning


def test_parse_bans_reports_a_sentence_with_no_day_of_month() -> None:
    """Four real rows are weekday rules, not monthly bans: they must not drive a deadline."""
    bans, warning = parse_bans_from_text(
        "Parkering  förbjuden  vardag före sön-  helgdag klockan 08.00 - 15.00",
        fallback=Ban(8, 8, 12),
    )
    assert bans == ()
    assert warning is not None and "no day of the month" in warning


def test_parse_bans_accepts_a_day_without_the_leading_den() -> None:
    """gid 3929859 really spells it "30:e i månaden"."""
    bans, warning = parse_bans_from_text(
        "Parkering  förbjuden klockan 08.00 - 12.00  30:e i månaden.",
        fallback=Ban(30, 8, 12),
    )
    assert bans == (Ban(30, 8, 12),)
    assert warning is None


def test_parse_bans_reports_a_disagreement_with_the_columns() -> None:
    bans, warning = parse_bans_from_text(
        "Parkering förbjuden klockan 12.00 - 16.00 den 7:e i månaden.",
        fallback=Ban(8, 12, 16),
    )
    assert bans == (Ban(7, 12, 16),)
    assert warning is not None and "using the text" in warning
