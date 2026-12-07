#!/usr/bin/env python3
"""
每日海外高清影视与流媒体/蓝光动态推送脚本（零第三方依赖，仅使用 Python 3 标准库）
数据源：
  1. 海外流媒体与蓝光发行 RSS：WhenToStream + Blu-ray.com（追踪海外电影/剧集上线数字流媒体与蓝光发行）
  2. 豆瓣海外评分榜：欧美/韩国/日本电影 + 美剧/英剧/韩剧/日剧（零国产，评分 >= 6.5）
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
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path

CST = timezone(timedelta(hours=8))

ENV_PATH = Path(os.environ.get("ENV_PATH", str(Path(__file__).resolve().parent / ".env")))
STATE_PATH = Path(os.environ.get("STATE_PATH", str(Path(__file__).resolve().parent.parent / "state" / "sent_movies.json")))

MIN_RATING = 6.5
MAX_DOUBAN_MOVIES = 3
MAX_DOUBAN_TV = 2
MAX_RSS_ITEMS_TO_LLM = 20
RSS_LOOKBACK_HOURS = 48

# 1. 海外流媒体 / 蓝光官方发行 RSS
RELEASE_RSS_FEEDS = [
    ("WhenToStream(流媒体上线)", "https://whentostream.com/feed/"),
    ("Blu-ray.com(新发蓝光)", "https://www.blu-ray.com/rss/newreleasesfeed.xml"),
]

# 2. 豆瓣海外最新榜（按时间排序，只抓近期新片/新剧，完全排除国产和经典老剧）
DOUBAN_OVERSEAS_QUERIES = [
    ("海外电影", "movie", "欧美", "time", 20),
    ("海外电影", "movie", "韩国", "time", 10),
    ("海外电影", "movie", "日本", "time", 10),
    ("海外剧集", "tv", "美剧", "time", 15),
    ("海外剧集", "tv", "英剧", "time", 10),
    ("海外剧集", "tv", "韩剧", "time", 10),
    ("海外剧集", "tv", "日剧", "time", 10),
]

SYSTEM_PROMPT = """你是一名专注海外影视的资深影迷编辑（不推任何国产片）。请根据输入的两部分素材，生成一份干净、无剧透的中文 HTML 影视晚报。

