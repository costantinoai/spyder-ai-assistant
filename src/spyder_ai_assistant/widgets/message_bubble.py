"""A transcript built from message widgets rather than one text document.

Qt's rich-text engine cannot round a corner: `border-radius` inside a
QTextDocument is parsed and discarded, which is why the old transcript shipped
a `bubble_border_radius` setting that did nothing at any value. Widgets have no
such limit, so each message becomes a `QFrame` carrying its own gradient,
hairline, radius, shadow, alignment and width, and the markdown pipeline keeps
rendering only the *content* inside it.

The content still goes through a `QTextBrowser`, so tables, lists, blockquotes
and highlighted code render exactly as before. Each is sized to its own
document, because a bubble must hug its text rather than take a fixed height.

Cost of this shape, measured before choosing it: 1,000 messages occupy about
31 MB and repaint in roughly 7 ms regardless of conversation length, since only
visible bubbles paint. A web engine cost 289 MB for a single view before any
messages existed.
"""

from __future__ import annotations

import math
import time

from qtpy.QtCore import QEvent, Qt, QTimer, QUrl, Signal
from qtpy.QtGui import QColor, QFont, QGuiApplication, QTextBlockFormat, QTextCursor
from qtpy.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from spyder_ai_assistant.utils.chat_themes import (
    get_theme_colors,
    parse_color_overrides,
)
from spyder_ai_assistant.utils.markdown_render import MarkdownRenderer
from spyder_ai_assistant.utils.transcript import (
    RENDERER_APPEARANCE_KEYS,
    ROLE_ASSISTANT,
    ROLE_NOTICE,
    ROLE_USER,
    SCROLL_BOTTOM_THRESHOLD_PX,
    STARTER_ACTIONS,
    STREAM_RENDER_INTERVAL_MS,
    dispatch_anchor,
    has_code_block,
    next_stream_interval_ms,
    open_web_link,
    replay_messages,
    resolve_appearance,
    split_thinking,
    thinking_html,
)
from spyder_ai_assistant.utils.ui_tokens import (
    ALERT_LEVELS,
    build_tokens,
    notice_accent,
    tint,
    transcript_theme,
)

# How much of the pane one bubble may occupy. The remainder is the gutter that
# shows which side a turn belongs to; without it every turn looks alike. A
# maximum width alone does not achieve this: the frame still shrinks to its
# content, so the row carries stretch factors instead.
BUBBLE_WIDTH_SHARE = 78
GUTTER_SHARE = 22

# A drop shadow renders its whole widget into an off-screen image and blurs
# it, so what it costs follows the bubble's height and not what is visible.
# Measured: five bubbles of 11,000 px cost 132 ms per scroll step with
# shadows and 4 ms without, and a 500-line reply spent two thirds of every
# stream frame on its shadow. Past about one screen of height the shadow is
# only ever seen along an edge, so a bubble that tall is drawn without it.
SHADOW_MAX_BUBBLE_HEIGHT = 1200

ROLE_LABELS = {ROLE_USER: "YOU", ROLE_ASSISTANT: "ASSISTANT"}

# Appearance keys that decide the palette. While none of them changes, a
# transcript keeps the colours of the tokens it already has.
THEME_APPEARANCE_KEYS = ("theme_preset", "theme_color_overrides", "is_dark")


class BubbleBrowser(QTextBrowser):
    """A bubble's text view whose links also answer to the keyboard.

    Qt activates a focused link on Return and Enter. Space is the key people
    expect on a control, so all three are sent to the same ``anchorClicked``
    signal a mouse click emits: one handler serves every route.
    """

    def keyPressEvent(self, event):
        """Activate the link under the text cursor, otherwise defer to Qt."""
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            anchor = self.textCursor().charFormat().anchorHref()
            if anchor:
                self.anchorClicked.emit(QUrl(anchor))
                event.accept()
                return
        super().keyPressEvent(event)


