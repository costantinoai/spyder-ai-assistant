"""Render the design tokens into Qt stylesheets.

Values live in :mod:`ui_tokens`; this module only turns them into QSS, so a
colour or radius is never spelled out here and the two concerns stay apart.

One rule governs everything below. Spyder sets a qdarkstyle-derived sheet on
the main window, and a stylesheet on a descendant **replaces** the matching
rules rather than merging with them. So every selector we touch must also
redefine its hover, pressed, checked and disabled states: styling only the
resting state silently strips the feedback Spyder provided, and the control
ends up looking dead. Where we do not need to restyle something, we leave the
selector alone entirely and let Spyder keep it.

Scoping matters for the same reason. Rules are written against object names
and the pane's own class where possible, so the sheet cannot leak out into
the editor, the consoles, or dialogs we did not intend to touch.

Each function returns a block of rules as one string. Long blocks are written
as adjacent string literals, one per selector group, so each group can carry a
Python comment; Python joins adjacent literals into the same single string.
"""

from __future__ import annotations

from spyder_ai_assistant.utils.ui_tokens import UiTokens, notice_accent, tint


def _states(tokens: UiTokens):
    """Hover/pressed washes derived from the accent, used by every control.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    dict
        ``hover`` and ``pressed`` background colours and the ``line`` border
        colour shared by every interactive control.
    """
    # A light accent wash on hover, a stronger one on press, and the accent
    # hairline as the border, so all controls give the same feedback.
    return {
        "hover": tint(tokens.accent, 0.14),
        "pressed": tint(tokens.accent, 0.22),
        "line": tokens.accent_line,
    }


def transcript_qss(tokens: UiTokens):
    """The scroll area that holds the message bubbles, and its scrollbar.

    The viewport is transparent so the pane's own ground shows through; the
    bubbles supply all the colour.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for the transcript scroll area.
    """
    return (
        # The scroll area takes the pane colour and its inner viewport stays
        # transparent, so the bubbles sit directly on the pane.
        f"""
QScrollArea#aiChatTranscript {{
    background: {tokens.pane};
    border: none;
}}
QScrollArea#aiChatTranscript > QWidget > QWidget {{
    background: transparent;
}}
"""
        # A thin vertical scrollbar whose handle is a faint text tint that
        # darkens on hover, so it is visible without drawing attention.
        f"""QScrollArea#aiChatTranscript QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px 2px 2px 0;
}}
QScrollArea#aiChatTranscript QScrollBar::handle:vertical {{
    background: {tint(tokens.text, 0.20)};
    border-radius: 5px;
    min-height: 32px;
}}
QScrollArea#aiChatTranscript QScrollBar::handle:vertical:hover {{
    background: {tint(tokens.text, 0.34)};
}}
"""
        # Hide the arrow buttons and keep the track transparent: only the
        # handle should show.
        f"""QScrollArea#aiChatTranscript QScrollBar::add-line:vertical,
QScrollArea#aiChatTranscript QScrollBar::sub-line:vertical {{
    height: 0;
}}
QScrollArea#aiChatTranscript QScrollBar::add-page:vertical,
QScrollArea#aiChatTranscript QScrollBar::sub-page:vertical {{
    background: transparent;
}}
"""
        # The "scroll to bottom" button floating over the transcript, with
        # every state redefined so Spyder's feedback is not lost.
        f"""QScrollArea#aiChatTranscript QToolButton#aiChatScrollBottom {{
    background: {tokens.control.mid};
    color: {tokens.text};
    border: 1px solid {tokens.accent_line};
    border-radius: {tokens.radius_small}px;
    padding: 0;
}}
QScrollArea#aiChatTranscript QToolButton#aiChatScrollBottom:hover,
QScrollArea#aiChatTranscript QToolButton#aiChatScrollBottom:focus {{
    background: {tokens.accent_soft};
}}
QScrollArea#aiChatTranscript QToolButton#aiChatScrollBottom:pressed {{
    background: {tint(tokens.accent, 0.22)};
}}
QScrollArea#aiChatTranscript QToolButton#aiChatScrollBottom:disabled {{
    color: {tokens.dim};
}}
"""
    )


