import string
import unittest

from nihao_tyan.i18n import _load_language, translate
from nihao_tyan.telegram.callbacks import Callback


class CallbackTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        callback = Callback("adminappeal", 42, "15.new.0")
        self.assertEqual(Callback.unpack(callback.pack()), callback)

    def test_invalid_callback_is_rejected(self) -> None:
        self.assertIsNone(Callback.unpack(None))
        self.assertIsNone(Callback.unpack("main:not-a-number"))


class LocalizationTests(unittest.TestCase):
    def test_languages_have_identical_keys(self) -> None:
        self.assertEqual(set(_load_language("ru")), set(_load_language("en")))

    def test_all_placeholders_match_between_languages(self) -> None:
        formatter = string.Formatter()
        ru = _load_language("ru")
        en = _load_language("en")
        for key in ru:
            ru_fields = {field for _, field, _, _ in formatter.parse(ru[key]) if field}
            en_fields = {field for _, field, _, _ in formatter.parse(en[key]) if field}
            self.assertEqual(ru_fields, en_fields, key)

    def test_unknown_language_falls_back_to_russian(self) -> None:
        self.assertEqual(translate("command.start", "kk"), translate("command.start", "ru"))


def test_regional_language_and_recent_dialog():
    from nihao_tyan.i18n import telegram_language
    from nihao_tyan.storage.models import AppealMessage
    from nihao_tyan.telegram.presentation import format_dialog

    assert telegram_language("en-US") == "en"
    messages = [AppealMessage(i, 1, 7, "user", f"Message {i}", "2026-10-01T10:00:00+00:00", "text", None, None) for i in range(9)]
    dialog = format_dialog(messages, "en")
    assert "Recent messages shown: 8" in dialog
    assert "Message 0" not in dialog
    assert "User · 01.10 10:00 UTC\nMessage 8" in dialog
    short = format_dialog(messages, "en", 80)
    assert len(short) <= 80
    assert short.endswith("User · 01.10 10:00 UTC\nMessage 8")
