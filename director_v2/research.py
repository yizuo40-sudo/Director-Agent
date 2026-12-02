"""Read-only, on-demand web research through the vendored Hermes web backend."""

from __future__ import annotations

import json
import re
import asyncio
from datetime import datetime
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from .kernel import _load_agent

WEB_REQUEST = re.compile(r"上网|联网|全网|网页搜索|网络搜索|检索资料|搜索资料|搜一下|搜索|检索|最新消息|最新版本|官网|web search|browse the web", re.I)
CURRENT_FACTS = re.compile(r"(?:202[6-9]|20[3-9]\d|今年|当前|目前|最近|实时|最新|今天|今日|现在).{0,25}(?:消息|新闻|市场|数据|政策|版本|产品|模型|发布|动态|行业|事实|资料|进展)|(?:消息|新闻|市场|数据|政策|版本|产品|模型|发布|动态|行业|事实|资料|进展).{0,25}(?:202[6-9]|20[3-9]\d|今年|当前|目前|最近|实时|最新|今天|今日|现在)", re.I)
TARGET_RESULTS = 40
BATCH_SIZE = 4
MAX_QUERIES = 40


def wants_web(message: str) -> bool:
    return bool(WEB_REQUEST.search(message) or CURRENT_FACTS.search(message))


def _queries(message: str) -> list[str]:
    cleaned = re.sub(r"[*`#]+", " ", message)
    cleaned = re.sub(r"^(?:请|帮我|给我)?(?:上网|联网|全网|网页搜索|网络搜索|搜一下|搜索|检索)(?:一下|资料|关于)?[：:\s]*", "", cleaned.strip(), count=1)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    queries = [cleaned[:180]] if cleaned else []
    year = (re.search(r"20\d{2}", cleaned) or [str(datetime.now().year)])[0]
    if "番茄" in cleaned and "女频" in cleaned:
        # A ranking question needs ranking and book pages, not 20 rewrites of
        # the same long conversational sentence.
        queries.extend([
            f"番茄小说 {year} 女频 阅读榜 前20 官方",
            f"番茄小说 女频 热门榜 {year} 排名",
            f"番茄小说 女频 巅峰榜 {year}",
            f"番茄小说 女频 完结榜 {year}",
            f"番茄小说 女频 连载榜 {year}",
            f"番茄小说 女频 新书榜 {year}",
            f"番茄小说 女频 推荐榜 {year}",
            f"番茄小说 女频 飙升榜 {year}",
            f"番茄小说 女频 排行榜 作品 简介",
            f"番茄小说 女频 榜单 书名 作者 简介",
            f"番茄小说 女频 现代言情 排行榜 {year}",
            f"番茄小说 女频 古代言情 排行榜 {year}",
            f"番茄小说 女频 玄幻言情 排行榜 {year}",
            f"番茄小说 女频 青春甜宠 排行榜 {year}",
            f"番茄小说 女频 现言脑洞 排行榜 {year}",
            f"番茄小说 女频 宫斗宅斗 排行榜 {year}",
            f"番茄小说 女频 年代文 排行榜 {year}",
            f"番茄小说 女频 萌宝 马甲 热门作品 {year}",
            f"site:fanqienovel.com/page 女频 小说 简介",
            f"site:fanqienovel.com 女频 热门榜",
            f"site:fanqienovel.com/rank 女频",
            f"site:fanqienovel.com 女频 阅读榜",
            f"番茄小说 女频 官方 榜单 页面",
            f"番茄小说 女频 榜单 更新时间",
            f"番茄小说 女频 小说 读者评论 热门",
            f"番茄小说 女频 小说 作品详情 作者",
            f"番茄小说 女频 TOP20 书单 {year}",
            f"番茄小说 女频 畅读榜 {year}",
            f"番茄小说 女频 改编 短剧 热门IP",
            f"番茄小说 女频 影视版权 热门IP",
            f"番茄小说 女频 月榜 {year}",
            f"番茄小说 女频 周榜 {year}",
            f"番茄小说 女频 搜索榜 {year}",
            f"番茄小说 女频 收藏榜 {year}",
            f"番茄小说 女频 口碑榜 {year}",
            f"番茄小说 女频 新作 热门 {year}",
            f"番茄小说 女频 完结 热门 {year}",
            f"番茄小说 女频 原创平台 排行规则",
            f"番茄小说 女频 热门作品 改编价值",
        ])
    elif "女频" in cleaned and "短剧" in cleaned:
        queries.extend([
            f"{year} 女频短剧 红果 热播榜", f"{year} 女频短剧 抖音 热门题材",
            f"{year} 女频短剧 投流 数据 DataEye", f"{year} 微短剧 女频 行业报告 QuestMobile",
            f"{year} 萌宝 马甲 女频短剧 热度", f"{year} 女频短剧 追妻 题材 热度",
            f"{year} 女频短剧 重生 复仇 热播", f"{year} 9月 女频短剧 新剧 榜单",
            f"{year} 红果 女频 短剧 官方", f"{year} 女频短剧 用户画像 报告",
            f"{year} 女频短剧 制作 趋势 平台", f"{year} 女频短剧 市场 数据",
            f"{year} 微短剧 数据平台 榜单", f"{year} 女频短剧 播放量 排名",
            f"{year} 女频短剧 热门 IP 改编", f"{year} 红果短剧 萌宝 排行",
            f"{year} 抖音短剧 女频 近期热度", f"{year} 女频短剧 平台 公开数据",
            f"{year} 女频短剧 新上线 作品", f"{year} 女频短剧 题材分析 报告",
        ])
    else:
        stem = cleaned[:105]
        queries.extend(f"{stem} {variant}" for variant in (
            "官方资料", "行业报告", "最新数据", "榜单排行", "新闻发布", "研究论文",
            "市场分析", "平台公告", "统计来源", "近期进展", "专题报告", "数据对比",
            "权威机构", "原始文件", "行业动态", "使用案例", "政策标准", "深度报道",
            "竞争格局", "历史变化",
        ))
    return list(dict.fromkeys(query for query in queries if query))[:MAX_QUERIES]


