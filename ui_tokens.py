"""Shared visual tokens and pure display helpers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GridRect:
    """A rectangle expressed in the shared HUD coordinate system."""

    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x <= self.right and self.y <= y <= self.bottom


class LayoutGrid:
    """Shared 2 px alignment grid and the canonical GTK HUD geometry.

    The 2 px base keeps the compact 520 px canvas crisp while allowing the
    intentionally odd 460x259 camera aspect-ratio frame as the only media
    exception. All panel, card, control and text-anchor coordinates use even
    coordinates; spacing is expressed by named tokens rather than literals.
    """

    UNIT = 2
    OUTER = 10
    PANEL_INSET = 20
    CONTENT_X = OUTER + PANEL_INSET
    CONTENT_RIGHT = 490
    CONTENT_WIDTH = CONTENT_RIGHT - CONTENT_X
    CARD_GAP = 12
    ROW_GAP = CARD_GAP
    FORM_COLUMN_GAP = 8
    FORM_ROW_GAP = 8
    FORM_LABEL_WIDTH = 180
    CONTROL_GAP = 8
    CARD_ACTION_GAP = 2
    SETTINGS_WIDTH = 640
    SETTINGS_HEIGHTS = (480, 600, 760)
    SETTINGS_MARGIN = 20
    WINDOW_SCREEN_MARGIN = 20
    ACTION_TOP = 8
    ACTION_BOTTOM = 16
    NOTICE_PADDING = 16
    NOTICE_SIZE = (460, 210)

    PANEL = GridRect(10, 10, 500, 548)
    SETTINGS_HIT = GridRect(334, 14, 32, 32)
    HISTORY_HIT = GridRect(290, 14, 32, 32)
    CLOSE_HIT = GridRect(474, 14, 32, 32)
    MODE_BADGE = GridRect(234, 22, 48, 16)
    MODE_BADGE_GAP = 8
    NOZZLE_EDIT_HIT = GridRect(226, 238, 24, 24)
    BED_EDIT_HIT = GridRect(462, 238, 24, 24)
    SPEED_EDIT_HIT = GridRect(462, 306, 24, 24)
    STATUS = GridRect(374, 20, 96, 24)
    METRIC_CARDS = (
        GridRect(30, 168, 224, 56),
        GridRect(266, 168, 224, 56),
        GridRect(30, 236, 224, 56),
        GridRect(266, 236, 224, 56),
    )
    BOTTOM_CARDS = (
        GridRect(30, 304, 144, 56),
        GridRect(186, 304, 148, 56),
        GridRect(346, 304, 144, 56),
    )
    ACE = GridRect(30, 372, 460, 100)
    ACTIONS = GridRect(30, 484, 460, 40)
    ACTION_STATUS = GridRect(30, 532, 460, 16)
    ACTION_STATUS_GAP = 8
    CAMERA = GridRect(30, 598, 460, 259)

    HEADER_CENTER_Y = 30
    HEADER_DRAG_HEIGHT = 56
    HEADER_BRAND_X = 52
    STATUS_CENTER = (422, 32)
    JOB = (CONTENT_X, 58)
    META = (CONTENT_X, 86)
    FRESHNESS = (CONTENT_RIGHT, 86)
    PROGRESS_BAR = GridRect(CONTENT_X, 112, CONTENT_WIDTH, 44)
    PROGRESS_LABEL_CENTER = (
        PROGRESS_BAR.x + PROGRESS_BAR.width // 2,
        PROGRESS_BAR.y + PROGRESS_BAR.height // 2,
    )
    PROGRESS_BAR_GAP = 12
    CARD_TEXT_INSET_X = 14
    CARD_LABEL_TOP = 8
    CARD_VALUE_TOP = 30
    ACE_PATH_LABEL_OFFSET = CARD_LABEL_TOP
    ACE_PATH_ROW_HEIGHT = 12
    ACE_PATH_UNIT_GAP = CARD_GAP
    ACE_UNIT_INSET_X = CARD_TEXT_INSET_X
    ACE_UNIT_INSET_TOP = 10
    ACE_UNIT_INSET_BOTTOM = 10
    ACE_UNIT_CARD_HEIGHT = 80
    ACE_UNIT_GAP = CARD_GAP
    ACE_MAX_UNITS = 4
    ACE_UNIT_WITH_PATH_OFFSET = ACE_UNIT_INSET_TOP + ACE_PATH_ROW_HEIGHT + ACE_PATH_UNIT_GAP
    ACE_UNIT_SLOTS_OFFSET = 30
    ACE_SLOT_SIZE = 40
    ACE_SLOT_WIDTH = 88
    ACE_SLOT_GAP = 16
    ACE_ACTIVE_OUTLINE_WIDTH = 3
    ACE_ACTIVE_HALO_WIDTH = 5
    ACE_FILAMENT_LINE_WIDTH = 2
    ACE_FILAMENT_EDGE_INSET_X = 8
    ACE_FILAMENT_TOP_INSET = 4
    ACE_SLOT_MATERIAL_OFFSET = 26
    ACE_SLOT_MATERIAL_SIZE = 7
    ERROR = (CONTENT_X, 448)
    CAMERA_HINT_Y = 574
    CAMERA_SECTION_GAP = 16
    CAMERA_HINT_TO_IMAGE = 24
    CAMERA_BOTTOM_INSET = 20

    @classmethod
    def is_aligned(cls, value: int) -> bool:
        return value % cls.UNIT == 0

    @classmethod
    def ace_height(cls, unit_count: int, path_available: bool = False) -> int:
        """Return the content height required by a vertically stacked ACE list."""
        count = max(1, min(cls.ACE_MAX_UNITS, int(unit_count)))
        top = cls.ACE_UNIT_WITH_PATH_OFFSET if path_available else cls.ACE_UNIT_INSET_TOP
        return top + count * cls.ACE_UNIT_CARD_HEIGHT + (count - 1) * cls.ACE_UNIT_GAP + cls.ACE_UNIT_INSET_BOTTOM

    @classmethod
    def viewport_height(cls, content_height: int, requested_height: int, workarea_height: int) -> int:
        """Keep the HUD within the monitor work area and scroll taller content."""
        desired = max(1, int(content_height), int(requested_height))
        available = max(1, int(workarea_height) - 2 * cls.WINDOW_SCREEN_MARGIN)
        return min(desired, available)

    @classmethod
    def speed_value_width(cls) -> int:
        card = cls.BOTTOM_CARDS[2]
        return card.width - cls.CARD_TEXT_INSET_X * 2

    @classmethod
    def aligned_rects(cls) -> tuple[GridRect, ...]:
        return (
            cls.PANEL,
            cls.SETTINGS_HIT,
            cls.HISTORY_HIT,
            cls.CLOSE_HIT,
            cls.MODE_BADGE,
            cls.NOZZLE_EDIT_HIT,
            cls.BED_EDIT_HIT,
            cls.SPEED_EDIT_HIT,
            cls.STATUS,
            cls.PROGRESS_BAR,
            *cls.METRIC_CARDS,
            *cls.BOTTOM_CARDS,
            cls.ACE,
        )

    @classmethod
    def content_rects(cls) -> tuple[tuple[str, GridRect], ...]:
        """Return visible blocks that must not overlap one another."""
        return (
            ("settings_hit", cls.SETTINGS_HIT),
            ("history_hit", cls.HISTORY_HIT),
            ("close_hit", cls.CLOSE_HIT),
            ("mode_badge", cls.MODE_BADGE),
            ("status", cls.STATUS),
            ("progress_bar", cls.PROGRESS_BAR),
            *tuple((f"metric_{index}", rect) for index, rect in enumerate(cls.METRIC_CARDS, 1)),
            *tuple((f"bottom_{index}", rect) for index, rect in enumerate(cls.BOTTOM_CARDS, 1)),
            ("ace", cls.ACE),
            ("actions", cls.ACTIONS),
            ("action_status", cls.ACTION_STATUS),
            ("camera", cls.CAMERA),
        )

    @staticmethod
    def _overlaps(first: GridRect, second: GridRect) -> bool:
        return first.x < second.right and second.x < first.right and first.y < second.bottom and second.y < first.bottom

    @classmethod
    def audit(cls) -> tuple[str, ...]:
        """Return geometry violations for the active HUD layout."""
        errors: list[str] = []
        for index, rect in enumerate(cls.aligned_rects()):
            for field in ("x", "y", "width", "height"):
                if not cls.is_aligned(getattr(rect, field)):
                    errors.append(f"rect[{index}].{field}")
        content_rects = cls.content_rects()
        for index, (name, rect) in enumerate(content_rects):
            for other_name, other_rect in content_rects[index + 1 :]:
                if cls._overlaps(rect, other_rect):
                    errors.append(f"overlap.{name}.{other_name}")
        for name, rect in content_rects:
            if name != "camera" and not (
                cls.PANEL.x <= rect.x
                and rect.right <= cls.PANEL.right
                and cls.PANEL.y <= rect.y
                and rect.bottom <= cls.PANEL.bottom
            ):
                errors.append(f"outside_panel.{name}")
        for field in ("x", "y", "width"):
            if not cls.is_aligned(getattr(cls.CAMERA, field)):
                errors.append(f"camera.{field}")
        points = {
            "header_center_y": cls.HEADER_CENTER_Y,
            "header_drag_height": cls.HEADER_DRAG_HEIGHT,
            "job_x": cls.JOB[0],
            "job_y": cls.JOB[1],
            "meta_x": cls.META[0],
            "meta_y": cls.META[1],
            "freshness_x": cls.FRESHNESS[0],
            "freshness_y": cls.FRESHNESS[1],
            "progress_label_x": cls.PROGRESS_LABEL_CENTER[0],
            "progress_label_y": cls.PROGRESS_LABEL_CENTER[1],
            "progress_bar_gap": cls.PROGRESS_BAR_GAP,
            "card_gap": cls.CARD_GAP,
            "row_gap": cls.ROW_GAP,
            "camera_hint_y": cls.CAMERA_HINT_Y,
            "camera_section_gap": cls.CAMERA_SECTION_GAP,
            "camera_hint_to_image": cls.CAMERA_HINT_TO_IMAGE,
            "camera_bottom_inset": cls.CAMERA_BOTTOM_INSET,
            "action_status_gap": cls.ACTION_STATUS_GAP,
            "status_center_x": cls.STATUS_CENTER[0],
            "status_center_y": cls.STATUS_CENTER[1],
            "card_text_inset_x": cls.CARD_TEXT_INSET_X,
            "mode_badge_gap": cls.MODE_BADGE_GAP,
            "card_label_top": cls.CARD_LABEL_TOP,
            "card_value_top": cls.CARD_VALUE_TOP,
            "ace_path_label_offset": cls.ACE_PATH_LABEL_OFFSET,
            "ace_path_row_height": cls.ACE_PATH_ROW_HEIGHT,
            "ace_path_unit_gap": cls.ACE_PATH_UNIT_GAP,
            "ace_unit_inset_x": cls.ACE_UNIT_INSET_X,
            "ace_unit_inset_top": cls.ACE_UNIT_INSET_TOP,
            "ace_unit_inset_bottom": cls.ACE_UNIT_INSET_BOTTOM,
            "ace_unit_card_height": cls.ACE_UNIT_CARD_HEIGHT,
            "ace_unit_gap": cls.ACE_UNIT_GAP,
            "ace_unit_with_path_offset": cls.ACE_UNIT_WITH_PATH_OFFSET,
            "ace_unit_slots_offset": cls.ACE_UNIT_SLOTS_OFFSET,
            "ace_slot_size": cls.ACE_SLOT_SIZE,
            "ace_slot_width": cls.ACE_SLOT_WIDTH,
            "ace_slot_gap": cls.ACE_SLOT_GAP,
            "ace_filament_line_width": cls.ACE_FILAMENT_LINE_WIDTH,
            "ace_filament_edge_inset_x": cls.ACE_FILAMENT_EDGE_INSET_X,
            "ace_filament_top_inset": cls.ACE_FILAMENT_TOP_INSET,
            "ace_slot_material_offset": cls.ACE_SLOT_MATERIAL_OFFSET,
            "form_column_gap": cls.FORM_COLUMN_GAP,
            "form_row_gap": cls.FORM_ROW_GAP,
            "form_label_width": cls.FORM_LABEL_WIDTH,
            "control_gap": cls.CONTROL_GAP,
            "settings_width": cls.SETTINGS_WIDTH,
            "settings_margin": cls.SETTINGS_MARGIN,
            "action_top": cls.ACTION_TOP,
            "action_bottom": cls.ACTION_BOTTOM,
            "notice_padding": cls.NOTICE_PADDING,
            "notice_width": cls.NOTICE_SIZE[0],
            "notice_height": cls.NOTICE_SIZE[1],
        }
        for index, value in enumerate((*cls.SETTINGS_HEIGHTS, *cls.NOTICE_SIZE)):
            if not cls.is_aligned(value):
                errors.append(f"form_size[{index}]")
        errors.extend(name for name, value in points.items() if not cls.is_aligned(value))
        if cls.METRIC_CARDS[1].right != cls.CONTENT_RIGHT or cls.METRIC_CARDS[3].right != cls.CONTENT_RIGHT:
            errors.append("metric_cards.right")
        if cls.METRIC_CARDS[0].y - cls.PROGRESS_BAR.bottom != cls.PROGRESS_BAR_GAP:
            errors.append("metric_cards.progress_gap")
        if cls.ROW_GAP != cls.CARD_GAP:
            errors.append("card_gap.uniform")
        if cls.METRIC_CARDS[1].x - cls.METRIC_CARDS[0].right != cls.CARD_GAP:
            errors.append("metric_cards.gap_x")
        if cls.METRIC_CARDS[3].x - cls.METRIC_CARDS[2].right != cls.CARD_GAP:
            errors.append("metric_cards.gap_x2")
        if cls.METRIC_CARDS[2].y - cls.METRIC_CARDS[0].bottom != cls.ROW_GAP:
            errors.append("metric_cards.gap_y")
        if cls.BOTTOM_CARDS[1].x - cls.BOTTOM_CARDS[0].right != cls.CARD_GAP:
            errors.append("bottom_cards.gap_x1")
        if cls.BOTTOM_CARDS[2].x - cls.BOTTOM_CARDS[1].right != cls.CARD_GAP:
            errors.append("bottom_cards.gap_x2")
        if cls.BOTTOM_CARDS[0].y - cls.METRIC_CARDS[2].bottom != cls.ROW_GAP:
            errors.append("bottom_cards.gap_y")
        if cls.BOTTOM_CARDS[-1].right != cls.CONTENT_RIGHT:
            errors.append("bottom_cards.right")
        for name, button, card in (
            ("nozzle_edit", cls.NOZZLE_EDIT_HIT, cls.METRIC_CARDS[2]),
            ("bed_edit", cls.BED_EDIT_HIT, cls.METRIC_CARDS[3]),
            ("speed_edit", cls.SPEED_EDIT_HIT, cls.BOTTOM_CARDS[2]),
        ):
            if not (
                card.x <= button.x
                and button.right <= card.right
                and card.y <= button.y
                and button.bottom <= card.bottom
            ):
                errors.append(f"{name}.inside_card")
        for name, button, card in (
            ("nozzle_edit", cls.NOZZLE_EDIT_HIT, cls.METRIC_CARDS[2]),
            ("bed_edit", cls.BED_EDIT_HIT, cls.METRIC_CARDS[3]),
        ):
            thermometer_top = card.y + cls.CARD_VALUE_TOP + 8 - 10
            if button.bottom + cls.CARD_ACTION_GAP > thermometer_top:
                errors.append(f"{name}.thermometer_gap")
        if cls.speed_value_width() <= 0:
            errors.append("speed_edit.value_width")
        speed_value_top = cls.BOTTOM_CARDS[2].y + cls.CARD_VALUE_TOP
        if cls.SPEED_EDIT_HIT.bottom + cls.CARD_ACTION_GAP > speed_value_top:
            errors.append("speed_edit.value_gap")
        if any(rect.y != cls.BOTTOM_CARDS[0].y for rect in cls.BOTTOM_CARDS[1:]):
            errors.append("bottom_cards.row_alignment")
        if cls.ACE.y - cls.BOTTOM_CARDS[-1].bottom != cls.ROW_GAP:
            errors.append("ace.gap_y")
        if cls.ACE.right != cls.CONTENT_RIGHT:
            errors.append("ace.right")
        if cls.ACE.bottom > cls.PANEL.bottom:
            errors.append("ace.bottom")
        if cls.ACTIONS.y - cls.ACE.bottom != cls.CARD_GAP:
            errors.append("actions.ace_gap")
        if cls.ACTION_STATUS.y - cls.ACTIONS.bottom != cls.ACTION_STATUS_GAP:
            errors.append("actions.status_gap")
        if cls.ACTION_STATUS.bottom + cls.CARD_GAP // 2 > cls.PANEL.bottom:
            errors.append("actions.status_bottom_padding")
        if cls.ace_height(1) != cls.ACE.height:
            errors.append("ace.single_unit_height")
        expected_path_height = cls.ACE_UNIT_WITH_PATH_OFFSET + cls.ACE_UNIT_CARD_HEIGHT + cls.ACE_UNIT_INSET_BOTTOM
        if cls.ace_height(1, path_available=True) != expected_path_height:
            errors.append("ace.single_path_unit_height")
        if cls.ACE_UNIT_WITH_PATH_OFFSET != (cls.ACE_UNIT_INSET_TOP + cls.ACE_PATH_ROW_HEIGHT + cls.ACE_PATH_UNIT_GAP):
            errors.append("ace.path_section_spacing")
        if cls.ACE_UNIT_INSET_TOP != cls.ACE_UNIT_INSET_BOTTOM:
            errors.append("ace.outer_vertical_inset")
        if cls.ACE_UNIT_SLOTS_OFFSET + cls.ACE_SLOT_SIZE > cls.ACE_UNIT_CARD_HEIGHT:
            errors.append("ace.slots_bottom_padding")
        if cls.ACE_ACTIVE_HALO_WIDTH <= cls.ACE_ACTIVE_OUTLINE_WIDTH:
            errors.append("ace.active_outline_contrast")
        if not 0 < cls.ACE_FILAMENT_EDGE_INSET_X < cls.ACE_SLOT_WIDTH / 2:
            errors.append("ace.filament_edge_anchor")
        if not 0 < cls.ACE_FILAMENT_TOP_INSET < cls.ACE_UNIT_SLOTS_OFFSET:
            errors.append("ace.filament_top_anchor")
        if cls.ACE_UNIT_INSET_X != cls.CARD_TEXT_INSET_X:
            errors.append("ace.text_inset_x")
        if cls.ACE_PATH_LABEL_OFFSET != cls.CARD_LABEL_TOP:
            errors.append("ace.path_label_top")
        if cls.ACE_UNIT_GAP != cls.CARD_GAP or cls.ACE_PATH_UNIT_GAP != cls.CARD_GAP:
            errors.append("ace.card_gap")
        unit_width = cls.ACE.width - cls.ACE_UNIT_INSET_X * 2
        slot_area_width = unit_width - cls.ACE_UNIT_INSET_X * 2
        if slot_area_width < cls.ACE_SLOT_WIDTH * 4 + cls.ACE_SLOT_GAP * 3:
            errors.append("ace.slot_fit")
        for count in range(1, cls.ACE_MAX_UNITS + 1):
            if cls.ace_height(count) < cls.ACE_UNIT_INSET_TOP + count * cls.ACE_UNIT_CARD_HEIGHT:
                errors.append(f"ace.stack_height_{count}")
        return tuple(errors)


class OSD:
    """Palette and geometry helpers for the GTK frontend."""

    WIDTH = 520
    COMPACT_HEIGHT = 568
    CAMERA_HEIGHT = 780
    BG = "#111820"
    PANEL = "#1a232e"
    CARD = "#242f3b"
    TRACK = "#354454"
    PROGRESS_FILL = "#3f7883"
    BORDER = "#445467"
    TEXT = "#f3f5f7"
    MUTED = "#bdc7d3"
    ACCENT = "#77cbd3"
    ACCENT_LABEL = "#77cbd3"
    GREEN = "#92d8a9"
    AMBER = "#f2c578"
    RED = "#f29aa4"
    SURFACE_SUCCESS = "#20382c"
    SURFACE_WARNING = "#3e321f"
    SURFACE_ERROR = "#40262d"
    SURFACE_ACCENT = "#1f3940"
    BORDER_WARNING = "#766343"
    BORDER_ERROR = "#80545d"
    DISABLED_TEXT = "#9ba8b5"
    ACCENT_HOVER_RGBA = "rgba(119, 203, 211, 0.12)"
    ACCENT_FOCUS_RGBA = "rgba(119, 203, 211, 0.14)"
    PANEL_RADIUS = 18
    CARD_RADIUS = 12
    PILL_RADIUS = 12
    GRID = LayoutGrid

    @staticmethod
    def _filament_surface(color: tuple[int, int, int] | None) -> str:
        if color is None:
            return OSD.CARD
        return "#%02x%02x%02x" % color

    @staticmethod
    def _surface_text(surface: str) -> str:
        background = _parse_hex_color(surface)
        if background is None:
            return OSD.TEXT
        foreground = _parse_hex_color(OSD.TEXT) or (255, 255, 255)
        background_color = _parse_hex_color(OSD.BG) or (0, 0, 0)
        if _contrast(foreground, background) >= _contrast(background_color, background):
            return OSD.TEXT
        return OSD.BG

    @staticmethod
    def _slot_outline(color: tuple[int, int, int] | None) -> str:
        if color is None:
            return OSD.BORDER
        luminance = (0.299 * color[0]) + (0.587 * color[1]) + (0.114 * color[2])
        if luminance >= 80:
            return OSD.BORDER
        mixed = tuple(round(channel * 0.35 + base * 0.65) for channel, base in zip(color, (95, 105, 100)))
        return "#%02x%02x%02x" % mixed

    @staticmethod
    def _status_surface(color: str) -> str:
        surfaces = {
            OSD.GREEN: OSD.SURFACE_SUCCESS,
            OSD.AMBER: OSD.SURFACE_WARNING,
            OSD.RED: OSD.SURFACE_ERROR,
            OSD.ACCENT: OSD.SURFACE_ACCENT,
            OSD.ACCENT_LABEL: OSD.SURFACE_ACCENT,
        }
        return surfaces.get(color, OSD.SURFACE_ACCENT)

    @staticmethod
    def apply_palette(palette: "ThemePalette") -> None:
        for name in (
            "BG",
            "PANEL",
            "CARD",
            "TRACK",
            "PROGRESS_FILL",
            "BORDER",
            "TEXT",
            "MUTED",
            "ACCENT",
            "ACCENT_LABEL",
            "GREEN",
            "AMBER",
            "RED",
            "SURFACE_SUCCESS",
            "SURFACE_WARNING",
            "SURFACE_ERROR",
            "SURFACE_ACCENT",
            "BORDER_WARNING",
            "BORDER_ERROR",
            "DISABLED_TEXT",
            "ACCENT_HOVER_RGBA",
            "ACCENT_FOCUS_RGBA",
        ):
            setattr(OSD, name, getattr(palette, name))

    @staticmethod
    def _fit_job(job: str) -> str:
        # Bound pathological filenames before handing them to Pango. Ordinary
        # titles are ellipsized by the renderer using its actual font metrics.
        if len(job) <= 128:
            return job
        return f"{job[:64]}{job[-64:]}"


@dataclass(frozen=True)
class ThemePalette:
    """Accessible app colors derived from GTK theme and desktop appearance hints."""

    BG: str
    PANEL: str
    CARD: str
    TRACK: str
    PROGRESS_FILL: str
    PROGRESS_TEXT: str
    BORDER: str
    TEXT: str
    MUTED: str
    ACCENT: str
    ACCENT_LABEL: str
    ACCENT_TEXT: str
    GREEN: str
    AMBER: str
    RED: str
    SURFACE_SUCCESS: str
    SURFACE_WARNING: str
    SURFACE_ERROR: str
    SURFACE_ACCENT: str
    BORDER_WARNING: str
    BORDER_ERROR: str
    DISABLED_TEXT: str
    ACCENT_HOVER_RGBA: str
    ACCENT_FOCUS_RGBA: str
    dark: bool
    high_contrast: bool
    source: str
    theme_name: str

    @classmethod
    def builtin(cls) -> "ThemePalette":
        return cls(
            BG="#111820",
            PANEL="#1a232e",
            CARD="#242f3b",
            TRACK="#354454",
            PROGRESS_FILL="#3f7883",
            PROGRESS_TEXT="#f3f5f7",
            BORDER="#445467",
            TEXT="#f3f5f7",
            MUTED="#bdc7d3",
            ACCENT="#77cbd3",
            ACCENT_LABEL="#77cbd3",
            ACCENT_TEXT="#1a232e",
            GREEN="#92d8a9",
            AMBER="#f2c578",
            RED="#f29aa4",
            SURFACE_SUCCESS="#20382c",
            SURFACE_WARNING="#3e321f",
            SURFACE_ERROR="#40262d",
            SURFACE_ACCENT="#1f3940",
            BORDER_WARNING="#766343",
            BORDER_ERROR="#80545d",
            DISABLED_TEXT="#9ba8b5",
            ACCENT_HOVER_RGBA="rgba(119, 203, 211, 0.12)",
            ACCENT_FOCUS_RGBA="rgba(119, 203, 211, 0.14)",
            dark=True,
            high_contrast=False,
            source="built-in fallback",
            theme_name="",
        )


def _parse_hex_color(value: str | None) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lstrip("#")
    if len(text) == 3:
        text = "".join(character * 2 for character in text)
    if len(text) not in {6, 8}:
        return None
    try:
        values = tuple(int(text[index : index + 2], 16) for index in (0, 2, 4))
        if len(text) == 8:
            alpha = int(text[6:8], 16) / 255
            values = tuple(round(channel * alpha + 255 * (1 - alpha)) for channel in values)
        return values  # type: ignore[return-value]
    except ValueError:
        return None


def _hex_color(value: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(channel))) for channel in value)


def _mix_color(first: tuple[int, int, int], second: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    fraction = max(0.0, min(1.0, amount))
    return tuple(round(left * (1 - fraction) + right * fraction) for left, right in zip(first, second))


def _luminance(color: tuple[int, int, int]) -> float:
    linear = []
    for channel in color:
        value = channel / 255
        linear.append(value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4)
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(first: tuple[int, int, int], second: tuple[int, int, int]) -> float:
    brighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (brighter + 0.05) / (darker + 0.05)


def _ensure_contrast(
    foreground: tuple[int, int, int],
    background: tuple[int, int, int],
    minimum: float,
    *,
    toward: tuple[int, int, int] | None = None,
) -> tuple[int, int, int]:
    if _contrast(foreground, background) >= minimum:
        return foreground
    target = toward or ((0, 0, 0) if _luminance(background) > 0.45 else (255, 255, 255))
    low, high = 0.0, 1.0
    for _ in range(24):
        middle = (low + high) / 2
        candidate = _mix_color(foreground, target, middle)
        if _contrast(candidate, background) >= minimum:
            high = middle
        else:
            low = middle
    return _mix_color(foreground, target, high)


def build_theme_palette(
    *,
    background: str | None,
    foreground: str | None,
    base: str | None = None,
    text: str | None = None,
    accent: str | None = None,
    dark_preference: bool | None = None,
    high_contrast: bool = False,
    theme_name: str = "",
    source: str = "GTK theme",
) -> ThemePalette:
    """Build a theme-aware palette while keeping app geometry and semantic colors."""
    sampled_background = _parse_hex_color(background)
    sampled_foreground = _parse_hex_color(foreground) or _parse_hex_color(text)
    sampled_base = _parse_hex_color(base)
    sampled_accent = _parse_hex_color(accent)
    if dark_preference is None:
        if sampled_background is not None:
            dark = _luminance(sampled_background) < 0.48
        elif sampled_foreground is not None:
            dark = _luminance(sampled_foreground) > 0.55
        else:
            dark = "dark" in theme_name.casefold() if theme_name else True
    else:
        dark = bool(dark_preference)

    fallback = ThemePalette.builtin()
    fallback_bg = _parse_hex_color(fallback.BG) or (17, 24, 32)
    fallback_text = _parse_hex_color(fallback.TEXT) or (243, 245, 247)
    if sampled_background is None or (dark and _luminance(sampled_background) > 0.70):
        bg = fallback_bg if dark else (246, 247, 249)
    elif not dark and _luminance(sampled_background) < 0.30:
        bg = (246, 247, 249)
    else:
        bg = sampled_background

    if sampled_foreground is None or (dark and _luminance(sampled_foreground) < 0.50):
        foreground_rgb = fallback_text if dark else (31, 36, 42)
    elif not dark and _luminance(sampled_foreground) > 0.65:
        foreground_rgb = (31, 36, 42)
    else:
        foreground_rgb = sampled_foreground
    minimum_surface_gap = 0.08 if high_contrast else 0.025
    panel = _mix_color(bg, foreground_rgb, minimum_surface_gap)
    card = _mix_color(panel, foreground_rgb, 0.13 if high_contrast else 0.075)
    if sampled_base is not None and (_luminance(sampled_base) > 0.68) == (not dark):
        card = _mix_color(card, sampled_base, 0.20)
    track = _mix_color(card, foreground_rgb, 0.20 if high_contrast else 0.12)
    border = _mix_color(card, foreground_rgb, 0.52 if high_contrast else 0.28)
    muted = _mix_color(foreground_rgb, bg, 0.25 if high_contrast else 0.39)
    for surface in (bg, panel, card):
        muted = _ensure_contrast(muted, surface, 4.5, toward=foreground_rgb)

    accent_rgb = sampled_accent or _parse_hex_color(fallback.ACCENT) or (119, 203, 211)
    accent_label_rgb = _ensure_contrast(accent_rgb, card, 4.5)
    accent_text_candidates = ((0, 0, 0), (255, 255, 255))
    fallback_accent_text = _parse_hex_color(fallback.ACCENT_TEXT)
    if sampled_accent is None and fallback_accent_text and _contrast(fallback_accent_text, accent_rgb) >= 4.5:
        accent_text_rgb = fallback_accent_text
    else:
        accent_text_rgb = max(accent_text_candidates, key=lambda candidate: _contrast(candidate, accent_rgb))

    if sampled_accent is None:
        # Keep the built-in teal progress treatment, designed for white text.
        progress_text_rgb = foreground_rgb
        progress_rgb = _ensure_contrast(
            accent_rgb,
            progress_text_rgb,
            4.5,
            toward=(0, 0, 0) if dark else (255, 255, 255),
        )
    else:
        # Use the desktop accent as-is when black or white text remains legible.
        progress_text_rgb = accent_text_rgb
        progress_rgb = accent_rgb
        if _contrast(progress_text_rgb, progress_rgb) < 4.5:
            target = (255, 255, 255) if progress_text_rgb == (0, 0, 0) else (0, 0, 0)
            progress_rgb = _ensure_contrast(progress_rgb, progress_text_rgb, 4.5, toward=target)
            progress_text_rgb = max(accent_text_candidates, key=lambda candidate: _contrast(candidate, progress_rgb))

    if dark:
        success = (126, 213, 155)
        warning = (244, 194, 104)
        error = (244, 145, 157)
    else:
        success = (30, 112, 62)
        warning = (133, 87, 0)
        error = (176, 35, 54)
    status_minimum = 4.5 if high_contrast else 3.0
    success = _ensure_contrast(success, bg, status_minimum)
    warning = _ensure_contrast(warning, bg, status_minimum)
    error = _ensure_contrast(error, bg, status_minimum)
    success_surface = _mix_color(bg, success, 0.19 if dark else 0.12)
    warning_surface = _mix_color(bg, warning, 0.18 if dark else 0.12)
    error_surface = _mix_color(bg, error, 0.18 if dark else 0.12)
    surface_minimum = 4.5 if high_contrast else 3.0
    success = _ensure_contrast(success, success_surface, surface_minimum)
    warning = _ensure_contrast(warning, warning_surface, surface_minimum)
    error = _ensure_contrast(error, error_surface, surface_minimum)
    accent_surface = _mix_color(bg, accent_rgb, 0.20)

    return ThemePalette(
        BG=_hex_color(bg),
        PANEL=_hex_color(panel),
        CARD=_hex_color(card),
        TRACK=_hex_color(track),
        PROGRESS_FILL=_hex_color(progress_rgb),
        PROGRESS_TEXT=_hex_color(progress_text_rgb),
        BORDER=_hex_color(border),
        TEXT=_hex_color(foreground_rgb),
        MUTED=_hex_color(muted),
        ACCENT=_hex_color(accent_rgb),
        ACCENT_LABEL=_hex_color(accent_label_rgb),
        ACCENT_TEXT=_hex_color(accent_text_rgb),
        GREEN=_hex_color(success),
        AMBER=_hex_color(warning),
        RED=_hex_color(error),
        SURFACE_SUCCESS=_hex_color(success_surface),
        SURFACE_WARNING=_hex_color(warning_surface),
        SURFACE_ERROR=_hex_color(error_surface),
        SURFACE_ACCENT=_hex_color(accent_surface),
        BORDER_WARNING=_hex_color(_mix_color(bg, warning, 0.56)),
        BORDER_ERROR=_hex_color(_mix_color(bg, error, 0.56)),
        DISABLED_TEXT=_hex_color(_mix_color(foreground_rgb, bg, 0.58)),
        ACCENT_HOVER_RGBA=f"rgba({accent_rgb[0]}, {accent_rgb[1]}, {accent_rgb[2]}, 0.12)",
        ACCENT_FOCUS_RGBA=f"rgba({accent_rgb[0]}, {accent_rgb[1]}, {accent_rgb[2]}, 0.18)",
        dark=dark,
        high_contrast=high_contrast,
        source=source,
        theme_name=theme_name,
    )
