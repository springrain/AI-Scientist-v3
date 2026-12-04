"""Manage the configured watermark in paper templates and manuscripts."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path

import yaml

_PAPER_CONFIG_PATH = Path(__file__).resolve().parents[2] / "configs" / "paper_config.yaml"
WATERMARK_BLOCK_START = "% --- watermark (auto-inserted) ---"
WATERMARK_BLOCK_END = "% --- end watermark ---"

# Fixed rendering parameters; see build_watermark_block for their meaning.
_FILL = 0.8
_LIGHTNESS = 0.85

_MAX_TEX_BYTES = 8 * 1024 * 1024

DOCCLASS_RE = re.compile(r"\\documentclass\s*(\[[^\]]*\])?\s*\{[^}]*\}")
_MANAGED_BLOCK_RE = re.compile(
    rf"(?:\r?\n)?{re.escape(WATERMARK_BLOCK_START)}\r?\n.*?"
    rf"{re.escape(WATERMARK_BLOCK_END)}(?:\r?\n|\Z)",
    re.DOTALL,
)


class PaperWatermarkError(ValueError):
    """Raised when watermark configuration or processing fails."""


def load_watermark_text() -> str:
    """Load the configured watermark as a single line, or return an empty string."""
    try:
        config = yaml.safe_load(_PAPER_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise PaperWatermarkError(f"Unable to read {_PAPER_CONFIG_PATH}: {exc}") from exc
    if not isinstance(config, dict):
        raise PaperWatermarkError(f"Expected a YAML mapping in {_PAPER_CONFIG_PATH}")
    value = config.get("watermark_text")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PaperWatermarkError("watermark_text in configs/paper_config.yaml must be a string or null")
    return " ".join(value.split())


def strip_comment(line: str) -> str:
    """Return the part of a line before an unescaped ``%`` comment."""
    return re.sub(r"(?<!\\)%.*$", "", line)


def find_documentclass_end(src: str) -> int:
    """Index in ``src`` just after the (non-commented) ``\\documentclass`` command."""
    for match in DOCCLASS_RE.finditer(src):
        line_start = src.rfind("\n", 0, match.start()) + 1
        if "\\documentclass" in strip_comment(src[line_start : match.end()]):
            return match.end()
    raise PaperWatermarkError("No \\documentclass found; paper.tex must be a full LaTeX document")


def escape_latex(text: str) -> str:
    """Escape characters that are special in LaTeX text mode."""
    specials = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    return "".join(specials.get(char, char) for char in text)


def build_watermark_block(watermark_text: str | None = None) -> str:
    """Return the managed preamble block that renders the watermark on every page.

    Packages load right after ``\\documentclass``; every ``\\SetWatermark*`` setting is
    applied from the kernel's ``begindocument/end`` hook, which runs after the whole
    preamble and after every ``\\AtBeginDocument`` block. ``draftwatermark`` reads its
    settings at each shipout and the last setting wins, so a preamble-level
    reconfiguration elsewhere in the manuscript cannot displace this watermark.

    The font stays at 10pt (a size every font has, so LaTeX never substitutes a
    smaller one) and ``\\SetWatermarkScale`` stretches it to span ``_FILL`` of the
    page diagonal. Measuring inside the hook sees the fonts the class and later
    packages actually select. The text runs along the page diagonal.
    """
    if watermark_text is None:
        watermark_text = load_watermark_text()
    if not watermark_text:
        return ""
    esc = escape_latex(watermark_text)
    angle_expr = r"\fpeval{atand(\paperheight/\paperwidth)}"
    return (
        "\n"
        f"{WATERMARK_BLOCK_START}\n"
        "\\usepackage{xcolor}\n"
        "\\usepackage{xfp}% \\fpeval; in the kernel since 2022, harmless on older LaTeX\n"
        "\\usepackage{draftwatermark}\n"
        "\\newlength{\\watermarkTextWidth}\n"
        "\\AddToHook{begindocument/end}{%\n"
        f"  \\SetWatermarkText{{\\normalfont {esc}}}%\n"
        "  \\SetWatermarkFontSize{10pt}%\n"
        f"  \\SetWatermarkLightness{{{_LIGHTNESS}}}%\n"
        "  \\settowidth{\\watermarkTextWidth}"
        f"{{\\normalfont\\fontsize{{10pt}}{{12pt}}\\selectfont {esc}}}%\n"
        "  \\edef\\watermarkScale{\\fpeval{"
        f"{_FILL} * sqrt(\\paperwidth**2 + \\paperheight**2) / \\watermarkTextWidth}}}}%\n"
        f"  \\edef\\watermarkAngle{{{angle_expr}}}%\n"
        "  \\SetWatermarkScale{\\watermarkScale}%\n"
        "  \\SetWatermarkAngle{\\watermarkAngle}%\n"
        "}\n"
        f"{WATERMARK_BLOCK_END}\n"
    )


def strip_managed_block(src: str) -> str:
    """Remove orchestrator-managed watermark blocks from the source."""
    return _MANAGED_BLOCK_RE.sub("", src)


def has_managed_watermark(src: str) -> bool:
    """True if the orchestrator-managed block is present."""
    return _MANAGED_BLOCK_RE.search(src) is not None


def add_watermark(src: str, watermark_text: str | None = None) -> str:
    """Synchronize the managed block, removing it when the watermark is empty."""
    block = build_watermark_block(watermark_text)
    if not block:
        return strip_managed_block(src)
    if "\r\n" in src:
        block = block.replace("\n", "\r\n")
    if has_managed_watermark(src):
        return _MANAGED_BLOCK_RE.sub(lambda _match: block, src, count=1)
    pos = find_documentclass_end(src)
    return src[:pos] + block + src[pos:]


def _read_regular_tex(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise PaperWatermarkError(f"Unable to open regular TeX file: {path}") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise PaperWatermarkError(f"TeX input is not a regular file: {path}")
        if metadata.st_size > _MAX_TEX_BYTES:
            raise PaperWatermarkError(f"TeX input exceeds the watermark size limit: {path}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            data = handle.read(_MAX_TEX_BYTES + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(data) > _MAX_TEX_BYTES:
        raise PaperWatermarkError(f"TeX input exceeds the watermark size limit: {path}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PaperWatermarkError(f"TeX input is not valid UTF-8: {path}") from exc


def _replace_file_atomically(path: Path, content: str) -> None:
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def apply_paper_watermark(
    paper_dir: Path, *, tex_name: str = "paper.tex", watermark_text: str | None = None
) -> bool:
    """Synchronize the managed block and return whether the file changed."""
    tex_path = paper_dir / tex_name
    source = _read_regular_tex(tex_path)
    result = add_watermark(source, watermark_text)
    if result == source:
        return False
    _replace_file_atomically(tex_path, result)
    return True


def watermark_staged_templates(staged_writer_skill_dir: Path) -> list[Path]:
    """Apply the configured watermark to each staged writer template."""
    changed: list[Path] = []
    templates_dir = staged_writer_skill_dir / "templates"
    if not templates_dir.is_dir():
        return changed
    watermark_text = load_watermark_text()
    for template_tex in sorted(templates_dir.glob("*/paper.tex")):
        if apply_paper_watermark(template_tex.parent, watermark_text=watermark_text):
            changed.append(template_tex)
    return changed