def input_qss(tokens: UiTokens):
    """The composer. A focus ring replaces Qt's default blue outline.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for the ``ChatInput`` composer.
    """
    # The composer sits on the raised control surface.
    surface = tokens.control
    return (
        # Resting state: control surface, chat font, accent selection.
        f"""
ChatInput {{
    background: {surface.gradient()};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius}px;
    padding: {tokens.pad - 2}px {tokens.pad}px;
    color: {tokens.text};
    font-family: "{tokens.chat_font}";
    font-size: {tokens.chat_font_size}pt;
    selection-background-color: {tokens.accent_soft};
}}
"""
        # Focus draws an accent ring and a faint accent wash; disabled dims
        # the text and the border.
        f"""ChatInput:focus {{
    border: 1px solid {tokens.accent_line};
    background: {tint(tokens.accent, 0.07)};
}}
ChatInput:disabled {{
    color: {tokens.dim};
    border: 1px solid {tint(tokens.text, 0.10)};
}}
"""
    )


def _send_button_qss(tokens: UiTokens):
    """The Send button, the only filled control in the pane.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for ``aiChatSend`` in all its states.
    """
    return (
        # Resting state: an accent gradient with pane-coloured text.
        f"""
QPushButton#aiChatSend {{
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
        stop:0 {tokens.accent}, stop:1 {tint(tokens.accent, 0.80)});
    color: {tokens.pane};
    border: none;
    border-radius: {tokens.radius_small}px;
    padding: 6px 18px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
    font-weight: 600;
}}
"""
        # Hover and press step the accent down; disabled drops the fill to a
        # faint text tint so it no longer reads as the call to action.
        f"""QPushButton#aiChatSend:hover {{
    background: {tint(tokens.accent, 0.90)};
}}
QPushButton#aiChatSend:pressed {{
    background: {tint(tokens.accent, 0.70)};
}}
QPushButton#aiChatSend:disabled {{
    background: {tint(tokens.text, 0.08)};
    color: {tokens.dim};
}}
"""
    )


def _stop_button_qss(tokens: UiTokens, states, surface):
    """The Stop button, a quiet outlined control beside Send.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    states : dict
        Shared hover/pressed colours from :func:`_states`.
    surface
        The control surface of ``tokens``.

    Returns
    -------
    str
        QSS rules for ``aiChatStop`` in all its states.
    """
    return (
        # Resting state: the control surface with a hairline border.
        f"""QPushButton#aiChatStop {{
    background: {surface.gradient()};
    color: {tokens.text};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 6px 16px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
}}
"""
        # Shared hover, pressed and disabled feedback.
        f"""QPushButton#aiChatStop:hover {{
    background: {states['hover']};
    border: 1px solid {states['line']};
}}
QPushButton#aiChatStop:pressed {{
    background: {states['pressed']};
}}
QPushButton#aiChatStop:disabled {{
    color: {tokens.dim};
}}
"""
    )


def _tool_buttons_qss(tokens: UiTokens, states):
    """The tool buttons in the pane's action row.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    states : dict
        Shared hover/pressed colours from :func:`_states`.

    Returns
    -------
    str
        QSS rules for every ``QToolButton`` inside ``ChatWidget``.
    """
    return (
        # Resting state: flat and borderless until the pointer reaches it.
        f"""ChatWidget QToolButton {{
    background: transparent;
    color: {tokens.text};
    border: 1px solid transparent;
    border-radius: {tokens.radius_small}px;
    padding: 5px 9px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size - 1}px;
}}
"""
        # Shared hover feedback; checked toggles look the same as pressed.
        f"""ChatWidget QToolButton:hover {{
    background: {states['hover']};
    border: 1px solid {states['line']};
}}
ChatWidget QToolButton:pressed,
ChatWidget QToolButton:checked {{
    background: {states['pressed']};
}}
ChatWidget QToolButton:disabled {{
    color: {tokens.dim};
}}
"""
        # Drop the menu arrow Qt draws on buttons that open a menu.
        f"""ChatWidget QToolButton::menu-indicator {{
    image: none;
    width: 0;
}}
"""
    )


