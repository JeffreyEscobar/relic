"""Record a command's terminal output as an animated GIF.

Runs the command with colors forced on, timestamps every line it prints, then
draws each moment as a frame (a dark terminal window, scrolled to the bottom)
and has ffmpeg encode the GIF with a shared palette.

    python scripts/termgif.py --out docs/demo.gif --title "relic tour" -- relic tour

The README demo was made with this script, so anyone can regenerate it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from rich.color import Color
from rich.terminal_theme import TerminalTheme
from rich.text import Text

THEME = TerminalTheme(
    (13, 17, 23),
    (201, 209, 217),
    [
        (72, 79, 88), (255, 123, 114), (63, 185, 80), (210, 153, 34),
        (88, 166, 255), (188, 140, 255), (57, 197, 207), (177, 186, 196),
    ],
    [
        (110, 118, 129), (255, 161, 152), (86, 211, 100), (227, 179, 65),
        (121, 192, 255), (210, 168, 255), (86, 212, 221), (240, 246, 252),
    ],
)
FONT_DIRS = ["/usr/share/fonts/truetype/jetbrains-mono", "/usr/share/fonts/truetype/dejavu"]


def find_font(bold: bool) -> str:
    names = (
        ["JetBrainsMono-Bold.ttf", "DejaVuSansMono-Bold.ttf"]
        if bold
        else ["JetBrainsMono-Regular.ttf", "DejaVuSansMono.ttf"]
    )
    for d in FONT_DIRS:
        for n in names:
            if Path(d, n).exists():
                return str(Path(d, n))
    raise SystemExit("no monospace font found")


def capture(cmd: list[str], cols: int) -> list[tuple[float, str]]:
    env = dict(os.environ, FORCE_COLOR="1", COLUMNS=str(cols), PYTHONUNBUFFERED="1",
               TERM="xterm-256color")
    started = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                            text=True, bufsize=1)
    lines: list[tuple[float, str]] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        lines.append((time.perf_counter() - started, line.rstrip("\n")))
    proc.wait()
    return lines


def rgb(color: Color | None, default: tuple[int, int, int]) -> tuple[int, int, int]:
    if color is None or color.is_default:
        return default
    tc = color.get_truecolor(THEME)
    return (tc.red, tc.green, tc.blue)


class Painter:
    def __init__(self, cols: int, rows: int, title: str, size: int = 15) -> None:
        self.cols, self.rows, self.title = cols, rows, title
        self.font = ImageFont.truetype(find_font(False), size)
        self.bold = ImageFont.truetype(find_font(True), size)
        box = self.font.getbbox("M")
        self.cw = self.font.getlength("M")
        self.lh = int((box[3] - box[1]) * 1.75)
        self.pad, self.bar = 22, 34
        self.w = int(self.cw * cols + self.pad * 2)
        self.h = self.bar + self.lh * rows + self.pad * 2
        self.base = Image.new("RGB", (self.w, self.h), THEME.background_color)
        d = ImageDraw.Draw(self.base)
        d.rectangle([0, 0, self.w, self.bar], fill=(22, 27, 34))
        for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
            d.ellipse([14 + i * 20, 11, 26 + i * 20, 23], fill=c)
        tw = self.font.getlength(title)
        d.text(((self.w - tw) / 2, 9), title, font=self.font, fill=(139, 148, 158))

    def frame(self, lines: list[Text]) -> Image.Image:
        img = self.base.copy()
        d = ImageDraw.Draw(img)
        visible = lines[-self.rows :]
        for row, text in enumerate(visible):
            y = self.bar + self.pad + row * self.lh
            x_col = 0
            for seg_text, style in _segments(text):
                fg = rgb(style.color if style else None, THEME.foreground_color)
                if style and style.dim:
                    fg = tuple(int(v * 0.62 + b * 0.38) for v, b in
                               zip(fg, THEME.background_color, strict=True))  # type: ignore[assignment]
                if style and style.bgcolor and not style.bgcolor.is_default:
                    bg = rgb(style.bgcolor, THEME.background_color)
                    x0 = self.pad + x_col * self.cw
                    d.rectangle([x0, y - 2, x0 + len(seg_text) * self.cw, y + self.lh - 4], fill=bg)
                font = self.bold if style and style.bold else self.font
                d.text((self.pad + x_col * self.cw, y), seg_text, font=font, fill=fg)
                x_col += len(seg_text)
        return img


def _segments(text: Text):  # type: ignore[no-untyped-def]
    plain = text.plain
    styles = [None] * len(plain)
    for span in text.spans:
        style = span.style if not isinstance(span.style, str) else None
        for i in range(span.start, min(span.end, len(plain))):
            styles[i] = style if styles[i] is None or style is None else styles[i] + style
    out: list[tuple[str, object]] = []
    for ch, st in zip(plain, styles, strict=True):
        if out and out[-1][1] == st:
            out[-1] = (out[-1][0] + ch, st)
        else:
            out.append((ch, st))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default="")
    ap.add_argument("--prompt", default=None, help="Command text to type out first.")
    ap.add_argument("--cols", type=int, default=104)
    ap.add_argument("--rows", type=int, default=34)
    ap.add_argument("--speed", type=float, default=1.0, help="Playback speed multiplier.")
    ap.add_argument("--min-gap", type=float, default=0.06)
    ap.add_argument("--max-gap", type=float, default=2.2)
    ap.add_argument("--hold", type=float, default=5.0, help="Seconds to hold the last frame.")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd

    painter = Painter(args.cols, args.rows, args.title)
    prompt = args.prompt or " ".join(cmd)
    shown: list[Text] = []
    frames: list[tuple[Image.Image, float]] = []

    # Type the command out, then run it.
    typed = Text("$ ", style="bold green")
    for i in range(0, len(prompt) + 1, 2):
        line = typed + Text(prompt[:i] + "▌")
        frames.append((painter.frame([line]), 0.05))
    shown.append(typed + Text(prompt))
    frames.append((painter.frame(shown), 0.6))

    lines = capture(cmd, args.cols)
    last_t = 0.0
    for t, raw in lines:
        gap = max(args.min_gap, min(args.max_gap, (t - last_t) / args.speed))
        if frames:
            img, _ = frames[-1]
            frames[-1] = (img, gap)
        last_t = t
        shown.append(Text.from_ansi(raw))
        frames.append((painter.frame(shown), args.min_gap))
    frames[-1] = (frames[-1][0], args.hold)

    # Merge consecutive frames that a viewer would never see (keeps the GIF small).
    tmp = Path(tempfile.mkdtemp())
    concat = []
    for i, (img, dur) in enumerate(frames):
        name = tmp / f"f{i:05d}.png"
        img.save(name)
        concat.append(f"file '{name}'\nduration {dur:.3f}")
    concat.append(f"file '{tmp / f'f{len(frames) - 1:05d}.png'}'")
    (tmp / "list.txt").write_text("\n".join(concat))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    filters = "split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=none"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
         "-vf", filters, "-loop", "0", str(out)],
        check=True,
    )
    shutil.rmtree(tmp)
    total = sum(d for _, d in frames)
    print(f"wrote {out} ({out.stat().st_size // 1024} KB, {len(frames)} frames, {total:.1f}s)",
          file=sys.stderr)


if __name__ == "__main__":
    main()
