"""Shared parsing and formatting helpers.

Money rule: CSV/JSON rupees are parsed with Decimal and stored as integer paise
(1 rupee = 100 paise) so additions and comparisons never use binary floats.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_EVEN

# Each input file uses explicit formats; Tally mixes D-Mon-YY and YYYY-MM-DD.
# Primary format first per source; ISO / month-name fallbacks are unambiguous (never DD/MM vs MM/DD).
SAP_DATE_FORMATS = (
    ("%d.%m.%Y", "DD.MM.YYYY"), ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%d-%b-%y", "D-Mon-YY"), ("%d-%b-%Y", "DD-Mon-YYYY"),
)
TALLY_DATE_FORMATS = (
    ("%d-%b-%y", "D-Mon-YY"), ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%d-%b-%Y", "DD-Mon-YYYY"), ("%d.%m.%Y", "DD.MM.YYYY"),
)
BANK_DATE_FORMATS = (
    ("%d/%m/%Y", "DD/MM/YYYY"), ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%d-%b-%y", "D-Mon-YY"), ("%d-%b-%Y", "DD-Mon-YYYY"),
)
ALL_DATE_FORMATS = SAP_DATE_FORMATS + TALLY_DATE_FORMATS + BANK_DATE_FORMATS

INDIAN_AMOUNT_RE = re.compile(r"^(?:\d{1,2}(?:,\d{2})*,\d{3}|\d{1,3})\.\d{2}$")
PLAIN_AMOUNT_RE = re.compile(r"^\d+\.\d{2}$")

RUPEE_PAISE = 100
ROUNDING_TOLERANCE_PAISE = 100  # Rs 1 covers half-up vs half-even TDS rounding


class DataError(ValueError):
    """Raised when a source value cannot be parsed without guessing."""


def parse_date(raw: str, formats=ALL_DATE_FORMATS, where: str = "") -> tuple[date, str]:
    """Return (date, format_name). Never guesses day/month order."""
    text = (raw or "").strip()
    # Some Tally exports write 4-Sep-26 as 4-Sept-26; strptime %b only accepts Sep.
    text = re.sub(r"^(\d{1,2}-)Sept(-\d{2,4})$", r"\1Sep\2", text, flags=re.IGNORECASE)
    for fmt, label in formats:
        # Guard length/pattern so e.g. 01/07/2026 is never read as %d.%m.%Y.
        if fmt == "%d.%m.%Y" and not re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", text):
            continue
        if fmt == "%d-%b-%y" and not re.fullmatch(r"\d{1,2}-[A-Za-z]{3}-\d{2}", text):
            continue
        if fmt == "%d-%b-%Y" and not re.fullmatch(r"\d{1,2}-[A-Za-z]{3}-\d{4}", text):
            continue
        if fmt == "%Y-%m-%d" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            continue
        if fmt == "%d/%m/%Y" and not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", text):
            continue
        try:
            return datetime.strptime(text, fmt).date(), label
        except ValueError as exc:
            raise DataError(f"Invalid calendar date {raw!r} at {where}") from exc
    raise DataError(f"Unrecognised date format {raw!r} at {where}")


def rupees_to_paise(raw: str, *, indian: bool = False, where: str = "") -> int:
    """Parse a positive/plain 2-decimal rupee string into integer paise."""
    text = (raw or "").strip()
    pattern = INDIAN_AMOUNT_RE if indian else PLAIN_AMOUNT_RE
    if not pattern.fullmatch(text):
        kind = "Indian-grouped" if indian else "plain 2-decimal"
        raise DataError(f"Expected {kind} amount, got {raw!r} at {where}")
    value = Decimal(text.replace(",", ""))
    return int((value * RUPEE_PAISE).to_integral_exact())


def json_rupees_to_paise(value, where: str = "") -> int:
    text = str(value).strip()
    if "," in text:
        if not INDIAN_AMOUNT_RE.fullmatch(text):
            raise DataError(f"Bad Indian-grouped number {value!r} at {where}")
        text = text.replace(",", "")
    dec = Decimal(text)
    paise = dec * RUPEE_PAISE
    if paise != paise.to_integral_value():
        raise DataError(f"More than 2 decimals in {value!r} at {where}")
    return int(paise)


def paise_to_rupees_float(paise: int) -> float:
    """2-decimal number for JSON output (e.g. 4963229900 -> 49632299.0)."""
    return float((Decimal(paise) / RUPEE_PAISE).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def paise_to_str(paise: int) -> str:
    sign = "-" if paise < 0 else ""
    paise = abs(int(paise))
    return f"{sign}{paise // 100}.{paise % 100:02d}"


def format_indian(paise: int) -> str:
    """Format paise with Indian digit grouping: 161194426 -> '16,11,944.26'."""
    sign = "-" if paise < 0 else ""
    paise = abs(int(paise))
    rupees, frac = divmod(paise, 100)
    digits = str(rupees)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join(groups) + "," + tail
    return f"{sign}{digits}.{frac:02d}"


def format_signed_indian(paise: int) -> str:
    """Signed Indian-grouped string: +1,92,222.54 / -590.00 / 0.00 (never '--')."""
    return ("+" if paise > 0 else "") + format_indian(paise)


def tds_paise(net_paise: int, rate: Decimal) -> int:
    """TDS withheld on NET (before GST), rounded half-even to the whole rupee.

    Note: Decimal('1E+2') has exponent +2 (hundreds of paise = whole rupees);
    Decimal('100') has exponent 0 and would round to whole paise instead.
    """
    raw_paise = Decimal(net_paise) * rate
    return int(raw_paise.quantize(Decimal("1E+2"), rounding=ROUND_HALF_EVEN))


def expected_cash_paise(net_paise: int, gross_paise: int, rate: Decimal) -> int:
    return gross_paise - tds_paise(net_paise, rate)


def month_key(d: date | str) -> str:
    return d.isoformat()[:7] if isinstance(d, date) else d[:7]


def month_end(month: str) -> date:
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, mon + 1, 1)
    return date.fromordinal(nxt.toordinal() - 1)


def month_start(month: str) -> date:
    return date(int(month[:4]), int(month[5:7]), 1)


def add_months(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    idx = year * 12 + (mon - 1) + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def norm_text(text: str) -> str:
    """Uppercase alphanumeric token string with '&' -> AND."""
    text = (text or "").upper().replace("&", " AND ")
    return " ".join(re.findall(r"[A-Z0-9]+", text))
