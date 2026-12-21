import pytest

from conftest import ROOT
from jobmon import filters as F
from jobmon.config import load_rules

RULES = load_rules(ROOT / "rules.yml")


def sp(text):
    return F.detect_sponsorship(text, RULES)


@pytest.mark.parametrize("text,label,action", [
    ("We welcome H-1B transfers and will sponsor visas.", F.H1B_TRANSFER, "High priority"),
    ("We accept H-1B transfer candidates for this role.", F.H1B_TRANSFER, "High priority"),
    ("We are happy to sponsor and welcome candidates on H-1B.", F.H1B_TRANSFER, "High priority"),
    ("Visa sponsorship is available for qualified candidates.", F.AVAILABLE, "Verify (confirm H-1B transfer)"),
    ("We offer visa sponsorship for eligible hires.", F.AVAILABLE, "Verify (confirm H-1B transfer)"),
    ("Great benefits and a fun team.", F.NOT_MENTIONED, "Consider applying"),
    ("Sponsorship may be available for exceptional candidates.", F.AMBIGUOUS, "Manual review"),
    ("Visa sponsorship is considered on a case-by-case basis.", F.AMBIGUOUS, "Manual review"),
    ("We are unable to sponsor work visas for this role.", F.NO_SPONSOR, "Low priority"),
    ("Must be a U.S. citizen to be considered.", F.CITIZEN_ONLY, "Review eligibility"),
    ("Active Secret clearance required.", F.CITIZEN_ONLY, "Review eligibility"),
])
def test_every_category_and_its_action(text, label, action):
    r = sp(text)
    assert (r.label, r.action) == (label, action)


@pytest.mark.parametrize("text", [None, "", "   \n "])
def test_missing_description_is_unavailable_never_not_mentioned(text):
    r = sp(text)
    assert r.label == F.UNAVAILABLE and r.action == "Verify manually" and "could not be loaded" in r.note


@pytest.mark.parametrize("text", [
    "We do not accept H-1B transfers.",
    "We cannot support visa transfers for this role.",
    "H-1B transfers are not accepted for this position.",
])
def test_a_negated_transfer_never_reads_as_support(text):
    assert sp(text).label != F.H1B_TRANSFER
    assert sp(text).label in (F.NO_SPONSOR, F.AMBIGUOUS)


def test_conflicting_statements_are_ambiguous_and_show_both_sentences():
    r = sp("We sponsor visas for some roles. This role is unable to sponsor.")
    assert r.label == F.AMBIGUOUS and r.action == "Manual review"
    assert "unable to sponsor" in r.note and "We sponsor visas" in r.note


def test_citizen_and_no_sponsorship_together():
    r = sp("We cannot sponsor visas. US citizenship is required.")
    assert r.label == "No sponsorship + US citizen / PR only" and r.rank == 3 and r.action == "Low priority"


def test_exclusion_rule_covers_combined_labels_but_never_ambiguous_or_unavailable():
    r = load_rules(ROOT / "rules.yml")
    assert r.sponsor_exclude == {"No sponsorship", "US citizen / PR only"}
    assert F.sponsorship_excluded(sp("We cannot sponsor visas. US citizenship is required."), r)
    assert F.sponsorship_excluded(sp("We are unable to sponsor."), r)
    for text in ("Sponsorship may be available for exceptional candidates.", None, "Nothing about visas here."):
        assert not F.sponsorship_excluded(sp(text), r)


@pytest.mark.parametrize("text,label", [
    ("We offer sponsorship; relocation is not provided.", F.AVAILABLE),
    ("We do not offer relocation, but visa sponsorship is available.", F.AVAILABLE),
    ("Hybrid role, no remote work. Visa sponsorship is available for the right candidate.", F.AVAILABLE),
    ("Sponsorship is not available for this role.", F.NO_SPONSOR),
    ("Visa sponsorship is unavailable.", F.NO_SPONSOR),
    ("Candidates must not require sponsorship now or in the future.", F.NO_SPONSOR),
    ("No visa sponsorship will be provided.", F.NO_SPONSOR),
])
def test_unrelated_negatives_in_the_same_sentence_do_not_cause_false_exclusions(text, label):
    assert sp(text).label == label
