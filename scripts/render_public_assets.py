#!/usr/bin/env python3
"""Generate byte-bot's synthetic public demo assets.

All content is deterministic and synthetic. The dashboard screenshot is rendered from
the checked-in Textual demo scenario; the wordmark, Telegram preview and short animated
overview use only fixed project/demo text from this file.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"

BG = "#0B1220"
PANEL = "#111827"
SURFACE = "#172033"
BORDER = "#334155"
TEXT = "#F8FAFC"
MUTED = "#94A3B8"
BYTE = "#A78BFA"
INFO = "#67E8F9"
GOOD = "#4ADE80"
WARN = "#FBBF24"
BAD = "#FB7185"
FONT = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace"


def esc(value: str) -> str:
    return html.escape(value, quote=True)


def svg_text(
    x: int,
    y: int,
    text: str,
    *,
    size: int = 22,
    fill: str = TEXT,
    weight: str = "400",
    anchor: str = "start",
) -> str:
    return (
        f'<text x="{x}" y="{y}" fill="{fill}" font-family="{FONT}" '
        f'font-size="{size}" font-weight="{weight}" text-anchor="{anchor}">'
        f"{esc(text)}</text>"
    )


def rounded_rect(
    x: int,
    y: int,
    width: int,
    height: int,
    *,
    fill: str = PANEL,
    stroke: str = BORDER,
    radius: int = 14,
) -> str:
    return (
        f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="{radius}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
    )


def wordmark_svg() -> str:
    body = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="980" height="220" '
        'viewBox="0 0 980 220" role="img" aria-labelledby="title desc">',
        '<title id="title">byte-bot wordmark</title>',
        (
            '<desc id="desc">Synthetic original wordmark: Byte, the face-only '
            "terminal cat, beside the byte-bot name.</desc>"
        ),
        f'<rect width="980" height="220" rx="26" fill="{BG}"/>',
        svg_text(118, 68, "/\\_/\\", size=32, fill=BYTE, weight="700", anchor="middle"),
        svg_text(118, 110, "( o.o )", size=32, fill=BYTE, weight="700", anchor="middle"),
        svg_text(118, 152, "> ^ <", size=32, fill=BYTE, weight="700", anchor="middle"),
        svg_text(218, 94, "byte-bot", size=46, weight="700"),
        svg_text(
            220,
            137,
            "One glance for all your coding-agent work.",
            size=22,
            fill=MUTED,
        ),
        svg_text(
            220,
            172,
            "Local-first · read-only · Telegram (optional)",
            size=18,
            fill=INFO,
        ),
        "</svg>",
    ]
    return "\n".join(body) + "\n"


def telegram_svg() -> str:
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="900" height="560" '
        'viewBox="0 0 900 560" role="img" aria-labelledby="title desc">',
        '<title id="title">Synthetic byte-bot Telegram preview</title>',
        (
            '<desc id="desc">A synthetic private Telegram status showing one running '
            "OpenCode session and navigation buttons.</desc>"
        ),
        f'<rect width="900" height="560" rx="28" fill="{BG}"/>',
        svg_text(44, 54, "Telegram · synthetic preview", size=18, fill=MUTED),
        rounded_rect(44, 82, 620, 178, fill=SURFACE, stroke=SURFACE, radius=24),
        svg_text(72, 120, "🐾 Byte · cached 2s ago", size=18, fill=MUTED),
        svg_text(72, 158, "Project Atlas · agents", size=20, weight="700"),
        svg_text(72, 194, "🟢 OpenCode session 1 · RUNNING · FRESH", size=19),
        svg_text(96, 228, "↳ reading files · RUNNING", size=18, fill=INFO),
        rounded_rect(44, 278, 296, 58, fill="#1D2B3A", stroke=BORDER, radius=12),
        rounded_rect(350, 278, 314, 58, fill="#1D2B3A", stroke=BORDER, radius=12),
        rounded_rect(44, 346, 296, 58, fill="#1D2B3A", stroke=BORDER, radius=12),
        rounded_rect(350, 346, 314, 58, fill="#1D2B3A", stroke=BORDER, radius=12),
        rounded_rect(44, 414, 620, 58, fill="#1D2B3A", stroke=BORDER, radius=12),
        svg_text(192, 316, "📊 Status", size=18, anchor="middle"),
        svg_text(507, 316, "🤖 Agents", size=18, anchor="middle"),
        svg_text(192, 384, "🚨 Blockers", size=18, anchor="middle"),
        svg_text(507, 384, "🧪 Checks", size=18, anchor="middle"),
        svg_text(354, 452, "🔄 Refresh", size=18, anchor="middle"),
        svg_text(708, 116, "/\\_/\\", size=25, fill=BYTE, weight="700", anchor="middle"),
        svg_text(708, 150, "( o.o )", size=25, fill=BYTE, weight="700", anchor="middle"),
        svg_text(708, 184, "> ^ <", size=25, fill=BYTE, weight="700", anchor="middle"),
        svg_text(708, 232, "Status only.", size=18, fill=MUTED),
        svg_text(708, 259, "No remote shell.", size=18, fill=MUTED),
        svg_text(
            44,
            524,
            "Synthetic data · no real chat, user, token, session, or credential data",
            size=16,
            fill=MUTED,
        ),
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


def animated_demo_svg() -> str:
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1180" height="620" '
        'viewBox="0 0 1180 620" role="img" aria-labelledby="title desc">',
        '<title id="title">byte-bot synthetic dashboard activity demo</title>',
        (
            '<desc id="desc">A short synthetic animation: an agent reads files, '
            "waits for permission, then becomes ready for review.</desc>"
        ),
        f'<rect width="1180" height="620" rx="24" fill="{BG}"/>',
        rounded_rect(34, 30, 1112, 148),
        svg_text(62, 70, "byte-bot  Demo workstation · cached 2s", size=19, weight="700"),
        svg_text(62, 104, "2 projects · RUNNING 1 · blockers 0 · src OK 2", size=18),
        svg_text(1002, 72, "/\\_/\\", size=23, fill=BYTE, weight="700", anchor="middle"),
        svg_text(1002, 136, "> ^ <", size=23, fill=BYTE, weight="700", anchor="middle"),
        svg_text(62, 152, "PROJECTS", size=16, fill=BYTE, weight="700"),
        rounded_rect(34, 198, 720, 252),
        svg_text(62, 234, "AGENTS · Project Atlas", size=16, fill=INFO, weight="700"),
        svg_text(62, 280, "OpenCode session 1 · RUNNING · FRESH · 2s", size=19),
        svg_text(82, 318, "example-code-model · 18,420 tokens · ctx 33%", size=17, fill=MUTED),
        rounded_rect(780, 198, 366, 118),
        svg_text(808, 234, "ATTENTION", size=16, fill=GOOD, weight="700"),
        rounded_rect(780, 332, 366, 118),
        svg_text(808, 368, "CHECKS & SOURCES", size=16, fill=GOOD, weight="700"),
        svg_text(808, 406, "PASS unit tests · Sources OK 2", size=17),
        rounded_rect(34, 468, 1112, 86),
        svg_text(62, 504, "WORKTREE", size=16, fill=BYTE, weight="700"),
        svg_text(62, 534, "Project Atlas · main · @ demo123 · clean", size=17),
    ]

    frames = (
        (
            "reading files · RUNNING",
            INFO,
            "Nothing needs you right now.",
            GOOD,
            "Byte is working.",
            "( o.o )",
        ),
        (
            "waiting for permission",
            WARN,
            "Permission requested in OpenCode.",
            WARN,
            "Byte needs you.",
            "( O.O )",
        ),
        (
            "response ready · DONE",
            GOOD,
            "Review handoff is ready.",
            BYTE,
            "Byte needs you.",
            "( ^.^ )",
        ),
    )
    values = ("1;0;0;1", "0;1;0;0", "0;0;1;0")
    for index, (activity, activity_color, attention, attention_color, byte_line, face) in enumerate(
        frames
    ):
        opacity = "1" if index == 0 else "0"
        parts.append(f'<g opacity="{opacity}">')
        parts.append(
            f'<animate attributeName="opacity" values="{values[index]}" '
            'keyTimes="0;0.333;0.666;1" dur="12s" repeatCount="indefinite" calcMode="discrete"/>'
        )
        parts.append(svg_text(82, 356, f"↳ {activity}", size=19, fill=activity_color, weight="700"))
        parts.append(svg_text(808, 278, attention, size=17, fill=attention_color))
        parts.append(svg_text(1002, 104, face, size=23, fill=BYTE, weight="700", anchor="middle"))
        parts.append(
            svg_text(1002, 162, byte_line, size=16, fill=BYTE, weight="700", anchor="middle")
        )
        parts.append("</g>")

    parts.extend(
        [
            svg_text(
                34,
                594,
                (
                    "Synthetic demo · activity labels are coarse status, never "
                    "transcript or private reasoning"
                ),
                size=15,
                fill=MUTED,
            ),
            "</svg>",
        ]
    )
    return "\n".join(parts) + "\n"


def sanitize_textual_svg(svg: str) -> str:
    # Rich chooses a randomized class/id prefix. Normalize it so the generated asset
    # is stable and remove its optional CDN font faces so the public asset is self-contained.
    svg = re.sub(r"terminal-\d+", "byte-demo", svg)
    svg = re.sub(r"\s*@font-face\s*\{.*?\}\s*", "\n", svg, flags=re.DOTALL)
    svg = svg.replace(
        "font-family: Fira Code, monospace;",
        f"font-family: {FONT};",
    )
    svg = svg.replace("font-family: arial;", f"font-family: {FONT};")
    svg = svg.replace(
        "<!-- Generated with Rich https://www.textualize.io -->",
        "<!-- Generated from byte-bot's checked-in synthetic Textual demo. -->",
    )
    svg = svg.replace(
        '<svg class="rich-terminal"',
        '<svg class="rich-terminal" role="img" aria-labelledby="title desc"',
        1,
    )
    marker = 'xmlns="http://www.w3.org/2000/svg">'
    replacement = (
        marker
        + '\n<title id="title">byte-bot synthetic TUI screenshot</title>'
        + (
            '\n<desc id="desc">A deterministic synthetic byte-bot dashboard '
            "with two demo projects and no real user data.</desc>"
        )
    )
    svg = svg.replace(marker, replacement, 1)
    remote_check = svg.replace(marker, "")
    if "http://" in remote_check or "https://" in remote_check:
        raise RuntimeError("generated dashboard asset unexpectedly references a remote URL")
    return "\n".join(line.rstrip() for line in svg.splitlines()).rstrip() + "\n"


async def dashboard_svg() -> str:
    from byte_bot.demo import dashboard_demo_scenario
    from byte_bot.tui import ByteTui

    scenario = dashboard_demo_scenario()
    app = ByteTui(
        scenario.snapshot,
        now=scenario.viewed_at,
        reduced_motion=True,
    )
    async with app.run_test(size=(118, 34)) as pilot:
        await pilot.pause()
        raw = app.export_screenshot(title=None)
    return sanitize_textual_svg(raw)


def generated_assets() -> dict[str, str]:
    return {
        "byte-wordmark.svg": wordmark_svg(),
        "dashboard-demo.svg": animated_demo_svg(),
        "telegram-preview.svg": telegram_svg(),
    }


async def render(*, check: bool) -> int:
    assets = generated_assets()
    assets["status-demo.svg"] = await dashboard_svg()
    failures: list[str] = []
    for name, content in assets.items():
        path = ASSETS / name
        if check:
            if not path.is_file() or path.read_text(encoding="utf-8") != content:
                failures.append(name)
        else:
            path.write_text(content, encoding="utf-8")
            path.chmod(0o644)
    if failures:
        print("public demo assets are stale: " + ", ".join(sorted(failures)), file=sys.stderr)
        return 1
    if check:
        print("public demo assets are reproducible")
    else:
        print("generated: " + ", ".join(sorted(assets)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail unless checked-in assets match deterministic generation",
    )
    args = parser.parse_args()
    return asyncio.run(render(check=args.check))


if __name__ == "__main__":
    raise SystemExit(main())
