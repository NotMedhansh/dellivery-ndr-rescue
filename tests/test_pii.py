import logging

from app import nlu_rules, pii


def test_mask_for_llm_removes_phone_pincode_email_and_address_span():
    text = "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 411021. Call 9876543210 ya a.b@mail.com"
    span = nlu_rules.parse_address(text)["span"]
    masked = pii.mask_for_llm(text, [span], ["Kavya Sharma"])
    for secret in ("302", "Shanti", "Sector 21", "SBI ATM", "411021", "9876543210", "a.b@mail.com"):
        assert secret not in masked
    assert "[ADDRESS]" in masked and "[PHONE]" in masked and "[EMAIL]" in masked


def test_mask_handles_hindi_and_tamil_digits_and_known_values():
    assert "९८७६५४३२१०" not in pii.mask_for_llm("मेरा नंबर ९८७६५४३२१० है")
    assert "[PHONE]" in pii.mask_for_llm("மொபைல் ௯௮௭௬௫௪௩௨௧௦")
    assert "Kavya" not in pii.mask_for_llm("this is Kavya Sharma speaking", known_values=["Kavya Sharma"])
    assert "+91 98765 43210" not in pii.mask_for_llm("call +91 98765 43210")


def test_log_filter_scrubs_numbers(caplog):
    logger = logging.getLogger("pii-test")
    logger.addFilter(pii.RedactFilter())
    with caplog.at_level(logging.INFO):
        logger.info("customer %s lives at pin %s", "9876543210", "560038")
    assert "9876543210" not in caplog.text and "560038" not in caplog.text


def test_console_masks():
    assert pii.mask_phone("9167021521") == "XXXXXX1521"
    assert pii.mask_name("Kavya Sharma") == "K*** S***"
    assert pii.phone_hash("+91 91670 21521") == pii.phone_hash("9167021521")
    assert pii.phone_hash("9167021521", "tenantA") != pii.phone_hash("9167021521", "tenantB")
