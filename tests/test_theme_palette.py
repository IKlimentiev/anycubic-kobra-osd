import unittest

from kobra_osd import gtk_css_for_palette
from ui_tokens import ThemePalette, _contrast, _parse_hex_color, build_theme_palette


class ThemePaletteTests(unittest.TestCase):
    @staticmethod
    def mint_purple_palette():
        return build_theme_palette(
            background="#383838",
            foreground="#dadada",
            base="#404040",
            text="#dadada",
            accent="#866cba",
            dark_preference=True,
            theme_name="Mint-L-Dark-Purple",
        )

    @staticmethod
    def light_blue_palette():
        return build_theme_palette(
            background="#ffffff",
            foreground="#222222",
            base="#ffffff",
            accent="#3584e4",
            dark_preference=False,
            theme_name="Light-Blue",
        )

    @staticmethod
    def high_contrast_palette(*, dark: bool):
        return build_theme_palette(
            background="#000000" if dark else "#ffffff",
            foreground="#ffffff" if dark else "#000000",
            base="#000000" if dark else "#ffffff",
            accent="#ffff00" if dark else "#0000ff",
            dark_preference=dark,
            high_contrast=True,
            theme_name="High-Contrast-Dark" if dark else "High-Contrast-Light",
        )

    def test_theme_accent_is_preserved_for_filled_elements(self):
        palette = self.mint_purple_palette()

        self.assertEqual(palette.ACCENT, "#866cba")
        self.assertEqual(palette.PROGRESS_FILL, "#866cba")
        self.assertEqual(palette.PROGRESS_TEXT, "#000000")

    def test_theme_accent_text_variants_keep_contrast(self):
        palette = self.mint_purple_palette()
        card = _parse_hex_color(palette.CARD)

        self.assertGreaterEqual(_contrast(_parse_hex_color(palette.ACCENT_LABEL), card), 4.5)
        self.assertGreaterEqual(
            _contrast(_parse_hex_color(palette.PROGRESS_TEXT), _parse_hex_color(palette.PROGRESS_FILL)), 4.5
        )

    def test_muted_text_keeps_normal_text_contrast_on_every_surface(self):
        palettes = (
            ThemePalette.builtin(),
            self.mint_purple_palette(),
            self.light_blue_palette(),
            self.high_contrast_palette(dark=True),
            self.high_contrast_palette(dark=False),
        )
        for palette in palettes:
            muted = _parse_hex_color(palette.MUTED)
            for name in ("BG", "PANEL", "CARD"):
                with self.subTest(theme=palette.theme_name or "built-in", surface=name):
                    surface = _parse_hex_color(getattr(palette, name))
                    self.assertGreaterEqual(_contrast(muted, surface), 4.5)

    def test_css_uses_accent_for_fills_and_label_variant_for_text(self):
        palette = self.mint_purple_palette()
        css = gtk_css_for_palette(palette)

        self.assertIn(".kobra-header-label, .kobra-section {\n    color: #bbadd8;", css)
        self.assertIn(".kobra-primary {\n    background-color: #866cba;\n    color: #000000;", css)
        self.assertNotIn("__ACCENT_LABEL__", css)

    def test_builtin_palette_keeps_its_progress_colors(self):
        self.assertEqual(ThemePalette.builtin().PROGRESS_FILL, "#3f7883")
        self.assertEqual(ThemePalette.builtin().PROGRESS_TEXT, "#f3f5f7")


if __name__ == "__main__":
    unittest.main()
