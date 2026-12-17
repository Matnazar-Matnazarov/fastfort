"""The three places untrusted text crosses into FastFort, fed generated input.

Each test below states a property that must hold for *every* string, not only
for the handful a person thought to write down. The hand-written cases next to
each boundary are what was imagined; these are what was not. Two real defects
were found this way before the file existed -- a redirect guard that let a tab
through and a TOTP check that refused Arabic-Indic digits -- which is the
argument for keeping it.

Hypothesis shrinks a failure to its smallest example and replays it on the next
run from its database, so a counterexample is a regression test from then on.
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from hypothesis import given, settings
from hypothesis import strategies as st

from fastfort.admin.security import safe_next_url
from fastfort.auth import totp
from fastfort.spec.query import ListQuery

FALLBACK = "/admin/"

#: Biased toward the characters an attacker reaches for, so the interesting
#: neighbourhood is searched instead of a million letters.
HOSTILE = st.text(
    alphabet=st.sampled_from(list("/\\\t\r\n :.@%?#evil.com\x00\x7f")) | st.characters(),
    max_size=40,
)


def _as_a_browser_reads_it(url: str) -> str:
    """The WHATWG parser's first two moves: strip tab and newline, `\\` is `/`."""
    for char in "\t\r\n":
        url = url.replace(char, "")
    return url.replace("\\", "/")


@settings(max_examples=600, deadline=None)
@given(HOSTILE)
def test_a_next_url_never_leaves_the_site(candidate: str) -> None:
    kept = safe_next_url(candidate, fallback=FALLBACK)
    if kept == FALLBACK:
        return
    seen = _as_a_browser_reads_it(kept.lstrip(" "))
    assert seen.startswith("/"), kept
    assert not seen.startswith("//"), kept
    parts = urlsplit(seen)
    assert not parts.scheme, kept
    assert not parts.netloc, kept


@settings(max_examples=300, deadline=None)
@given(
    st.dictionaries(
        st.sampled_from(["q", "o", "p", "page_size", "name", "name__in", "price__gte", "x__y"])
        | st.text(max_size=12),
        st.text(max_size=30),
        max_size=8,
    )
)
def test_a_query_string_only_ever_names_allowed_fields(params: dict[str, str]) -> None:
    query = ListQuery.from_params(
        params,
        sortable_fields={"name", "price"},
        filterable_fields={"name", "price"},
        page_size=25,
        max_page_size=200,
    )
    assert {sort.field for sort in query.ordering} <= {"name", "price"}
    assert {condition.field for condition in query.filters} <= {"name", "price"}
    assert 1 <= query.page_size <= 200
    assert query.page >= 1


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=24))
def test_a_typed_code_is_a_match_or_a_miss_and_never_a_crash(code: str) -> None:
    window = totp.verify(totp.new_secret(), code)
    assert window is None or isinstance(window, int)


def test_a_code_typed_in_arabic_indic_digits_is_read_as_the_same_code() -> None:
    secret = totp.new_secret()
    now = time.time()
    code = totp.code_at(secret, int(now // totp.PERIOD))
    arabic = code.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
    assert totp.verify(secret, arabic, now=now) is not None
    assert totp.normalise_code("١٢٣ ٤٥٦") == "123456"
    # A superscript is a digit to `isdigit()` and no number to anyone.
    assert totp.normalise_code("12345²") == "12345"
