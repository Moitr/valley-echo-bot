"""AI 对话 handler — 由 handlers.py 注册表调用"""

import base64
import random
import re
import threading
import time
from collections import defaultdict

from onebot.transport import at, image, send_group_json_card, send_group_msg, text
from config import section
from modules.ai.service import (
    chat,
    get_affection,
    is_cooldown,
    proactive_chat,
    set_affection,
    set_cooldown,
)
from modules.ai.cards import fishing_image_path, load_json_card
from modules.knowledge.stardew_valley.wiki import render_wiki_infobox_image
from logger import logger

# 近期发言追踪：{group_id: {user_id: timestamp}}
_recent_speakers: dict[str, dict[str, float]] = defaultdict(dict)
_ai_config = section("ai")
_RECENT_WINDOW = float(_ai_config["recent_speaker_window_seconds"])
_PROACTIVE_MIN_AFFECTION = float(_ai_config["proactive_min_affection"])


def _format_ai_log_text(text_stripped, image_urls):
    """返回不暴露图片地址的 AI 请求日志摘要。"""
    if image_urls:
        return f"{text_stripped} [图片]"
    return text_stripped


def _record_speaker(group_id, user_id):
    """记录用户发言时间，并清理过期记录"""
    now = time.time()
    group = _recent_speakers[str(group_id)]
    # 清理该群过期记录
    expired = [uid for uid, ts in group.items() if now - ts > _RECENT_WINDOW]
    for uid in expired:
        del group[uid]
    group[str(user_id)] = now


def _count_recent_speakers(group_id) -> int:
    """返回最近 _RECENT_WINDOW 秒内发言的不同用户数（含当前用户）"""
    now = time.time()
    group = _recent_speakers.get(str(group_id), {})
    count = sum(1 for ts in group.values() if now - ts <= _RECENT_WINDOW)
    return max(count, 1)  # 至少 1（当前用户）

_FISHING_IMAGE_B64: str | None = None


def _load_fishing_image():
    """加载钓鱼图片并转为 base64"""
    global _FISHING_IMAGE_B64
    if _FISHING_IMAGE_B64 is None:
        image_path = fishing_image_path()
        if image_path:
            with open(image_path, "rb") as f:
                _FISHING_IMAGE_B64 = "base64://" + base64.b64encode(f.read()).decode("ascii")
            logger.info(f"[AI] 钓鱼图片已加载: {image_path}")
        else:
            logger.warning("[AI] 钓鱼图片不存在")
    return _FISHING_IMAGE_B64


def _send_card_action(group_id, action):
    """按统一 card_id 发送动作；卡片内容由注册表提供。"""
    if not isinstance(action, dict):
        return
    card_id = str(action.get("card_id") or "").strip()
    if card_id == "fishing_guide":
        fish_img = _load_fishing_image()
        if fish_img:
            time.sleep(random.uniform(0.3, 0.6))
            send_group_msg(group_id, [image(fish_img)])
            logger.info(f"[群 {group_id}] 卡片已发送: {card_id}")
        return
    card_data = load_json_card(card_id)
    if card_data is not None:
        send_group_json_card(group_id, card_data)
        logger.info(f"[群 {group_id}] 卡片已发送: {card_id}")


def _speech_text(speech) -> str:
    if isinstance(speech, list):
        return "\n".join(str(item).strip() for item in speech if str(item).strip())
    return str(speech or "").strip()


def _send_wiki_action(group_id, action):
    """在 AI 文字回复之后，后台渲染并发送星露谷 Wiki 信息框图片。"""
    if not isinstance(action, dict) or action.get("type") != "wiki_infobox_image":
        return
    try:
        image_data = render_wiki_infobox_image(action)
        if not image_data:
            logger.info(f"[群 {group_id}] AI Wiki 信息框截图跳过或失败: {action.get('url')}")
            return
        for attempt in range(1, 4):
            if send_group_msg(group_id, [image(image_data)]):
                logger.info(
                    f"[群 {group_id}] AI Wiki 信息框图片已发送: {action.get('item_name')}"
                )
                return
            logger.info(f"[群 {group_id}] AI Wiki 图片发送失败，重试 {attempt}/3")
            time.sleep(1)
    except Exception:
        logger.exception(f"[群 {group_id}] AI Wiki 信息框图片发送异常")


def _send_search_action(group_id, user_id, speech, action):
    """先发送主 AI 文字，再单独发送搜索报告截图。"""
    if not isinstance(action, dict) or action.get("type") != "search_report_image":
        return
    image_data = action.get("image")
    message = [at(user_id), text(" ")]
    speech_text = _speech_text(speech)
    if speech_text:
        message.append(text(_strip_markdown(speech_text)))
    if image_data:
        try:
            if speech_text:
                send_group_msg(group_id, message)
                time.sleep(random.uniform(0.4, 0.8))
            if send_group_msg(group_id, [image(image_data)]):
                logger.info(f"[群 {group_id}] 搜索报告图片已发送: user={user_id}")
                return
        except Exception:
            logger.exception(f"[群 {group_id}] 搜索报告图片发送异常")
        logger.warning(f"[群 {group_id}] 搜索报告图片发送失败，改发文字摘要")
    fallback = text(action["fallback"])
    send_group_msg(group_id, [fallback] if image_data and speech_text else [*message, text("\n"), fallback] if speech_text else [*message, fallback])


