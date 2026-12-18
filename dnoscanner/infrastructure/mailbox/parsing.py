from __future__ import annotations

import re
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def message_text(raw: bytes) -> tuple[str, tuple[str, ...], str | None]:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    parts = []
    links = []
    for part in message.walk():
        if part.get_content_maintype() != "text":
            continue
        content = part.get_content()
        if part.get_content_type() == "text/html":
            parser = _Links()
            parser.feed(content)
            links.extend(parser.links)
            content = re.sub(r"<[^>]+>", " ", content)
        parts.append(content)
    text = "\n".join(parts)
    links.extend(re.findall(r"https?://[^\s<>\"']+", text))
    match = re.search(r"(?<![A-Za-z0-9])\d{4,8}(?![A-Za-z0-9])", text)
    return text, tuple(dict.fromkeys(links)), match.group(0) if match else None
