"""Safe Markdown → HTML for article bodies (dashboard preview, Promise Tracker submissions)."""

from __future__ import annotations

from typing import Any

from markdown_it import MarkdownIt

MD = MarkdownIt("commonmark", {"html": False, "linkify": False})


def rendered_links(text: str) -> tuple[list[tuple[str, str, bool]], bool]:
    """Every link the RENDERER would produce, however it was written (inline, reference,
    autolink, with a title, or an image): ``[(anchor, href, has_title_or_is_image)]``, plus
    whether the text defines link references. QA checks these, not a regex over the source."""
    env: dict[str, Any] = {}
    tokens = MD.parse(text, env)
    out: list[tuple[str, str, bool]] = []
    for tok in tokens:
        children = tok.children or []
        for i, child in enumerate(children):
            if child.type == "link_open":
                anchor = []
                for nxt in children[i + 1 :]:
                    if nxt.type == "link_close":
                        break
                    anchor.append(nxt.content)
                odd = bool(child.attrGet("title"))
                out.append(("".join(anchor), str(child.attrGet("href") or ""), odd))
            elif child.type == "image":
                out.append((child.content, str(child.attrGet("src") or ""), True))
    return out, bool(env.get("references"))


def render_markdown(text: str) -> str:
    """Markdown → HTML with raw HTML disabled; every link gets rel="noopener noreferrer"."""
    env: dict[str, Any] = {}
    tokens = MD.parse(text, env)
    for tok in tokens:
        for child in tok.children or []:
            if child.type == "link_open":
                child.attrSet("rel", "noopener noreferrer")
    return str(MD.renderer.render(tokens, MD.options, env))
