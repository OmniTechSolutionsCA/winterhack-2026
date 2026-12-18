from copy import deepcopy
from dataclasses import replace

import pytest
from nacl.signing import SigningKey

from decision_card.receipt_demo import issue_receipt, sample_brief, verify_receipt


@pytest.fixture
def signed():
    signer = SigningKey.generate()
    brief = sample_brief()
    receipt = issue_receipt(
        signer, decision_id="demo-01", audience="caller-a", selected_option="B", brief=brief
    )
    return signer.verify_key, receipt, brief


def test_original_receipt_verifies(signed):
    key, receipt, brief = signed
    assert verify_receipt(key, receipt, expected_decision_id="demo-01",
                          expected_audience="caller-a", brief=brief)


def test_changed_quote_rejected(signed):
    key, receipt, brief = signed
    altered = deepcopy(brief)
    altered["options"]["B"]["total_cents"] = 125000
    assert not verify_receipt(key, receipt, expected_decision_id="demo-01",
                              expected_audience="caller-a", brief=altered)


def test_changed_choice_rejected(signed):
    key, receipt, brief = signed
    forged = replace(receipt, selected_option="A")
    assert not verify_receipt(key, forged, expected_decision_id="demo-01",
                              expected_audience="caller-a", brief=brief)


@pytest.mark.parametrize(("decision_id", "audience"), [
    ("demo-02", "caller-a"), ("demo-01", "caller-b"),
])
def test_receipt_not_valid_in_a_different_context(signed, decision_id, audience):
    key, receipt, brief = signed
    assert not verify_receipt(key, receipt, expected_decision_id=decision_id,
                              expected_audience=audience, brief=brief)


def test_unknown_signer_rejected(signed):
    _, receipt, brief = signed
    assert not verify_receipt(SigningKey.generate().verify_key, receipt,
                              expected_decision_id="demo-01",
                              expected_audience="caller-a", brief=brief)


def test_issuer_rejects_choice_not_on_brief():
    with pytest.raises(ValueError, match="not on"):
        issue_receipt(SigningKey.generate(), decision_id="demo-01",
                      audience="caller-a", selected_option="C", brief=sample_brief())
