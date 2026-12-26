"""Shared window layout. Pages own their commands, form rows and disclosure state."""

from PySide6.QtWidgets import QLabel


def dock_actions(page, target_layout):
    """Pin the declared action bar as a unit; never infer roles from button text."""
    footer = getattr(page, "_action_stack", None) or getattr(page, "_action_footer", None)
    if footer is not None:
        target_layout.addWidget(footer)


def wrap_descriptions(page):
    """Short field labels and table cells must not be reflowed into multiple lines."""
    for label in page.findChildren(QLabel):
        if label.property("cssClass") in {
            "subtitle", "muted-label", "path-display", "info-card", "text-muted", "page-title",
        }:
            label.setWordWrap(True)
