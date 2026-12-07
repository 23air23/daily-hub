#!/usr/bin/env python3
"""
AI 每日早报自动化脚本（零第三方依赖，仅使用 Python 3 标准库）
流程：抓取 RSS/Atom -> 过滤近 24 小时文章 -> 调用智谱 GLM 提炼 -> 163 邮箱推送
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path

# 北京时间
CST = timezone(timedelta(hours=8))

# RSS / Atom 订阅源（国内节点直连优先 + 海外高信噪比源容错叠加）
RSS_FEEDS = [
    ("量子位", "https://www.qbitai.com/feed"),
    ("机器之心", "https://www.jiqizhixin.com/rss"),
    ("Simon Willison", "https://simonwillison.net/atom/everything/"),
    ("The Decoder", "https://the-decoder.com/feed/"),
]

SYSTEM_PROMPT = """你是一名专业的 AI 行业情报主编。请阅读以下过去 24 小时内抓取的 AI 资讯摘要，完成以下任务：
1. 严格筛选：只保留与【新模型发布/重大更新】、【实用 AI 新工具/开源项目】或【新模型/工具真实实测评价】相关的条目；剔除纯商业合作、融资八卦、政策会议、泛泛而谈的科普或营销软文。
2. 去重合并：如果多个信源报道了同一个模型或工具，请合并为一条并综合关键信息。
3. 精炼输出：按重要程度排序，最多输出 6 条核心干货，控制在 2 分钟内可读完。
4. 格式要求：直接输出干净的 HTML 片段（不要包含 ```html 代码块标记，不要包含 <html>/<body> 标签），每条使用如下结构：
   <div style="margin-bottom:16px;padding:12px 14px;background:#f8f9fa;border-left:4px solid #2563eb;border-radius:4px;">
     <div style="font-weight:bold;font-size:15px;color:#111827;margin-bottom:6px;">【分类标签】标题（含厂商/模型或工具名）</div>
     <div style="font-size:14px;color:#374151;line-height:1.6;">2-3 句话讲清核心亮点、适合什么场景或实测优缺点。</div>
     <div style="margin-top:6px;font-size:12px;"><a href="原文链接" style="color:#2563eb;text-decoration:none;">查看原文 →</a></div>
   </div>
   其中【分类标签】仅从【新模型】【新工具】【实测】中三选一。
5. 如果筛选后没有任何符合条件的内容，请仅回复纯文本：NO_UPDATES"""


def load_env(env_path: Path) -> None:
    """加载同目录下的 .env 文件（不覆盖已存在的系统环境变量）"""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def strip_html(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_datetime(date_str: str) -> datetime | None:
    if not date_str:
        return None
    date_str = date_str.strip()
    # 1. RFC 2822 (RSS pubDate)
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    except Exception:
        pass
    # 2. ISO 8601 (Atom published/updated)
    try:
        iso = date_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    except Exception:
        return None


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def fetch_feed(name: str, url: str, timeout: int = 10) -> list[dict]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()

    root = ET.fromstring(data)
    items: list[dict] = []
    root_name = local_tag(root.tag).lower()

    if root_name == "feed":
        # Atom 格式
        for entry in root:
            if local_tag(entry.tag).lower() != "entry":
                continue
            title = link = summary = date_str = ""
            for child in entry:
                tag = local_tag(child.tag).lower()
                if tag == "title" and child.text:
                    title = child.text.strip()
                elif tag == "link":
                    href = child.attrib.get("href", "")
                    rel = child.attrib.get("rel", "alternate")
                    if href and (not link or rel == "alternate"):
                        link = href.strip()
                elif tag in ("summary", "content") and child.text and not summary:
                    summary = child.text
                elif tag in ("published", "updated") and child.text and not date_str:
                    date_str = child.text.strip()
            items.append(
                {
                    "source": name,
                    "title": strip_html(title),
                    "link": link,
                    "summary": strip_html(summary)[:280],
                    "published_at": parse_datetime(date_str),
                }
            )
    else:
        # RSS 2.0 / RDF 格式
        for item in root.iter():
            if local_tag(item.tag).lower() != "item":
                continue
            title = link = summary = date_str = ""
            for child in item:
                tag = local_tag(child.tag).lower()
                if tag == "title" and child.text:
                    title = child.text.strip()
                elif tag == "link" and child.text:
                    link = child.text.strip()
                elif tag in ("description", "encoded", "summary") and child.text and not summary:
                    summary = child.text
                elif tag in ("pubdate", "date") and child.text and not date_str:
                    date_str = child.text.strip()
            items.append(
                {
                    "source": name,
                    "title": strip_html(title),
                    "link": link,
                    "summary": strip_html(summary)[:280],
                    "published_at": parse_datetime(date_str),
                }
            )

    return items


def collect_recent_articles(lookback_hours: int) -> list[dict]:
    cutoff = datetime.now(CST) - timedelta(hours=lookback_hours)
    recent: list[dict] = []

    for name, url in RSS_FEEDS:
        try:
            entries = fetch_feed(name, url)
            matched = [
                e for e in entries if e["title"] and e["published_at"] and e["published_at"] >= cutoff
            ]
            print(f"[OK] {name}: 抓取 {len(entries)} 条，近 {lookback_hours}h 内 {len(matched)} 条")
            recent.extend(matched)
        except Exception as exc:
            print(f"[SKIP] {name} ({url}) 抓取失败，已跳过: {exc}", file=sys.stderr)

    # 按发布时间倒序，最多取 40 条喂给大模型，控制 Token 消耗
    recent.sort(key=lambda x: x["published_at"], reverse=True)
    return recent[:40]


def summarize_with_glm(articles: list[dict]) -> str:
    api_key = os.environ.get("GLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少环境变量 GLM_API_KEY，请在 .env 中配置智谱 API Key")

    model = os.environ.get("GLM_MODEL", "glm-4.7-flash").strip()
    base_url = os.environ.get(
        "GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    ).strip()

    lines = []
    for idx, art in enumerate(articles, 1):
        ts = art["published_at"].strftime("%m-%d %H:%M")
        lines.append(
            f"{idx}. [{art['source']} | {ts}] {art['title']}\n"
            f"   链接: {art['link']}\n"
            f"   摘要: {art['summary']}"
        )
    user_content = "以下是过去 24 小时抓取的 AI 资讯列表：\n\n" + "\n\n".join(lines)

    base_payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.3,
    }
    attempts = [
        {**base_payload, "thinking": {"type": "low"}},
        {**base_payload, "reasoning_effort": "low"},
        base_payload,
    ]

    result = None
    last_err: Exception | None = None
    for payload in attempts:
        req = urllib.request.Request(
            base_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            last_err = RuntimeError(f"GLM API 请求失败 HTTP {exc.code}: {body}")
            if exc.code == 400:
                continue
            raise last_err from exc
    if result is None:
        raise last_err or RuntimeError("GLM API 调用失败")

    content = result["choices"][0]["message"]["content"].strip()
    # 清理模型偶尔自带的 markdown 代码块包裹
    content = re.sub(r"^```(?:html)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    return content.strip()


