import pytest

from onionshare_cli.mode_settings import ModeSettings
from onionshare_cli.settings import Settings
from onionshare_cli.web import Web


@pytest.fixture
def chat_web(common_obj):
    common_obj.settings = Settings(common_obj)
    web = Web(common_obj, False, ModeSettings(common_obj), "chat")
    web.app.testing = True
    return web


def join(web, username=None):
    """
    A participant opens the chat, optionally picks a username over HTTP, and
    connects to the chat room. Returns their HTTP and Socket.IO test clients.
    """
    http = web.app.test_client()
    http.get("/")
    if username is not None:
        res = http.post("/update-session-username", json={"username": username})
        assert res.get_json() == {"username": username, "success": True}
    sio = web.socketio.test_client(web.app, namespace="/chat", flask_test_client=http)
    assert sio.is_connected("/chat")
    return http, sio


def set_name_over_http(http, username):
    return http.post("/update-session-username", json={"username": username}).get_json()


def set_name_over_socketio(sio, username):
    sio.get_received("/chat")
    sio.emit("update_username", {"username": username}, namespace="/chat")
    return [m["args"][0] for m in sio.get_received("/chat")]


IMPERSONATIONS = [
    # (name already in the chat, name someone else tries to take)
    ("alice", "аlice"),  # Cyrillic "а"
    ("alice", "‮ecila"),  # right-to-left override, displays as "alice"
    ("alice", "alice​"),  # zero-width space
    ("alice", "al­ice"),  # soft hyphen
    ("alice bob", "alice  bob"),  # runs of spaces display as one
    ("alice bob", "alice bob"),  # no-break space
    ("alice", "alice"),
]


class TestChatUsernames:
    @pytest.mark.parametrize("taken,impostor", IMPERSONATIONS)
    def test_impersonation_over_http(self, chat_web, taken, impostor):
        join(chat_web, taken)
        http, _ = join(chat_web)
        own_name = chat_web.chat_mode.connected_users[1]

        assert set_name_over_http(http, impostor) == {
            "username": own_name,
            "success": False,
        }

    @pytest.mark.parametrize("taken,impostor", IMPERSONATIONS)
    def test_impersonation_over_socketio(self, chat_web, taken, impostor):
        join(chat_web, taken)
        _, sio = join(chat_web)
        users_before = list(chat_web.chat_mode.connected_users)

        messages = set_name_over_socketio(sio, impostor)
        assert messages == [{"msg": "Failed to update username."}]
        assert chat_web.chat_mode.connected_users == users_before

    @pytest.mark.parametrize(
        "username",
        [
            "José",  # stored and shown as-is, but checked as "Jos"
            "bob!",
            "<b>bob</b>",
            "bob\nsmith",
            "bob​ smith",
            "a" + "​" * 5000,  # checked as "a", but 5001 characters long
            "a" * 128,
            "",
        ],
    )
    def test_invalid_usernames_rejected(self, chat_web, username):
        http, sio = join(chat_web)
        own_name = chat_web.chat_mode.connected_users[0]

        assert set_name_over_http(http, username) == {
            "username": own_name,
            "success": False,
        }
        assert set_name_over_socketio(sio, username) == [
            {"msg": "Failed to update username."}
        ]
        assert chat_web.chat_mode.connected_users == [own_name]

    @pytest.mark.parametrize(
        "username", ["bob", "Bob Smith", "bob-smith_2", "a" * 127, "x"]
    )
    def test_valid_usernames_accepted(self, chat_web, username):
        join(chat_web, "alice")
        http, sio = join(chat_web)
        old_name = chat_web.chat_mode.connected_users[1]

        assert set_name_over_http(http, f"  {username} ") == {
            "username": username,
            "success": True,
        }
        messages = set_name_over_socketio(sio, f" {username}  ")
        assert messages[0]["old_name"] == old_name
        assert messages[0]["new_name"] == username
        assert chat_web.chat_mode.connected_users == ["alice", username]

    def test_messages_carry_the_validated_name(self, chat_web):
        _, alice = join(chat_web, "alice")
        _, impostor = join(chat_web)
        set_name_over_socketio(impostor, "аlice")
        alice.get_received("/chat")

        impostor.emit("text", {"msg": "hi"}, namespace="/chat")
        received = [m["args"][0] for m in alice.get_received("/chat")]
        assert received == [
            {"username": chat_web.chat_mode.connected_users[1], "msg": "hi"}
        ]
        assert received[0]["username"] != "аlice"

    def test_generated_usernames_are_valid(self, chat_web):
        for _ in range(20):
            _, sio = join(chat_web)
        assert len(chat_web.chat_mode.connected_users) == 20


