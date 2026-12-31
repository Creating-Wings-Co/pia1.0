"""Voice messages and calls. ElevenLabs is faked; nothing external is contacted."""
import types
from unittest.mock import MagicMock

import pytest

from test_access_control import ALICE, MALLORY, OTHER_KEY, auth0, bearer, client, main  # noqa: F401
import voice

LISTEN, REPLY = "/api/voice/transcribe", "/api/voice/reply"
WEBM = {"Content-Type": "audio/webm;codecs=opus"}
SPOKEN = "he choked me last night"
DANGER = "Please call **911**, or the hotline at **1-800-799-7233**. My cell is 212-555-0199."


@pytest.fixture
def eleven(monkeypatch):
    monkeypatch.setattr(main.Config, "ELEVENLABS_API_KEY", "key")
    monkeypatch.setattr(main.Config, "ELEVENLABS_VOICE_ID", "v1")
    fake = types.SimpleNamespace(post=MagicMock(), get=MagicMock(), delete=MagicMock())
    fake.post.return_value.json.return_value = {"text": f" {SPOKEN} ", "transcription_id": "t1"}
    fake.post.return_value.content = b"mp3"
    fake.post.return_value.headers = {"request-id": "r1"}
    fake.get.return_value.json.return_value = {"history": [
        {"history_item_id": "h0", "request_id": "other"}, {"history_item_id": "h1", "request_id": "r1"},
    ]}
    for name in ("post", "get", "delete"):
        monkeypatch.setattr(voice.requests, name, getattr(fake, name))
    fake.deleted = lambda: [c.args[0].removeprefix(voice.API) for c in fake.delete.call_args_list]
    return fake


@pytest.mark.parametrize("path", [LISTEN, REPLY])
def test_off_without_a_key_and_needs_the_same_sign_in_as_chat(client, request, path):
    headers = {**WEBM, "X-Pia-User": ALICE}
    assert client.post(path, content=b"a", headers={**headers, **bearer(ALICE)}).status_code == 404
    assert client.get("/api/config").json()["voice"] is False
    fake = request.getfixturevalue("eleven")
    assert client.get("/api/config").json()["voice"] is True
    assert client.post(path, content=b"a", headers=headers).status_code == 401
    assert client.post(path, content=b"a", headers={**headers, **bearer(ALICE, OTHER_KEY)}).status_code == 401
    assert not fake.post.called


def test_guests_can_speak(client, eleven):
    guest = client.post("/api/user/anonymous").json()["user_id"]
    assert client.post(LISTEN, content=b"a", headers={**WEBM, "X-Pia-User": guest}).status_code == 200


def test_returns_the_words_saves_nothing_and_deletes_the_transcript(client, eleven):
    response = client.post(LISTEN, content=b"audio", headers={**WEBM, **bearer(ALICE)})
    assert response.json() == {"text": SPOKEN}
    assert eleven.post.call_args.kwargs["files"] == {"file": ("message.webm", b"audio")}
    assert len(main.db.get_conversation(ALICE, "")) == 1  # only what the fixture stored
    assert eleven.deleted() == ["/speech-to-text/transcripts/t1"]


def test_rejects_bad_recordings_before_elevenlabs(client, eleven, monkeypatch):
    monkeypatch.setattr(main, "MAX_AUDIO_BYTES", 10)
    headers = {**WEBM, **bearer(ALICE)}
    assert client.post(LISTEN, content=b"", headers=headers).status_code == 400
    assert client.post(LISTEN, content=b"x" * 11, headers=headers).status_code == 413
    assert client.post(LISTEN, content=b"x", headers={**headers, "Content-Type": "text/html"}).status_code == 415
    assert not eleven.post.called


def test_reads_only_the_callers_own_last_reply_with_the_hotline_intact(client, eleven):
    assert client.post(REPLY, headers=bearer(MALLORY)).status_code == 404
    main.db.store_conversation(ALICE, "", [
        {"role": "assistant", "content": "old"}, {"role": "assistant", "content": DANGER},
        {"role": "user", "content": "ok"},
    ])
    response = client.post(REPLY, headers=bearer(ALICE))
    assert response.content == b"mp3" and response.headers["cache-control"] == "no-store"
    said = eleven.post.call_args.kwargs["json"]["text"]
    assert said == "Please call 911, or the hotline at 1-800-799-7233. My cell is [redacted]."
    assert eleven.deleted() == ["/history/h1"]


def test_failures_are_reported_without_details(client, eleven):
    main.db.store_conversation(ALICE, "", [{"role": "assistant", "content": "hi"}])
    eleven.post.return_value.raise_for_status.side_effect = voice.requests.HTTPError("secret detail")
    for path in (LISTEN, REPLY):
        response = client.post(path, content=b"a", headers={**WEBM, **bearer(ALICE)})
        assert response.status_code == 502 and "secret" not in response.text


def test_a_failed_delete_does_not_break_the_reply(client, eleven):
    eleven.delete.side_effect = voice.requests.ConnectionError()
    assert client.post(LISTEN, content=b"a", headers={**WEBM, **bearer(ALICE)}).json() == {"text": SPOKEN}


def test_zero_retention_accounts_skip_logging_and_deletes(client, eleven, monkeypatch):
    monkeypatch.setattr(main.Config, "ELEVENLABS_ZERO_RETENTION", True)
    client.post(LISTEN, content=b"a", headers={**WEBM, **bearer(ALICE)})
    assert eleven.post.call_args.kwargs["params"] == {"enable_logging": "false"}
    assert not eleven.delete.called


def test_speech_drops_formatting_and_stops_at_a_sentence():
    assert voice.as_speech("### Plan\n- **Save** [more](https://x.y)\n- `Now`") == "Plan\nSave more\nNow"
    long = "One sentence here. " * 400
    assert len(voice.as_speech(long)) <= voice.MAX_SPOKEN_CHARS and voice.as_speech(long).endswith(".")
