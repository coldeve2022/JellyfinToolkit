"""One representation for every retained replacement field, in any table column."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QTableWidgetItem

from censor.release_filter import FIELDS, RELEASE_FIELDS
from ui.widgets import make_number_item

COLUMN_FIELDS = RELEASE_FIELDS
DEFAULT_HIDDEN = frozenset(('filename', 'tag_cnsub', 'tag_leak'))
COLUMN_WIDTHS = {'number': 145, 'files': 140, 'state': 190, 'candidates': 95,
                 'favorite': 145, 'played': 165, 'filename': 320,
                 'lookup_status': 125, 'magnets': 95, 'tag_cnsub': 190, 'tag_leak': 190}


def field_text(field, value):
    spec = FIELDS[field]
    if spec.kind == 'enum':
        return dict(spec.choices).get(value, '未知')
    if spec.kind == 'bool':
        return '是' if value else '否'
    if field == 'number' and not value:
        return '（无番号）'
    return str(value) if value is not None and str(value) else '—'


def make_field_item(field, row, context, *, unknown_text='未知', review_tooltip=''):
    spec = FIELDS[field]
    value = spec.getter(row, context)
    text = row.state_text if field == 'state' else field_text(field, value)
    if field in ('favorite', 'played') and value == 'unknown':
        text = unknown_text
    item = make_number_item(text, value) if spec.kind == 'number' else QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    item.setToolTip(review_tooltip if field in ('favorite', 'played') else text)
    if field == 'number':
        item.setData(Qt.UserRole, row.key)
    return item