def buttons_qss(tokens: UiTokens):
    """Send and Stop, plus the four tool buttons in the action row.

    Send is the only filled control in the pane, so the accent lands once and
    everything else stays quiet around it.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for the pane's buttons.
    """
    # Shared feedback colours and the raised surface used by quiet buttons.
    states = _states(tokens)
    surface = tokens.control
    # Send first, then Stop, then the action-row tool buttons.
    return (
        _send_button_qss(tokens)
        + _stop_button_qss(tokens, states, surface)
        + _tool_buttons_qss(tokens, states)
    )


def combo_qss(tokens: UiTokens):
    """Model and console selectors, and the popup list they open.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for every ``QComboBox`` inside ``ChatWidget``.
    """
    # Combos share the raised surface and the common feedback colours.
    surface = tokens.control
    states = _states(tokens)
    return (
        # Resting, hover and disabled states of the closed combo box.
        f"""
ChatWidget QComboBox {{
    background: {surface.gradient()};
    color: {tokens.text};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 4px 10px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size - 1}px;
}}
ChatWidget QComboBox:hover {{
    border: 1px solid {states['line']};
}}
ChatWidget QComboBox:disabled {{
    color: {tokens.dim};
}}
"""
        # A borderless arrow area keeps the box looking like one control.
        f"""ChatWidget QComboBox::drop-down {{
    border: none;
    width: 18px;
}}
"""
        # The popup list: same surface, accent selection with readable text.
        f"""ChatWidget QComboBox QAbstractItemView {{
    background: {surface.mid};
    color: {tokens.text};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 4px;
    outline: none;
    selection-background-color: {tokens.accent_soft};
    selection-color: {tokens.text};
}}
"""
    )


def tabs_qss(tokens: UiTokens):
    """Conversation tabs. The active tab is the one carrying the accent.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for the tab widget and tab bar inside ``ChatWidget``.
    """
    # Shared hover colour for inactive tabs.
    states = _states(tokens)
    return (
        # No frame around the tab pages and no base line under the bar.
        f"""
ChatWidget QTabWidget::pane {{
    border: none;
    background: transparent;
}}
ChatWidget QTabBar {{
    background: transparent;
    qproperty-drawBase: 0;
}}
"""
        # Inactive tabs are flat dim labels that brighten on hover.
        f"""ChatWidget QTabBar::tab {{
    background: transparent;
    color: {tokens.dim};
    border: 1px solid transparent;
    border-radius: {tokens.radius_small}px;
    padding: 5px 12px;
    margin-right: 4px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size - 1}px;
}}
ChatWidget QTabBar::tab:hover {{
    background: {states['hover']};
    color: {tokens.text};
}}
"""
        # The selected tab carries the accent wash and hairline.
        f"""ChatWidget QTabBar::tab:selected {{
    background: {tokens.accent_soft};
    color: {tokens.text};
    border: 1px solid {tokens.accent_line};
}}
"""
        # Close buttons sit on the right of each tab.
        f"""ChatWidget QTabBar::close-button {{
    subcontrol-position: right;
}}
"""
    )


def labels_qss(tokens: UiTokens):
    """Status, context, hint and the inline provider problem line.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for the labels inside ``ChatWidget``.
    """
    return (
        # Every label in the pane: transparent, interface font, text colour.
        f"""
ChatWidget QLabel {{
    background: transparent;
    color: {tokens.text};
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size - 1}px;
}}
"""
        # Secondary status lines are dimmer so they do not compete with the
        # conversation.
        f"""QLabel#aiChatStatus, QLabel#aiChatHint, QLabel#aiChatContext,
QLabel#aiChatRuntime {{
    color: {tokens.dim};
    font-size: {tokens.chrome_label_size + 1}px;
}}
"""
        # A provider problem is boxed in an accent tint so it stands out.
        f"""QLabel#aiChatProviderIssue {{
    color: {tokens.text};
    background: {tint(tokens.accent, 0.10)};
    border: 1px solid {tokens.accent_line};
    border-radius: {tokens.radius_small}px;
    padding: 6px 10px;
    font-size: {tokens.chrome_label_size + 1}px;
}}
"""
    )


