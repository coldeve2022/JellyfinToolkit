"""检测页的「更多筛选」对话框。

把 Jellyfin 里那批覆盖率够高的元数据一次摆出来：分辨率、时长、年份、评分、
分级、厂牌、导演、字幕、入库时间。挑的都是用户库里真正有内容的字段，
封面（0%）和 ProviderIds（13%）这种覆盖太低的没有放进来。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from utils.review_extra_filter import RESOLUTION_LABELS, ExtraFilter


class ExtraFilterDialog(QDialog):
    def __init__(self, parent, *, current: ExtraFilter | None = None, choices=None):
        super().__init__(parent)
        self.setWindowTitle('更多筛选')
        self.setModal(True)
        self._current = current or ExtraFilter()
        self._choices = choices or {}
        self._picked = {'studios': tuple(self._current.studios),
                        'directors': tuple(self._current.directors)}

        layout = QVBoxLayout(self)
        hint = QLabel('留空即不限制。所有条件之间是「且」，与页面上其它筛选一起生效。')
        hint.setWordWrap(True)
        hint.setProperty('cssClass', 'muted-label')
        layout.addWidget(hint)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)

        # 分辨率：按高度归桶，比"文件名含 4K"可靠
        self.res_boxes = {}
        res_row = QWidget()
        res_lay = QHBoxLayout(res_row)
        res_lay.setContentsMargins(0, 0, 0, 0)
        for key in ('2160', '1080', '720', 'sd', 'unknown'):
            box = QCheckBox(RESOLUTION_LABELS[key])
            box.setChecked(key in self._current.resolutions)
            self.res_boxes[key] = box
            res_lay.addWidget(box)
        res_lay.addStretch()
        form.addRow('分辨率', res_row)

        self.min_minutes = QSpinBox()
        self.min_minutes.setRange(0, 999)
        self.min_minutes.setSuffix(' 分钟')
        self.min_minutes.setSpecialValueText('不限')
        self.min_minutes.setValue(int(self._current.min_minutes))
        self.max_minutes = QSpinBox()
        self.max_minutes.setRange(0, 9999)
        self.max_minutes.setSuffix(' 分钟')
        self.max_minutes.setSpecialValueText('不限')
        self.max_minutes.setValue(int(self._current.max_minutes))
        row = QWidget()
        row_lay = QHBoxLayout(row)
        row_lay.setContentsMargins(0, 0, 0, 0)
        row_lay.addWidget(self.min_minutes)
        row_lay.addWidget(QLabel('到'))
        row_lay.addWidget(self.max_minutes)
        row_lay.addStretch()
        form.addRow('时长', row)

        self.min_year = QSpinBox()
        self.min_year.setRange(0, 2100)
        self.min_year.setSpecialValueText('不限')
        self.min_year.setValue(int(self._current.min_year))
        self.max_year = QSpinBox()
        self.max_year.setRange(0, 2100)
        self.max_year.setSpecialValueText('不限')
        self.max_year.setValue(int(self._current.max_year))
        row = QWidget()
        row_lay = QHBoxLayout(row)
        row_lay.setContentsMargins(0, 0, 0, 0)
        row_lay.addWidget(self.min_year)
        row_lay.addWidget(QLabel('到'))
        row_lay.addWidget(self.max_year)
        row_lay.addStretch()
        form.addRow('年份', row)

        self.min_rating = QDoubleSpinBox()
        self.min_rating.setRange(0, 10)
        self.min_rating.setDecimals(1)
        self.min_rating.setSingleStep(0.5)
        self.min_rating.setSpecialValueText('不限')
        self.min_rating.setValue(float(self._current.min_rating))
        form.addRow('社区评分 ≥', self.min_rating)

        self.rating_button = QPushButton()
        self.rating_button.clicked.connect(lambda: self._pick_multi('rating'))
        self._ratings = tuple(self._current.ratings)
        form.addRow('分级', self.rating_button)

        self.studio_button = QPushButton()
        self.studio_button.clicked.connect(lambda: self._pick_multi('studios'))
        form.addRow('厂牌', self.studio_button)

        self.director_button = QPushButton()
        self.director_button.clicked.connect(lambda: self._pick_multi('directors'))
        form.addRow('导演', self.director_button)

        self.subtitles = QComboBox()
        for text, value in (('不限', 'all'), ('有字幕', 'yes'), ('没有字幕', 'no')):
            self.subtitles.addItem(text, value)
        index = self.subtitles.findData(self._current.subtitles)
        self.subtitles.setCurrentIndex(max(0, index))
        form.addRow('字幕', self.subtitles)

        self.added_days = QSpinBox()
        self.added_days.setRange(0, 3650)
        self.added_days.setSuffix(' 天')
        self.added_days.setSpecialValueText('不限')
        self.added_days.setValue(int(self._current.added_days))
        form.addRow('最近入库', self.added_days)

        layout.addLayout(form)

        buttons = QDialogButtonBox()
        clear = buttons.addButton('清空条件', QDialogButtonBox.ResetRole)
        clear.clicked.connect(self._clear)
        buttons.addButton(QDialogButtonBox.Cancel).setText('取消')
        ok = buttons.addButton(QDialogButtonBox.Ok)
        ok.setText('应用')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._refresh_buttons()
        self.resize(520, 520)

    def _refresh_buttons(self):
        def text(label, values):
            return f'{label}（已选 {len(values)}）' if values else f'{label}（不限）'

        self.rating_button.setText(text('选择分级', self._ratings))
        self.studio_button.setText(text('选择厂牌', self._picked['studios']))
        self.director_button.setText(text('选择导演', self._picked['directors']))

    def _pick_multi(self, kind):
        from ui.widgets import MultiPickDialog

        values = list(self._choices.get(kind) or [])
        if not values:
            return
        if kind == 'rating':
            current = self._ratings
            label = '分级'
        else:
            current = self._picked[kind]
            label = '厂牌' if kind == 'studios' else '导演'
        picked = MultiPickDialog.pick(self, title=f'选择{label}', values=values,
                                      selected=current)
        if picked is None:
            return
        if kind == 'rating':
            self._ratings = tuple(picked)
        else:
            self._picked[kind] = tuple(picked)
        self._refresh_buttons()

    def _clear(self):
        for box in self.res_boxes.values():
            box.setChecked(False)
        self.min_minutes.setValue(0)
        self.max_minutes.setValue(0)
        self.min_year.setValue(0)
        self.max_year.setValue(0)
        self.min_rating.setValue(0)
        self._ratings = ()
        self._picked = {'studios': (), 'directors': ()}
        self.subtitles.setCurrentIndex(0)
        self.added_days.setValue(0)
        self._refresh_buttons()

    def value(self) -> ExtraFilter:
        return ExtraFilter(
            resolutions=tuple(k for k, box in self.res_boxes.items() if box.isChecked()),
            min_minutes=self.min_minutes.value(),
            max_minutes=self.max_minutes.value(),
            min_year=self.min_year.value(),
            max_year=self.max_year.value(),
            min_rating=self.min_rating.value(),
            ratings=tuple(self._ratings),
            studios=tuple(self._picked['studios']),
            directors=tuple(self._picked['directors']),
            subtitles=self.subtitles.currentData() or 'all',
            added_days=self.added_days.value(),
        )
