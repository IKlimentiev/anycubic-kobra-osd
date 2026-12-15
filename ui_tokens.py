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
    FORM_COLUMN_GAP = 10
    FORM_ROW_GAP = 8
    FORM_LABEL_WIDTH = 180
    CONTROL_GAP = 8
    SETTINGS_WIDTH = 640
    SETTINGS_HEIGHTS = (480, 600, 760)
    SETTINGS_MARGIN = 20
    WINDOW_SCREEN_MARGIN = 20
    ACTION_TOP = 8
    ACTION_BOTTOM = 16
    NOTICE_PADDING = 16
    NOTICE_SIZE = (460, 210)

    PANEL = GridRect(10, 10, 500, 474)
    SETTINGS_HIT = GridRect(334, 14, 32, 32)
    HISTORY_HIT = GridRect(290, 14, 32, 32)
    CONTROLS_HIT = GridRect(246, 14, 32, 32)
    CLOSE_HIT = GridRect(474, 14, 32, 32)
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
    CAMERA = GridRect(30, 512, 460, 259)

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
    CAMERA_HINT_Y = 480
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
    def aligned_rects(cls) -> tuple[GridRect, ...]:
        return (
            cls.PANEL,
            cls.SETTINGS_HIT,
            cls.HISTORY_HIT,
            cls.CONTROLS_HIT,
            cls.CLOSE_HIT,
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
            ("controls_hit", cls.CONTROLS_HIT),
            ("close_hit", cls.CLOSE_HIT),
            ("status", cls.STATUS),
            ("progress_bar", cls.PROGRESS_BAR),
            *tuple((f"metric_{index}", rect) for index, rect in enumerate(cls.METRIC_CARDS, 1)),
            *tuple((f"bottom_{index}", rect) for index, rect in enumerate(cls.BOTTOM_CARDS, 1)),
            ("ace", cls.ACE),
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
            "status_center_x": cls.STATUS_CENTER[0],
            "status_center_y": cls.STATUS_CENTER[1],
            "card_text_inset_x": cls.CARD_TEXT_INSET_X,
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
        if any(rect.y != cls.BOTTOM_CARDS[0].y for rect in cls.BOTTOM_CARDS[1:]):
            errors.append("bottom_cards.row_alignment")
        if cls.ACE.y - cls.BOTTOM_CARDS[-1].bottom != cls.ROW_GAP:
            errors.append("ace.gap_y")
        if cls.ACE.right != cls.CONTENT_RIGHT:
            errors.append("ace.right")
        if cls.ACE.bottom > cls.PANEL.bottom:
            errors.append("ace.bottom")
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
    COMPACT_HEIGHT = 470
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
        red = int(surface[1:3], 16)
        green = int(surface[3:5], 16)
        blue = int(surface[5:7], 16)
        luminance = (0.299 * red) + (0.587 * green) + (0.114 * blue)
        return OSD.PANEL if luminance > 125 else OSD.TEXT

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
        }
        return surfaces.get(color, OSD.SURFACE_ACCENT)

    @staticmethod
    def _fit_job(job: str) -> str:
        if len(job) <= 44:
            return job
        return f"{job[:27]}…{job[-16:]}"
