from string import Formatter

from localization import SETTINGS_TEXT, UI_TEXT


def _format_fields(template):
    return tuple(field for _, field, _, _ in Formatter().parse(template) if field is not None)


def test_ru_en_translation_keys_and_format_fields_match():
    for translations in (UI_TEXT, SETTINGS_TEXT):
        russian, english = translations["ru"], translations["en"]
        assert russian.keys() == english.keys()
        for key in russian:
            assert _format_fields(russian[key]) == _format_fields(english[key]), key
