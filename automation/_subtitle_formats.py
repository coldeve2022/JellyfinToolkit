"""Read-only subtitle decoding and cue extraction, independent of media and UI code."""
from __future__ import annotations

import codecs
from dataclasses import dataclass
from html import unescape
import re


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class ParsedSubtitle:
    encoding: str
    cues: tuple[Cue, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")
_BOM_CODECS = (
    (codecs.BOM_UTF8, "utf-8-sig", "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le", "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be", "utf-16-be"),
)


def _decode(data: bytes) -> tuple[str, str | None, tuple[str, ...]]:
    # A broken Unicode file with an explicit BOM must not fall through to a
    # more permissive legacy codec. UTF-32 LE also starts with the UTF-16 BOM.
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise ValueError("unsupported Unicode byte order")
    for mark, name, codec in _BOM_CODECS:
        if data.startswith(mark):
            return name, data[len(mark):].decode(codec), ()
    try:
        return "utf-8", data.decode("utf-8"), ()
    except UnicodeDecodeError:
        pass

    # Round-trip checks rule out lossy interpretations. In particular, many
    # Big5 files also decode as GB18030 with *different* apparent Chinese.
    candidates = {}
    for codec in ("gb18030", "big5"):
        try:
            text = data.decode(codec)
            if not _CONTROL.search(text) and text.encode(codec) == data:
                candidates[codec] = text
        except UnicodeError:
            continue
    if not candidates:
        raise ValueError("invalid encoding")
    if len(set(candidates.values())) > 1:
        return "unknown", None, ("ambiguous_encoding",)
    name, text = next(iter(candidates.items()))
    return name, text, ("legacy_encoding",)


_CLOCKS = {
    "srt": re.compile(r"([0-9]{1,8}):([0-5][0-9]):([0-5][0-9])[,.]([0-9]{3})"),
    "vtt": re.compile(r"(?:([0-9]{2,8}):)?([0-5][0-9]):([0-5][0-9])\.([0-9]{3})"),
    "ass": re.compile(r"([0-9]{1,8}):([0-5][0-9]):([0-5][0-9])\.([0-9]{2})"),
}


def _millis(raw: str, kind: str) -> int | None:
    match = _CLOCKS[kind].fullmatch(raw.strip())
    if not match:
        return None
    hours, minutes, seconds, fraction = match.groups("0")
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(
        fraction.ljust(3, "0")
    )


_TAGS = re.compile(
    r"</?(?:b|i|u|s|strike|font|span|ruby|rt|v|lang|c)\b[^<>\n]*>"
    r"|<(?:[0-9]+:)?[0-9]{2}:[0-9]{2}\.[0-9]{3}>",
    re.IGNORECASE,
)
_ASS_TAG = re.compile(r"(\{[^{}\n]*\})")
_DRAWING = re.compile(r"\\p([0-9]+)\b", re.IGNORECASE)


def _ass_text(raw: str) -> str:
    # ASS uses the dialogue channel for vector drawings, too. Coordinates and
    # override blocks contain no spoken text, including when mixed with words.
    drawing = False
    visible = []
    for part in _ASS_TAG.split(raw):
        if part.startswith("{") and part.endswith("}"):
            for switch in _DRAWING.finditer(part):
                drawing = bool(switch[1].strip("0"))
        elif not drawing:
            visible.append(part)
    return "".join(visible).replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")


def _plain_text(raw: str) -> str:
    body = re.sub(r"\{\\[^{}\n]*\}", "", raw)
    body = re.sub(r"<br\s*/?>", "\n", body, flags=re.IGNORECASE)
    if re.search(r"&#(?:[0-9]{12}|[xX][0-9a-fA-F]{12})", body):
        raise ValueError("oversized character reference")
    return unescape(_TAGS.sub("", body))


class _Reader:
    def __init__(self):
        self.cues: list[Cue] = []
        self.errors: dict[str, None] = {}
        self.warnings: dict[str, None] = {}
        self.latest_end = 0

    def add(self, start: str, end: str, body: str, kind: str):
        first, last = _millis(start, kind), _millis(end, kind)
        if first is None or last is None:
            self.errors["invalid_timestamp"] = None
            return
        if first >= last:
            self.errors["invalid_interval"] = None
            return
        try:
            visible = _ass_text(body) if kind == "ass" else _plain_text(body)
        except ValueError:
            # Oversized numeric HTML entities exceed Python's integer limit.
            self.errors["invalid_cue"] = None
            return
        visible = visible.replace("\u200b", "").replace("\ufeff", "").strip()
        if not visible:
            self.warnings["empty_cue"] = None
            return
        if self.cues and first < self.cues[-1].start_ms:
            self.errors["out_of_order"] = None
        elif first < self.latest_end:
            self.warnings["overlap"] = None
        self.latest_end = max(self.latest_end, last)
        self.cues.append(Cue(first, last, visible))

    def timed_blocks(self, text: str, kind: str):
        blocks = re.split(r"\n[ \t]*\n", text.strip())
        if kind == "vtt":
            if re.match(r"^WEBVTT(?:[ \t\n]|$)", text) and "-->" not in blocks[0]:
                blocks = blocks[1:]  # signature, title and header metadata
            else:
                self.errors["invalid_header"] = None
        for block in blocks:
            lines = block.strip().split("\n")
            if not lines[0]:
                continue
            if kind == "vtt" and re.match(r"^(?:NOTE|STYLE|REGION)(?:[ \t]|$)", lines[0]):
                continue
            # SRT sequence numbers and WebVTT cue IDs do not belong to dialogue.
            index = 0 if "-->" in lines[0] else 1
            if index >= len(lines) or lines[index].count("-->") != 1:
                self.errors["invalid_cue"] = None
                continue
            if index and kind == "srt" and not lines[0].strip().isdecimal():
                self.errors["invalid_cue"] = None
            timing = re.fullmatch(
                r"(\S+)[ \t]*-->[ \t]*(\S+)(?:[ \t]+[A-Za-z0-9_-]+:[^ \t]+)*",
                lines[index].strip(),
            )
            if not timing:
                self.errors["invalid_timestamp"] = None
                continue
            body = lines[index + 1:]
            if any("-->" in line and (kind == "vtt" or re.match(r"\s*\d+:", line))
                   for line in body):
                # A second timeline without a separator must not become speech.
                self.errors["invalid_cue"] = None
                continue
            self.add(timing[1], timing[2], "\n".join(body), kind)

    def events(self, text: str):
        in_events = False
        # ASS Layer and SSA Marked occupy the same column. The three relevant
        # fields have identical positions in both standard layouts.
        fields = ["layer", "start", "end", "style", "name", "marginl",
                  "marginr", "marginv", "effect", "text"]
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                in_events = line.casefold() == "[events]"
                continue
            if not in_events or not line or line.startswith(";"):
                continue
            key, sep, values = line.partition(":")
            key = key.strip().casefold()
            if key == "format":
                fields = [x.strip().casefold() for x in values.split(",")]
                if any(fields.count(field) != 1 for field in ("start", "end", "text")):
                    self.errors["invalid_format"] = None
                    fields = []
                continue
            if key != "dialogue" or not fields:
                continue
            if not sep:
                self.errors["invalid_cue"] = None
                continue
            body_at = fields.index("text")
            parts = values.split(",", body_at)
            tail = len(fields) - body_at - 1
            if tail:
                parts = parts[:-1] + parts[-1].rsplit(",", tail)
            if len(parts) != len(fields):
                self.errors["invalid_cue"] = None
                continue
            self.add(parts[fields.index("start")], parts[fields.index("end")],
                     parts[body_at], "ass")


def parse_subtitle(data: bytes, suffix: str) -> ParsedSubtitle:
    """Parse bytes only. Retain valid cues in file order, return diagnostics instead of raising."""
    if not isinstance(data, bytes) or not data:
        return ParsedSubtitle("unknown", (), ("empty_file",), ())
    if not isinstance(suffix, str) or (kind := suffix.strip().lower().lstrip(".")) not in (
        "srt", "vtt", "ass", "ssa"
    ):
        return ParsedSubtitle("unknown", (), ("unsupported_format",), ())
    try:
        encoding, text, warnings = _decode(data)
    except ValueError:
        return ParsedSubtitle("unknown", (), ("bad_encoding",), ())
    if text is None:
        return ParsedSubtitle(encoding, (), (), warnings)
    if _CONTROL.search(text):
        return ParsedSubtitle(encoding, (), ("bad_encoding",), warnings)
    if not text.strip():
        return ParsedSubtitle(encoding, (), ("empty_file",), warnings)
    reader = _Reader()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if kind in ("srt", "vtt"):
        reader.timed_blocks(text, kind)
    else:
        reader.events(text)
    if not reader.cues:
        reader.errors["no_cues"] = None
    return ParsedSubtitle(encoding, tuple(reader.cues), tuple(reader.errors),
                          (*warnings, *reader.warnings))
