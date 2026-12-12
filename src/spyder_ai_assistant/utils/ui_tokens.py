"""One owner for every visual decision in the assistant's interface.

Colour, typography, radius and spacing all resolve here, so a change lands in
one place instead of being retyped into widget stylesheets and message HTML.
Two rules in particular are easy to get wrong and are therefore centralised:

**Surfaces are solved, not hardcoded.** A bubble has to lift off whatever pane
sits behind it in six presets across light and dark. Stepping HSL lightness by
a constant does not achieve that: sRGB luminance is steeply non-linear near
white, so a step that reads clearly on a dark ground is nearly invisible on a
cream one (measured 1.31-1.55 on dark presets against 1.07-1.11 on light ones
for the same step). So walk the lightness away from the pane until the pair
reaches a target contrast ratio.

**Saturation bleeds as the step grows.** Targeting the ratio alone turned
solarized light amber and gruvbox light mustard, because holding saturation
while dropping lightness on an already saturated cream intensifies the chroma,
and those palettes need the largest steps. A surface travelling far from its
ground should read as a surface, not as a colour statement. Since desaturating
also moves luminance, the decay happens inside the search rather than after it.

Fonts are resolved against what is actually installed. Qt substitutes a missing
family silently, which is how an interface looks correct to its author and
wrong to everybody else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from qtpy.QtGui import QColor, QFontDatabase
from qtpy.QtWidgets import QApplication

from spyder_ai_assistant.utils.assistant_settings import ASSISTANT_CONF_DEFAULTS
from spyder_ai_assistant.utils.transcript import ROLE_USER, resolve_appearance

# --- Typography --------------------------------------------------------------
# Ordered by preference. Clarity at small sizes on a dark ground wants a large
# x-height and open apertures, which is why Inter leads; the rest are ordinary
# system faces so the chain always terminates in something sane.
UI_FONT_CANDIDATES = (
    "Inter",
    "IBM Plex Sans",
    "Source Sans 3",
    "Source Sans Pro",
    "Noto Sans",
    "Open Sans",
    "Ubuntu",
    "Cantarell",
    "Roboto",
    "DejaVu Sans",
    "Liberation Sans",
)

MONO_FONT_CANDIDATES = (
    "JetBrains Mono",
    "Fira Code",
    "Cascadia Code",
    "Source Code Pro",
    "IBM Plex Mono",
    "Roboto Mono",
    "Ubuntu Mono",
    "DejaVu Sans Mono",
    "Liberation Mono",
    "Monospace",
)

# Resolved family per candidate list, filled on first lookup.
_font_cache: dict[tuple[str, ...], str] = {}


def resolve_font(candidates=UI_FONT_CANDIDATES, fallback="sans-serif"):
    """Return the first installed family, or `fallback` when none is present.

    Cached because QFontDatabase construction is not free and this is consulted
    on every stylesheet rebuild.
    """
    # Reuse an earlier answer for the same candidate list.
    key = tuple(candidates)
    if key in _font_cache:
        return _font_cache[key]

    # QFontDatabase aborts the process, rather than raising, when no
    # QApplication exists yet. Importing this module must never be able to
    # kill its caller, so answer with the fallback instead of asking Qt.
    if QApplication.instance() is None:
        return fallback

    # Ask Qt which families are installed and keep the first candidate found.
    try:
        installed = set(QFontDatabase().families())
    except Exception:  # pragma: no cover - only when Qt has no font backend
        installed = set()
    chosen = next((name for name in candidates if name in installed), fallback)
    _font_cache[key] = chosen
    return chosen


# --- Contrast ----------------------------------------------------------------
def relative_luminance(color):
    """WCAG relative luminance for a QColor."""

    def channel(value):
        """Linearise one 0-255 sRGB channel, as the WCAG formula defines.

        Parameters
        ----------
        value : int
            Channel value in 0-255.

        Returns
        -------
        float
            Linear-light channel value in 0-1.
        """
        # Scale to 0-1, then undo the sRGB gamma curve.
        value /= 255.0
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    # Weight the linear channels by the eye's sensitivity to each.
    return (
        0.2126 * channel(color.red())
        + 0.7152 * channel(color.green())
        + 0.0722 * channel(color.blue())
    )


def contrast_ratio(first, second):
    """Contrast ratio between two QColors, lighter over darker."""
    # WCAG ratio: lighter luminance over darker, each offset by 0.05.
    high = max(relative_luminance(first), relative_luminance(second))
    low = min(relative_luminance(first), relative_luminance(second))
    return (high + 0.05) / (low + 0.05)


# --- Readable text -----------------------------------------------------------
# The contrast body text needs against its background (WCAG AA).
TEXT_CONTRAST_MIN = 4.5
# Matches the ``rgba(r, g, b, a)`` strings :func:`tint` writes.
_RGBA_RE = re.compile(r"rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)")


def composite(color, background):
    """The opaque colour a possibly translucent ``color`` shows as.

    Tints are written as ``rgba(...)`` strings, and what the eye compares
    text against is the tint laid over the surface behind it, not the tint
    alone. Returns a QColor; an opaque ``color`` comes back unchanged.
    """
    # A colour that is not an rgba() string is already opaque.
    match = _RGBA_RE.fullmatch(str(color).strip())
    if not match:
        return QColor(color)
    # Blend each channel over the background in proportion to the alpha.
    alpha = float(match.group(4))
    behind = QColor(background)
    front = [int(match.group(index)) for index in (1, 2, 3)]
    back = [behind.red(), behind.green(), behind.blue()]
    return QColor(
        *[round(over * alpha + under * (1 - alpha)) for over, under in zip(front, back)]
    )


def readable_on(color, background, minimum=TEXT_CONTRAST_MIN):
    """Return ``color`` adjusted until it reads as text on ``background``.

    An accent is chosen to look right as a fill, and measured as text it
    often fails: the presets' link colours reach 2.0 to 4.1 against the
    bubbles they sit on. Keep the hue and saturation, which are what make
    it the accent, and walk the lightness away from the background until
    the pair reaches ``minimum``. A colour that already passes is returned
    untouched.
    """
    # An invalid colour, or one that already reads, is returned as is.
    text, behind = QColor(color), QColor(background)
    if not text.isValid() or contrast_ratio(text, behind) >= minimum:
        return text.name() if text.isValid() else color
    hue, saturation, lightness, _alpha = text.getHsl()
    # Go towards whichever end can reach more contrast with this background.
    lighter = contrast_ratio(QColor("#ffffff"), behind) >= contrast_ratio(
        QColor("#000000"), behind
    )
    step = 1 if lighter else -1
    candidate = text
    # Step the lightness one unit at a time until the contrast is enough or
    # the lightness runs out of range.
    while 0 < lightness < 255:
        lightness += step
        candidate = QColor.fromHsl(hue, saturation, lightness)
        if contrast_ratio(candidate, behind) >= minimum:
            break
    return candidate.name()


# --- Surfaces ----------------------------------------------------------------
# Contrast a surface aims for against its ground, and the lowest one that
# still reads as separate.
SURFACE_TARGET_RATIO = 1.25
SURFACE_FLOOR_RATIO = 1.20
# How fast saturation bleeds per lightness step, and the most it may lose.
_SATURATION_DECAY_SCALE = 95.0
_MAX_SATURATION_DECAY = 0.62


def _stepped(hue, saturation, lightness, alpha, direction, step):
    """One candidate surface: lightness moved by `step`, chroma bled by it."""
    # Move the lightness within 0-255 and scale the saturation down with the
    # distance travelled, capped so some colour always remains.
    moved = max(0, min(255, lightness + direction * step))
    decay = 1.0 - min(_MAX_SATURATION_DECAY, step / _SATURATION_DECAY_SCALE)
    return QColor.fromHsl(hue, int(saturation * decay), moved, alpha)


@dataclass(frozen=True)
class Surface:
    """A drawable surface: gradient stops, its flat mid tone, and a hairline."""

    top: str
    mid: str
    bottom: str
    border: str
    ratio: float

    def gradient(self, vertical=True):
        """QSS gradient string for this surface."""
        # Top-to-bottom gradient, or a diagonal one when not vertical.
        coords = "x1:0,y1:0,x2:0,y2:1" if vertical else "x1:0,y1:0,x2:1,y2:1"
        return f"qlineargradient({coords}," f"stop:0 {self.top}, stop:1 {self.bottom})"


def solve_surface(
    behind, is_dark, target=SURFACE_TARGET_RATIO, spread=None, lighter=None
):
    """Build a surface that provably separates from the colour behind it.

    Walks lightness away from `behind` (up on dark grounds, down on light ones),
    bleeding saturation as it goes, and stops at the first step that reaches
    `target`. When a palette cannot reach the target at all, the best available
    step is used rather than failing, so an extreme preset degrades instead of
    breaking.

    `lighter` overrides that direction for surfaces whose role fixes it. A code
    card has to recede whatever the theme: lifting it on a dark theme not only
    reads wrong, it makes the card light enough that the syntax highlighter
    picks its *light* palette, so a dark theme ends up with navy keywords on a
    grey block.
    """
    # An unparsable ground falls back to mid grey so a surface still forms.
    pane = QColor(behind)
    if not pane.isValid():
        pane = QColor("#808080")
    hue, saturation, lightness, alpha = pane.getHsl()
    # Lift on dark grounds and sink on light ones, unless the caller fixed it.
    go_lighter = is_dark if lighter is None else lighter
    direction = 1 if go_lighter else -1

    # Walk away from the ground, remembering the best step so far, and stop
    # at the target or at the end of the lightness range.
    best_step, best_ratio, best = 0, 1.0, pane
    for step in range(1, 140):
        candidate = _stepped(hue, saturation, lightness, alpha, direction, step)
        ratio = contrast_ratio(pane, candidate)
        if ratio > best_ratio:
            best_step, best_ratio, best = step, ratio, candidate
        if ratio >= target:
            break
        if candidate.lightness() in (0, 255):
            break

    # Spread gradient stops evenly above and below the chosen mid tone.
    mid_hue, mid_saturation, mid_lightness, mid_alpha = best.getHsl()
    gap = spread if spread is not None else max(5, best_step // 2)
    top = QColor.fromHsl(
        mid_hue, mid_saturation, max(0, min(255, mid_lightness + gap)), mid_alpha
    )
    bottom = QColor.fromHsl(
        mid_hue, mid_saturation, max(0, min(255, mid_lightness - gap)), mid_alpha
    )
    # The hairline continues the direction of the lift.
    border = top.lighter(115) if is_dark else bottom.darker(107)
    return Surface(
        top=top.name(),
        mid=best.name(),
        bottom=bottom.name(),
        border=border.name(),
        ratio=round(best_ratio, 3),
    )


def tint(color, alpha):
    """An rgba() string for `color` at `alpha` (0-1), for accent washes."""
    # An unparsable colour falls back to mid grey rather than failing.
    base = QColor(color)
    if not base.isValid():
        base = QColor("#808080")
    return f"rgba({base.red()},{base.green()},{base.blue()},{alpha:.3f})"


# --- The token set -----------------------------------------------------------
@dataclass(frozen=True)
class UiTokens:
    """Every value the interface draws with, resolved for one theme."""

    is_dark: bool
    ui_font: str
    mono_font: str

    pane: str
    text: str
    dim: str
    accent: str
    accent_soft: str
    accent_line: str

    user: Surface
    assistant: Surface
    control: Surface
    code_bg: str
    code_text: str

    radius: int = 14
    radius_small: int = 10
    radius_pill: int = 11
    gap: int = 10
    pad: int = 12

    # Chrome typography (buttons, tabs, labels, dialogs) is in pixels and
    # does not follow the chat font size setting.
    chrome_font_size: int = 13
    chrome_label_size: int = 10

    # Transcript typography is in points, the unit of the chat font size
    # setting. Each size has exactly one name here, so a reader never has to
    # ask which of two fields a widget should use.
    chat_font: str = ASSISTANT_CONF_DEFAULTS["chat_font_family"]
    chat_font_size: int = ASSISTANT_CONF_DEFAULTS["chat_font_size"]
    chat_label_size: int = 10
    chat_line_height: float = ASSISTANT_CONF_DEFAULTS["chat_line_height"]
    bubble_padding: int = ASSISTANT_CONF_DEFAULTS["bubble_padding"]
    bubble_radius: int = ASSISTANT_CONF_DEFAULTS["bubble_border_radius"]
    bubble_spacing: int = ASSISTANT_CONF_DEFAULTS["bubble_spacing"]
    bubble_corner: int = 5
    bubble_label_gap: int = 6
    shadow_blur: int = 22
    shadow_offset: int = 6
    shadow_alpha: int = 150
    user_text: str = ""
    user_label: str = ""
    theme_colors: dict = field(default_factory=dict)

    extra: dict = field(default_factory=dict)


def ghost_palette(tokens):
    """Colours for an inline suggestion, derived from the assistant's accent.

    Returns the ``(foreground, background, underline)`` triple the ghost text
    manager expects. Three properties are load-bearing and must survive any
    recolour: the background keeps an alpha, the underline stays dotted, and
    the text stays italic, because that combination is how the manager
    recognises its own selection when clearing it.

    The suggestion sits on the editor's ground, not the chat pane's, so the
    accent is softened rather than used at full strength: it has to read as
    provisional text, not as a highlight.
    """
    # Start from the accent, or a default blue when it cannot be parsed.
    accent = QColor(tokens.accent)
    if not accent.isValid():
        accent = QColor("#5ac8fa")

    hue, saturation, lightness, _ = accent.getHsl()
    # Dark editors get light, muted text on a dark wash; light editors the
    # reverse. Both keep a translucent background.
    if tokens.is_dark:
        foreground = QColor.fromHsl(
            hue, int(saturation * 0.55), min(235, lightness + 40)
        )
        background = QColor.fromHsl(
            hue, int(saturation * 0.60), max(38, lightness - 62)
        )
        background.setAlpha(150)
    else:
        foreground = QColor.fromHsl(
            hue, int(saturation * 0.70), max(60, lightness - 55)
        )
        background = QColor.fromHsl(
            hue, int(saturation * 0.45), min(232, lightness + 78)
        )
        background.setAlpha(130)
    # The dotted underline uses the text colour.
    underline = QColor(foreground)
    return foreground, background, underline


def build_tokens(theme_colors, is_dark, *, appearance=None):
    """Resolve one theme's colour dict into the full token set.

    `theme_colors` is the mapping `chat_themes.get_theme_colors` returns, so
    presets and user overrides flow through unchanged and this module never
    needs its own palette.

    Transcript sizes are points, separate from chrome's pixel sizes. Inputs
    are passed in rather than read from configuration so direct updates use
    the same settings schema as the pane.
    """
    # The pane ground and accent anchor every derived colour.
    pane = theme_colors.get("assistant_bg", "#252525" if is_dark else "#f0f0f0")
    accent = theme_colors.get("link_color", "#5ac8fa")
    # Transcript appearance settings, with defaults filled in.
    values = resolve_appearance(appearance)
    family = values["chat_font_family"]
    # The generic family resolves to the best installed interface font.
    if family == "sans-serif":
        family = resolve_font(UI_FONT_CANDIDATES)

    # Assemble the token set: fonts, base colours, solved surfaces, code
    # colours and transcript sizes.
    return UiTokens(
        is_dark=is_dark,
        ui_font=resolve_font(UI_FONT_CANDIDATES),
        mono_font=resolve_font(MONO_FONT_CANDIDATES, fallback="monospace"),
        pane=pane,
        text=theme_colors.get("assistant_text", "#e8ecf6" if is_dark else "#1a1a1a"),
        dim=theme_colors.get("assistant_label", "#8b93a7"),
        accent=accent,
        accent_soft=tint(accent, 0.15),
        accent_line=tint(accent, 0.34),
        user=solve_surface(theme_colors.get("user_bg", accent), is_dark),
        assistant=solve_surface(pane, is_dark),
        control=solve_surface(pane, is_dark, target=1.18),
        code_bg=theme_colors.get("code_block_bg", "#1e1e1e"),
        code_text=theme_colors.get("code_block_text", "#dcdcdc"),
        chat_font=family,
        chat_font_size=values["chat_font_size"],
        # The role label above a bubble scales with the text below it, but
        # never below a size that is still legible.
        chat_label_size=max(8, round(values["chat_font_size"] * 0.78)),
        chat_line_height=values["chat_line_height"],
        bubble_padding=values["bubble_padding"],
        bubble_radius=values["bubble_border_radius"],
        bubble_spacing=values["bubble_spacing"],
        shadow_alpha=150 if is_dark else 60,
        user_text=theme_colors.get("user_text", "#e8ecf6" if is_dark else "#1a1a1a"),
        user_label=theme_colors.get("user_label", "#8b93a7"),
        theme_colors=dict(theme_colors),
    )


# Notice levels that must stand out from ordinary assistant messages.
ALERT_LEVELS = ("error", "warning")


def notice_accent(tokens, level):
    """The colour that marks a notice of ``level`` on its bubble.

    Every preset names a colour for errors and for warnings
    (``error_label``, ``warning_label``). It is drawn as the bubble's label
    and edge, so it is solved for contrast against the assistant surface
    the notice sits on. Other levels, and a theme without the key, use the
    ordinary accent: an info notice is not an alarm.
    """
    # Only alert levels look up their own colour; the result is then made
    # readable on the assistant surface.
    color = tokens.theme_colors.get(f"{level}_label") if level in ALERT_LEVELS else None
    return readable_on(color or tokens.accent, tokens.assistant.mid)


def transcript_theme(tokens, overrides=None, role=None):
    """Derive the colours of a bubble's content, keeping explicit overrides.

    ``role`` names whose bubble the content sits in. The user's bubble has
    its own surface, so the accent-coloured text inside it (links, inline
    code) is solved against that surface and not the assistant's: the same
    blue that reads on a grey bubble disappears on a blue one.
    """
    # Start from the theme and pick the surface the content sits on.
    theme = dict(tokens.theme_colors)
    overrides = overrides or {}
    surface = tokens.user if role == ROLE_USER else tokens.assistant
    # The code card always recedes from the assistant bubble.
    card = solve_surface(
        tokens.assistant.mid, tokens.is_dark, target=1.35, lighter=False
    )
    # Inline code is accent text on an accent-tinted chip, so its text is
    # measured against the chip as it shows over the bubble.
    chip = overrides.get("inline_code_bg", tint(tokens.accent, 0.18))
    derived = {
        "code_block_bg": card.mid,
        "inline_code_bg": chip,
        "inline_code_text": readable_on(tokens.accent, composite(chip, surface.mid)),
        "link_color": readable_on(tokens.accent, surface.mid),
    }
    # Derived colours fill in only what the caller did not override.
    theme.update({key: value for key, value in derived.items() if key not in overrides})
    # The language label and unhighlighted code sit on the code card, which
    # is derived above. The preset's own colours for them were written for
    # the preset's own card and can vanish on this one (a pale grey meant
    # for a dark block, on a light card), so both are solved against the
    # card that is actually drawn.
    card_text = {
        "lang_label": tokens.dim,
        "code_block_text": theme["code_block_text"],
    }
    for key, color in card_text.items():
        if key not in overrides:
            theme[key] = readable_on(color, theme["code_block_bg"])
    return theme
