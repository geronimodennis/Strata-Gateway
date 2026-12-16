"""Stable public ID scheme: reversible escaping, no collisions."""
from gateway.ids import IdError, public_id, split_public_id


def test_plain_roundtrip():
    pid = public_id("local", "qwen4-iq3-s")
    assert pid == "local--qwen4-iq3-s"
    assert split_public_id(pid) == ("local", "qwen4-iq3-s")


def test_hyphen_runs_are_escaped_and_recover():
    for name, model in [("a--b", "c"), ("a", "b--c"), ("a--b", "c--d"),
                        ("-leading", "x"), ("x-", "y"), ("a-", "-b")]:
        pid = public_id(name, model)
        assert split_public_id(pid) == (name, model), pid


def test_percent_and_unicode_roundtrip():
    for name, model in [("srv%20", "mod%el"), ("serv", "mo del"), ("日本", "modelé")]:
        pid = public_id(name, model)
        assert split_public_id(pid) == (name, model), pid


def test_idempotent_double_escape():
    # A part that literally contains "%2D" must survive too.
    name, model = "a%2Db", "c"
    assert split_public_id(public_id(name, model)) == (name, model)


def test_injective_across_pair_shapes():
    pairs = [("a-", "-b"), ("a", "-b-"), ("a--", "-b"), ("a", "--b"), ("a- -", "-b")]
    ids = [public_id(n, m) for n, m in pairs]
    assert len(set(ids)) == len(ids)


def test_malformed_ids_rejected():
    for bad in ["nosep", "a--", "--b", "", 42, None, "a--b--c"]:
        try:
            split_public_id(bad)
        except IdError:
            continue
        raise AssertionError(f"{bad!r} should raise IdError")


def test_invalid_escape_rejected():
    try:
        split_public_id("a--%2Zb")  # %2Z is not hex
    except IdError:
        return
    raise AssertionError("invalid escape should raise")