class StreamBuffer:
    """Holds back markup that is still arriving, so it is never painted raw.

    Two things flash on screen without this. A ``<think>`` tag split across
    chunks paints its prefix (``<th``) as literal text before vanishing when
    the rest lands, and a fence paints ``` and then ```python as prose until
    the block's body arrives. Both are one defect: text that only becomes
    meaningful when complete gets rendered while still partial.

    So withhold a trailing fragment that could still become markup, and release
    it as soon as it either completes or proves to be ordinary text.
    """

    #: Longest prefix worth withholding, the length of ``<think>``.
    MAX_HELD = 7

    def __init__(self):
        """Start with nothing received."""
        self._text = ""

    def add(self, chunk):
        """Absorb a chunk and return the text that is safe to render now."""
        self.append(chunk)
        return self.safe_text()

    def append(self, chunk):
        """Buffer a token without scanning markup until the next render frame."""
        self._text += chunk

    def safe_text(self):
        """Everything except a trailing fragment that may still be markup."""
        held = self._pending_length()
        return self._text[: len(self._text) - held] if held else self._text

    def full_text(self):
        """Everything received, including whatever is currently withheld."""
        return self._text

    def clear(self):
        """Forget the stream, ready for the next reply."""
        self._text = ""

    def _pending_length(self):
        """How many trailing characters form an incomplete tag or fence."""
        text = self._text
        if not text:
            return 0

        # An unterminated tag: hold from '<' onward until '>' arrives. Only a
        # short run can still become a tag we care about, so a stray '<' in
        # prose is released rather than stalling the stream.
        angle = text.rfind("<")
        if angle != -1 and ">" not in text[angle:]:
            if len(text) - angle <= self.MAX_HELD:
                return len(text) - angle

        # An opening fence. The renderer draws an *unclosed* block as a partial
        # code card, but only once it has a body, so withholding until the
        # closing fence would keep a long block invisible while it streams.
        # Hold only while the opener itself is still meaningless as markup.
        if text.count("```") % 2 == 1:
            opener = text.rfind("```")
            newline = text.find("\n", opener)
            if newline == -1:
                # The info string is still arriving: ``` or ```pyth
                return len(text) - opener
            if newline == len(text) - 1:
                # Opener complete, body empty. This is the frame where the
                # reported flash happened, with ```python shown as prose.
                return len(text) - opener
            return 0

        # An inline code span on the current line, the same defect at a smaller
        # scale. A closing ``` also lands on a line, so skip lines carrying a
        # fence or its three backticks read as one unbalanced span.
        line_start = text.rfind("\n") + 1
        trailing = text[line_start:]
        if "```" in trailing:
            return 0
        if trailing.count("`") % 2 == 1:
            return len(text) - (line_start + trailing.rfind("`"))
        return 0


