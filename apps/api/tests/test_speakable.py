import time

import pytest
from app.routers.chat_media import _speakable


@pytest.mark.parametrize(("text", "spoken"), [
    ("The user_id field in **api_key** is _empty_.", "The user_id field in api_key is empty."),
    ("__Two words__ and `max__retries`", "Two words and max__retries"),
    ("_See user_id_, then *_both_*", "See user_id, then both"),
    ("See [docs](http://a)", "See docs"),
    ("Before\n```py\nuser_id = 1\n```\nafter", "Before after"),
    ("The API is written in C# and F#.", "The API is written in C# and F#."),
    ("Open ports > 1024 and a > b.", "Open ports > 1024 and a > b."),
    ("#123 is fixed.", "#123 is fixed."),
    ("# Heading\n## Subheading\nBody", "Heading Subheading Body"),
    ("# Heading ##\n## C#\n# foo #bar\n###", "Heading C# foo #bar"),
    ("> Quoted line\n> > Nested quote\n> # Quoted heading\nRegular line", "Quoted line Nested quote Quoted heading Regular line"),
    ("| Name | Value |\n| --- | :---: |\n| a | 1 |\n| b | 2 |", "Name Value a 1 b 2"),
    ("| Name | Value |\r\n| --- | :---: |\r\n| a | 1 |\r\n", "Name Value a 1"),
    ("| a | b |\n|---|---|", "a b"),
    ("a | b\n---|---\n1 | 2", "a b 1 2"),
    ("| a | b\n| --- | ---\n| 1 | 2", "a b 1 2"),
    ("a | b\n--- | --- |\n1 | 2", "a b 1 2"),
    ("| Col |\n|---|\n| Val |", "Col Val"),
    ("| a | b |\n| --- | --- |\n| 1 | 2 |", "a b 1 2"),
    ("- # Heading\n- > Quote", "- Heading - Quote"),
    ("1. # First\n2) > Second\n* C#\n+ a > b", "1. First 2) Second C# + a > b"),
    ("- C#\n- a > b", "- C# - a > b"),
    ("> - # Nested heading\n> - > Nested quote", "- Nested heading - Nested quote"),
    ("- |---|\nItem", "Item"),
    ("||", ""),
])
def test_markdown_is_removed_and_names_are_kept(text, spoken):
    assert _speakable(text) == spoken


@pytest.mark.parametrize("line", ["# a{}b", "{}x|", "-{}x|"])
def test_long_runs_of_spaces_are_cleaned_quickly(line):
    started = time.perf_counter()
    _speakable(line.format(" " * 30_000))
    assert time.perf_counter() - started < 2