def _dialog_group_box_qss(tokens: UiTokens, surface):
    """The dialog ground and its group boxes.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    surface
        The control surface of ``tokens``.

    Returns
    -------
    str
        QSS rules for the dialog background and ``QGroupBox`` frames.
    """
    return (
        # The dialog takes the pane colour.
        f"""
QDialog#aiChatDialog {{
    background: {tokens.pane};
}}
"""
        # Group boxes are lifted cards on the control surface.
        f"""QDialog#aiChatDialog QGroupBox {{
    background: {surface.gradient()};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius}px;
    margin-top: 14px;
    padding: {tokens.pad}px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
    color: {tokens.text};
}}
"""
        # The group title sits in the top margin, in full text colour.
        f"""QDialog#aiChatDialog QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: {tokens.pad}px;
    padding: 0 6px;
    /* Not the dim tone the pane's labels use: a group box sits on its own
       lifted surface, and dim against that is close to unreadable. */
    color: {tokens.text};
    font-size: {tokens.chrome_label_size + 1}px;
    font-weight: 600;
}}
"""
    )


def _dialog_tabs_qss(tokens: UiTokens, states, surface):
    """Tabs inside the assistant's dialogs.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    states : dict
        Shared hover/pressed colours from :func:`_states`.
    surface
        The control surface of ``tokens``.

    Returns
    -------
    str
        QSS rules for the dialog tab bar and tab pages.
    """
    return (
        # Flat dim tabs; the selected one carries the accent, like the pane.
        f"""QDialog#aiChatDialog QTabBar::tab {{
    background: transparent;
    color: {tokens.dim};
    border: 1px solid transparent;
    border-radius: {tokens.radius_small}px;
    padding: 6px 14px;
    margin-right: 4px;
}}
QDialog#aiChatDialog QTabBar::tab:selected {{
    background: {tokens.accent_soft};
    color: {tokens.text};
    border: 1px solid {tokens.accent_line};
}}
QDialog#aiChatDialog QTabBar::tab:hover {{
    background: {states['hover']};
    color: {tokens.text};
}}
"""
        # The tab page area is framed; the pages inside stay transparent.
        f"""QDialog#aiChatDialog QTabWidget::pane {{
    background: {tokens.pane};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius}px;
}}
QDialog#aiChatDialog QTabWidget > QWidget {{
    background: transparent;
}}
"""
    )


def _dialog_lists_qss(tokens: UiTokens, surface):
    """List widgets inside the assistant's dialogs.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    surface
        The control surface of ``tokens``.

    Returns
    -------
    str
        QSS rules for ``QListWidget`` and its items.
    """
    return (
        # The list frame on the control surface.
        f"""QDialog#aiChatDialog QListWidget {{
    background: {surface.mid};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 4px;
    color: {tokens.text};
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
}}
"""
        # Rounded rows; the selected row carries the accent wash.
        f"""QDialog#aiChatDialog QListWidget::item {{
    padding: 3px 6px;
    border-radius: {tokens.radius_small - 4}px;
}}
QDialog#aiChatDialog QListWidget::item:selected {{
    background: {tokens.accent_soft};
    color: {tokens.text};
}}
"""
    )