class MessageBubble(QFrame):
    """One message: a rounded, gradient surface wrapping rendered content."""

    def __init__(self, role, tokens, label=None, level=None, parent=None):
        """Build the frame, its optional role label and its text view.

        ``role`` picks the surface and the tightened corner; ``label`` is the
        small heading above the text (YOU, ASSISTANT, ERROR...), hidden when
        empty, as on the empty-tab guidance. ``level`` is a notice's level
        ("error", "warning", "info"); errors and warnings are marked on the
        label and the edge.
        """
        super().__init__(parent)
        self._role = role
        self._level = level
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._label = QLabel(label or "", self)
        self._label.setVisible(bool(label))
        layout.addWidget(self._label)

        self._body = BubbleBrowser(self)
        self._body.document().setUndoRedoEnabled(False)
        self._body.viewport().installEventFilter(self)
        self._body.setFrameShape(QFrame.NoFrame)
        self._body.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._body.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._body.setOpenExternalLinks(False)
        self._body.setOpenLinks(False)
        self._body.setTextInteractionFlags(
            Qt.TextSelectableByMouse
            | Qt.TextSelectableByKeyboard
            | Qt.LinksAccessibleByMouse
            | Qt.LinksAccessibleByKeyboard
        )
        layout.addWidget(self._body)

        # Effects are owned by Qt; replacing them on every theme update also
        # discards their paint cache. Keep one and update its parameters.
        self._shadow = QGraphicsDropShadowEffect(self)
        self.setGraphicsEffect(self._shadow)
        # ``apply_tokens`` skips its work when handed the tokens already in
        # force, so the bubble starts with none and the first call styles it.
        self._tokens = None
        self.apply_tokens(tokens)

    # --- content ---------------------------------------------------------
    @property
    def anchor_clicked(self):
        """The body's anchor signal, so a list can route actions centrally."""
        return self._body.anchorClicked

    def set_html(self, html):
        """Replace the bubble's content and resize it to the new document."""
        self._body.setHtml(html)
        if self._tokens is not None:
            # Qt ignores CSS line-height in several rich-text containers.
            # Set actual block geometry so the line-height control has effect.
            block = self._body.document().begin()
            while block.isValid():
                # pre-wrap makes code blocks report nonBreakableLines=False.
                # Their block background identifies the card; leave its line
                # spacing intact or Qt paints separated background stripes.
                if block.blockFormat().background().style() == Qt.NoBrush:
                    cursor = QTextCursor(block)
                    fmt = block.blockFormat()
                    fmt.setLineHeight(
                        self._tokens.chat_line_height * 100,
                        QTextBlockFormat.ProportionalHeight,
                    )
                    cursor.setBlockFormat(fmt)
                block = block.next()
        self._resize_to_document()

    def html(self):
        """The rendered content as Qt holds it, for tests and restyling."""
        return self._body.toHtml()

    def plain_text(self):
        """The content without markup, as a reader would copy it."""
        return self._body.toPlainText()

    def _resize_to_document(self):
        """Height the body to its content, wrapping at the width it paints into.

        The viewport is the surface the document actually renders onto, so the
        wrap width has to match it. Reading the widget's width instead leaves
        the document laid out at Qt's default 100px until the first real
        layout arrives, and a code block then wraps narrower than the card it
        paints inside: the continuation lines land on the bubble, outside the
        card's background.

        Before any layout there is no honest width to use, so do nothing and
        let ``resizeEvent`` call back once there is one.
        """
        width = self._body.viewport().width()
        if width <= 1:
            margins = self.layout().contentsMargins()
            width = self.width() - margins.left() - margins.right()
        if width <= 1:
            return
        document = self._body.document()
        document.setTextWidth(width)
        height = document.size().height() - self._trailing_space(document)
        self._body.setFixedHeight(int(height) + 2)
        # Decided here because this is where the height is known, for a
        # finished message and for every frame of a growing one alike.
        self._shadow.setEnabled(height <= SHADOW_MAX_BUBBLE_HEIGHT)

    @staticmethod
    def _trailing_space(document):
        """The empty space Qt reserves under the last content of a message.

        Two things put blank space at the bottom of a bubble, with nothing
        to match it at the top:

        - Proportional line height adds its extra spacing after every line,
          the last one included. Between lines that is the spacing the
          setting asks for; under the last line it is half an empty line.
        - A document cannot end in a table, so after the Copy/Apply row of a
          closing code block Qt appends an empty paragraph: a whole line.

        Both are measured rather than computed: whatever the document claims
        beyond the bottom of its last real content, and its margin, is that
        space.
        """
        block = document.lastBlock()
        rect = document.documentLayout().blockBoundingRect(block)
        if not block.text() and block.blockNumber() > 0:
            # The paragraph Qt appended: the content ends where it begins.
            content_bottom = rect.top()
        elif (
            block.blockFormat().lineHeightType() == QTextBlockFormat.ProportionalHeight
        ):
            content_bottom = rect.bottom()
        else:
            # A code card keeps its natural spacing and has nothing to trim.
            return 0.0
        claimed = document.size().height() - document.documentMargin()
        return max(0.0, claimed - content_bottom)

    def resizeEvent(self, event):
        """Re-wrap the text when the bubble itself changes width."""
        super().resizeEvent(event)
        self._resize_to_document()

    def eventFilter(self, watched, event):
        """Re-wrap when the text view's viewport resizes.

        The viewport is what the document paints into, and it can change
        size without the frame doing so (a scrollbar appearing in the pane).
        """
        if watched is self._body.viewport() and event.type() == QEvent.Resize:
            self._resize_to_document()
        return super().eventFilter(watched, event)

    # --- appearance ------------------------------------------------------
    def apply_tokens(self, tokens):
        """Restyle from the current design tokens."""
        if tokens is None or tokens == self._tokens:
            return
        self._tokens = tokens
        pad = tokens.bubble_padding
        self.layout().setContentsMargins(pad, pad, pad, pad)
        self.layout().setSpacing(tokens.bubble_label_gap)
        surface = tokens.user if self._role == ROLE_USER else tokens.assistant
        # The corner nearest the speaker is tightened, which is what makes a
        # bubble read as coming *from* a side rather than floating.
        tight = (
            f"border-bottom-right-radius: {min(tokens.bubble_corner, tokens.bubble_radius)}px;"
            if self._role == ROLE_USER
            else f"border-bottom-left-radius: {min(tokens.bubble_corner, tokens.bubble_radius)}px;"
        )
        # An error or a warning is marked on the label and on the edge, in
        # the preset's own colour for that level; everything else keeps the
        # surface's hairline and the accent.
        alert = (
            notice_accent(tokens, self._level) if self._level in ALERT_LEVELS else None
        )
        border = tint(alert, 0.55) if alert else surface.border
        self.setStyleSheet(
            "MessageBubble {"
            f" background: {surface.gradient()};"
            f" border: 1px solid {border};"
            f" border-radius: {tokens.bubble_radius}px; {tight} }}"
        )
        self._shadow.setBlurRadius(tokens.shadow_blur)
        self._shadow.setXOffset(0)
        self._shadow.setYOffset(tokens.shadow_offset)
        self._shadow.setColor(QColor(0, 0, 0, tokens.shadow_alpha))

        label_color = (
            tokens.user_label if self._role == ROLE_USER else (alert or tokens.accent)
        )
        self._label.setStyleSheet(
            f"color: {label_color}; font-family: '{tokens.chat_font}';"
            f" font-size: {tokens.chat_label_size}pt; letter-spacing: 1.3px;"
            " border: none; background: transparent;"
        )
        self._body.setStyleSheet(
            "QTextBrowser { background: transparent; border: none;"
            f" color: {tokens.user_text if self._role == ROLE_USER else tokens.text};"
            f" font-family: '{tokens.chat_font}';"
            f" font-size: {tokens.chat_font_size}pt; }}"
        )
        # A newly inserted bubble may not be polished until the next layout.
        # Set the document font now so sizing and HTML use the requested size.
        font = QFont(tokens.chat_font, tokens.chat_font_size)
        self._body.setFont(font)
        self._body.document().setDefaultFont(font)
        self._resize_to_document()


