from app.safety import enforce_no_promise_output, is_stop_opt_out, mask_phone_display, mask_pii


def test_pii_masking():
    masked = mask_pii("Rohan: call 9876543210 or mail a@b.com", {"customer_name": "Rohan"})
    assert "9876543210" not in masked
    assert "a@b.com" not in masked
    assert "[NAME_1]" in masked
    assert mask_phone_display("9876543210") == "XXXXXX3210"



def test_stop_guardrail_avoids_bus_stop():
    assert is_stop_opt_out("STOP") is True
    assert is_stop_opt_out("near bus stop") is False


def test_no_promise_guardrail():
    out = enforce_no_promise_output("We will give you a discount", "en")
    assert "cannot offer discounts" in out.lower()
