"""Read and parse Vietnamese amounts in whole đồng."""

from __future__ import annotations

import unicodedata

MAX_AMOUNT = 999_999_999_999_999
_MAX_PHRASE_CHARS = 512
_DIGIT_WORDS = ("không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín")
_DIGITS = {word: digit for digit, word in enumerate(_DIGIT_WORDS)}
_COUNTING_DIGITS = {word: digit for word, digit in _DIGITS.items() if digit}
_TENS_UNITS = {**_COUNTING_DIGITS, "mốt": 1, "tư": 4, "lăm": 5}
_SCALES = ("", "nghìn", "triệu", "tỷ", "nghìn tỷ")
_SCALE_RANK = {word: rank for rank, word in enumerate(_SCALES) if rank}
_SCALE_ALIASES = {"ngàn": "nghìn", "tỉ": "tỷ"}


def _read_triplet(value: int, *, pad_hundreds: bool) -> list[str]:
    hundreds, remainder = divmod(value, 100)
    tens, units = divmod(remainder, 10)
    words = []
    if hundreds or pad_hundreds:
        words.extend((_DIGIT_WORDS[hundreds], "trăm"))

    if tens >= 2:
        words.extend((_DIGIT_WORDS[tens], "mươi"))
    elif tens == 1:
        words.append("mười")
    elif words and units:
        words.append("linh")

    if tens >= 2 and units == 1:
        words.append("mốt")
    elif tens >= 2 and units == 4:
        words.append("tư")
    elif tens and units == 5:
        words.append("lăm")
    elif units:
        words.append(_DIGIT_WORDS[units])
    return words


def amount_to_words(amount: int) -> str:
    """Read an integer from 0 through MAX_AMOUNT, without a currency suffix."""
    if not isinstance(amount, int) or isinstance(amount, bool):
        raise TypeError("amount must be an integer")
    if not 0 <= amount <= MAX_AMOUNT:
        raise ValueError(f"amount must be between 0 and {MAX_AMOUNT}")
    if amount == 0:
        return "không"

    words = []
    for rank in reversed(range(len(_SCALES))):
        group, amount = divmod(amount, 1_000**rank)
        if group:
            words.extend(_read_triplet(group, pad_hundreds=bool(words)))
            if rank:
                words.append(_SCALES[rank])
    return " ".join(words)


def _parse_triplet(words: list[str], *, after_scale: bool, before_scale: bool = False) -> int | None:
    has_hundreds = len(words) >= 2 and words[1] == "trăm"
    hundreds = 0
    if has_hundreds:
        digit = _DIGITS.get(words[0])
        if digit is None or (digit == 0 and not after_scale):
            return None
        hundreds = digit * 100
        words = words[2:]
    if not words:
        return hundreds or None

    if words[0] in {"linh", "lẻ"}:
        if len(words) != 2 or not (has_hundreds or after_scale):
            return None
        units = _COUNTING_DIGITS.get(words[1])
        return hundreds + units if units is not None else None

    if words[0] == "mười":
        tens = 1
        words = words[1:]
    elif len(words) >= 2 and words[1] == "mươi":
        tens = _DIGITS.get(words[0], 0)
        if tens < 2:
            return None
        words = words[2:]
    elif len(words) == 1 and not has_hundreds and (before_scale or not after_scale):
        return _COUNTING_DIGITS.get(words[0])
    else:
        return None

    if not words:
        return hundreds + tens * 10
    if len(words) != 1 or (tens == 1 and words[0] == "mốt"):
        return None
    units = _TENS_UNITS.get(words[0])
    return hundreds + tens * 10 + units if units is not None else None


def parse_amount_words(text: str) -> int | None:
    """Parse a complete phrase with optional đồng/đồng chẵn and final punctuation.

    Return None for invalid phrases or input longer than 512 characters.
    """
    if not isinstance(text, str) or len(text) > _MAX_PHRASE_CHARS:
        return None
    words = unicodedata.normalize("NFC", text).lower().strip().rstrip(".,;:!?…").split()
    if words[-2:] == ["đồng", "chẵn"]:
        words = words[:-2]
    elif words[-1:] == ["đồng"]:
        words = words[:-1]
    if words == ["không"]:
        return 0

    words = [_SCALE_ALIASES.get(word, word) for word in words]
    total = 0
    previous_rank = len(_SCALES)
    start = index = 0
    while index < len(words):
        scale = words[index]
        width = 1
        # Adjacent scale words form one unit only in nghìn tỷ (10**12).
        if scale == "nghìn" and words[index + 1 : index + 2] == ["tỷ"]:
            scale = "nghìn tỷ"
            width = 2
        rank = _SCALE_RANK.get(scale)
        if rank is None:
            index += 1
            continue
        group = _parse_triplet(words[start:index], after_scale=total > 0, before_scale=True)
        if group is None or rank >= previous_rank:
            return None
        total += group * 1_000**rank
        previous_rank = rank
        index += width
        start = index

    if start == len(words):
        return total or None
    group = _parse_triplet(words[start:], after_scale=total > 0)
    return total + group if group is not None else None