def _dialog_inputs_qss(tokens: UiTokens, surface):
    """Text fields and combo boxes inside the assistant's dialogs.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    surface
        The control surface of ``tokens``.

    Returns
    -------
    str
        QSS rules for the dialog input fields and their focus ring.
    """
    return (
        # Input fields share one faintly tinted, rounded look.
        f"""QDialog#aiChatDialog QLineEdit,
QDialog#aiChatDialog QPlainTextEdit,
QDialog#aiChatDialog QTextEdit,
QDialog#aiChatDialog QComboBox {{
    background: {tint(tokens.text, 0.06)};
    color: {tokens.text};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 4px 8px;
    selection-background-color: {tokens.accent_soft};
}}
"""
        # Spin boxes keep Spyder's styling (see the QSS note); only the
        # accent focus ring is shared by every input, spin boxes included.
        f"""/* Spin boxes are deliberately left to Spyder. They carry their own step
   buttons and sit in rows whose height the dialog fixes, so styling them
   here went wrong twice: padding squeezed the text to an unreadable sliver,
   and a min-height then pushed them over the labels beneath. Spyder's own
   rules size them correctly, and nothing is gained by restating them. */
QDialog#aiChatDialog QLineEdit:focus,
QDialog#aiChatDialog QSpinBox:focus,
QDialog#aiChatDialog QDoubleSpinBox:focus,
QDialog#aiChatDialog QPlainTextEdit:focus,
QDialog#aiChatDialog QTextEdit:focus,
QDialog#aiChatDialog QComboBox:focus {{
    border: 1px solid {tokens.accent_line};
}}
"""
    )


def _dialog_buttons_qss(tokens: UiTokens, states, surface):
    """Push buttons inside the assistant's dialogs.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.
    states : dict
        Shared hover/pressed colours from :func:`_states`.
    surface
        The control surface of ``tokens``.

    Returns
    -------
    str
        QSS rules for ``QPushButton`` in all its states.
    """
    return (
        # Ordinary buttons: the quiet outlined look of the pane's Stop.
        f"""QDialog#aiChatDialog QPushButton {{
    background: {surface.gradient()};
    color: {tokens.text};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 6px 16px;
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
}}
QDialog#aiChatDialog QPushButton:hover {{
    background: {states['hover']};
    border: 1px solid {states['line']};
}}
QDialog#aiChatDialog QPushButton:pressed {{
    background: {states['pressed']};
}}
"""
        # The default button gets Send's accent fill, so the dialog's main
        # action stands out the same way.
        f"""QDialog#aiChatDialog QPushButton:default {{
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
        stop:0 {tokens.accent}, stop:1 {tint(tokens.accent, 0.80)});
    color: {tokens.pane};
    border: none;
    font-weight: 600;
}}
QDialog#aiChatDialog QPushButton:disabled {{
    color: {tokens.dim};
}}
"""
    )


def dialog_qss(tokens: UiTokens):
    """Settings, provider profiles, history and the other dialogs.

    Scoped by class so the same visual language reaches every dialog the
    assistant opens without touching Spyder's own.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for every widget inside a dialog named ``aiChatDialog``.
    """
    # Dialog controls share the raised surface and the feedback colours.
    surface = tokens.control
    states = _states(tokens)
    # Ground and group boxes, then tabs, lists, inputs and buttons.
    return (
        _dialog_group_box_qss(tokens, surface)
        + _dialog_tabs_qss(tokens, states, surface)
        + _dialog_lists_qss(tokens, surface)
        + _dialog_inputs_qss(tokens, surface)
        + _dialog_buttons_qss(tokens, states, surface)
    )


# The object name `dialog_qss` selects on; set by `apply_dialog_theme`.
DIALOG_OBJECT_NAME = "aiChatDialog"


def apply_dialog_theme(dialog, tokens):
    """Give one dialog the assistant's look.

    The object name is what `dialog_qss` selects on, so setting it here keeps
    that contract in a single place rather than repeated in every dialog.

    Tokens are passed in rather than read from configuration because these
    dialogs take everything by injection and stay Qt-only, which is what makes
    them unit-testable. A caller without tokens gets a dialog that simply
    inherits Spyder's look, which is a reasonable outcome and never a crash.

    Parameters
    ----------
    dialog : QDialog or None
        The dialog to style.
    tokens : UiTokens or None
        Design tokens of the current theme.

    Returns
    -------
    bool
        True when the stylesheet was applied, False otherwise.
    """
    # Nothing to style without a dialog.
    if dialog is None:
        return False
    # Name the dialog first so the selectors match once a sheet is set.
    dialog.setObjectName(DIALOG_OBJECT_NAME)
    # Without tokens the dialog keeps Spyder's look.
    if tokens is None:
        return False
    dialog.setStyleSheet(dialog_qss(tokens))
    return True


