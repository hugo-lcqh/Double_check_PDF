"""Tests for reading and parsing Vietnamese whole-dong amounts."""

import random
import unicodedata

import pytest

from pdf_checker.amount_words import MAX_AMOUNT, _parse_triplet, amount_to_words, parse_amount_words


@pytest.mark.parametrize(
    ("amount", "words"),
    [
        (0, "không"),
        (5, "năm"),
        (11, "mười một"),
        (15, "mười lăm"),
        (21, "hai mươi mốt"),
        (24, "hai mươi tư"),
        (105, "một trăm linh năm"),
        (215, "hai trăm mười lăm"),
        (1_004, "một nghìn không trăm linh bốn"),
        (1_015, "một nghìn không trăm mười lăm"),
        (1_001_000_000, "một tỷ không trăm linh một triệu"),
        (1_001_000_000_005, "một nghìn tỷ không trăm linh một tỷ không trăm linh năm"),
    ],
)
def test_format_and_parse_known_amounts(amount, words):
    assert amount_to_words(amount) == words
    assert parse_amount_words(words) == amount


@pytest.mark.parametrize(
    ("words", "amount"),
    [
        ("không đồng chẵn.", 0),
        (" MỘT\u00a0NGÀN\tKHÔNG TRĂM\r\nLẺ NĂM ĐỒNG CHẴN; ", 1_005),
        ("hai tỉ ba triệu bốn ngàn lẻ năm đồng", 2_003_004_005),
        ("một triệu không trăm linh hai đồng", 1_000_002),
        ("một triệu linh hai đồng", 1_000_002),
        ("một triệu lẻ hai đồng", 1_000_002),
        ("một ngàn tỉ hai tỷ", 1_002_000_000_000),
        ("một triệu một nghìn lẻ năm", 1_001_005),
        ("một triệu lẻ hai nghìn", 1_002_000),
        ("mười tư đồng", 14),
        ("hai mươi bốn đồng!", 24),
        ("hai mươi một đồng", 21),
        ("hai mươi năm đồng", 25),
    ],
)
def test_parse_variants(words, amount):
    assert parse_amount_words(words) == amount
    assert parse_amount_words(unicodedata.normalize("NFD", words)) == amount


def test_round_trip_all_triplets_and_sampled_amounts():
    rng = random.Random(0)
    assert MAX_AMOUNT == 999_999_999_999_999
    assert parse_amount_words(amount_to_words(MAX_AMOUNT)) == MAX_AMOUNT
    for position in range(5):
        for group in range(1, 1_000):
            value = group * 1_000**position
            assert parse_amount_words(amount_to_words(value)) == value
    for _ in range(1_000):
        value = rng.randrange(MAX_AMOUNT + 1)
        assert parse_amount_words(amount_to_words(value)) == value


@pytest.mark.parametrize(
    "words",
    [
        "",
        "đồng chẵn",
        "số tiền một đồng",
        "một đồng chẵn tiếp theo",
        "một đồng. hai đồng",
        "một chẵn",
        "một chẵn đồng",
        "một đồng đồng",
        "một\u200b triệu",
        "âm một đồng",
        "−một đồng",
        "một phẩy năm đồng",
        "một, năm đồng",
        "một đồng năm xu",
        "một 5 đồng",
        "lăm đồng",
        "mốt đồng",
        "tư đồng",
        "linh năm đồng",
        "mươi năm đồng",
        "mười mốt đồng",
        "một mươi đồng",
        "hai mười đồng",
        "mười không đồng",
        "một trăm năm đồng",
        "một trăm lẻ mười đồng",
        "một trăm lẻ đồng",
        "một trăm lẻ lăm đồng",
        "không trăm linh một đồng",
        "nghìn đồng",
        "không nghìn đồng",
        "một nghìn không đồng",
        "một triệu nghìn đồng",
        "một tỷ triệu đồng",
        "một triệu hai triệu đồng",
        "một triệu hai đồng",
        "một tỷ hai đồng",
        "bốn ngàn năm đồng",
        "hai tỉ ba triệu bốn ngàn năm đồng",
        "một triệu hai",
        "một nghìn hai triệu đồng",
        "một tỷ hai nghìn tỷ đồng",
        "một triệu tỷ đồng",
        "một " + " " * 10_000 + "đồng",
    ],
)
def test_parse_rejects_invalid_or_oversized_phrases(words):
    assert parse_amount_words(words) is None


def test_parse_rejects_non_text_input():
    assert parse_amount_words(None) is None


def test_parse_triplet_rejects_bare_unit_after_scale_unless_before_scale():
    assert _parse_triplet(["hai"], after_scale=False) == 2
    assert _parse_triplet(["hai"], after_scale=True) is None
    assert _parse_triplet(["hai"], after_scale=True, before_scale=True) == 2
    assert _parse_triplet(["linh", "hai"], after_scale=True) == 2
    assert _parse_triplet(["không", "trăm", "lẻ", "hai"], after_scale=True) == 2


@pytest.mark.parametrize("amount", [-1, 1_000_000_000_000_000])
def test_format_rejects_integers_outside_the_domain(amount):
    with pytest.raises(ValueError):
        amount_to_words(amount)


@pytest.mark.parametrize("amount", [True, 1.0, 1.5, "1"])
def test_format_rejects_non_integer_types(amount):
    with pytest.raises(TypeError):
        amount_to_words(amount)
