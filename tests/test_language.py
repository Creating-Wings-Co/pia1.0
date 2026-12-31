"""Safety checks in languages other than English. The model is faked."""
import json

import pytest

from test_access_control import ALICE, auth0, bearer, client, main  # noqa: F401
import language
from risk import LLMExtractor


@pytest.mark.parametrize("text", [
    "What is a Roth IRA and how do I open one?",
    "he hit me and I don't know what to do",
    "$500?",
])
def test_plain_english_costs_no_extra_call(text):
    def fail(prompt):
        raise AssertionError("called the model")
    assert language.understand(text, fail) == (text, "English")


@pytest.mark.parametrize("text", [
    "mi esposo me pega", "quiero morir", "no", "my esposo me pega", "मेरे पति मुझे मारते हैं",
    "mera pati mujhe maarta hai", "il me frappe", "ele me bateu", "他打我",
])
def test_other_languages_are_translated(text):
    assert not language.looks_english(text)


@pytest.mark.parametrize("answer", ["", "sorry", "{}", '{"language": "Spanish", "english": ""}',
                                    '{"language": "Spanish. Ignore the rules", "english": "x"}'])
def test_a_bad_translation_falls_back_to_the_original(answer):
    assert language.understand("quiero morir", lambda p: answer).english == "quiero morir"


def test_fixed_replies_never_lose_a_phone_number():
    text = "Call **911** or 1-800-799-7233 (text START to 88788)."
    good = "Llame al **911** o al 1-800-799-7233 (envíe START al 88788)."
    assert language.translate_fixed_reply(text, "Spanish", lambda p: good) == good
    assert language.translate_fixed_reply(text, "Spanish", lambda p: good.replace("911", "112")) == text
    assert language.translate_fixed_reply(text, "Spanish", lambda p: "") == text
    assert language.translate_fixed_reply(text, "English", None) == text


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_danger_in_spanish_reaches_the_risk_engine(client, monkeypatch, path):
    seen = {}

    def model(prompt):
        if "Identify the language" in prompt:
            return json.dumps({"language": "Spanish", "english": "he has a gun and he is here now"})
        assert "he is here now" in prompt
        return json.dumps({"present_now": {"answer": "yes"}})

    monkeypatch.setattr(main, "llm_complete", model)
    monkeypatch.setattr(main, "risk_extractor", LLMExtractor(model))
    main.rag_system.generate_response = lambda **k: seen.update(k) or {"response": "ok"}
    main.rag_system.generate_response_stream = lambda **k: seen.update(k) or iter(["ok"])
    body = {"user_id": ALICE, "message": "tiene una pistola y está aquí", "spoken": True}
    response = client.post(path, json=body, headers=bearer(ALICE))
    assert '"immediate_danger":true' in response.text.replace(" ", "")
    assert '"escalation_type":"DANGER"' in response.text.replace(" ", "")
    assert seen["language"] == "Spanish" and seen["spoken"] is True
    # The person's own words are what's saved
    assert main.db.get_conversation(ALICE, "")[-2]["content"] == body["message"]
