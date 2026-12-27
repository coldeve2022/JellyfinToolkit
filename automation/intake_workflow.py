"""File-intake recipes. A saved recipe never contains files or approval decisions."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import unicodedata


STEPS = {
    "pair": "配对清单", "apply": "入库打标", "compress": "压缩", "verify": "校验",
    "subtitles": "字幕盘点", "generate": "生成待审字幕", "cleanup": "清理预览",
}
# Mandatory read-only checks may be selected by the editor. A write is always
# an explicit user choice, never a side effect of ticking a later step.
REQUIRES = {
    "apply": {"pair", "verify"},
    "compress": {"verify"},
    "subtitles": {"verify"},
    "generate": {"apply", "subtitles"},
    "cleanup": {"apply", "compress", "subtitles"},
}


def make_workflow(steps, *, name="", backend="local"):
    if not isinstance(steps, (tuple, list, set, frozenset)) or not steps:
        raise ValueError("请至少勾选一个步骤。")
    if any(not isinstance(k, str) or k not in STEPS for k in steps) or len(set(steps)) != len(steps):
        raise ValueError("步骤名称无效或重复。")
    selected = set(steps)
    if "pair" in selected and "apply" not in selected and len(selected) > 1:
        raise ValueError("只配对会停在清单。要继续处理库内文件，请勾选入库打标。")
    for key in STEPS:
        if key in selected:
            missing = REQUIRES.get(key, set()) - selected
            if missing:
                need = "、".join(label for k, label in STEPS.items() if k in missing)
                raise ValueError(f"{STEPS[key]}需要先选择{need}。")
    if backend not in ("local", "yingjian"):
        raise ValueError("请选择本地 FFmpeg 或映简。")
    if not isinstance(name, str) or len(name.strip()) > 36 or any(
        ch in '/\\:*?"<>|' or unicodedata.category(ch).startswith("C") for ch in name
    ):
        raise ValueError("模板名称限 36 个字，请去掉路径符号和控制字符。")
    return {"version": 1, "name": name.strip(), "steps": [k for k in STEPS if k in selected],
            "backend": backend if "compress" in selected else "local"}


def validate(recipe):
    if (not isinstance(recipe, dict) or set(recipe) != {"version", "name", "steps", "backend"}
            or type(recipe.get("version")) is not int or recipe["version"] != 1
            or not isinstance(recipe["steps"], list)):
        raise ValueError("此模板的格式或版本不匹配。")
    expected = make_workflow(recipe["steps"], name=recipe["name"], backend=recipe["backend"])
    if expected != recipe:
        raise ValueError("模板的步骤顺序或压缩方式不匹配。")
    return expected


def start_mode(recipe):
    steps = recipe["steps"]
    if "pair" in steps:
        return "scan"
    if "compress" in steps:
        return "direct"
    return "inventory" if "subtitles" in steps else "filecheck"


def route_for(recipe):
    steps = recipe["steps"]
    if "pair" in steps and "apply" not in steps:
        return "pair"
    if "compress" in steps:
        return "full" if "subtitles" in steps else "compact"
    return "original" if "subtitles" in steps else "verify_only"


def includes(batch, step):
    """3.38 batches use the original route and manual stage controls."""
    return not batch.get("workflow") or step in batch["workflow"]["steps"]


class Templates:
    """Transactional, profile-local storage. Edits never change a running batch."""

    def __init__(self):
        from config import DATA_DIR
        self.path = DATA_DIR / "intake" / "templates.sqlite"

    def _open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS templates("
                       "name TEXT PRIMARY KEY, recipe TEXT NOT NULL, pinned INTEGER NOT NULL)")
        except Exception:
            db.close()
            raise
        return db

    def list(self):
        if not self.path.is_file():
            return []
        with closing(self._open()) as db:
            return [r[0] for r in db.execute("SELECT name FROM templates ORDER BY pinned DESC, rowid DESC")]

    def get(self, name=None):
        if not self.path.is_file():
            if name is None:
                return None
            raise ValueError("该模板已移除。")
        with closing(self._open()) as db:
            if name is None:
                rows = db.execute("SELECT name, recipe FROM templates WHERE pinned=1").fetchall()
                if not rows:
                    return None
                if len(rows) != 1:
                    raise ValueError("请重新选择拖入默认模板。")
                name, raw = rows[0]
            else:
                row = db.execute("SELECT recipe FROM templates WHERE name=?", (name,)).fetchone()
                if not row:
                    raise ValueError("该模板已移除。")
                raw, = row
        recipe = validate(json.loads(raw))
        if not name or recipe["name"] != name:
            raise ValueError("模板名称与记录不符，请重新保存。")
        return recipe

    def save(self, recipe, *, default=True, replace=False):
        recipe = validate(recipe)
        if not recipe["name"]:
            raise ValueError("请先为模板命名。")
        raw = json.dumps(recipe, ensure_ascii=False)
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            name = recipe["name"]
            exists = db.execute("SELECT 1 FROM templates WHERE name=?", (name,)).fetchone()
            if exists and not replace:
                raise ValueError("已有同名模板，请确认更新或更换名称。")
            if default:
                db.execute("UPDATE templates SET pinned=0 WHERE pinned=1")
            db.execute("INSERT OR REPLACE INTO templates VALUES(?,?,?)", (name, raw, int(default)))

    def delete(self, name):
        with closing(self._open()) as db, db:
            if db.execute("DELETE FROM templates WHERE name=?", (name,)).rowcount != 1:
                raise ValueError("该模板已移除。")
