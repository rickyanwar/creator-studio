from phone_runner.config import get_mobilerun_gateway_url, get_mobilerun_model


def test_get_mobilerun_model_defaults_on_unset_empty_or_whitespace(monkeypatch):
    monkeypatch.delenv("MOBILERUN_MODEL", raising=False)
    assert get_mobilerun_model() == "cx/gpt-6.2-sol"

    monkeypatch.setenv("MOBILERUN_MODEL", "")
    assert get_mobilerun_model() == "cx/gpt-6.2-sol"

    monkeypatch.setenv("MOBILERUN_MODEL", "   ")
    assert get_mobilerun_model() == "cx/gpt-6.2-sol"

    monkeypatch.setenv("MOBILERUN_MODEL", "  custom/model  ")
    assert get_mobilerun_model() == "custom/model"


def test_get_mobilerun_gateway_url_defaults_on_unset_empty_or_whitespace(monkeypatch):
    monkeypatch.delenv("MOBILERUN_API_BASE", raising=False)
    monkeypatch.delenv("MOBILERUN_GATEWAY_URL", raising=False)
    assert get_mobilerun_gateway_url() == "http://172.17.0.1:8097/v1"

    monkeypatch.setenv("MOBILERUN_GATEWAY_URL", "")
    assert get_mobilerun_gateway_url() == "http://172.17.0.1:8097/v1"

    monkeypatch.setenv("MOBILERUN_GATEWAY_URL", "   ")
    assert get_mobilerun_gateway_url() == "http://172.17.0.1:8097/v1"

    monkeypatch.setenv("MOBILERUN_GATEWAY_URL", "  http://10.0.0.1:8097/v1  ")
    assert get_mobilerun_gateway_url() == "http://10.0.0.1:8097/v1"
