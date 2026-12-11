"""Local files produced by Brightspace tools."""

import csv
import filecmp
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree


class DestinationDenied(ValueError):
    """A path selected for a course file was refused."""


def atomic_json(path, value, *, validate=None):
    atomic_write(path, json.dumps(value, ensure_ascii=False).encode(), replace=True, validate=validate)


def atomic_write(path, content, *, replace, validate=None):
    temporary = path.parent / (".brightspace-" + uuid.uuid4().hex)
    if validate is not None:
        validate(path)
        validate(temporary)
    stream = open(temporary, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))
    try:
        with stream:
            if isinstance(content, Path):
                with content.open("rb") as source:
                    shutil.copyfileobj(source, stream)
            else:
                stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if validate is not None:
            validate(path)
        if replace:
            temporary.replace(path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class OutputPaths:
    """Hermes write policy and the user-configured boundary for coursework files."""

    def __init__(self, root=None):
        self.root = Path(root or Path.home() / "Documents" / "Brightspace").expanduser().resolve()

    @staticmethod
    def require_write(path):
        from agent.file_safety import get_write_denied_error

        if denied := get_write_denied_error(str(path)):
            raise DestinationDenied(denied)

    def checked(self, path):
        self.require_write(path)
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            raise DestinationDenied(f"Choose a location inside the Brightspace download root ({self.root}).")
        return resolved

    def destination(self, value=None):
        if value is None:
            return self.make_directory(self.root)
        folder = Path(value)
        if not folder.is_absolute():
            raise DestinationDenied("Choose an existing absolute directory inside the Brightspace download root.")
        target = self.checked(folder)
        if not target.is_dir():
            raise DestinationDenied("Choose an existing absolute directory inside the Brightspace download root.")
        return target

    def make_directory(self, path):
        target = self.checked(path)
        missing = []
        parent = target
        while not parent.is_dir():
            self.require_write(parent)
            missing.append(parent)
            parent = parent.parent
        for folder in reversed(missing):
            self.require_write(folder)
            folder.mkdir(exist_ok=True)
        return self.checked(path)

    def file(self, path):
        self.checked(path.parent)
        self.checked(path)
        if path.is_symlink():
            raise DestinationDenied("The destination file is a symbolic link.")
        if path.exists() and not path.is_file():
            raise DestinationDenied("Choose a regular file destination.")


def safe_name(name, fallback="brightspace-file"):
    cleaned = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|]", "_", str(name or "")).strip(" .")
    return (cleaned or fallback).encode("utf-8")[:180].decode("utf-8", "ignore").rstrip(" .")


def file_name(header, fallback):
    message = Message()
    if header:
        message["Content-Disposition"] = header
    return safe_name(message.get_filename() or fallback)


def content_size(content):
    return content.stat().st_size if isinstance(content, Path) else len(content)


def save_file(paths, folder, name, content, existing="keep_both"):
    target = folder / safe_name(name)
    if existing == "replace":
        atomic_write(target, content, replace=True, validate=paths.file)
        return target, True
    size = content_size(content)
    for copy in range(1000):
        path = target if not copy else target.with_stem(f"{target.stem} ({copy})")
        paths.file(path)
        if not path.exists():
            try:
                atomic_write(path, content, replace=False, validate=paths.file)
                return path, True
            except FileExistsError:
                pass
        if path.is_file() and not path.is_symlink():
            if existing == "skip":
                return path, False
            if path.stat().st_size == size and (
                filecmp.cmp(path, content, shallow=False) if isinstance(content, Path) else path.read_bytes() == content
            ):
                return path, False
    raise ValueError("Too many files use the requested filename.")


class Markup(HTMLParser):
    BREAKS = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"}

    def __init__(self):
        super().__init__()
        self.output = []
        self.links = []
        self.link = None
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style"}:
            self.ignored += 1
        if self.ignored:
            return
        if tag in self.BREAKS:
            self.output.append("\n")
        if tag == "li":
            self.output.append("- ")
        if tag == "a" and attrs.get("href"):
            self.link = attrs["href"]
            self.links.append(self.link)
            if re.match(r"^(?:https?://|/[^/])", self.link):
                self.output.append("[")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignored = max(0, self.ignored - 1)
        if self.ignored:
            return
        if tag in self.BREAKS:
            self.output.append("\n")
        if tag == "a" and self.link:
            if re.match(r"^(?:https?://|/[^/])", self.link):
                self.output.append(f"]({self.link})")
            self.link = None

    def handle_data(self, text):
        if not self.ignored:
            self.output.append(text)

    @property
    def text(self):
        return re.sub(r"\n{3,}", "\n\n", "".join(self.output)).strip()


def markup(value):
    html = value.get("Html") if isinstance(value, dict) else value
    parser = Markup()
    parser.feed(html or "")
    return parser


def text_of(value):
    if isinstance(value, dict):
        return markup(value).text or value.get("Text") or ""
    return markup(value).text if isinstance(value, str) else ""