def _compact_page(content: str, message: str, limit: int = 950) -> str:
    clean = re.sub(r"\s+", " ", content).strip()
    if len(clean) <= limit:
        return clean
    terms = list(dict.fromkeys(re.findall(r"20\d{2}|女频|短剧|萌宝|马甲|红果|抖音|投流|热度|榜单|数据|趋势|市场", message)))
    excerpts = [clean[:250]]
    for term in terms:
        found = clean.find(term, 250)
        if found >= 0:
            excerpts.append(clean[max(0, found - 110):found + 210])
        if sum(map(len, excerpts)) >= limit:
            break
    return " … ".join(excerpts)[:limit]


def search(message: str, progress: Callable[[str], None] | None = None) -> list[dict[str, str]]:
    # The model never receives a general browser, terminal or file tool here.
    _load_agent()
    from tools.web_tools import web_search_tool, web_extract_tool

    results = []
    failures = []
    seen_urls = set()
    domains = {}
    queries = _queries(message)
    for query_number, query in enumerate(queries, 1):
        try:
            data = json.loads(web_search_tool(query, limit=BATCH_SIZE))
            if not data.get("success"):
                failures.append(str(data.get("error") or "检索未返回结果")[:300])
                continue
            batch = (data.get("data") or {}).get("web") or []
        except (ValueError, TypeError) as exc:
            failures.append(str(exc)[:300])
            continue
        for item in batch:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")[:500]
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname:
                continue
            canonical = urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), parsed.query, ""))
            if canonical in seen_urls or domains.get(parsed.hostname.lower(), 0) >= 8:
                continue
            seen_urls.add(canonical)
            domains[parsed.hostname.lower()] = domains.get(parsed.hostname.lower(), 0) + 1
            results.append({"title": str(item.get("title") or "")[:160],
                            "url": url,
                            "description": str(item.get("description") or "")[:950],
                            "extracted": False})
        if progress:
            progress(f"联网检索第 {query_number}/{len(queries)} 轮：累计 {len(results)} 条不同来源")
        if len(results) >= TARGET_RESULTS:
            break
    if not results:
        raise RuntimeError("联网检索未找到可用的 HTTPS 来源" + (f"：{failures[0]}" if failures else ""))
    results = results[:TARGET_RESULTS]
    for start in range(0, len(results), BATCH_SIZE):
        urls = [item["url"] for item in results[start:start + BATCH_SIZE]]
        try:
            extracted = json.loads(asyncio.run(web_extract_tool(urls, char_limit=2200)))
            pages = {str(item.get("url")): str(item.get("content") or "")
                     for item in extracted.get("results", []) if isinstance(item, dict)}
            for item in results[start:start + len(urls)]:
                if pages.get(item["url"]):
                    item["description"] = _compact_page(pages[item["url"]], message)
                    item["extracted"] = True
        except (OSError, ValueError, RuntimeError, TypeError):
            # Search metadata remains usable when a source blocks extraction.
            pass
        if progress:
            progress(f"网页读取第 {start // BATCH_SIZE + 1} 轮：已处理 {min(start + BATCH_SIZE, len(results))}/{len(results)} 条")
    if progress and len(results) < TARGET_RESULTS:
        progress(f"去重后仅找到 {len(results)} 条来源，未用重复网页凑满 40 条")
    return results


def evidence_text(results: list[dict[str, str]]) -> str:
    groups = []
    for start in range(0, len(results), BATCH_SIZE):
        lines = [f"第 {start // BATCH_SIZE + 1} 组来源（{start + 1}-{min(start + BATCH_SIZE, len(results))}）："]
        for index, row in enumerate(results[start:start + BATCH_SIZE], start + 1):
            kind = "已读取正文" if row.get("extracted") else "仅搜索摘要"
            lines.append(f"{index}. {row['title']} | {row['url']} | {kind} | {row['description'][:320]}")
        groups.append("\n".join(lines))
    return "\n\n".join(groups)
