#!/usr/bin/env python3
"""
区块链每日重要新闻早报脚本（零第三方依赖，仅使用 Python 3 标准库）
流程：抓取已验证可直连的中英文权威区块链 RSS -> 近 24h 过滤与历史去重 -> GLM 严选去噪提炼 -> 163 邮箱推送
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path

CST = timezone(timedelta(hours=8))

ENV_PATH = Path(os.environ.get("ENV_PATH", str(Path(__file__).resolve().parent / ".env")))
STATE_PATH = Path(os.environ.get("STATE_PATH", str(Path(__file__).resolve().parent.parent / "state" / "sent_crypto.json")))

LOOKBACK_HOURS_DEFAULT = 24
MAX_ITEMS_PER_FEED = 12
MAX_TOTAL_TO_LLM = 45

# 北京节点实测 HTTP 200 直连的 5 个高质量中英文区块链 RSS 源
RSS_FEEDS = [
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Odaily 深度", "https://rss.odaily.news/rss/post"),
    ("Odaily 快讯", "https://rss.odaily.news/rss/newsflash"),
]

SYSTEM_PROMPT = """你是一名专业的区块链与加密行业资深主编。请阅读以下过去 24 小时内抓取的中英文区块链新闻摘要，严格去噪并完成以下任务：
1. 严格筛选：只保留真正有行业分量的新闻，聚焦三大方向：
   - 【宏观与监管】：各国监管政策/法案、SEC/香港合规动态、现货 ETF 资金与审批进展、宏观经济对加密市场的重大影响。
   - 【生态与技术】：BTC / ETH / Solana 等主流公链重大升级、Layer2 / DeFi / 稳定币 / RWA 基础设施关键进展。
   - 【行业大事件】：头部机构或协议的大额融资、主流交易所重大动作、重大安全漏洞/黑客攻击预警。
2. 彻底剔除：山寨币/Meme 币推广软文、交易所常规上新币公告、无实质基本面变化的“短线涨跌 2%”行情水文、KOL 主观喊单、空投撸毛教程或项目公关通稿。
3. 跨源去重合并：如果多个中英文媒体报道了同一事件，请合并为一条，综合多方关键数据与事实，全部输出为流畅客观的中文。
4. 篇幅控制：按重要程度排序，最多输出 6 条核心干货，控制在 2 分钟内可读完。
5. 格式要求：直接输出干净的 HTML 片段（不要包含 ```html 代码块标记，不要包含 <html>/<body> 标签），每条使用如下卡片结构：
   <div style="margin-bottom:16px;padding:12px 14px;background:#f8f9fa;border-left:4px solid #059669;border-radius:4px;">
     <div style="font-weight:bold;font-size:15px;color:#111827;margin-bottom:6px;">【分类标签】中文标题</div>
     <div style="font-size:14px;color:#374151;line-height:1.6;">2-3 句话讲清核心事实、关键数据及对行业的潜在影响。</div>
     <div style="margin-top:6px;font-size:12px;"><a href="原文链接" style="color:#059669;text-decoration:none;">查看原文 →</a></div>
   </div>
   其中【分类标签】仅从【宏观与监管】【生态与技术】【行业大事件】中三选一。
6. 如果筛选后没有任何符合条件的重要新闻，请仅回复纯文本：NO_UPDATES"""


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_sent_links() -> set[str]:
    if not STATE_PATH.exists():
        return set()
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return set(str(x) for x in data.get("sent_links", []))
    except Exception:
        return set()


def save_sent_links(sent_links: set[str]) -> None:
    payload = {
        "updated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "sent_links": sorted(sent_links)[-3000:],
    }
    STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def strip_html(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_datetime(date_str: str) -> datetime | None:
    if not date_str:
        return None
    date_str = date_str.strip()
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    except Exception:
        return None


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def fetch_url_bytes(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            return subprocess.check_output(
                ["curl", "-fsSL", "--max-time", str(timeout), "-A", "Mozilla/5.0", url],
                timeout=timeout + 3,
            )
        raise


def fetch_feed(name: str, url: str) -> list[dict]:
    data = fetch_url_bytes(url, timeout=12)
    root = ET.fromstring(data)
    items: list[dict] = []
    if local_tag(root.tag).lower() == "feed":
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
                    "summary": strip_html(summary)[:240],
                    "published_at": parse_datetime(date_str),
                }
            )
    else:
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
                    "summary": strip_html(summary)[:240],
                    "published_at": parse_datetime(date_str),
                }
            )
    return items


def collect_recent_articles(lookback_hours: int, sent_links: set[str]) -> list[dict]:
    cutoff = datetime.now(CST) - timedelta(hours=lookback_hours)
    recent: list[dict] = []

    for name, url in RSS_FEEDS:
        try:
            entries = fetch_feed(name, url)
            matched = [
                e
                for e in entries
                if e["title"]
                and e["link"]
                and e["link"] not in sent_links
                and e["published_at"]
                and e["published_at"] >= cutoff
            ]
            matched.sort(key=lambda x: x["published_at"], reverse=True)
            kept = matched[:MAX_ITEMS_PER_FEED]
            print(f"[OK] {name}: 抓取 {len(entries)} 条，近 {lookback_hours}h 未推 {len(matched)} 条（入选 {len(kept)} 条）")
            recent.extend(kept)
        except Exception as exc:
            print(f"[SKIP] {name} 抓取失败，已跳过: {exc}", file=sys.stderr)

    recent.sort(key=lambda x: x["published_at"], reverse=True)
    return recent[:MAX_TOTAL_TO_LLM]


def summarize_with_glm(articles: list[dict]) -> str:
    api_key = os.environ.get("GLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少 GLM_API_KEY")
    model = os.environ.get("GLM_MODEL", "glm-5.3-flash").strip()
    base_url = os.environ.get(
        "GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    ).strip()

    lines = []
    for i, a in enumerate(articles, 1):
        ts = a["published_at"].strftime("%m-%d %H:%M")
        lines.append(
            f"{i}. [{a['source']} | {ts}] {a['title']}\n"
            f"   链接: {a['link']}\n"
            f"   摘要: {a['summary']}"
        )

    base_payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "以下是过去 24 小时抓取的中英文区块链资讯列表：\n\n" + "\n\n".join(lines)},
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
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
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
    content = re.sub(r"^```(?:html)?\s*", "", content)
    return re.sub(r"\s*```$", "", content).strip()


