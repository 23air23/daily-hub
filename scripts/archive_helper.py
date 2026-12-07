#!/usr/bin/env python3
"""
极简个人日报站共享归档模块（零第三方依赖，仅 Python 3 标准库）
将 AI 早报 / 区块链早报 / 海外影视晚报的 HTML 卡片解析并原子写入 /var/www/daily-hub/data/archive.json
"""
from __future__ import annotations

import html as html_lib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

CST = timezone(timedelta(hours=8))
ARCHIVE_PATH = Path(
    os.environ.get("ARCHIVE_PATH", str(Path(__file__).resolve().parent.parent / "docs" / "data" / "archive.json"))
)
MAX_ENTRIES = 600


class _CardParser(HTMLParser):
    """将早报/晚报的 HTML 卡片片段解析为结构化条目，方便前端统一渲染与搜索。"""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict] = []
        self.current_section = ""
        self._in_h3 = False
        self._h3_buf: list[str] = []

        self._card_depth = 0
        self._div_depth = 0
        self._card_parts: list[str] = []
        self._current_part_buf: list[str] = []
        self._in_card_child_div = False
        self._current_link = ""
        self._current_link_text = ""
        self._in_a = False
        self._a_buf: list[str] = []
        self._badge = ""
        self._in_span = False
        self._span_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = dict(attrs)
        style = (attr_map.get("style") or "").lower()

        if tag == "h3":
            self._in_h3 = True
            self._h3_buf = []
            return

        if tag == "div":
            if self._card_depth == 0 and ("border-left" in style or "margin-bottom" in style):
                self._card_depth = 1
                self._div_depth = 1
                self._card_parts = []
                self._current_link = ""
                self._current_link_text = ""
                self._badge = ""
                return
            if self._card_depth > 0:
                self._div_depth += 1
                if self._div_depth == 2:
                    self._in_card_child_div = True
                    self._current_part_buf = []
                return

        if self._card_depth > 0:
            if tag == "a":
                self._in_a = True
                self._a_buf = []
                href = (attr_map.get("href") or "").strip()
                if href:
                    self._current_link = href
            elif tag == "span":
                self._in_span = True
                self._span_buf = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "h3" and self._in_h3:
            self._in_h3 = False
            self.current_section = re.sub(r"\s+", " ", "".join(self._h3_buf)).strip()
            return

        if self._card_depth > 0:
            if tag == "a" and self._in_a:
                self._in_a = False
                self._current_link_text = re.sub(r"\s+", " ", "".join(self._a_buf)).strip()
            elif tag == "span" and self._in_span:
                self._in_span = False
                span_text = re.sub(r"\s+", " ", "".join(self._span_buf)).strip()
                if span_text:
                    self._badge = span_text
            elif tag == "div":
                if self._div_depth == 2 and self._in_card_child_div:
                    self._in_card_child_div = False
                    part = re.sub(r"\s+", " ", "".join(self._current_part_buf)).strip()
                    self._card_parts.append(part)
                self._div_depth -= 1
                if self._div_depth == 0:
                    self._finalize_card()
                    self._card_depth = 0

    def handle_data(self, data: str) -> None:
        if self._in_h3:
            self._h3_buf.append(data)
            return
        if self._card_depth > 0:
            if self._in_a:
                self._a_buf.append(data)
            if self._in_span:
                self._span_buf.append(data)
                return  # badge text handled separately from title
            if self._in_card_child_div:
                self._current_part_buf.append(data)

    def _finalize_card(self) -> None:
        if not self._card_parts:
            return
        raw_title = self._card_parts[0] if len(self._card_parts) >= 1 else ""
        summary = self._card_parts[1] if len(self._card_parts) >= 2 else ""

        tag = ""
        title = raw_title
        m = re.match(r"^【([^】]+)】\s*(.*)$", raw_title)
        if m:
            tag = m.group(1).strip()
            title = m.group(2).strip()

        if not title and not summary:
            return

        self.items.append(
            {
                "section": self.current_section,
                "tag": tag,
                "title": title,
                "summary": summary,
                "badge": self._badge,
                "link": self._current_link,
                "link_text": self._current_link_text or "查看原文 →",
            }
        )


def parse_html_cards(html_fragment: str) -> list[dict]:
    parser = _CardParser()
    parser.feed(html_fragment)
    parser.close()
    return parser.items


def strip_plain_text(html_fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html_fragment)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def save_brief(
    category: str,
    date_str: str,
    title: str,
    html_fragment: str,
    archive_path: Path = ARCHIVE_PATH,
) -> Path:
    """将单次早报/晚报结果写入共享归档 JSON（按 category + date 去重更新）。"""
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    data: dict = {"updated_at": "", "entries": []}
    if archive_path.exists():
        try:
            loaded = json.loads(archive_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                data = loaded
        except Exception:
            pass

    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    entry_id = f"{category}-{date_str}"
    items = parse_html_cards(html_fragment)

    new_entry = {
        "id": entry_id,
        "category": category,
        "date": date_str,
        "created_at": now_str,
        "title": title,
        "items": items,
        "html": html_fragment if not items else "",
        "plain_text": strip_plain_text(html_fragment),
    }

    entries = [e for e in data["entries"] if e.get("id") != entry_id]
    entries.append(new_entry)
    # 按日期倒序、创建时间倒序排列
    entries.sort(key=lambda e: (e.get("date", ""), e.get("created_at", "")), reverse=True)
    entries = entries[:MAX_ENTRIES]

    data["updated_at"] = now_str
    data["entries"] = entries

    tmp_path = archive_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, archive_path)
    print(f"[OK] 已归档至个人主页 ({entry_id}，解析 {len(items)} 张卡片)")
    return archive_path
