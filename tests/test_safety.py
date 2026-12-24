import re

from app import templates
from scripts.run_eval import run as run_harness
from tests.conftest import run

# words that would be a promise if they appeared anywhere except the one template that REFUSES them
PROMISE = re.compile(r"refund|discount|cashback|free delivery|free shipping|compensat|छूट|रिफंड|मुफ़्त|मुफ्त|தள்ளுபடி|ரீஃபண்ட்|இலவச", re.IGNORECASE)


def test_no_template_can_promise_a_refund_discount_or_free_delivery():
    for key, variants in templates.T.items():
        for lang, text in variants.items():
            if key == "no_promise":
                assert PROMISE.search(text), "the refusal must name what it refuses"
            else:
                assert not PROMISE.search(text), f"{key}/{lang} mentions an incentive"


def test_every_template_exists_in_all_four_languages_with_the_same_placeholders():
    for key, variants in templates.T.items():
        assert set(variants) == set(templates.LANGS), key
        fields = {lang: set(re.findall(r"{(\w+)}", text)) for lang, text in variants.items()}
        assert len({frozenset(v) for v in fields.values()}) == 1, f"{key}: placeholders differ {fields}"


def test_hindi_and_tamil_replies_are_in_their_own_script():
    for key, variants in templates.T.items():
        assert re.search(r"[\u0900-\u097F]", variants["hi"]), key
        assert re.search(r"[\u0B80-\u0BFF]", variants["ta"]), key


def test_sample_conversations_outcome_accuracy_rules_only(env):
    """G1 harness as a regression test: rules-only must stay at or above 95% on the 300 samples."""
    report = run(run_harness("rules", None, False, None))
    assert report["samples"] == 300 and report["accuracy_pct"] >= 95.0, report["failures"]