class TestChatRequestBodyLimit:
    def test_oversized_body_rejected_before_parsing(self, chat_web):
        """
        A body larger than the cap is rejected with 413 instead of being read
        and parsed into memory. The username is never looked at.
        """
        http = chat_web.app.test_client()
        http.get("/")
        oversized = "a" * (chat_web.chat_mode.MAX_BODY_SIZE + 1)
        res = http.post(
            "/update-session-username",
            data='{"username": "%s"}' % oversized,
            content_type="application/json",
        )
        assert res.status_code == 413

    def test_body_at_cap_is_still_parsed(self, chat_web):
        """A body up to the cap is parsed normally (here the name is invalid)."""
        http = chat_web.app.test_client()
        http.get("/")
        res = http.post(
            "/update-session-username",
            json={"username": "a" * 200},
        )
        assert res.status_code == 200
        assert res.get_json()["success"] is False

    @pytest.mark.parametrize("body", [b"not json", b"[1, 2, 3]", b"null", b""])
    def test_malformed_body_does_not_error(self, chat_web, body):
        """
        A malformed or non-object body must not raise (no 400/500). It is
        treated as no username given, so the participant keeps their own name.
        """
        http = chat_web.app.test_client()
        http.get("/")
        res = http.post(
            "/update-session-username",
            data=body,
            content_type="application/json",
        )
        assert res.status_code == 200
        body_json = res.get_json()
        assert "username" in body_json and "success" in body_json

    @pytest.mark.parametrize("username", [123, ["alice"], {"a": 1}, None, True, ""])
    def test_non_string_or_empty_username_rejected(self, chat_web, username):
        """A username that isn't a non-empty string is rejected, not a 500."""
        http = chat_web.app.test_client()
        http.get("/")
        res = http.post("/update-session-username", json={"username": username})
        assert res.status_code == 200
        assert res.get_json()["success"] is False

    def test_no_session_does_not_error(self, chat_web):
        """A POST without first loading the chat page is rejected, not a 500."""
        http = chat_web.app.test_client()
        res = http.post("/update-session-username", json={})
        assert res.status_code == 200
        assert res.get_json()["success"] is False

    def test_overlong_username_rejected_without_sanitizing(self, chat_web):
        """A name that is too long is rejected before the per-character work."""

        def fail(text):
            raise AssertionError("sanitized an overlong username")

        chat_web.chat_mode.remove_unallowed_characters = fail
        assert chat_web.chat_mode.validate_username("a" * 128) is False
        assert chat_web.chat_mode.validate_username("a" * 1000000) is False


class TestChatSocketIOInput:
    @pytest.mark.parametrize(
        "message", [{"username": 123}, {"username": ["alice"]}, {}, "alice", None, 5]
    )
    def test_malformed_update_username_rejected(self, chat_web, message):
        _, sio = join(chat_web)
        users_before = list(chat_web.chat_mode.connected_users)
        sio.get_received("/chat")

        sio.emit("update_username", message, namespace="/chat")
        received = [m["args"][0] for m in sio.get_received("/chat")]
        assert received == [{"msg": "Failed to update username."}]
        assert chat_web.chat_mode.connected_users == users_before

    @pytest.mark.parametrize(
        "message", [{"msg": 123}, {"msg": {"a": 1}}, {"msg": None}, {}, "hi", None]
    )
    def test_malformed_text_not_broadcast(self, chat_web, message):
        _, alice = join(chat_web, "alice")
        _, bob = join(chat_web, "bob")
        alice.get_received("/chat")

        bob.emit("text", message, namespace="/chat")
        assert alice.get_received("/chat") == []

        bob.emit("text", {"msg": "hi"}, namespace="/chat")
        received = [m["args"][0] for m in alice.get_received("/chat")]
        assert received == [{"username": "bob", "msg": "hi"}]