def _strip_markdown(text: str) -> str:
    """去掉 AI 偶尔输出的 Markdown 语法（QQ 不支持）"""
    # 粗体：**text**  __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    # 斜体：*text*  _text_（注意不要误删代码标识符里的下划线，如 search_game_data）
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<![a-zA-Z0-9])_(.+?)_(?![a-zA-Z0-9])", r"\1", text)
    # 删除线：~~text~~
    text = re.sub(r"~~(.+?)~~", r"\1", text)
    # 行内代码：`text`
    text = re.sub(r"`(.+?)`", r"\1", text)
    # 标题：### text → text
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    return text


def _send_speech(group_id, speech):
    """发送消息：speech 可以是字符串或字符串列表，多条消息间有自然的短暂延迟"""
    if isinstance(speech, list):
        for i, msg in enumerate(speech):
            if not isinstance(msg, str) or not msg.strip():
                continue
            if i > 0:
                time.sleep(random.uniform(0.4, 1.0))
            send_group_msg(group_id, [text(_strip_markdown(msg))])
    else:
        speech = str(speech or "").strip()
        if speech:
            send_group_msg(group_id, [text(_strip_markdown(speech))])


def _stream_speech_sender(group_id, sent_messages, send_immediately=True):
    """返回 speech 回调；搜索回答统一等最终图片一起发送。"""
    def _send_piece(piece):
        piece = str(piece or "").strip()
        if not piece:
            return
        try:
            if send_immediately:
                _send_speech(group_id, piece)
                sent_messages.append(piece)
        except Exception:
            logger.exception(f"[群 {group_id}] 流式 speech 发送失败")
            return

    return _send_piece


def _send_unsent_speech(group_id, speech, sent_count):
    """流式解析只发出部分消息时，补发最终 JSON 中剩余的消息。"""
    if isinstance(speech, list):
        remaining = speech[sent_count:]
        if remaining:
            _send_speech(group_id, remaining)
    elif not sent_count:
        _send_speech(group_id, speech)


def _run_background(task, group_id):
    try:
        task()
    except Exception:
        logger.exception(f"[群 {group_id}] AI 后台任务异常")
        send_group_msg(group_id, [text("脑袋卡住了，等会儿再和我说吧！")])


def handle_ai_chat_command(message, group_id, user_id, msg_text, message_id, self_id,
                           has_at, all_triggers, has_reply_to_bot=None, image_urls=None,
                           reply_context=None):
    """@机器人 或 引用机器人消息 → AI 对话；任意引用内容可作为上下文。"""
    image_urls = tuple(image_urls or ())
    # @ 和引用回复都可以触发，逻辑一致
    is_at_bot = has_at(message, self_id)
    is_reply_to_bot = bool(reply_context and reply_context.get("is_bot"))
    if not is_reply_to_bot and reply_context is None and has_reply_to_bot:
        is_reply_to_bot = has_reply_to_bot(message, self_id)

    if not is_at_bot and not is_reply_to_bot:
        return False

    text_stripped = msg_text.strip()
    if text_stripped.isdigit():
        return False
    if text_stripped.startswith(all_triggers()):
        return False

    quoted_text = ""
    quoted_image_urls = ()
    if reply_context and reply_context.get("available"):
        quoted_text = str(reply_context.get("text") or "").strip()
        source = str(reply_context.get("source") or "引用消息")
        quoted_text = f"来源：{source}\n{quoted_text or '（无文字内容）'}"
        quoted_image_urls = tuple(reply_context.get("image_urls") or ())

    # 有 @ 或引用回复，但没有文字内容 → 图片消息仍交给视觉模型处理
    if not text_stripped:
        text_stripped = (
            "请看看这张图片"
            if image_urls or quoted_image_urls
            else "（用户引用了你的消息）"
        )
        # 纯 @ 无文字也没有回复 → 留给兜底 handler
        has_available_quote = bool(reply_context and reply_context.get("available"))
        if (
            not image_urls
            and not quoted_image_urls
            and is_at_bot
            and not is_reply_to_bot
            and not has_available_quote
        ):
            return False

    now = time.time()
    if is_cooldown(group_id, user_id, now):
        logger.info(f"[群 {group_id}] AI 请求被冷却限制: user={user_id}")
        return True
    set_cooldown(group_id, user_id, now)

    _record_speaker(group_id, user_id)
    logger.info(
        f"[群 {group_id}] 用户 {user_id} AI对话: "
        f"{_format_ai_log_text(text_stripped, image_urls)!r}"
    )

    affection = get_affection(group_id, user_id)

    def _call_and_reply():
        streamed_messages = []
        on_speech = _stream_speech_sender(
            group_id,
            streamed_messages,
            send_immediately=False,
        )
        all_image_urls = tuple(dict.fromkeys((*quoted_image_urls, *image_urls)))
        if all_image_urls:
            result = chat(
                group_id, user_id, text_stripped, affection,
                image_urls=all_image_urls, quoted_context=quoted_text,
                on_speech=on_speech,
            )
        else:
            result = chat(
                group_id, user_id, text_stripped, affection,
                image_urls=all_image_urls, quoted_context=quoted_text,
                on_speech=on_speech,
            )
        if result:
            speech, new_affection, card_actions, search_actions, wiki_actions = result
            set_affection(group_id, user_id, new_affection)
            if search_actions:
                _send_search_action(group_id, user_id, speech, search_actions[0])
            else:
                _send_speech(group_id, speech)
            for action in card_actions:
                _send_card_action(group_id, action)
            for action in wiki_actions[:2]:
                threading.Thread(
                    target=_send_wiki_action,
                    args=(group_id, action),
                    daemon=True,
                    name="ai-wiki-image",
                ).start()
        else:
            if streamed_messages:
                logger.warning(
                    f"[群 {group_id}] AI 流式回复中断，已发送 {len(streamed_messages)} 条"
                )
            else:
                send_group_msg(group_id, [text("呜…脑袋卡住了，等会儿再说啦！")])

    threading.Thread(
        target=_run_background,
        args=(_call_and_reply, group_id),
        daemon=True,
        name="ai-chat",
    ).start()
    return True