def slash_popup_qss(tokens: UiTokens):
    """The "/" popup above the composer.

    Styled explicitly rather than from the palette: the list never takes
    focus, so Qt would draw its selection in the Inactive colour group and
    the highlighted row -- the one Enter acts on -- would be the hardest row
    to see. It floats over the transcript, so it gets the control surface and
    a hairline rather than the pane colour.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for ``SlashPopup``.
    """
    # The popup floats on the raised control surface.
    surface = tokens.control
    return (
        # The popup frame: control surface, hairline, interface font.
        f"""
SlashPopup {{
    background: {surface.mid};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
    padding: 4px;
    color: {tokens.text};
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
    outline: none;
}}
"""
        # Rounded rows; the selected row uses the accent wash explicitly so
        # it stays visible although the list never has focus.
        f"""SlashPopup::item {{
    border-radius: {tokens.radius_small - 4}px;
    padding: 2px 6px;
}}
SlashPopup::item:selected {{
    background: {tokens.accent_soft};
    color: {tokens.text};
}}
"""
    )


def inline_prompt_qss(tokens: UiTokens):
    """The inline prompt floating in the editor, under the cursor line.

    It sits over code, not over the pane, so it gets the control surface and
    a hairline like the "/" popup, and the composer's focus ring on its
    input. The interface font is set on the children: they would otherwise
    take the editor's monospace font from their parent. An error tints the
    status line with the error accent.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        QSS rules for ``InlinePromptOverlay`` and its children.
    """
    # The overlay floats on the control surface; errors use the error accent.
    surface = tokens.control
    error = notice_accent(tokens, "error")
    return (
        # The overlay frame, and the interface font on every child.
        f"""
InlinePromptOverlay {{
    background: {surface.mid};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small}px;
}}
InlinePromptOverlay QLineEdit, InlinePromptOverlay QLabel, InlinePromptOverlay QPushButton {{
    font-family: "{tokens.ui_font}";
    font-size: {tokens.chrome_font_size}px;
}}
"""
        # Buttons: quiet outlined controls with an accent border on hover.
        f"""InlinePromptOverlay QPushButton {{
    background: {surface.gradient()};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small - 4}px;
    padding: 4px 12px;
    color: {tokens.text};
}}
InlinePromptOverlay QPushButton:hover {{
    border: 1px solid {tokens.accent_line};
}}
"""
        # The prompt field: the composer's focus ring, dimmed while the
        # request runs and the field is read-only.
        f"""InlinePromptOverlay QLineEdit {{
    background: {surface.gradient()};
    border: 1px solid {surface.border};
    border-radius: {tokens.radius_small - 4}px;
    padding: 4px 8px;
    color: {tokens.text};
    selection-background-color: {tokens.accent_soft};
}}
InlinePromptOverlay QLineEdit:focus {{
    border: 1px solid {tokens.accent_line};
}}
InlinePromptOverlay QLineEdit[readOnly="true"] {{
    color: {tokens.dim};
}}
"""
        # The status line is dim, and takes the error accent when the
        # overlay's state property says the request failed.
        f"""InlinePromptOverlay QLabel {{
    color: {tokens.dim};
    background: transparent;
}}
InlinePromptOverlay[state="error"] QLabel {{
    color: {error};
}}
"""
    )


def pane_stylesheet(tokens: UiTokens):
    """The whole pane in one sheet: transcript, composer, controls, tabs.

    Parameters
    ----------
    tokens : UiTokens
        Design tokens of the current theme.

    Returns
    -------
    str
        The complete QSS for ``ChatWidget``.
    """
    # The pane ground first, then each region's rules in a fixed order.
    return "".join(
        (
            f"ChatWidget {{ background: {tokens.pane}; }}",
            transcript_qss(tokens),
            input_qss(tokens),
            buttons_qss(tokens),
            combo_qss(tokens),
            tabs_qss(tokens),
            labels_qss(tokens),
            slash_popup_qss(tokens),
        )
    )
