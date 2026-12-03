"""星露谷各 Wiki 的统一搜索适配层。"""

import base64
import logging
import os
import re
import threading
import time

logger = logging.getLogger("valley-echo-bot.wiki")
_WIKI_IMAGE_CACHE_LOCK = threading.RLock()


def _expand_bare_link(wiki, summary: str) -> str:
    """当页面没有 infobox 仅返回裸链接时，回退抓取页面正文。"""
    if not summary or not summary.startswith("Wiki链接："):
        return summary
    url = summary.removeprefix("Wiki链接：").strip()
    if not url:
        return summary
    get_full_text = getattr(wiki, "get_page_full_text", None)
    if callable(get_full_text):
        full_text = get_full_text(url)
        if full_text:
            return full_text
    else:
        page = wiki.fetch_page_html_by_url(url)
        if page:
            from modules.knowledge.stardew_valley.wiki.vanilla import extract_page_text
            html, final_url = page
            text = extract_page_text(html)
            if text:
                return f"{text}\n\nWiki链接：{final_url}"
    return summary


def _wiki_module(source: str):
    if source == "sve_wiki":
        from modules.knowledge.stardew_valley.wiki import sve as wiki
        return wiki, "SVE Wiki"
    from modules.knowledge.stardew_valley.wiki import vanilla as wiki
    return wiki, "原版 Wiki"


def _wiki_cache_path(item_name: str, cache_dir: str) -> str | None:
    name = str(item_name or "").strip()
    name = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", name).strip("._-")
    if not name:
        return None
    return os.path.join(cache_dir, f"{name}.png")


def _wait_image_ready(image_path: str) -> bool:
    last_size = -1
    for _ in range(10):
        if os.path.exists(image_path):
            current_size = os.path.getsize(image_path)
            if current_size > 0 and current_size == last_size:
                return True
            last_size = current_size
        time.sleep(0.2)
    return os.path.exists(image_path) and os.path.getsize(image_path) > 0


def render_wiki_infobox_image(action: dict) -> str | None:
    """渲染（或复用缓存）Wiki 信息框截图，返回 OneBot 可用的 base64:// 字符串。"""
    if not isinstance(action, dict) or action.get("type") != "wiki_infobox_image":
        return None
    source = str(action.get("source") or "vanilla_wiki").strip().lower()
    item_name = str(action.get("item_name") or "").strip()
    url = str(action.get("url") or "").strip()
    html = action.get("html") or ""
    if not url or not html:
        return None

    wiki, label = _wiki_module(source)
    cache_dir = wiki.SCREENSHOT_DIR
    cache_path = _wiki_cache_path(item_name, cache_dir)

    image_path = None
    if cache_path:
        with _WIKI_IMAGE_CACHE_LOCK:
            if _wait_image_ready(cache_path):
                logger.info("%s 图片命中缓存 (AI): %s", label, item_name)
                image_path = cache_path
            else:
                rendered = wiki.save_infobox_screenshot(html, url)
                if rendered and _wait_image_ready(rendered):
                    os.makedirs(cache_dir, exist_ok=True)
                    try:
                        os.replace(rendered, cache_path)
                    except OSError:
                        if not os.path.exists(cache_path):
                            raise
                    logger.info("%s 图片写入缓存 (AI): %s", label, item_name)
                    image_path = cache_path if os.path.exists(cache_path) else rendered
                else:
                    image_path = rendered
    else:
        image_path = wiki.save_infobox_screenshot(html, url)

    if not image_path or not _wait_image_ready(image_path):
        return None
    with open(image_path, "rb") as file:
        return "base64://" + base64.b64encode(file.read()).decode("ascii")


def search_wiki_for_ai(query: str, source: str, include_image: bool = False) -> dict:
    """供 AI tool 调用的 Wiki 搜索：返回给模型的纯文本 context 与可选的截图动作。"""
    query = str(query or "").strip()
    wiki, label = _wiki_module(source)
    if not query:
        return {"context": f"{label}搜索需要提供关键词。", "wiki_action": None}
    try:
        summary, html, page_url, has_image = wiki.get_direct_page_summary_data(query)
        item_name = query
        if not summary:
            results = wiki.get_search_results(query, limit=5)
            if not results:
                return {
                    "context": f"{label}上没有找到关于「{query}」的内容。建议换个关键词试试。",
                    "wiki_action": None,
                }
            first = results[0]
            item_name = str(first.get("title") or query).strip() or query
            summary, html, page_url, has_image = wiki.get_page_summary_data(first["url"])
            if not summary:
                titles = "、".join(item.get("title", "?") for item in results)
                return {"context": f"{label}搜索结果：{titles}", "wiki_action": None}

        context = _expand_bare_link(wiki, summary)
        wiki_action = None
        if include_image and has_image and page_url and html:
            wiki_action = {
                "type": "wiki_infobox_image",
                "source": "sve_wiki" if source == "sve_wiki" else "vanilla_wiki",
                "item_name": item_name,
                "url": page_url,
                "html": html,
            }
        return {"context": context, "wiki_action": wiki_action}
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        if status:
            return {"context": f"{label}查询失败（状态码 {status}），请稍后再试。", "wiki_action": None}
        return {"context": f"{label}查询出错：{exc}", "wiki_action": None}


def search_wiki_source(query: str, source: str) -> str:
    return search_wiki_for_ai(query, source)["context"]