def handle_proactive(message, group_id, user_id, msg_text, message_id, self_id,
                     has_at, all_triggers, has_reply=None, image_urls=None,
                     recent_context=""):
    """不 @ 时随机主动搭话。返回 True 表示已处理"""
    image_urls = tuple(image_urls or ())
    # 被 @ 了或引用回复了留给上面处理
    if has_at(message, self_id):
        return False
    if has_reply and has_reply(message):
        return False

    text_stripped = msg_text.strip()
    if not text_stripped and not image_urls:
        logger.info(f"[群 {group_id}] 主动搭话跳过: 空消息")
        return False
    if not text_stripped:
        text_stripped = "请看看这张图片"
    if text_stripped.isdigit():
        logger.info(f"[群 {group_id}] 主动搭话跳过: 纯数字消息 {text_stripped!r}")
        return False
    if text_stripped.startswith(all_triggers()):
        logger.info(f"[群 {group_id}] 主动搭话跳过: 命令消息 {text_stripped!r}")
        return False

    # 记录发言，统计近期活跃人数
    _record_speaker(group_id, user_id)
    recent_count = _count_recent_speakers(group_id)

    affection = get_affection(group_id, user_id)
    if affection < _PROACTIVE_MIN_AFFECTION:
        logger.info(f"[群 {group_id}] 主动搭话跳过: 好感过低 {affection}")
        return False

    # 概率 = (好感/100)² × (12% / 近期发言人数)，好感越高、人越少概率越大，上限 12%
    chance = (affection / 100) ** 2 * (0.12 / recent_count)
    roll = random.random()
    if roll > chance:
        logger.info(
            f"[群 {group_id}] 主动搭话未触发: user={user_id}, "
            f"好感={affection}, 近期发言{recent_count}人, 概率={chance:.1%}, 随机={roll:.1%}"
        )
        return False

    logger.info(
        f"[群 {group_id}] 用户 {user_id} 主动搭话触发"
        f" {_format_ai_log_text(text_stripped, image_urls)!r}"
        f" (近期发言{recent_count}人, 概率={chance:.1%}, 随机={roll:.1%})"
    )

    def _call_and_reply():
        streamed_messages = []
        on_speech = _stream_speech_sender(group_id, streamed_messages)
        if image_urls:
            result = proactive_chat(
                group_id,
                user_id,
                text_stripped,
                affection,
                image_urls=image_urls,
                recent_context=recent_context,
                on_speech=on_speech,
            )
        else:
            result = proactive_chat(
                group_id, user_id, text_stripped, affection,
                recent_context=recent_context,
                on_speech=on_speech,
            )
        if result:
            speech, new_affection = result
            set_affection(group_id, user_id, new_affection)
            _send_unsent_speech(group_id, speech, len(streamed_messages))
        elif streamed_messages:
            logger.warning(
                f"[群 {group_id}] 主动搭话流式回复中断，已发送 {len(streamed_messages)} 条"
            )

    threading.Thread(
        target=_run_background,
        args=(_call_and_reply, group_id),
        daemon=True,
        name="ai-proactive",
    ).start()
    return True
