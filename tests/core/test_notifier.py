import urllib.error
from unittest.mock import patch

from agentic_fx.core.notifier import Notifier


def test_disabled_is_noop():
    n = Notifier(enabled=False, webhook_url="https://example.com/hook")
    with patch("urllib.request.urlopen") as mock:
        n.send("hello")
        mock.assert_not_called()


def test_send_posts_json():
    n = Notifier(enabled=True, webhook_url="https://example.com/hook")
    with patch("urllib.request.urlopen") as mock:
        n.send("hello")
        req = mock.call_args[0][0]
        assert req.full_url == "https://example.com/hook"
        assert b"hello" in req.data


def test_send_failure_swallowed():
    n = Notifier(enabled=True, webhook_url="https://example.com/hook")
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        n.send("hello")  # 例外が漏れないこと


def test_send_failure_log_hides_webhook_value(caplog):
    n = Notifier(enabled=True, webhook_url="discord-webhook-FAKE123")
    n.send("hello")
    assert "ValueError" in caplog.text
    assert "FAKE123" not in caplog.text


def test_send_http_error_log_has_status_only(caplog):
    error = urllib.error.HTTPError(
        "https://example.com/FAKE123", 404, "FAKE123 reason", {}, None)
    n = Notifier(enabled=True, webhook_url="https://example.com/FAKE123")
    with patch("urllib.request.urlopen", side_effect=error):
        n.send("hello")
    assert "HTTPError" in caplog.text and "404" in caplog.text
    assert "FAKE123" not in caplog.text
