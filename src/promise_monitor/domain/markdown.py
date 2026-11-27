"""Safe Markdown → HTML for article bodies (dashboard preview, Promise Tracker submissions)."""

from __future__ import annotations

from typing import Any

from markdown_it import MarkdownIt

MD = MarkdownIt("commonmark", {"html": False, "linkify": False})


def render_markdown(text: str) -> str:
    """Markdown → HTML with raw HTML disabled; every link gets rel="noopener noreferrer"."""
    env: dict[str, Any] = {}
    tokens = MD.parse(text, env)
    for tok in tokens:
        for child in tok.children or []:
            if child.type == "link_open":
                child.attrSet("rel", "noopener noreferrer")
    return str(MD.renderer.render(tokens, MD.options, env))