class MessageRow(QWidget):
    """A bubble plus its gutter, which is what aligns a turn to one side."""

    def __init__(self, bubble, role, parent=None):
        """Place ``bubble`` on the side its ``role`` speaks from.

        ``source`` holds the message's original text. The transcript sets it
        after building the row, so restyling can render the message again
        without asking the session for its history.
        """
        super().__init__(parent)
        self.bubble = bubble
        self.role = role
        self.source = ""
        self.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if role == ROLE_USER:
            layout.addStretch(GUTTER_SHARE)
            layout.addWidget(bubble, BUBBLE_WIDTH_SHARE)
            self._gutter_index = 0
        else:
            layout.addWidget(bubble, BUBBLE_WIDTH_SHARE)
            layout.addStretch(GUTTER_SHARE)
            self._gutter_index = 1

    def set_full_width(self, full):
        """Give the bubble the whole row, or return its gutter.

        The gutter is a stretch in the row's layout; taking its share away
        lets the bubble fill the row without touching the bubble itself.
        """
        self.layout().setStretch(self._gutter_index, 0 if full else GUTTER_SHARE)


class MessageList(QScrollArea):
    """The transcript: a scrolling column of message bubbles.

    Exposes the same surface the single-document transcript did, so a session
    can be handed either one.
    """

    sig_apply_code_requested = Signal(str)
    sig_starter_action = Signal(str)

    def __init__(self, parent=None, renderer=None, tokens=None, appearance=None):
        """Build an empty transcript showing the empty-tab guidance.

        ``appearance`` holds settings values (fonts, bubble geometry, theme);
        ``tokens`` is the pane's resolved design token set. Either may be
        missing: a transcript built before the pane is styled, or on its own
        in a test, resolves what it was not given from the settings defaults.
        ``renderer`` lets a caller supply the markdown renderer; by default
        each transcript owns one, because the renderer holds the code blocks
        that this tab's Copy and Apply links index into.
        """
        super().__init__(parent)
        self.setObjectName("aiChatTranscript")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setAccessibleName("Chat transcript")

        initial = {"is_dark": tokens.is_dark if tokens else False}
        if tokens is not None:
            initial.update(self._token_appearance(tokens))
        initial.update(appearance or {})
        self._appearance = resolve_appearance(initial)
        self._tokens = tokens or self._make_tokens()
        # The first tab is built before pane styling. It still needs a real
        # renderer: raw text passed to setHtml loses tags and code actions.
        self._renderer = (
            renderer if renderer is not None else self._build_renderer(ROLE_ASSISTANT)
        )
        # The user's bubble is a different surface, so its links and inline
        # code need colours solved against it. A second renderer carries that
        # theme; user messages never register code blocks, so the Copy and
        # Apply indices stay with the first one.
        self._user_renderer = self._build_renderer(ROLE_USER)
        # The messages and the streaming answer, then the scroll behaviour
        # with its jump-to-bottom button, then the column the bubbles go in.
        self._init_stream_state()
        self._init_scroll_state()
        self._build_canvas()
        self._placeholder_row = None
        self._show_placeholder()

    def _init_stream_state(self):
        """Start with no rows and no streaming answer, and set the render timer.

        Streamed chunks are rendered in frames rather than one by one; the
        single-shot timer schedules the next frame.
        """
        # The bubble rows, and the answer being streamed into its bubble.
        self._rows = []
        self._stream = StreamBuffer()
        self._stream_bubble = None
        self._stream_row = None
        self._stream_dirty = False
        self._last_safe = None
        # When the last stream frame ended, and how long to wait after it.
        # The wait follows the cost of that frame (see
        # ``next_stream_interval_ms``).
        self._last_stream_render = 0.0
        self._stream_interval_ms = STREAM_RENDER_INTERVAL_MS
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_stream)

    def _init_scroll_state(self):
        """Set up following the bottom, the scroll timer and the scroll button."""
        # Scroll state. ``_follow_bottom`` is the reader's intent: True while
        # they sit at the end of the conversation, False once they scroll up
        # to read. ``_programmatic_scroll`` marks moves this widget makes
        # itself, so they are not mistaken for the reader's.
        self._follow_bottom = True
        self._programmatic_scroll = False
        self._batch_render = False
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._settle_scroll)

        # Built before the scrollbar signals are connected: their handlers
        # position this button, and the first range change can arrive as
        # soon as _build_canvas installs the canvas.
        self._scroll_btn = QToolButton(self)
        self._scroll_btn.setObjectName("aiChatScrollBottom")
        self._scroll_btn.setText("↓")
        self._scroll_btn.setToolTip("Scroll to bottom")
        self._scroll_btn.setAccessibleName("Scroll to bottom")
        self._scroll_btn.setFixedSize(32, 32)
        self._scroll_btn.hide()
        self._scroll_btn.clicked.connect(self._on_scroll_to_bottom_clicked)

        self.verticalScrollBar().valueChanged.connect(self._on_scroll_moved)
        self.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)

    def _build_canvas(self):
        """Create the transparent column the bubbles are stacked in.

        A stretch at the end keeps the bubbles at the top while they do not
        fill the view.
        """
        self._canvas = QWidget()
        self._canvas.setStyleSheet("background: transparent;")
        self._column = QVBoxLayout(self._canvas)
        self._column.setContentsMargins(
            self._tokens.pad, self._tokens.pad, self._tokens.pad, self._tokens.pad
        )
        self._column.setSpacing(self._tokens.bubble_spacing)
        self._column.addStretch(1)
        self.setWidget(self._canvas)

    # --- appearance ------------------------------------------------------
    @staticmethod
    def _token_appearance(tokens):
        """The typography/geometry portion of an externally supplied token set."""
        return {
            "chat_font_family": tokens.chat_font,
            "chat_font_size": tokens.chat_font_size,
            "chat_line_height": tokens.chat_line_height,
            "bubble_padding": tokens.bubble_padding,
            "bubble_border_radius": tokens.bubble_radius,
            "bubble_spacing": tokens.bubble_spacing,
            "is_dark": tokens.is_dark,
        }

    def _build_renderer(self, role):
        """A markdown renderer themed for the bubble ``role`` speaks from."""
        return MarkdownRenderer(
            transcript_theme(self._tokens, self._overrides(), role=role),
            **{key: self._appearance[key] for key in RENDERER_APPEARANCE_KEYS},
            is_dark=self._tokens.is_dark,
        )

    def _renderer_for(self, role):
        """The renderer whose theme matches the surface ``role`` sits on."""
        return self._user_renderer if role == ROLE_USER else self._renderer

    def _overrides(self):
        """The user's explicit colour overrides, parsed from their setting."""
        return parse_color_overrides(self._appearance["theme_color_overrides"])

    def _make_tokens(self, previous=None):
        """Resolve design tokens from this transcript's own appearance.

        ``previous`` is the appearance in force before the change being
        applied; None means there are no tokens yet. Tokens handed in by the
        pane carry colours but not the name of the preset they came from, so
        the stored preset can be stale. While no theme key changes, the
        colours of the current tokens are therefore kept, and only an actual
        theme change resolves the palette again from the stored preset.
        """
        theme_changed = previous is None or any(
            self._appearance[key] != previous[key] for key in THEME_APPEARANCE_KEYS
        )
        if theme_changed:
            colors = get_theme_colors(
                self._appearance["theme_preset"],
                self._appearance["is_dark"],
                self._overrides(),
            )
        else:
            colors = self._tokens.theme_colors
        return build_tokens(
            colors, self._appearance["is_dark"], appearance=self._appearance
        )

    def apply_tokens(self, tokens):
        """Apply tokens through the same restyling path as direct settings."""
        if tokens is None:
            return
        self.update_appearance(tokens=tokens, **self._token_appearance(tokens))

    def _style_bubbles(self, tokens):
        """Update widget styling, including the non-conversation placeholder."""
        self._tokens = tokens
        self._column.setSpacing(tokens.bubble_spacing)
        for row in self._rows:
            row.bubble.apply_tokens(tokens)
        if self._placeholder_row is not None:
            self._placeholder_row.bubble.apply_tokens(tokens)
            self._placeholder_row.bubble.set_html(self._placeholder_html())

    def update_appearance(self, tokens=None, **kwargs):
        """Honor direct settings and re-render existing content once.

        ``kwargs`` are settings values; ``tokens`` is the pane's token set
        when the pane drives the change, and is resolved here otherwise.
        Rows retain source text, so restyling includes notices and reasoning
        without reconstructing session history or losing an active stream.
        Tracking is rebuilt in row order to keep every code anchor stable.
        """
        appearance = resolve_appearance({**self._appearance, **kwargs})
        old = self._appearance
        self._appearance = appearance
        tokens = tokens or self._make_tokens(previous=old)
        if appearance == old and tokens == self._tokens:
            return
        changes = {
            key: appearance[key]
            for key in RENDERER_APPEARANCE_KEYS
            if appearance[key] != old[key]
        }
        for role in (ROLE_ASSISTANT, ROLE_USER):
            role_changes = dict(changes)
            if tokens != self._tokens:
                role_changes.update(
                    theme=transcript_theme(tokens, self._overrides(), role=role),
                    is_dark=tokens.is_dark,
                )
            self._renderer_for(role).update(**role_changes)
        position = self.verticalScrollBar().value()
        self._programmatic_scroll = True
        try:
            self._style_bubbles(tokens)
            self._renderer.clear_code_blocks()
            for row in self._rows:
                streaming = row is self._stream_row
                source = self._stream.safe_text() if streaming else row.source
                row.bubble.set_html(
                    self._render_content(
                        source,
                        row.role,
                        track_code_blocks=row.role == ROLE_ASSISTANT and not streaming,
                    )
                )
        finally:
            self._programmatic_scroll = False
        if self._follow_bottom:
            self._scroll_to_bottom()
        else:
            self.verticalScrollBar().setValue(position)

    # --- building blocks -------------------------------------------------
    def _render(self, text, role, track_code_blocks=False):
        """Markdown to the HTML one bubble shows.

        ``role`` picks the renderer themed for that bubble's surface.
        ``track_code_blocks`` registers the message's code blocks with the
        renderer, which is what gives them Copy and Apply links.
        """
        html = self._renderer_for(role).render(
            text, track_code_blocks=track_code_blocks
        )
        # The markdown pipeline terminates prose with a break for document
        # appends. An individual bubble needs no extra empty line at its end.
        return html.removesuffix("<br>")

    def _render_content(self, text, role, track_code_blocks=False):
        """Keep reasoning distinct and never register its example code."""
        if role != ROLE_ASSISTANT:
            return self._render(text, role)
        thinking, response, closed = split_thinking(text)
        html = ""
        if thinking:
            html = thinking_html(
                self._renderer,
                thinking,
                "Thought" if closed else "Thinking...",
                self._tokens.chat_font,
                self._tokens.chat_font_size,
            )
        return html + self._render(response, role, track_code_blocks=track_code_blocks)

    def _show_placeholder(self):
        """Explain an empty tab, and offer prompts that start a conversation.

        The single-document transcript grew this guidance last round; a blank
        pane gives a new user nothing to act on. The starter links reuse the
        same anchors the transcript already emits, so activation routes through
        one place, and the prompts fill the input rather than sending, since a
        starter that fired immediately would spend a model call on a guess.
        """
        if self._placeholder_row is not None or self._rows:
            return
        bubble = MessageBubble(ROLE_NOTICE, self._tokens, parent=self._canvas)
        bubble.set_html(self._placeholder_html())
        bubble.anchor_clicked.connect(self._on_anchor)
        row = MessageRow(bubble, ROLE_ASSISTANT, parent=self._canvas)
        self._column.insertWidget(self._column.count() - 1, row)
        self._placeholder_row = row

    def _placeholder_html(self):
        """Guidance is regenerated when either font or colors change."""
        tokens = self._tokens
        # The anchor carries the starter's index, not its prompt: a prompt
        # with spaces is not a valid URL and Qt would hand back nothing.
        links = "".join(
            f'<a href="starter://{index}" '
            f'style="color:{tokens.accent};text-decoration:none;">{label}</a>'
            + ("<br>" if index < len(STARTER_ACTIONS) - 1 else "")
            for index, (label, _prompt) in enumerate(STARTER_ACTIONS)
        )
        return (
            f'<div style="font-family:{tokens.chat_font};color:{tokens.dim};">'
            f'<span style="color:{tokens.text};">Ask about the file you have open.</span>'
            "<br>The assistant sees your current file, cursor, selection and "
            "open tabs.<br><br>"
            f"{links}</div>"
        )

    def _clear_placeholder(self):
        """Remove the guidance once there is a real conversation to show."""
        if self._placeholder_row is None:
            return
        self._column.removeWidget(self._placeholder_row)
        self._placeholder_row.setParent(None)
        self._placeholder_row.deleteLater()
        self._placeholder_row = None

    def _add_bubble(self, role, text, label=None, level=None):
        """Append one message as a new row and return its bubble.

        Every kind of message (user, assistant, notice, the empty bubble a
        stream fills) goes through here, so the guidance is cleared, the
        source text kept and the action links connected in one place.
        """
        self._clear_placeholder()
        bubble = MessageBubble(
            role, self._tokens, label=label, level=level, parent=self._canvas
        )
        bubble.set_html(
            self._render_content(text, role, track_code_blocks=role == ROLE_ASSISTANT)
        )
        bubble.anchor_clicked.connect(self._on_anchor)
        row = MessageRow(bubble, role, parent=self._canvas)
        row.source = text
        self._fit_row_width(row, text)
        # A notice that arrives while a reply streams goes above that reply,
        # so the reply keeps growing at the bottom; everything else goes
        # last, before the trailing stretch that keeps rows at the top.
        if role == ROLE_NOTICE and self._stream_row is not None:
            column_index = self._column.indexOf(self._stream_row)
            rows_index = self._rows.index(self._stream_row)
        else:
            column_index = self._column.count() - 1
            rows_index = len(self._rows)
        self._column.insertWidget(column_index, row)
        self._rows.insert(rows_index, row)
        self._scroll_to_bottom()
        return bubble

    def _scroll_to_bottom(self):
        """Follow after pending layouts have updated the scrollbar range."""
        if self._follow_bottom and not self._batch_render:
            self._scroll_timer.start(0)

    @staticmethod
    def _fit_row_width(row, text):
        """A reply that holds code takes the whole pane width.

        Only the assistant's own replies: the user's messages keep their
        side, and notices are short. Decided from the message's text, so it
        is the same for a streamed reply, a restored one and a restyle.
        """
        row.set_full_width(row.role == ROLE_ASSISTANT and has_code_block(text))

    def _settle_scroll(self):
        """Move to the end, once the layout has settled, if still following."""
        if not self._follow_bottom:
            return
        self._programmatic_scroll = True
        try:
            bar = self.verticalScrollBar()
            bar.setValue(bar.maximum())
        finally:
            self._programmatic_scroll = False
        self._update_scroll_button()

    def _on_scroll_moved(self, value):
        """Read the reader's intent from a scroll they made themselves.

        Near the end means "keep following the reply"; anywhere else means
        "I am reading, leave me here". Moves this widget makes are ignored.
        """
        if not self._programmatic_scroll:
            bar = self.verticalScrollBar()
            self._follow_bottom = value >= bar.maximum() - SCROLL_BOTTOM_THRESHOLD_PX
        self._update_scroll_button()

    def _on_scroll_range_changed(self, minimum, maximum):
        """Keep following when the content grows.

        Content grows asynchronously, after Qt lays the bubbles out, so the
        reader's intent has to be honoured here and not where text is added.
        """
        self._scroll_to_bottom()
        self._update_scroll_button()

    def _update_scroll_button(self):
        """Show the jump-to-end button only while the reader is scrolled up,
        and keep it in the bottom-right corner of the visible area."""
        self._scroll_btn.setVisible(
            not self._follow_bottom and self.verticalScrollBar().maximum() > 0
        )
        self._scroll_btn.move(
            self.viewport().width() - self._scroll_btn.width() - 10,
            self.viewport().height() - self._scroll_btn.height() - 10,
        )
        self._scroll_btn.raise_()

    def _on_scroll_to_bottom_clicked(self):
        """The reader asked for the end: follow the reply again."""
        self._follow_bottom = True
        self._scroll_to_bottom()

    def resizeEvent(self, event):
        """Keep the jump-to-end button in its corner as the pane resizes."""
        super().resizeEvent(event)
        self._update_scroll_button()

    # --- the transcript contract -----------------------------------------
    def append_user_message(self, text):
        """Add the user's turn; sending always returns the view to the end."""
        self._follow_bottom = True
        self._add_bubble(ROLE_USER, text, label=ROLE_LABELS[ROLE_USER])

    def append_assistant_message(self, text):
        """Add a complete assistant turn (a restored or non-streamed reply)."""
        self._add_bubble(
            ROLE_ASSISTANT,
            text,
            label=ROLE_LABELS[ROLE_ASSISTANT],
        )

    def start_assistant_message(self):
        """Open an empty bubble that the stream will fill."""
        self._stream.clear()
        self._render_timer.stop()
        self._stream_dirty = False
        self._last_safe = None
        self._last_stream_render = 0.0
        self._stream_interval_ms = STREAM_RENDER_INTERVAL_MS
        self._stream_bubble = self._add_bubble(
            ROLE_ASSISTANT, "", label=ROLE_LABELS[ROLE_ASSISTANT]
        )
        self._stream_row = self._rows[-1]

    def append_chunk(self, text):
        """Add streamed text, rendering only what is safe to show yet."""
        if self._stream_bubble is None:
            self.start_assistant_message()
        self._stream.append(text)
        self._stream_dirty = True
        # Draw now if the wait since the last frame is over; otherwise make
        # sure one frame is scheduled for when it is. Tokens arriving in
        # between only accumulate in the buffer.
        elapsed_ms = (time.monotonic() - self._last_stream_render) * 1000
        if elapsed_ms >= self._stream_interval_ms:
            self._render_stream()
        elif not self._render_timer.isActive():
            self._render_timer.start(
                max(1, math.ceil(self._stream_interval_ms - elapsed_ms))
            )

    def _render_stream(self):
        """Draw one stream frame and decide how long to wait for the next.

        A withheld fragment changes nothing visible, so it replaces no HTML.
        The wait is counted from the end of the frame, so it is time the
        interface really has for everything else, and it follows what this
        frame cost.
        """
        if self._stream_bubble is None or not self._stream_dirty:
            return
        self._render_timer.stop()
        self._stream_dirty = False
        started = time.monotonic()
        safe = self._stream.safe_text()
        if safe != self._last_safe:
            self._last_safe = safe
            # A reply widens at the moment its first code block opens.
            self._fit_row_width(self._stream_row, safe)
            self._stream_bubble.set_html(self._render_content(safe, ROLE_ASSISTANT))
            self._scroll_to_bottom()
        finished = time.monotonic()
        self._last_stream_render = finished
        self._stream_interval_ms = next_stream_interval_ms((finished - started) * 1000)

    def finish_assistant_message(self):
        """Commit the stream, including anything the buffer was holding."""
        if self._stream_bubble is None:
            return
        self._render_timer.stop()
        final = self._stream.full_text()
        if not final.strip():
            # An empty reply leaves no bubble behind, rather than an empty one.
            self.discard_assistant_message()
            return
        self._stream_row.source = final
        self._fit_row_width(self._stream_row, final)
        self._stream_bubble.set_html(
            self._render_content(final, ROLE_ASSISTANT, track_code_blocks=True)
        )
        self._stream_bubble = None
        self._stream_row = None
        self._stream_dirty = False
        self._stream.clear()
        self._scroll_to_bottom()

    def discard_assistant_message(self):
        """Drop the in-progress bubble without leaving a gap."""
        if self._stream_bubble is None:
            return
        self._render_timer.stop()
        row = self._stream_row
        self._column.removeWidget(row)
        row.setParent(None)
        row.deleteLater()
        self._rows.remove(row)
        self._stream_bubble = None
        self._stream_row = None
        self._stream_dirty = False
        self._stream.clear()
        if not self._rows:
            self._show_placeholder()

    def _append_notice(self, level, message):
        """Add a message from the assistant itself, labelled by its level."""
        return self._add_bubble(ROLE_NOTICE, message, label=level.upper(), level=level)

    def append_error(self, message):
        """Tell the reader something failed."""
        return self._append_notice("error", message)

    def append_warning(self, message):
        """Tell the reader something needs their attention."""
        return self._append_notice("warning", message)

    def append_info(self, message):
        """Tell the reader something happened (a tool ran, a mode changed)."""
        return self._append_notice("info", message)

    def clear_conversation(self):
        """Remove every bubble and forget the stream."""
        self._render_timer.stop()
        self._scroll_timer.stop()
        self._follow_bottom = True
        # Removing rows shrinks the scroll range; that is this widget moving
        # the view, not the reader, and must not be read as their intent.
        self._programmatic_scroll = True
        try:
            for row in list(self._rows):
                self._column.removeWidget(row)
                row.setParent(None)
                row.deleteLater()
            self._rows.clear()
            self._stream_bubble = None
            self._stream_row = None
            self._stream_dirty = False
            self._stream.clear()
            self._renderer.clear_code_blocks()
            # Highlighted code belongs to the conversation that is gone.
            self._renderer.clear_highlight_cache()
            # An emptied tab is an empty tab: the guidance comes back rather
            # than leaving a blank pane behind.
            self._show_placeholder()
        finally:
            self._programmatic_scroll = False

    def rebuild_from_messages(self, messages):
        """Re-render a whole conversation from authoritative history."""
        self.clear_conversation()
        self._batch_render = True
        try:
            replay_messages(self, messages)
        finally:
            self._batch_render = False
        self._scroll_to_bottom()

    def toPlainText(self):
        """Return the whole conversation as plain text.

        The single-document transcript inherited this from QTextEdit, and
        anything reading a conversation back from outside the widget uses it:
        validation harnesses assert on it, and it is the only way to see the
        transcript without reaching into bubbles. Bubbles have to provide it
        deliberately, so it is part of the contract rather than an accident of
        the base class.

        The guidance shown on an empty tab is excluded: it is not
        conversation, and a caller asking for the transcript should not have
        to filter it out.
        """
        return "\n".join(row.bubble.plain_text() for row in self._rows)

    # --- code actions -----------------------------------------------------
    def last_code_block(self):
        """The most recent code block, or None when the chat has none."""
        blocks = self._renderer.code_blocks
        return blocks[-1] if blocks else None

    def copy_last_code_block(self):
        """Copy the most recent code block; True when there was one."""
        code = self.last_code_block()
        if not code:
            return False
        QGuiApplication.clipboard().setText(code)
        return True

    def _on_anchor(self, url):
        """Route mouse and keyboard actions through the shared dispatcher.

        Anything that is not one of the transcript's own actions is a link
        from the message text, and only a web link is opened.
        """
        return dispatch_anchor(
            url,
            self._renderer.code_blocks,
            QGuiApplication.clipboard().setText,
            self.sig_apply_code_requested.emit,
            self.sig_starter_action.emit,
        ) or open_web_link(url)
