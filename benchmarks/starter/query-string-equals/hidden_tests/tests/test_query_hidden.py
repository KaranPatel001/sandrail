from urlkit import parse_query


def test_value_with_equals():
    assert parse_query("sig=abc==&next=/home") == {"sig": ["abc=="], "next": ["/home"]}


def test_value_with_inner_equals():
    assert parse_query("expr=a=b") == {"expr": ["a=b"]}


def test_plus_and_percent():
    assert parse_query("q=hello+world%21") == {"q": ["hello world!"]}


def test_repeated_and_bare_keys():
    assert parse_query("tag=a&tag=b&flag") == {"tag": ["a", "b"], "flag": [""]}


def test_keys_are_decoded_too():
    assert parse_query("full+name=x") == {"full name": ["x"]}


def test_encoded_equals_is_not_a_separator():
    assert parse_query("a%3Db=c") == {"a=b": ["c"]}


def test_empty_pairs_skipped():
    assert parse_query("") == {}
    assert parse_query("a=1&&b=2&") == {"a": ["1"], "b": ["2"]}