def send_email_163(subject: str, html_fragment: str) -> None:
    mail_user = os.environ.get("MAIL_USER", "").strip()
    mail_pass = os.environ.get("MAIL_PASS", "").strip()
    mail_to = os.environ.get("MAIL_TO", mail_user).strip()
    smtp_host = os.environ.get("SMTP_HOST", "smtp.163.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))

    if not mail_user or not mail_pass:
        raise RuntimeError("缺少 MAIL_USER 或 MAIL_PASS")

    today = datetime.now(CST).strftime("%Y-%m-%d")
    full_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;max-width:680px;margin:0 auto;padding:20px;color:#111827;">
  <h2 style="margin:0 0 6px 0;font-size:20px;color:#111827;">区块链重要新闻每日早报</h2>
  <p style="margin:0 0 18px 0;font-size:13px;color:#6b7280;">{today} · 过去 24 小时严选去噪（宏观监管 / 生态技术 / 行业大事件）</p>
  {html_fragment}
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0 10px 0;">
  <p style="font-size:12px;color:#9ca3af;">自动生成并推送自个人云服务器 · 由 GLM 自动去噪提炼</p>
</body></html>"""

    msg = MIMEText(full_html, "html", "utf-8")
    msg["From"] = mail_user
    msg["To"] = mail_to
    msg["Subject"] = subject

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
        server.login(mail_user, mail_pass)
        server.sendmail(mail_user, [mail_to], msg.as_string())

    print(f"[OK] 区块链早报已发送至 {mail_to}")


def archive_to_hub(date_str: str, subject: str, html_fragment: str) -> None:
    try:
        hub_dir = str(Path(__file__).resolve().parent)
        if hub_dir not in sys.path:
            sys.path.insert(0, hub_dir)
        from archive_helper import save_brief

        save_brief("crypto", date_str, subject, html_fragment)
    except Exception as exc:
        print(f"[WARN] 归档至个人主页失败（不影响邮件推送）: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="区块链每日重要新闻早报脚本")
    parser.add_argument("--dry-run", action="store_true", help="仅打印生成结果，不发邮件也不记录已发状态")
    parser.add_argument("--archive-only", action="store_true", help="仅写入个人主页归档，不发邮件也不修改去重记录")
    parser.add_argument("--ignore-sent", action="store_true", help="忽略历史去重记录（常与 --archive-only 配合补档）")
    parser.add_argument("--hours", type=int, default=LOOKBACK_HOURS_DEFAULT, help="回溯小时数（默认 24）")
    args = parser.parse_args()

    load_env(ENV_PATH)
    print(f"=== 开始执行区块链每日早报 ({datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}) ===")

    sent_links = set() if args.ignore_sent else load_sent_links()
    articles = collect_recent_articles(args.hours, sent_links)
    if not articles:
        print(f"过去 {args.hours} 小时内无新增未推送的区块链资讯，本次跳过。")
        return 0

    summary_html = summarize_with_glm(articles)
    if summary_html == "NO_UPDATES":
        print("大模型筛选后今日无符合条件的重要区块链新闻，不发邮件。")
        return 0

    today = datetime.now(CST).strftime("%Y-%m-%d")
    subject = f"区块链重要新闻每日早报 - {today}"
    if args.dry_run:
        print("\n--- DRY RUN 生成结果 ---\n" + summary_html)
        return 0

    if args.archive_only:
        archive_to_hub(today, subject, summary_html)
        if not args.ignore_sent:
            sent_links.update(a["link"] for a in articles)
            save_sent_links(sent_links)
            print(f"[OK] 已更新去重记录（累计 {len(sent_links)} 条链接）")
        return 0

    send_email_163(subject, summary_html)
    archive_to_hub(today, subject, summary_html)
    sent_links.update(a["link"] for a in articles)
    save_sent_links(sent_links)
    print(f"[OK] 已更新去重记录（累计 {len(sent_links)} 条链接）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
