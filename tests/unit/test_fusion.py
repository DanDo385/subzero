"""One fusion rule: positions combine, scores never mix."""

from __future__ import annotations

from subzero.retrieval.fusion import RRF_K, keyword_page_confidence, rrf


def test_rrf_rewards_presence_in_both_arms() -> None:
    fused = rrf([["a", "b"], ["b", "c"]])
    assert fused["b"] > fused["a"] > fused["c"]
    assert fused["b"] == 1 / (RRF_K + 1) + 1 / (RRF_K + 2)


def test_rrf_first_position_beats_second() -> None:
    fused = rrf([["a", "b"]])
    assert fused["a"] == 1 / (RRF_K + 1)
    assert fused["b"] == 1 / (RRF_K + 2)


def test_rrf_empty_arms_fuse_to_nothing() -> None:
    assert rrf([[], []]) == {}


def test_confidence_is_ok_without_terms_or_with_a_full_match() -> None:
    assert (
        keyword_page_confidence(wanted=0, best_coverage=0, exact_hit=False, phrase_hit=False)
        == "ok"
    )
    assert (
        keyword_page_confidence(wanted=3, best_coverage=3, exact_hit=False, phrase_hit=False)
        == "ok"
    )
    assert (
        keyword_page_confidence(wanted=3, best_coverage=1, exact_hit=True, phrase_hit=False) == "ok"
    )
    assert (
        keyword_page_confidence(wanted=3, best_coverage=1, exact_hit=False, phrase_hit=True) == "ok"
    )


def test_confidence_is_low_when_nothing_matched_every_term() -> None:
    assert (
        keyword_page_confidence(wanted=3, best_coverage=2, exact_hit=False, phrase_hit=False)
        == "low"
    )