def send_email_163(subject: str, html_fragment: str) -> None:
    mail_user = os.environ.get("MAIL_USER", "").strip()
    mail_pass = os.environ.get("MAIL_PASS", "").strip()
    mail_to = os.environ.get("MAIL_TO", mail_user).strip()
    smtp_host = os.environ.get("SMTP_HOST", "smtp.163.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))

    if not mail_user or not mail_pass:
        raise RuntimeError("缺少 MAIL_USER 或 MAIL_PASS（163 邮箱授权码），请在 .env 中配置")

    today = datetime.now(CST).strftime("%Y-%m-%d")
    full_html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;max-width:680px;margin:0 auto;padding:20px;color:#111827;">
  <h2 style="margin:0 0 6px 0;font-size:20px;color:#111827;">AI 新模型与工具早报</h2>
  <p style="margin:0 0 18px 0;font-size:13px;color:#6b7280;">{today} · 过去 24 小时精选 · 由 GLM 自动提炼</p>
  {html_fragment}
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0 10px 0;">
  <p style="font-size:12px;color:#9ca3af;">自动生成并推送自个人云服务器</p>
</body>
</html>"""

    msg = MIMEText(full_html, "html", "utf-8")
    msg["From"] = mail_user
    msg["To"] = mail_to
    msg["Subject"] = subject

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
        server.login(mail_user, mail_pass)
        server.sendmail(mail_user, [mail_to], msg.as_string())

    print(f"[OK] 邮件已发送至 {mail_to}")


def archive_to_hub(date_str: str, subject: str, html_fragment: str) -> None:
    try:
        hub_dir = str(Path(__file__).resolve().parent)
        if hub_dir not in sys.path:
            sys.path.insert(0, hub_dir)
        from archive_helper import save_brief

        save_brief("ai", date_str, subject, html_fragment)
    except Exception as exc:
        print(f"[WARN] 归档至个人主页失败（不影响邮件推送）: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="AI 每日早报脚本")
    parser.add_argument("--dry-run", action="store_true", help="仅抓取并生成内容打印到终端，不发送邮件")
    parser.add_argument("--archive-only", action="store_true", help="仅写入个人主页归档，不发送邮件")
    parser.add_argument("--hours", type=int, default=None, help="覆盖回溯小时数（默认 24）")
    args = parser.parse_args()

    load_env(Path(__file__).resolve().parent / ".env")
    lookback_hours = args.hours or int(os.environ.get("LOOKBACK_HOURS", "24"))

    print(f"=== 开始执行 AI 早报 ({datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}) ===")
    articles = collect_recent_articles(lookback_hours)
    if not articles:
        print(f"过去 {lookback_hours} 小时内未抓取到新文章，本次跳过。")
        return 0

    summary_html = summarize_with_glm(articles)
    if summary_html == "NO_UPDATES":
        print("大模型筛选后今日无重要新模型或新工具动态，本次不发邮件。")
        return 0

    today = datetime.now(CST).strftime("%Y-%m-%d")
    subject = f"AI 新模型与工具早报 - {today}"

    if args.dry_run:
        print("\n--- DRY RUN 生成结果 ---\n")
        print(summary_html)
        return 0

    if args.archive_only:
        archive_to_hub(today, subject, summary_html)
        return 0

    send_email_163(subject, summary_html)
    archive_to_hub(today, subject, summary_html)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