def office_text(stream, suffix):
    selectors = {
        ".docx": r"word/document.xml",
        ".pptx": r"ppt/slides/slide\d+.xml",
        ".xlsx": r"xl/(?:sharedStrings.xml|worksheets/sheet\d+.xml)",
    }
    with zipfile.ZipFile(stream) as archive:
        files = [info for info in archive.infolist() if re.fullmatch(selectors[suffix], info.filename)]
        if sum(info.file_size for info in files) > 30 * 1024**2:
            raise ValueError("The expanded document exceeds the text extraction limit.")
        files.sort(key=lambda info: [int(part) if part.isdigit() else part
                                     for part in re.split(r"(\d+)", info.filename)])
        sections = []
        strings = []
        for info in files:
            root = ElementTree.fromstring(archive.read(info))
            if info.filename.endswith("sharedStrings.xml"):
                strings = ["".join(entry.itertext()) for entry in root]
                continue
            if suffix == ".xlsx":
                rows = []
                for row in root.findall(".//{*}row"):
                    values = []
                    for cell in row.findall("{*}c"):
                        value = cell.findtext("{*}v")
                        inline = cell.find("{*}is")
                        if value is None and inline is not None:
                            value = "".join(inline.itertext())
                        if cell.get("t") == "s" and value and value.isdigit() and int(value) < len(strings):
                            value = strings[int(value)]
                        values.append(value or "")
                    output = io.StringIO()
                    csv.writer(output, lineterminator="").writerow(values)
                    rows.append(output.getvalue())
                sections.append("\n".join(rows))
            else:
                sections.append("\n".join("".join(node.text or "" for node in paragraph.findall(".//{*}t"))
                                          for paragraph in root.findall(".//{*}p")))
        return "\n\n".join(sections)


def pdf_text(stream, limit):
    if shutil.which("pdftotext"):
        with tempfile.TemporaryFile() as output:
            subprocess.run(["pdftotext", "-layout", stream.name, "-"], stdout=output,
                           stderr=subprocess.DEVNULL, timeout=30, check=True)
            output.seek(0)
            return io.TextIOWrapper(output, encoding="utf-8", errors="replace").read(limit + 1)
    from pypdf import PdfReader

    pages = []
    length = 0
    for page in PdfReader(stream).pages:
        text = (page.extract_text() or "")[:limit + 1]
        length += len(text) + bool(pages)
        pages.append(text)
        if length > limit:
            break
    return "\n".join(pages)


def extract(path, name, mime, limit=12000):
    suffix = Path(name).suffix.lower()
    try:
        with path.open("rb") as stream:
            if suffix in {".docx", ".pptx", ".xlsx"}:
                text = office_text(stream, suffix)
            elif suffix == ".pdf" or stream.peek(5).startswith(b"%PDF-"):
                text = pdf_text(stream, limit)
            elif mime.startswith("text/") or suffix in {".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm", ".vtt", ".srt"}:
                with io.TextIOWrapper(stream, encoding="utf-8-sig", errors="replace") as decoded:
                    if "html" in mime or suffix in {".html", ".htm"}:
                        parser = Markup()
                        for block in iter(lambda: decoded.read(8192), ""):
                            parser.feed(block)
                            if len(parser.text) > limit:
                                break
                        parser.close()
                        text = parser.text
                    else:
                        text = decoded.read(limit + 1)
            else:
                return {"textUnavailable": "Save the original file to open this format."}
    except ImportError:
        return {"textUnavailable": "Install pdftotext or pypdf in Hermes to extract PDF text."}
    except (ValueError, OSError, KeyError, zipfile.BadZipFile, ElementTree.ParseError, subprocess.SubprocessError):
        return {"textUnavailable": "The file could not be decoded as text."}
    return {"text": text[:limit], "truncated": len(text) > limit}


def ics_escape(value):
    return str(value).replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n").replace(
        "\n", "\\n"
    ).replace(",", "\\,").replace(";", "\\;")


def ics_fold(line):
    rows = [bytearray()]
    for char in line:
        encoded = char.encode()
        if len(rows[-1]) + len(encoded) > 75:
            rows.append(bytearray(b" "))
        rows[-1].extend(encoded)
    return b"\r\n".join(rows)


def calendar_file(paths, folder, name, items, hostname, complete, reminder):
    def stamp(value):
        return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    identifier = "PRODID:-//Brightspace Hermes Bridge//Deadlines//EN"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", identifier, "CALSCALE:GREGORIAN"]
    lines.append("X-WR-CALNAME:Brightspace deadlines" + ("" if complete else " (incomplete)"))
    generated = stamp(datetime.now(timezone.utc))
    for item in items:
        lines.extend([
            "BEGIN:VEVENT", f"UID:{item['type']}-{item['courseId']}-{item['id']}@{hostname}",
            "DTSTAMP:" + generated, "DTSTART:" + stamp(item["date"]), "TRANSP:TRANSPARENT",
            "SUMMARY:" + ics_escape(f"{item['title']} ({item['courseName']})"),
            "DESCRIPTION:" + ics_escape(item.get("url", "")),
        ])
        if item.get("url"):
            lines.append("URL:" + item["url"])
        if reminder is not None:
            trigger = f"-PT{reminder}M" if reminder else "PT0M"
            lines.extend(["BEGIN:VALARM", f"TRIGGER:{trigger}", "ACTION:DISPLAY",
                          "DESCRIPTION:" + ics_escape(item["title"]), "END:VALARM"])
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    content = b"\r\n".join(map(ics_fold, lines)) + b"\r\n"
    for copy in range(1000):
        target = folder / (name + (f" ({copy})" if copy else "") + ".ics")
        try:
            atomic_write(target, content, replace=False, validate=paths.file)
            return str(target)
        except FileExistsError:
            if not target.is_symlink() and target.is_file():
                with target.open("rb") as stream:
                    if identifier.encode() in stream.read(512):
                        atomic_write(target, content, replace=True, validate=paths.file)
                        return str(target)
    raise ValueError("No available filename for the calendar export.")
