"""Validated HTML-like markup for Telegram editable intros.

Formatting is translated to ASS without accepting raw ASS override sequences.
A <br spacing="N"/> sets the extra vertical gap after that line; ordinary
newlines and <br/> use the current <intro line-spacing="N"> default.
"""
from html.parser import HTMLParser
import re
import unicodedata

MAX_INTRO_CHARS = 2000
MAX_LINES = 8
MAX_DEPTH = 16
_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")


def _int_attr(value, name, low, high):
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,3}", value):
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    n = int(value)
    if not low <= n <= high:
        raise ValueError(f"{name} must be from {low} to {high}")
    return n


def _safe_text(text):
    # ASS recognizes braces and backslash escapes even outside HTML tags.
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


class _IntroParser(HTMLParser):
    def __init__(self, size, color, bold):
        super().__init__(convert_charrefs=True)
        self.state = {"size": size, "color": color, "b": bool(bold), "i": False, "u": False, "s": False}
        self.stack = []
        self.lines = [{"runs": [], "gap": 0}]
        self.line_spacing = 12
        self.root_seen = False
        self.root_closed = False

    def _attrs(self, attrs, allowed):
        values = {}
        for name, value in attrs:
            if name not in allowed or name in values or value is None:
                raise ValueError(f"Unsupported or repeated attribute: {name}")
            values[name] = value
        return values

    def _break(self, gap):
        if len(self.lines) >= MAX_LINES + 2:  # allow surrounding blank lines in pretty-printed markup
            raise ValueError(f"Use at most {MAX_LINES} intro lines")
        self.lines[-1]["gap"] = gap
        self.lines.append({"runs": [], "gap": 0})

    def handle_starttag(self, tag, attrs):
        if self.root_closed:
            raise ValueError("Content after </intro> is not allowed")
        if tag == "br":
            values = self._attrs(attrs, {"spacing"})
            gap = _int_attr(values["spacing"], "spacing", 0, 160) if "spacing" in values else self.line_spacing
            self._break(gap)
            return
        if tag not in ("intro", "span", "font", "b", "i", "u", "s"):
            raise ValueError(f"Unsupported tag: <{tag}>")
        if len(self.stack) >= MAX_DEPTH:
            raise ValueError("Intro markup is nested too deeply")
        if tag == "intro":
            if self.root_seen or self.stack or any(any(part.strip() for part, _ in line["runs"]) for line in self.lines):
                raise ValueError("<intro> must be the outermost tag")
            self.root_seen = True
            values = self._attrs(attrs, {"size", "color", "line-spacing"})
            if "line-spacing" in values:
                self.line_spacing = _int_attr(values["line-spacing"], "line-spacing", 0, 160)
        elif tag in ("span", "font"):
            values = self._attrs(attrs, {"size", "color"})
        else:
            values = self._attrs(attrs, set())
        old = dict(self.state)
        if "size" in values:
            self.state["size"] = _int_attr(values["size"], "size", 12, 160)
        if "color" in values:
            if not _COLOR.fullmatch(values["color"]):
                raise ValueError("color must be #RRGGBB")
            self.state["color"] = values["color"].upper()
        if tag in ("b", "i", "u", "s"):
            self.state[tag] = True
        self.stack.append((tag, old))

    def handle_startendtag(self, tag, attrs):
        if tag != "br":
            raise ValueError("Only <br/> may be self-closing")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "br":
            raise ValueError("Use <br> or <br/>, not </br>")
        if not self.stack or self.stack[-1][0] != tag:
            raise ValueError(f"Unexpected closing tag: </{tag}>")
        _, self.state = self.stack.pop()
        if tag == "intro":
            self.root_closed = True

    def handle_data(self, data):
        if self.root_closed and data.strip():
            raise ValueError("Content after </intro> is not allowed")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", data):
            raise ValueError("Control characters are not allowed")
        chunks = data.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for index, chunk in enumerate(chunks):
            if index:
                self._break(self.line_spacing)
            if chunk:
                self.lines[-1]["runs"].append((_safe_text(chunk), dict(self.state)))

    def handle_comment(self, data):
        raise ValueError("HTML comments are not supported")

    def handle_decl(self, decl):
        raise ValueError("HTML declarations are not supported")

    def handle_pi(self, data):
        raise ValueError("HTML instructions are not supported")


def parse_intro_markup(text, default_size=48, default_color="#FFFFFF", default_bold=True):
    if not isinstance(text, str) or len(text) > MAX_INTRO_CHARS:
        raise ValueError(f"Intro text must be at most {MAX_INTRO_CHARS} characters")
    parser = _IntroParser(default_size, default_color, default_bold)
    parser.feed(unicodedata.normalize("NFC", text.strip()))
    parser.close()
    if parser.stack:
        raise ValueError(f"Missing closing tag: </{parser.stack[-1][0]}>")
    # Strip leading/trailing empty lines, but preserve intentional internal blank lines.
    while parser.lines and not any(part.strip() for part, _ in parser.lines[0]["runs"]):
        parser.lines.pop(0)
    while parser.lines and not any(part.strip() for part, _ in parser.lines[-1]["runs"]):
        parser.lines.pop()
    if len(parser.lines) > MAX_LINES:
        raise ValueError(f"Use at most {MAX_LINES} intro lines")
    for line in parser.lines:
        runs = line["runs"]
        if runs:
            runs[0] = (runs[0][0].lstrip(), runs[0][1])
            runs[-1] = (runs[-1][0].rstrip(), runs[-1][1])
    return parser.lines


def render_intro_markup(text, default_size, default_color, default_bold, end_time):
    lines = parse_intro_markup(text, default_size, default_color, default_bold)
    if not lines:
        return []
    heights = [max([state["size"] for part, state in line["runs"] if part] or [default_size]) for line in lines]
    total = sum(heights) + sum(line["gap"] for line in lines[:-1])
    top = 540 - total / 2
    events = []
    for index, (line, height) in enumerate(zip(lines, heights)):
        y = round(top + height / 2)
        chunks = []
        for part, st in line["runs"]:
            if not part:
                continue
            h = st["color"][1:]
            color = f"&H00{h[4:6]}{h[2:4]}{h[0:2]}&".upper()
            tags = (f"\\fs{st['size']}\\c{color}\\b{int(st['b'])}\\i{int(st['i'])}"
                    f"\\u{int(st['u'])}\\s{int(st['s'])}")
            chunks.append("{" + tags + "}" + part)
        if chunks:
            events.append(f"Dialogue: 2,0:00:00.00,{end_time},Default,,0,0,0,,"
                          + rf"{{\an5\pos(960,{y})\q2\bord3\shad1\fad(250,350)}}" + "".join(chunks))
        top += height + line["gap"]
    return events
