"""Desktop text insertion without losing pasteboard items or representations."""

from __future__ import annotations

import ApplicationServices as AX
from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString

from safety import SafetyBlockedError


def focused_insert(text):
    """Return False only before attempting a write. Never retry an ambiguous edit."""
    if not AX.AXIsProcessTrusted():
        return False
    system = AX.AXUIElementCreateSystemWide()
    key = "AXFocusedUIElement"
    error, field = AX.AXUIElementCopyAttributeValue(system, key, None)
    if error or field is None:
        return False
    _, subrole = AX.AXUIElementCopyAttributeValue(field, "AXSubrole", None)
    if subrole == "AXSecureTextField":
        raise SafetyBlockedError("Enter secure text manually.")
    error, writable = AX.AXUIElementIsAttributeSettable(field, "AXSelectedText", None)
    if error or not writable:
        return False
    if AX.AXUIElementCopyAttributeValue(system, key, None) != (0, field):
        raise SafetyBlockedError("Focus changed before typing.")
    error = AX.AXUIElementSetAttributeValue(field, "AXSelectedText", text)
    if error:
        raise SafetyBlockedError(
            f"The app did not confirm text insertion ({error}). Check before retrying."
        )
    return True


def _copy_items(board):
    items = []
    for original in board.pasteboardItems() or ():
        copy = NSPasteboardItem.alloc().init()
        types = original.types()
        if not types:
            raise SafetyBlockedError("Clipboard item cannot be backed up. Use --type-mode unicode.")
        for kind in types:
            data = original.dataForType_(kind)
            if data is None or not copy.setData_forType_(data, kind):
                raise SafetyBlockedError("Could not preserve every clipboard format. Paste cancelled.")
        items.append(copy)
    if not items and board.types():
        raise SafetyBlockedError("Clipboard contains unreadable data. Paste cancelled.")
    return items


def paste_preserving_items(text, paste):
    board = NSPasteboard.generalPasteboard()
    before = board.changeCount()
    saved = _copy_items(board)
    if before != board.changeCount():
        raise SafetyBlockedError("Clipboard changed during backup. Paste cancelled.")
    owned = board.clearContents()
    try:
        if not board.setString_forType_(text, NSPasteboardTypeString):
            raise SafetyBlockedError("Could not prepare the paste.")
        written = board.changeCount()
        if board.stringForType_(NSPasteboardTypeString) != text or written != board.changeCount():
            raise SafetyBlockedError("Clipboard changed before paste.")
        owned = written
        paste()
    finally:
        if board.changeCount() == owned:
            board.clearContents()
            if saved and not board.writeObjects_(saved):
                raise SafetyBlockedError("macOS could not restore all original clipboard items.")