请严格按以下两部分输出干净的 HTML 片段（不要包含 ```html 代码块标记，不要包含 <html>/<body> 标签）：

【第一部分：海外流媒体 & 蓝光新上线动态】
- 从「流媒体/蓝光 RSS 动态」中，严格筛选出真正有热度、值得关注的海外电影/剧集（新上线 Digital/VOD/Netflix/Apple TV/Prime Video/Max/Disney+ 等流媒体，或热门新片发行 4K/蓝光）。
- 彻底剔除冷门演唱会、冷门小成本宗教片、老旧电影重发、纯分级公告（MPA Ratings）或月度大杂烩清单里无重点的杂项。
- 最多输出 4 条，每条用中文片名（附英文原名）、标明【流媒体上线】或【新发蓝光】及上线时间/平台、1-2 句话讲清看点，卡片样式：
  <h3 style="margin:18px 0 10px 0;font-size:16px;color:#111827;border-bottom:2px solid #e5e7eb;padding-bottom:6px;">🎬 海外流媒体 & 蓝光新上线</h3>
  <div style="margin-bottom:14px;padding:12px 14px;background:#f8f9fa;border-left:4px solid #2563eb;border-radius:4px;">
    <div style="font-weight:bold;font-size:15px;color:#111827;margin-bottom:5px;">【流媒体上线/新发蓝光】中文片名（English Title）</div>
    <div style="font-size:14px;color:#374151;line-height:1.6;">上线时间/平台 + 1-2 句话讲清题材、卡司与看点（如你知道该片口碑/IMDb口碑可顺带简述，不要编造精确分数）。</div>
    <div style="margin-top:6px;font-size:12px;"><a href="原文链接" style="color:#2563eb;text-decoration:none;">查看发行详情 →</a></div>
  </div>
- 如果 RSS 素材中没有值得关注的重点新片，则省略第一部分。

【第二部分：豆瓣海外高分热门片单（评分 ≥ 6.5）】
- 保留输入中提供的全部「豆瓣海外电影/剧集」条目，为每部写 2 句话的无剧透看点与适合人群，卡片样式：
  <h3 style="margin:20px 0 10px 0;font-size:16px;color:#111827;border-bottom:2px solid #e5e7eb;padding-bottom:6px;">⭐ 海外热门电影 & 剧集（豆瓣 ≥ 6.5）</h3>
  <div style="margin-bottom:14px;padding:12px 14px;background:#f8f9fa;border-left:4px solid #7c3aed;border-radius:4px;">
    <div style="font-weight:bold;font-size:15px;color:#111827;margin-bottom:5px;">【海外电影/海外剧集】片名 <span style="display:inline-block;margin-left:6px;padding:1px 6px;background:#fef3c7;color:#b45309;border-radius:4px;font-size:12px;">豆瓣 评分</span></div>
    <div style="font-size:14px;color:#374151;line-height:1.6;">2 句话讲清国家/题材、无剧透核心看点与观看体验。</div>
    <div style="margin-top:6px;font-size:12px;"><a href="豆瓣链接" style="color:#7c3aed;text-decoration:none;">查看豆瓣详情 →</a></div>
  </div>

如果两部分筛选后均无任何可推内容，请仅回复纯文本：NO_UPDATES"""


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_state() -> tuple[set[str], set[str]]:
    if not STATE_PATH.exists():
        return set(), set()
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return (
            set(str(x) for x in data.get("sent_douban_ids", [])),
            set(str(x) for x in data.get("sent_rss_links", [])),
        )
    except Exception:
        return set(), set()


def save_state(sent_douban_ids: set[str], sent_rss_links: set[str]) -> None:
    payload = {
        "updated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "sent_douban_ids": sorted(sent_douban_ids)[-2000:],
        "sent_rss_links": sorted(sent_rss_links)[-2000:],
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
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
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


def collect_release_rss(sent_rss_links: set[str]) -> list[dict]:
    cutoff = datetime.now(CST) - timedelta(hours=RSS_LOOKBACK_HOURS)
    collected: list[dict] = []

    for name, url in RELEASE_RSS_FEEDS:
        try:
            data = fetch_url_bytes(url, timeout=12)
            root = ET.fromstring(data)
            matched = 0
            total = 0
            for item in root.iter():
                if local_tag(item.tag).lower() != "item":
                    continue
                total += 1
                title = link = desc = date_str = ""
                for child in item:
                    tag = local_tag(child.tag).lower()
                    if tag == "title" and child.text:
                        title = child.text.strip()
                    elif tag == "link" and child.text:
                        link = child.text.strip()
                    elif tag in ("description", "encoded", "summary") and child.text and not desc:
                        desc = child.text
                    elif tag in ("pubdate", "date") and child.text and not date_str:
                        date_str = child.text.strip()
                if not title or not link or link in sent_rss_links:
                    continue
                pub_dt = parse_datetime(date_str)
                # Blu-ray.com 部分 item 无单条 pubDate，默认视为近期新发；有 pubDate 则按 48h 过滤
                if pub_dt is not None and pub_dt < cutoff:
                    continue
                collected.append(
                    {
                        "source": name,
                        "title": strip_html(title),
                        "link": link,
                        "summary": strip_html(desc)[:240],
                    }
                )
                matched += 1
                if matched >= 12:
                    break
            print(f"[OK] {name}: 解析 {total} 条，未推送新动态 {matched} 条")
        except Exception as exc:
            print(f"[SKIP] {name} 抓取失败: {exc}", file=sys.stderr)

    return collected[:MAX_RSS_ITEMS_TO_LLM]


def fetch_douban(media_type: str, tag: str, sort: str, limit: int) -> list[dict]:
    params = urllib.parse.urlencode(
        {
            "type": media_type,
            "tag": tag,
            "sort": sort,
            "page_limit": limit,
            "page_start": 0,
        }
    )
    url = f"https://movie.douban.com/j/search_subjects?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Referer": "https://movie.douban.com/explore",
            "Accept": "application/json, text/plain, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("subjects", [])


def collect_douban_overseas(sent_douban_ids: set[str], min_rating: float) -> list[dict]:
    seen: dict[str, dict] = {}
    for idx, (label, media_type, tag, sort, limit) in enumerate(DOUBAN_OVERSEAS_QUERIES):
        if idx > 0:
            time.sleep(1.2)
        try:
            subjects = fetch_douban(media_type, tag, sort, limit)
            kept = 0
            for item in subjects:
                item_id = str(item.get("id", "")).strip()
                if not item_id or item_id in sent_douban_ids or item_id in seen:
                    continue
                rate_str = str(item.get("rate", "")).strip()
                try:
                    rate_val = float(rate_str)
                except ValueError:
                    continue
                if rate_val < min_rating:
                    continue
                seen[item_id] = {
                    "id": item_id,
                    "category": label,
                    "region": tag,
                    "title": str(item.get("title", "")).strip(),
                    "rate": rate_val,
                    "rate_str": rate_str,
                    "is_new": bool(item.get("is_new", False)),
                    "episodes_info": str(item.get("episodes_info", "")).strip(),
                    "url": str(item.get("url", "")).strip(),
                    "from_hot": sort == "recommend",
                }
                kept += 1
            print(f"[OK] 豆瓣{label}({tag}/{sort}): 返回 {len(subjects)} 条，新增达标 {kept} 条")
        except Exception as exc:
            print(f"[SKIP] 豆瓣{label}({tag}/{sort}) 抓取失败: {exc}", file=sys.stderr)

    movies = [x for x in seen.values() if x["category"] == "海外电影"]
    tvs = [x for x in seen.values() if x["category"] == "海外剧集"]
    # 热门欧美/高分新片优先
    sort_key = lambda x: (x["from_hot"], x["is_new"], x["rate"])
    movies.sort(key=sort_key, reverse=True)
    tvs.sort(key=sort_key, reverse=True)

    return movies[:MAX_DOUBAN_MOVIES] + tvs[:MAX_DOUBAN_TV]


def generate_html_with_glm(rss_items: list[dict], douban_items: list[dict]) -> str:
    api_key = os.environ.get("GLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少 GLM_API_KEY")
    model = os.environ.get("GLM_MODEL", "glm-5.3-flash").strip()
    base_url = os.environ.get(
        "GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    ).strip()

    parts = []
    if rss_items:
        rss_lines = [
            f"{i}. [{x['source']}] {x['title']}\n   链接: {x['link']}\n   摘要: {x['summary']}"
            for i, x in enumerate(rss_items, 1)
        ]
        parts.append("【素材一：海外流媒体/蓝光 RSS 动态】\n" + "\n\n".join(rss_lines))

    if douban_items:
        db_lines = []
        for i, it in enumerate(douban_items, 1):
            extra = f" | {it['episodes_info']}" if it["episodes_info"] else ""
            new_tag = " | 近期新片" if it["is_new"] else ""
            db_lines.append(
                f"{i}. 【{it['category']}·{it['region']}】{it['title']} | 豆瓣 {it['rate_str']}{new_tag}{extra}\n"
                f"   豆瓣链接: {it['url']}"
            )
        parts.append("【素材二：豆瓣海外电影/剧集高分热门片单】\n" + "\n\n".join(db_lines))

    base_payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n---\n\n".join(parts)},
        ],
        "temperature": 0.35,
    }
    # glm-5.3-flash 仅支持 low/high/max 思考档位，优先用 low 提速，不兼容时自动回退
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
  <h2 style="margin:0 0 6px 0;font-size:20px;color:#111827;">海外影视流媒体 & 蓝光每日推送</h2>
  <p style="margin:0 0 14px 0;font-size:13px;color:#6b7280;">{today} · 仅海外电影 & 剧集 · 流媒体/蓝光上线动态 + 豆瓣 ≥ {MIN_RATING} 热门片单</p>
  {html_fragment}
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0 10px 0;">
  <p style="font-size:12px;color:#9ca3af;">自动生成并推送自个人云服务器 · 已自动过滤历史推送内容</p>
</body></html>"""

    msg = MIMEText(full_html, "html", "utf-8")
    msg["From"] = mail_user
    msg["To"] = mail_to
    msg["Subject"] = subject

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
        server.login(mail_user, mail_pass)
        server.sendmail(mail_user, [mail_to], msg.as_string())

    print(f"[OK] 海外影视晚报已发送至 {mail_to}")


def archive_to_hub(date_str: str, subject: str, html_fragment: str) -> None:
    try:
        hub_dir = str(Path(__file__).resolve().parent)
        if hub_dir not in sys.path:
            sys.path.insert(0, hub_dir)
        from archive_helper import save_brief

        save_brief("movie", date_str, subject, html_fragment)
    except Exception as exc:
        print(f"[WARN] 归档至个人主页失败（不影响邮件推送）: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="海外影视流媒体与蓝光每日推送")
    parser.add_argument("--dry-run", action="store_true", help="仅打印生成结果，不发邮件也不记录已发状态")
    parser.add_argument("--archive-only", action="store_true", help="仅写入个人主页归档，不发邮件也不修改去重记录")
    parser.add_argument("--ignore-sent", action="store_true", help="忽略历史去重记录（常与 --archive-only 配合补档）")
    parser.add_argument("--min-rating", type=float, default=MIN_RATING, help="最低豆瓣评分")
    args = parser.parse_args()

    load_env(ENV_PATH)
    print(f"=== 开始执行海外影视推送 ({datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}) ===")

    if args.ignore_sent:
        sent_douban_ids, sent_rss_links = set(), set()
    else:
        sent_douban_ids, sent_rss_links = load_state()
    rss_items = collect_release_rss(sent_rss_links)
    douban_items = collect_douban_overseas(sent_douban_ids, args.min_rating)

    if not rss_items and not douban_items:
        print("今日无新增海外流媒体/蓝光动态或高分海外新片，本次跳过。")
        return 0

    if douban_items:
        print("本次豆瓣海外片单:", ", ".join(f"[{x['region']}]{x['title']}({x['rate_str']})" for x in douban_items))

    html_fragment = generate_html_with_glm(rss_items, douban_items)
    if html_fragment == "NO_UPDATES":
        print("大模型筛选后今日无重点海外影视更新，不发邮件。")
        return 0

    today = datetime.now(CST).strftime("%Y-%m-%d")
    subject = f"海外影视流媒体 & 蓝光每日推送 - {today}"
    if args.dry_run:
        print("\n--- DRY RUN 生成结果 ---\n" + html_fragment)
        return 0

    if args.archive_only:
        archive_to_hub(today, subject, html_fragment)
        if not args.ignore_sent:
            sent_douban_ids.update(x["id"] for x in douban_items)
            sent_rss_links.update(x["link"] for x in rss_items)
            save_state(sent_douban_ids, sent_rss_links)
            print(f"[OK] 已更新去重记录（豆瓣 {len(sent_douban_ids)} 条，RSS {len(sent_rss_links)} 条）")
        return 0

    send_email_163(subject, html_fragment)
    archive_to_hub(today, subject, html_fragment)
    sent_douban_ids.update(x["id"] for x in douban_items)
    sent_rss_links.update(x["link"] for x in rss_items)
    save_state(sent_douban_ids, sent_rss_links)
    print(f"[OK] 已更新去重记录（豆瓣 {len(sent_douban_ids)} 条，RSS {len(sent_rss_links)} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
