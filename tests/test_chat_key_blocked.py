"""The chat key and chat.toml must never leave through chat text or file reads."""

import pytest

from dot_bridge import paseo_acp_queue as queue
from dot_bridge import sandbox

KEY_LINE = 'chat_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"'


@pytest.mark.parametrize("line", [KEY_LINE, "chat_key: abcdefghijklmnopqrstuvwxyz0123456789ABCDEF", "CHAT-KEY=abc"])
def test_chat_text_with_a_chat_key_assignment_is_rejected(line):
    with pytest.raises(ValueError):
        queue.check(line)


def test_chat_key_values_are_redacted_and_chat_toml_is_blocked():
    assert "abcdefghijklmnopqrstuvwxyz" not in sandbox.redact_secrets(KEY_LINE)
    assert "chat.toml" in sandbox._BLOCKED_FILE_PATTERNS
