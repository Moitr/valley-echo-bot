"""消息处理：入群欢迎、命令分发、Wiki 查询、AI 对话、群分析"""

import base64
import io
import json
import os
import random
import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime

from PIL import Image

from handlers.ai import handle_ai_chat_command, handle_proactive
from config import PROJECT_ROOT, section
from onebot.transport import (
    at,
    get_bot_nickname,
    get_bot_user_id,
    get_group_member_info,
    get_group_member_list,
    get_stranger_info,
    get_image,
    get_msg,
    image,
    node,
    reply,
    send_group_json_card,
    send_group_forward_msg,
    send_group_msg,
    send_like,
    set_msg_emoji_like,
    send_poke,
    set_group_add_request,
    set_group_special_title,
    text,
)
from config import (
    AI_CHAT_GROUPS,
    LEAVE_GROUPS,
    LIKE_ME_GROUPS,
    POKE_GROUPS,
    TITLE_GROUPS,
    WELCOME_GROUPS,
    WIKI_GROUPS,
)
from logger import logger
from modules.knowledge.stardew_valley.wiki.sve import (
    WikiRequestError as SveWikiRequestError,
    get_direct_page_summary_data as sve_get_direct_page_summary_data,
    get_page_summary_data as sve_get_page_summary_data,
    get_search_results as sve_get_search_results,
    save_infobox_screenshot as sve_save_infobox_screenshot,
    SCREENSHOT_DIR as SVE_SCREENSHOT_DIR,
)
from modules.knowledge.stardew_valley.wiki.vanilla import (
    WikiRequestError,
    get_direct_page_summary_data,
    get_page_summary_data,
    get_search_results,
    save_infobox_screenshot,
    SCREENSHOT_DIR as STARDEW_SCREENSHOT_DIR,
)
from modules.knowledge.stardew_valley.wiki.summarize import summarize_wiki_page
from modules.ai.service import moderate_group_request

# ═══════════════════════════════════════════════════════════════════════
# 欢迎消息
# ═══════════════════════════════════════════════════════════════════════

_welcome_config = section("welcome")
_wiki_config = section("wiki")
_poke_config = section("poke")
_like_me_config = section("storage")
LIKE_ME_DAILY_FILE = PROJECT_ROOT / str(_like_me_config["like_me_daily_file"])
WELCOME_IMAGE = str(PROJECT_ROOT / str(_welcome_config["image_path"]))
MAX_SIZE = int(_welcome_config["max_image_size"])
SELECTION_TIMEOUT_SECONDS = float(_wiki_config["selection_timeout_seconds"])
POKE_REPLIES = tuple(
    item.strip()
    for item in _poke_config["reply_messages"]
    if isinstance(item, str) and item.strip()
)
POKE_BACK = bool(_poke_config["poke_back"])
if not POKE_REPLIES:
    raise ValueError("poke.reply_messages must contain at least one non-empty message")

_ai_config = section("ai")
_RECENT_CONTEXT_MESSAGES = max(1, int(_ai_config["proactive_context_messages"]))
_RECENT_CONTEXT_MAX_CHARACTERS = max(
    200, int(_ai_config["proactive_context_max_characters"])
)
_REPLY_CONTEXT_MAX_CHARACTERS = max(
    200, int(_ai_config["reply_context_max_characters"])
)
_recent_group_messages: defaultdict[str, deque[str]] = defaultdict(
    lambda: deque(maxlen=_RECENT_CONTEXT_MESSAGES)
)
_recent_group_messages_lock = threading.RLock()
_like_me_lock = threading.RLock()
_pending_request_lock = threading.RLock()
_pending_request_reviews: dict[str, dict] = {}
_welcome_sent_users: dict[tuple[str, str], float] = {}
_welcome_lock = threading.RLock()
_EMOJI_OK = 478
_EMOJI_ERROR = 479
_REVIEW_MESSAGE = (
    "这条申请我有点拿不准啦，管理员帮忙看看嘛～\n"
    "昵称：{nickname}\n"
    "{application}\n"
    "答案：{answer}\n"
    "\n"
    "对勾同意，叉叉拒绝！"
)


def _send_welcome_once(group_id, user_id):
    """在审批回调和入群通知竞争时只发送一次欢迎消息。"""
    key = (str(group_id), str(user_id))
    now = time.time()
    with _welcome_lock:
        expired = [item for item, sent_at in _welcome_sent_users.items() if now - sent_at > 600]
        for item in expired:
            _welcome_sent_users.pop(item, None)
        if key in _welcome_sent_users:
            logger.info(f"[群 {group_id}] 已发送欢迎，跳过重复欢迎: user={user_id}")
            return False
        _welcome_sent_users[key] = now
    send_welcome_message(group_id, user_id)
    return True


def _react_to_message(message_id, emoji_id):
    if message_id is not None:
        set_msg_emoji_like(message_id, emoji_id)


def _handle_like_me(message, group_id, user_id, msg_text, message_id, self_id, reply_context=None):
    """Give the requesting user 20 likes once per day and quote the request."""
    if not msg_text.strip().startswith("赞我"):
        return False

    today = datetime.now().date().isoformat()
    user_key = str(user_id)
    with _like_me_lock:
        try:
            with LIKE_ME_DAILY_FILE.open("r", encoding="utf-8") as file:
                records = json.load(file)
            if not isinstance(records, dict):
                records = {}
        except FileNotFoundError:
            records = {}
        except (OSError, json.JSONDecodeError) as err:
            logger.error(f"赞我记录读取失败: {err}")
            send_group_msg(group_id, [reply(message_id), text("呜呜，今天的点赞记录读取失败了 (；ω；)")])
            _react_to_message(message_id, _EMOJI_ERROR)
            return True

        today_users = records.get(today, [])
        if not isinstance(today_users, list):
            today_users = []
        if user_key in today_users:
            send_group_msg(group_id, [reply(message_id), text("今天已经给你赞过啦，明天再来找我哦 (๑˃ᴗ˂)ﻭ")])
            _react_to_message(message_id, _EMOJI_ERROR)
            return True

        if send_like(user_id, times=20) is None:
            send_group_msg(group_id, [reply(message_id), text("点赞好像失败了，等会儿再试试嘛 (｡•́︿•̀｡)")])
            _react_to_message(message_id, _EMOJI_ERROR)
            return True

        records = {today: today_users + [user_key]}
        LIKE_ME_DAILY_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp_file = LIKE_ME_DAILY_FILE.with_suffix(LIKE_ME_DAILY_FILE.suffix + ".tmp")
        try:
            with temp_file.open("w", encoding="utf-8") as file:
                json.dump(records, file, ensure_ascii=False, indent=2)
                file.write("\n")
            os.replace(temp_file, LIKE_ME_DAILY_FILE)
        except OSError as err:
            logger.error(f"赞我记录写入失败: {err}")
            send_group_msg(group_id, [reply(message_id), text("赞好啦，不过记录没存成功…请先别重复喊我哦 (＞﹏＜)")])
            _react_to_message(message_id, _EMOJI_ERROR)
            return True

    send_group_msg(group_id, [reply(message_id), text("已经赞好咯，送你 20 个赞！(ﾉ˶>ᗜ<˵)ﾉ♡")])
    _react_to_message(message_id, _EMOJI_OK)
    return True


def load_welcome_image():
    """加载欢迎图片并缩放到合适大小，返回 base64 字符串"""
    if not os.path.exists(WELCOME_IMAGE):
        logger.info(f"欢迎图片不存在: {WELCOME_IMAGE}")
        return None

    img = Image.open(WELCOME_IMAGE)
    w, h = img.size

    if max(w, h) > MAX_SIZE:
        ratio = MAX_SIZE / max(w, h)
        new_w, new_h = int(w * ratio), int(h * ratio)
        img = img.resize((new_w, new_h), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return "base64://" + base64.b64encode(buf.getvalue()).decode("ascii")


def send_welcome_message(group_id, user_id):
    """发送入群欢迎消息（图片 + @ + 文字）"""
    logger.info(f"[群 {group_id}] 发送欢迎消息给用户 {user_id}")
    message = [at(user_id), text(" 欢迎加入！")]
    welcome_image = load_welcome_image()
    if welcome_image:
        message.append(image(welcome_image))
    result = send_group_msg(group_id, message)
    logger.info(f"[群 {group_id}] 欢迎消息发送结果: {result}")
    return result


# ═══════════════════════════════════════════════════════════════════════
# 消息解析辅助
# ═══════════════════════════════════════════════════════════════════════

def has_at(message, qq):
    return any(
        segment.get("type") == "at" and str(segment.get("data", {}).get("qq")) == str(qq)
        for segment in message or []
    )


def has_at_other(message, qq):
    return any(
        segment.get("type") == "at" and str(segment.get("data", {}).get("qq")) != str(qq)
        for segment in message or []
    )


def has_reply(message):
    """检查消息是否包含引用回复"""
    return any(
        segment.get("type") == "reply"
        for segment in message or []
    )


def _get_reply_target_id(message):
    """获取回复目标的消息 ID，没有回复则返回空字符串"""
    for segment in message or []:
        if not isinstance(segment, dict):
            continue
        if segment.get("type") == "reply":
            data = segment.get("data") or {}
            if isinstance(data, dict):
                return str(data.get("id", ""))
    return ""


def _resolve_reply_context(message, self_id, group_id=None, user_id=None):
    """Resolve any reply target and normalize its text and image content."""
    target_id = _get_reply_target_id(message)
    if not target_id:
        return None

    target = get_msg(target_id)
    if not target:
        return {"message_id": target_id, "is_bot": False, "available": False}

    sender = target.get("sender") or {}
    sender_id = str(sender.get("user_id", target.get("user_id", "")))
    is_bot = sender_id == str(self_id)
    target_group_id = target.get("group_id")
    if group_id is not None and target_group_id is not None:
        is_bot = is_bot and str(target_group_id) == str(group_id)
    if is_bot:
        source = "机器人消息"
    elif user_id is not None and sender_id == str(user_id):
        source = "用户自己的消息"
    else:
        source = "其他群友消息"
    context = {
        "message_id": target_id,
        "is_bot": is_bot,
        "sender_id": sender_id,
        "source": source,
        "available": True,
        "text": "",
        "image_urls": [],
    }

    text_parts = []
    for segment in target.get("message") or []:
        if not isinstance(segment, dict):
            continue
        segment_type = segment.get("type")
        data = segment.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if segment_type == "text":
            value = data.get("text", "")
            if value:
                text_parts.append(str(value))
        elif segment_type == "image":
            text_parts.append("[图片]")
            file_value = data.get("file")
            image_data = get_image(file_value) if isinstance(file_value, str) else None
            image_url = (image_data or {}).get("url") if image_data else None
            if not image_url:
                image_url = data.get("url")
            if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
                context["image_urls"].append(image_url)
        elif segment_type == "at":
            text_parts.append(f"[@{data.get('qq', '')}]")
        elif segment_type:
            text_parts.append(f"[{segment_type}]")

    context["text"] = " ".join(text_parts).strip()[:_REPLY_CONTEXT_MAX_CHARACTERS]
    return context


def has_reply_to_bot(message, self_id=None, reply_context=None, group_id=None):
    """检查消息是否回复了机器人发出的消息。"""
    if reply_context is not None:
        return bool(reply_context.get("is_bot"))
    if self_id is None:
        return False
    context = _resolve_reply_context(message, self_id, group_id=group_id)
    return bool(context and context.get("is_bot"))


def _msg_text(message):
    """从 OneBot message 数组提取纯文本"""
    return " ".join(
        segment.get("data", {}).get("text", "")
        for segment in message or []
        if segment.get("type") == "text"
    )


def _msg_log_text(message):
    """生成安全的日志摘要，不输出图片 URL、文件名或 Base64 内容。"""
    parts = []
    for segment in message or []:
        if not isinstance(segment, dict):
            continue
        segment_type = segment.get("type")
        if segment_type == "text":
            value = segment.get("data", {}).get("text", "")
            if value:
                parts.append(str(value))
        elif segment_type == "image":
            parts.append("[图片]")
    return " ".join(parts)


def _recent_group_context(group_id) -> str:
    """Return recent in-memory group messages for natural proactive replies."""
    with _recent_group_messages_lock:
        messages = list(_recent_group_messages.get(str(group_id), ()))
    if not messages:
        return ""
    context = "\n".join(messages)
    return context[-_RECENT_CONTEXT_MAX_CHARACTERS:]


def _record_recent_group_message(group_id, user_id, message):
    """Keep a short, non-persistent, privacy-safe context window per group."""
    summary = _msg_log_text(message).strip()
    if not summary:
        return
    with _recent_group_messages_lock:
        _recent_group_messages[str(group_id)].append(f"用户{user_id}：{summary}")


def _image_urls(message):
    """提取 OneBot 图片段可供视觉模型读取的 URL。"""
    urls = []
    for segment in message or []:
        if not isinstance(segment, dict) or segment.get("type") != "image":
            continue
        data = segment.get("data") or {}
        if not isinstance(data, dict):
            continue
        candidate = data.get("url")
        file_value = data.get("file")
        if isinstance(file_value, str) and file_value.strip():
            image_data = get_image(file_value)
            api_url = (image_data or {}).get("url") if image_data else None
            if isinstance(api_url, str) and api_url.strip():
                candidate = api_url
        if not isinstance(candidate, str):
            continue
        candidate = candidate.strip()
        if candidate.startswith("base64://"):
            payload = candidate.removeprefix("base64://").strip()
            if payload:
                candidate = f"data:image/jpeg;base64,{payload}"
        if not (
            candidate.startswith("http://")
            or candidate.startswith("https://")
            or candidate.startswith("data:image/")
        ):
            continue
        if candidate not in urls:
            urls.append(candidate)
    return urls


# ═══════════════════════════════════════════════════════════════════════
# 事件处理：入群 + 加群审批
# ═══════════════════════════════════════════════════════════════════════

def _handle_notice(body):
    """入群欢迎"""
    user_id = body.get("user_id")
    self_id = body.get("self_id")
    group_id = body["group_id"]

    if user_id == self_id:
        logger.info(f"[群 {group_id}] 机器人自己入群，跳过欢迎")
        return None

    sub_type = body.get("sub_type")
    logger.info(f"[群 {group_id}] 新成员加入: {user_id} (sub_type={sub_type})")
    _send_welcome_once(group_id, user_id)
    return None


def _handle_request(body):
    """加群审批"""
    user_id = body.get("user_id")
    flag = body.get("flag")
    comment = body.get("comment", "")
    group_id = body["group_id"]

    logger.info(
        f"[群 {group_id}] 收到入群申请: 用户={user_id}, "
        f"验证信息={comment}, flag={flag}"
    )
    moderation = moderate_group_request(comment)
    if moderation is None:
        _publish_request_review(
            group_id, user_id, flag, comment, "小芳暂时没能完成判断。"
        )
        return None

    decision, reason = moderation
    logger.info(f"[群 {group_id}] AI 审核结果: {decision}, 理由={reason}")
    if decision == "ignore":
        _publish_request_review(group_id, user_id, flag, comment, reason)
        return None

    result = set_group_add_request(
        flag,
        approve=decision == "approve",
        reason=reason,
    )
    logger.info(f"[群 {group_id}] 入群申请处理结果: {result}")

    if result and decision == "approve":
        logger.info(f"[群 {group_id}] 申请已同意，发送欢迎消息给 {user_id}")
        _send_welcome_once(group_id, review["user_id"])
    return None


def _publish_request_review(group_id, user_id, flag, comment, reason):
    """发送待人工审核消息，并记录申请与消息的对应关系。"""
    member = get_stranger_info(int(user_id), no_cache=True) or {}
    nickname = str(member.get("nickname") or user_id).strip()
    application, answer = _split_request_comment(comment)
    review_text = _REVIEW_MESSAGE.format(
        nickname=f"{nickname}（{user_id}）",
        application=application,
        answer=answer,
        reason=str(reason or "回答不知道呢，信息不太够，先放一放吧～"),
    )
    result = send_group_msg(
        group_id,
        [text(review_text)],
    )
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if message_id is None:
        logger.warning(f"[群 {group_id}] 待审核提示发送失败，无法等待表情审核")
        return
    set_msg_emoji_like(message_id, _EMOJI_OK, set_like=True)
    set_msg_emoji_like(message_id, _EMOJI_ERROR, set_like=True)
    with _pending_request_lock:
        _pending_request_reviews[str(message_id)] = {
            "group_id": group_id,
            "user_id": user_id,
            "flag": flag,
            "comment": comment,
            "reason": reason,
        }
    logger.info(f"[群 {group_id}] 入群申请已转人工审核: message_id={message_id}")


def _split_request_comment(comment):
    """将申请验证信息拆成申请和答案两部分。"""
    comment = str(comment or "（未填写）").replace("\r", "")
    application = comment
    answer = "（未填写）"
    lines = comment.split("\n")
    for index, line in enumerate(lines):
        if "答案：" in line or "答案:" in line:
            marker = "答案：" if "答案：" in line else "答案:"
            answer = line.split(marker, 1)[1].strip() or "（未填写）"
            application = "\n".join(lines[:index]).strip() or comment
            break
    return application, answer


def _group_admin_ids(group_id):
    members = get_group_member_list(group_id, no_cache=True)
    if members is None:
        return None
    return {
        str(member.get("user_id"))
        for member in members
        if isinstance(member, dict)
        and member.get("role") in {"owner", "admin"}
    }


def _handle_request_review_reaction(body):
    """仅允许群主/管理员用表情处理待审核入群申请。"""
    message_id = body.get("message_id")
    group_id = body.get("group_id")
    operator_id = body.get("user_id")
    self_id = body.get("self_id") or get_bot_user_id()
    if body.get("is_add") is not True:
        logger.info(f"[群 {group_id}] 忽略移除表情事件: message_id={message_id}")
        return None
    if self_id is not None and str(operator_id) == str(self_id):
        logger.info(f"[群 {group_id}] 忽略机器人自身审核表情: user_id={operator_id}, message_id={message_id}")
        return None
    likes = body.get("likes") or []
    emoji_ids = {
        str(item.get("emoji_id"))
        for item in likes
        if isinstance(item, dict)
    }
    direct_emoji_id = body.get("emoji_id", body.get("emoji"))
    if direct_emoji_id is not None:
        emoji_ids.add(str(direct_emoji_id))
    if str(_EMOJI_OK) in emoji_ids:
        emoji_id = _EMOJI_OK
    elif str(_EMOJI_ERROR) in emoji_ids:
        emoji_id = _EMOJI_ERROR
    else:
        return None

    with _pending_request_lock:
        review = _pending_request_reviews.get(str(message_id))
    if review is None:
        logger.info(f"[群 {group_id}] 忽略无效或已处理的审核表情: message_id={message_id}")
        return None
    admin_ids = _group_admin_ids(group_id)
    if admin_ids is None or str(operator_id) not in admin_ids:
        logger.info(f"[群 {group_id}] 忽略非管理员审核表情: user={operator_id}, message_id={message_id}")
        return None
    with _pending_request_lock:
        review = _pending_request_reviews.pop(str(message_id), None)
    if review is None:
        logger.info(f"[群 {group_id}] 忽略重复审核表情: message_id={message_id}")
        return None

    set_msg_emoji_like(message_id, _EMOJI_OK, set_like=False)
    set_msg_emoji_like(message_id, _EMOJI_ERROR, set_like=False)
    approve = emoji_id == _EMOJI_OK
    prompt = (
        "好哒，我先记下啦～"
        if approve else
        "好哒，我收到啦～"
    )
    send_group_msg(group_id, [at(operator_id), text(" " + prompt)])
    time.sleep(1)
    result = set_group_add_request(
        review["flag"],
        approve=approve,
        reason="管理员审核通过" if approve else "管理员审核未通过",
    )
    if result:
        if approve:
            _send_welcome_once(group_id, review["user_id"])
    logger.info(
        f"[群 {group_id}] 表情审核{'同意' if approve else '拒绝'}: "
        f"applicant={review['user_id']} operator={operator_id} result={result}"
    )
    return None


def _get_member_display_name(group_id, user_id):
    """Return a member's nickname, falling back to their ID when unavailable."""
    user_id = str(user_id)
    if not user_id or user_id == "0":
        return user_id
    try:
        info = get_group_member_info(group_id, int(user_id))
    except (TypeError, ValueError):
        return user_id
    if info:
        return str(info.get("nickname") or info.get("card") or user_id)
    return user_id


def _handle_decrease(body):
    """Announce a member leaving or being kicked from the group."""
    sub_type = body.get("sub_type")
    if sub_type == "kick_me":
        return None

    group_id = body["group_id"]
    user_id = body.get("user_id")
    user_name = _get_member_display_name(group_id, user_id)
    if sub_type == "leave":
        message = f"老乡{user_name}（{user_id}）离开了鹈鹕镇"
    elif sub_type == "kick":
        operator_id = body.get("operator_id")
        operator_name = _get_member_display_name(group_id, operator_id)
        message = f"老乡{user_name}（{user_id}）被{operator_name}（{operator_id}）请离了鹈鹕镇"
    else:
        logger.info(f"[群 {group_id}] 忽略未知群成员减少事件: sub_type={sub_type}")
        return None

    logger.info(f"[群 {group_id}] {message}")
    send_group_msg(group_id, [text(message)])
    return None


def _handle_poke(body):
    """Reply when a group member pokes this bot, then optionally poke back."""
    group_id = body.get("group_id")
    user_id = body.get("user_id")
    self_id = body.get("self_id")
    target_id = body.get("target_id")

    if not group_id or not user_id:
        logger.warning(f"[戳一戳] 忽略字段不完整的事件: {body}")
        return None
    if str(target_id) != str(self_id) or str(user_id) == str(self_id):
        logger.debug(
            f"[群 {group_id}] 忽略非机器人的戳一戳: user={user_id}, target={target_id}"
        )
        return None

    reply_text = random.choice(POKE_REPLIES)
    logger.info(f"[群 {group_id}] 收到戳一戳: user={user_id}")
    # 单独的文本段以空格开头，避免 QQ 中 @昵称 和正文粘在一起。
    send_group_msg(group_id, [at(user_id), text(" " + reply_text)])
    if POKE_BACK:
        send_poke(group_id, user_id)
    return None


_event_handlers = [
    {
        "match": {"post_type": "notice", "notice_type": "group_msg_emoji_like"},
        "handler": _handle_request_review_reaction,
        "groups": None,
    },
    {
        "match": {"post_type": "notice", "notice_type": "group_increase"},
        "handler": _handle_notice,
        "groups": WELCOME_GROUPS,
    },
    {
        "match": {"post_type": "request", "request_type": "group", "sub_type": "add"},
        "handler": _handle_request,
        "groups": WELCOME_GROUPS,
    },
    {
        "match": {"post_type": "notice", "notice_type": "group_decrease"},
        "handler": _handle_decrease,
        "groups": LEAVE_GROUPS,
    },
    {
        "match": {"post_type": "notice", "notice_type": "notify", "sub_type": "poke"},
        "handler": _handle_poke,
        "groups": POKE_GROUPS,
    },
]


def _dispatch_event(body):
    """遍历事件注册表，匹配则执行"""
    for evt in _event_handlers:
        match = evt["match"]
        if not all(body.get(k) == v for k, v in match.items()):
            continue
        groups = evt["groups"]
        if groups is not None and body.get("group_id") not in groups:
            continue
        return evt["handler"](body)
    return None


# ═══════════════════════════════════════════════════════════════════════
# Wiki 查询
# ═══════════════════════════════════════════════════════════════════════

PENDING_SEARCHES = {}
SVE_PENDING_SEARCHES = {}
_pending_lock = threading.RLock()


def _wiki_summary_parts(summary: str, fallback_title: str = "", structured=True):
    """Split a Wiki summary into title, description, fields and link text."""
    lines = [
        re.sub(r"\[\s*\d+\s*\]", "", line).strip()
        for line in str(summary or "").splitlines()
    ]
    while lines and not lines[0]:
        lines.pop(0)

    link_index = next(
        (index for index, line in enumerate(lines) if line.startswith("Wiki链接：")),
        len(lines),
    )
    body = lines[:link_index]
    link = lines[link_index] if link_index < len(lines) else ""

    if not structured:
        return (
            str(fallback_title or "Wiki查询"),
            "\n".join(body).strip() or "暂无简介",
            "暂无条目",
            link or "Wiki链接：暂无",
        )

    title = body[0] if body else str(fallback_title or "Wiki查询")
    rest = body[1:] if body else []
    try:
        separator = rest.index("")
    except ValueError:
        separator = len(rest)

    description_lines = [line for line in rest[:separator] if line]
    field_lines = [line for line in rest[separator + 1:] if line]
    return (
        title or str(fallback_title or "Wiki查询"),
        "\n".join(description_lines) or "暂无简介",
        "\n".join(field_lines) or "暂无条目",
        link or "Wiki链接：暂无",
    )


def _wiki_forward_nodes(
    summary,
    fallback_title="",
    structured=True,
):
    title, description, fields, link = _wiki_summary_parts(
        summary, fallback_title, structured=structured
    )
    node_kwargs = {}
    bot_id = get_bot_user_id()
    bot_name = get_bot_nickname()
    if bot_id:
        node_kwargs["uin"] = bot_id
    if bot_name:
        node_kwargs["name"] = bot_name
    return [
        node(title, **node_kwargs),
        node(description, **node_kwargs),
        node(fields, **node_kwargs),
        node(link, **node_kwargs),
    ]


def _wiki_cached_image(item_name, cache_dir):
    cache_path = _wiki_cache_path(item_name, cache_dir)
    return cache_path if cache_path and wait_image_ready(cache_path) else None


def image_base64(image_path):
    with open(image_path, "rb") as file:
        return "base64://" + base64.b64encode(file.read()).decode("ascii")


def wait_image_ready(image_path):
    last_size = -1
    for _ in range(10):
        if os.path.exists(image_path):
            current_size = os.path.getsize(image_path)
            if current_size > 0 and current_size == last_size:
                return True
            last_size = current_size
        time.sleep(0.2)
    return os.path.exists(image_path) and os.path.getsize(image_path) > 0


def send_image_with_retry(group_id, image_path, retries=3):
    if not wait_image_ready(image_path):
        logger.info(f"[群 {group_id}] Wiki 图片文件未准备好: {image_path}")
        return
    image_data = image_base64(image_path)
    for attempt in range(1, retries + 1):
        result = send_group_msg(group_id, [image(image_data)])
        if result:
            return
        logger.info(f"[群 {group_id}] Wiki 图片发送失败，重试 {attempt}/{retries}")
        time.sleep(1)


_WIKI_IMAGE_CACHE_LOCK = threading.RLock()


def _wiki_cache_path(item_name, cache_dir):
    """按物品名称生成稳定缓存路径，不把 URL 或用户信息写入文件名。"""
    name = str(item_name or "").strip()
    name = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", name).strip("._-")
    if not name:
        return None
    return os.path.join(cache_dir, f"{name}.png")


def _save_cached_wiki_image(item_name, html, url, save_func, cache_dir, label):
    """Return an existing item image or render it once and store by item name."""
    cache_path = _wiki_cache_path(item_name, cache_dir)
    if not cache_path:
        return save_func(html, url)

    with _WIKI_IMAGE_CACHE_LOCK:
        if wait_image_ready(cache_path):
            logger.info("%s Wiki 图片命中缓存: %s", label, item_name)
            return cache_path

        image_path = save_func(html, url)
        if not image_path or not wait_image_ready(image_path):
            return image_path
        os.makedirs(cache_dir, exist_ok=True)
        try:
            os.replace(image_path, cache_path)
        except OSError:
            # Another process may have created the same item between checks.
            if not os.path.exists(cache_path):
                raise
        logger.info("%s Wiki 图片写入缓存: %s", label, item_name)
        return cache_path if os.path.exists(cache_path) else image_path


def send_wiki_image(group_id, html, url, item_name):
    """在后台线程中截取并发送 Wiki 信息框图片。

    Args:
        html: 页面 HTML 内容（用于快速判断有无 infobox）
        url: Wiki 页面 URL
        item_name: 物品名称，用作持久化缓存键
    """
    try:
        image_path = _save_cached_wiki_image(
            item_name, html, url, save_infobox_screenshot, STARDEW_SCREENSHOT_DIR, "原版"
        )
        if image_path:
            send_image_with_retry(group_id, image_path)
        else:
            logger.info(f"[群 {group_id}] Wiki 信息框截图跳过或失败: {url}")
    except Exception as err:
        logger.error(f"[群 {group_id}] Wiki 信息框截图异常: {err}", exc_info=True)


def send_wiki_summary(
    group_id,
    message_id,
    summary,
    item_name=None,
    cache_dir=None,
    structured=True,
):
    image_path = _wiki_cached_image(item_name, cache_dir) if item_name and cache_dir else None
    send_group_forward_msg(
        group_id,
        _wiki_forward_nodes(
            summary,
            item_name or "",
            structured=structured,
        ),
    )
    _react_to_message(message_id, _EMOJI_OK)
    if image_path:
        send_image_with_retry(group_id, image_path)


def send_wiki_error(group_id, message_id, err):
    send_group_msg(group_id, [reply(message_id), text(f"发生错误，错误代码：{err.status_code}。\n这并不是机器人的问题")])
    _react_to_message(message_id, _EMOJI_ERROR)


def _auto_summarize(group_id, message_id, summary, page_url):
    """当 summary 只是裸 Wiki 链接或描述过长时，用 AI 生成摘要替换。"""
    if summary.startswith("Wiki链接："):
        logger.info(f"[群 {group_id}] 检测到裸链接，启动 AI 摘要: {page_url}")
        ai_summary = summarize_wiki_page(page_url)
        if ai_summary:
            return f"{ai_summary}\n（以上为AI总结）\n\nWiki链接：{page_url}"
        return summary  # AI 失败，退回裸链接

    return summary  # 正常 infobox 内容，不动


# ── SVE Wiki helpers ──

def sve_send_wiki_image(group_id, html, url, item_name):
    """在后台线程中截取并发送 SVE Wiki 信息框图片。

    Args:
        html: 页面 HTML 内容（用于快速判断有无 infobox）
        url: Wiki 页面 URL
        item_name: 物品名称，用作持久化缓存键
    """
    try:
        image_path = _save_cached_wiki_image(
            item_name, html, url, sve_save_infobox_screenshot, SVE_SCREENSHOT_DIR, "SVE"
        )
        if image_path:
            send_image_with_retry(group_id, image_path)
        else:
            logger.info(f"[群 {group_id}] SVE Wiki 信息框截图跳过或失败: {url}")
    except Exception as err:
        logger.error(f"[群 {group_id}] SVE Wiki 信息框截图异常: {err}", exc_info=True)


def sve_send_wiki_summary(
    group_id,
    message_id,
    summary,
    item_name=None,
    cache_dir=None,
    structured=True,
):
    image_path = _wiki_cached_image(item_name, cache_dir) if item_name and cache_dir else None
    send_group_forward_msg(
        group_id,
        _wiki_forward_nodes(
            summary,
            item_name or "",
            structured=structured,
        ),
    )
    _react_to_message(message_id, _EMOJI_OK)
    if image_path:
        send_image_with_retry(group_id, image_path)


def sve_send_wiki_error(group_id, message_id, err):
    send_group_msg(group_id, [reply(message_id), text(f"发生错误，错误代码：{err.status_code}。\n这并不是机器人的问题")])
    _react_to_message(message_id, _EMOJI_ERROR)


def _timeout_search(key):
    with _pending_lock:
        pending = PENDING_SEARCHES.pop(key, None)
    if pending:
        send_group_msg(
            pending["group_id"],
            [reply(pending["message_id"]), text("回复超时")],
        )
        _react_to_message(pending["message_id"], _EMOJI_ERROR)


def _sve_timeout_search(key):
    with _pending_lock:
        pending = SVE_PENDING_SEARCHES.pop(key, None)
    if pending:
        send_group_msg(
            pending["group_id"],
            [reply(pending["message_id"]), text("SVE回复超时")],
        )
        _react_to_message(pending["message_id"], _EMOJI_ERROR)


def handle_wiki_command(message, group_id, user_id, message_id, self_id):
    """处理 Wiki / SVE Wiki 查询命令；带 @ 机器人的查询交给 AI 判断路由。"""
    msg_text = _msg_text(message).strip()
    is_at_bot = has_at(message, self_id)
    is_at_other = has_at_other(message, self_id)

    # @ 了别人但没 @ 机器人 → 不处理
    if is_at_other and not is_at_bot:
        return False

    pending_key = (group_id, user_id)
    with _pending_lock:
        pending = PENDING_SEARCHES.get(pending_key)

    # 数字选择搜索结果
    if msg_text.isdigit() and pending:
        choice = int(msg_text)
        results = pending["results"]
        if 1 <= choice <= len(results):
            timer = pending.get("timer")
            if timer:
                timer.cancel()
            with _pending_lock:
                PENDING_SEARCHES.pop(pending_key, None)
            selected = results[choice - 1]
            try:
                summary, html, page_url, has_image = get_page_summary_data(selected["url"])
            except WikiRequestError as err:
                send_wiki_error(group_id, message_id, err)
                return True
            summary = _auto_summarize(group_id, message_id, summary, page_url)
            item_name = selected.get("title") or pending.get("item_name")
            send_wiki_summary(
                group_id,
                message_id,
                summary,
                item_name=item_name,
                cache_dir=STARDEW_SCREENSHOT_DIR,
                structured=has_image,
            )
            if has_image and not _wiki_cached_image(item_name, STARDEW_SCREENSHOT_DIR):
                threading.Thread(
                    target=send_wiki_image,
                    args=(group_id, html, page_url, selected.get("title") or pending.get("item_name")),
                    daemon=True,
                ).start()
        return True

    sve_pending_key = ("sve", group_id, user_id)
    with _pending_lock:
        sve_pending = SVE_PENDING_SEARCHES.get(sve_pending_key)
    if msg_text.isdigit() and sve_pending:
        choice = int(msg_text)
        results = sve_pending["results"]
        if 1 <= choice <= len(results):
            timer = sve_pending.get("timer")
            if timer:
                timer.cancel()
            with _pending_lock:
                SVE_PENDING_SEARCHES.pop(sve_pending_key, None)
            selected = results[choice - 1]
            try:
                summary, html, page_url, has_image = sve_get_page_summary_data(selected["url"])
            except SveWikiRequestError as err:
                sve_send_wiki_error(group_id, message_id, err)
                return True
            item_name = selected.get("title") or sve_pending.get("item_name")
            sve_send_wiki_summary(
                group_id,
                message_id,
                summary,
                item_name=item_name,
                cache_dir=SVE_SCREENSHOT_DIR,
                structured=has_image,
            )
            if has_image and not _wiki_cached_image(item_name, SVE_SCREENSHOT_DIR):
                threading.Thread(
                    target=sve_send_wiki_image,
                    args=(group_id, html, page_url, selected.get("title") or sve_pending.get("item_name")),
                    daemon=True,
                ).start()
        return True

    # 带 @ 机器人时交给 AI 判断是否为星露谷查询（命中星露谷由 AI 回复并附带 Wiki 信息框图）
    if is_at_bot:
        return False

    # 查询
    if msg_text.startswith("查询"):
        if pending:
            send_group_msg(group_id, [reply(message_id), text("上一个查询没有完成")])
            _react_to_message(message_id, _EMOJI_ERROR)
            return True

        search_text = msg_text.removeprefix("查询").strip()
        if search_text:
            try:
                direct_summary, html, page_url, has_image = get_direct_page_summary_data(search_text)
            except WikiRequestError as err:
                send_wiki_error(group_id, message_id, err)
                return True

            if direct_summary:
                direct_summary = _auto_summarize(group_id, message_id, direct_summary, page_url)
                send_wiki_summary(
                    group_id,
                    message_id,
                    direct_summary,
                    item_name=search_text,
                    cache_dir=STARDEW_SCREENSHOT_DIR,
                    structured=has_image,
                )
                if has_image and not _wiki_cached_image(search_text, STARDEW_SCREENSHOT_DIR):
                    threading.Thread(
                        target=send_wiki_image,
                        args=(group_id, html, page_url, search_text),
                        daemon=True,
                    ).start()
                return True

            try:
                results = get_search_results(search_text)
            except WikiRequestError as err:
                send_wiki_error(group_id, message_id, err)
                return True

            result_lines = "\n".join(
                f"{index}.{result['title']}" for index, result in enumerate(results, 1)
            )
            if not result_lines:
                result_lines = "没有搜索结果"
            result_text = f"以下是 {search_text} 的搜索结果：\n\n{result_lines}"
            if results:
                result_text = f"{result_text}\n\n请在 {SELECTION_TIMEOUT_SECONDS:g} 秒内回复1-{len(results)}"
                timer = threading.Timer(SELECTION_TIMEOUT_SECONDS, _timeout_search, args=(pending_key,))
                with _pending_lock:
                    PENDING_SEARCHES[pending_key] = {
                        "group_id": group_id,
                        "message_id": message_id,
                        "item_name": search_text,
                        "results": results,
                        "timer": timer,
                    }
                timer.start()
            send_group_msg(group_id, [reply(message_id), text(result_text)])
            _react_to_message(message_id, _EMOJI_OK)
        return True

    # sve查询
    if msg_text.startswith("sve查询"):
        if sve_pending:
            send_group_msg(group_id, [reply(message_id), text("上一个SVE查询没有完成")])
            _react_to_message(message_id, _EMOJI_ERROR)
            return True

        search_text = msg_text.removeprefix("sve查询").strip()
        if search_text:
            try:
                direct_summary, html, page_url, has_image = sve_get_direct_page_summary_data(search_text)
            except SveWikiRequestError as err:
                sve_send_wiki_error(group_id, message_id, err)
                return True

            if direct_summary:
                sve_send_wiki_summary(
                    group_id,
                    message_id,
                    direct_summary,
                    item_name=search_text,
                    cache_dir=SVE_SCREENSHOT_DIR,
                    structured=has_image,
                )
                if has_image and not _wiki_cached_image(search_text, SVE_SCREENSHOT_DIR):
                    threading.Thread(
                        target=sve_send_wiki_image,
                        args=(group_id, html, page_url, search_text),
                        daemon=True,
                    ).start()
                return True

            try:
                results = sve_get_search_results(search_text)
            except SveWikiRequestError as err:
                sve_send_wiki_error(group_id, message_id, err)
                return True

            result_lines = "\n".join(
                f"{index}.{result['title']}" for index, result in enumerate(results, 1)
            )
            if not result_lines:
                result_lines = "没有搜索结果"
            result_text = f"以下是 {search_text} 的SVE Wiki搜索结果：\n\n{result_lines}"
            if results:
                result_text = f"{result_text}\n\n请在 {SELECTION_TIMEOUT_SECONDS:g} 秒内回复1-{len(results)}"
                timer = threading.Timer(SELECTION_TIMEOUT_SECONDS, _sve_timeout_search, args=(sve_pending_key,))
                with _pending_lock:
                    SVE_PENDING_SEARCHES[sve_pending_key] = {
                        "group_id": group_id,
                        "message_id": message_id,
                        "item_name": search_text,
                        "results": results,
                        "timer": timer,
                    }
                timer.start()
            send_group_msg(group_id, [reply(message_id), text(result_text)])
            _react_to_message(message_id, _EMOJI_OK)
        return True

    return False


# ═══════════════════════════════════════════════════════════════════════
# 命令 handler
# ═══════════════════════════════════════════════════════════════════════

def _handle_title(message, group_id, user_id, msg_text, message_id, self_id, reply_context=None):
    """"我要头衔xxx" → 设置群头衔"""
    special_title = msg_text.strip().removeprefix("我要头衔").strip()
    if not special_title:
        return False

    logger.info(f"[群 {group_id}] 用户 {user_id} 请求设置头衔: {special_title!r}")
    result = set_group_special_title(group_id, user_id, special_title)
    if result:
        send_group_msg(group_id, [reply(message_id), text("好啦！")])
    else:
        send_group_msg(group_id, [reply(message_id), text("不可以哦！")])
    return True


def _handle_wiki(message, group_id, user_id, msg_text, message_id, self_id, reply_context=None):
    """Wiki 查询 — 代理到 handle_wiki_command"""
    return handle_wiki_command(message, group_id, user_id, message_id, self_id)


def _handle_ai_chat(message, group_id, user_id, msg_text, message_id, self_id, reply_context=None):
    """@机器人 or reply to bot → AI 对话, with any quote as context."""
    return handle_ai_chat_command(message, group_id, user_id, msg_text, message_id, self_id,
                                  has_at, _all_triggers, has_reply_to_bot,
                                  image_urls=_image_urls(message),
                                  reply_context=reply_context)


def _handle_proactive(message, group_id, user_id, msg_text, message_id, self_id, reply_context=None):
    """主动搭话（概率触发）"""
    return handle_proactive(message, group_id, user_id, msg_text, message_id, self_id,
                            has_at, _all_triggers, has_reply,
                            image_urls=_image_urls(message),
                            recent_context=_recent_group_context(group_id))


def _handle_chat(message, group_id, user_id, msg_text, message_id, self_id, reply_context=None):
    """@机器人 无实质内容 → 随机回复（兜底）"""
    if not has_at(message, self_id):
        return False

    text_stripped = msg_text.strip()
    if text_stripped.startswith(_all_triggers()):
        return False
    if text_stripped.isdigit():
        return False

    replies = ["到！", "怎么了！", "叫我什么事呀？"]
    reply_text = random.choice(replies)
    logger.info(f"[群 {group_id}] 用户 {user_id} @机器人, 回复: {reply_text}")
    send_group_msg(group_id, [reply(message_id), text(reply_text)])
    return True


# ═══════════════════════════════════════════════════════════════════════
# 命令注册表
# ═══════════════════════════════════════════════════════════════════════

_commands = [
    {
        "trigger": "赞我",
        "handler": _handle_like_me,
        "groups": LIKE_ME_GROUPS,
    },
    {
        "trigger": None,
        "handler": _handle_wiki,
        "groups": WIKI_GROUPS,
    },
    {
        "trigger": None,
        "handler": _handle_proactive,
        "groups": AI_CHAT_GROUPS,
    },
    {
        "trigger": "我要头衔",
        "handler": _handle_title,
        "groups": TITLE_GROUPS,
    },
    {
        "trigger": None,
        "handler": _handle_ai_chat,
        "groups": AI_CHAT_GROUPS,
    },
    {
        "trigger": None,
        "handler": _handle_chat,
        "groups": AI_CHAT_GROUPS,
    },
]


def _match_trigger(msg_text, trigger):
    text = msg_text.strip()
    return text.startswith(trigger)


def _dispatch_commands(message, group_id, user_id, msg_text, message_id, self_id):
    """遍历注册表，按序匹配，命中即停"""
    is_at_other = has_at_other(message, self_id)
    is_at_bot = has_at(message, self_id)
    is_reply = has_reply(message)
    reply_context = _resolve_reply_context(
        message, self_id, group_id=group_id, user_id=user_id
    )
    is_reply_to_bot = has_reply_to_bot(
        message, self_id, reply_context=reply_context
    )

    # 消息指向别人（@别人 或 回复别人）且没有指向 bot → 跳过
    is_targeting_other = is_at_other or (is_reply and not is_reply_to_bot)
    is_targeting_bot = is_at_bot or is_reply_to_bot
    if is_targeting_other and not is_targeting_bot:
        return

    for cmd in _commands:
        groups = cmd["groups"]
        if groups is not None and group_id not in groups:
            continue
        trigger = cmd["trigger"]
        if trigger is not None and not _match_trigger(msg_text, trigger):
            continue
        if cmd["handler"](
            message, group_id, user_id, msg_text, message_id, self_id,
            reply_context=reply_context,
        ):
            return


def _all_triggers():
    """收集注册表中所有非 None 触发词"""
    triggers = []
    for cmd in _commands:
        t = cmd["trigger"]
        if t is None:
            continue
        triggers.extend(t if isinstance(t, tuple) else [t])
    return tuple(triggers)


# ═══════════════════════════════════════════════════════════════════════
# 统一入口（app.py before_request 调用）
# ═══════════════════════════════════════════════════════════════════════

def dispatch_group_event(body):
    """所有群相关事件统一入口"""

    # ── 事件分发（notice / request） ──
    result = _dispatch_event(body)
    if result is not None:
        return result

    # ── message 事件 ──
    sender = body.get("sender")
    if not sender:
        return None

    message = body.get("message") or []
    msg_text = _msg_text(message)
    log_text = _msg_log_text(message)
    message_id = body.get("message_id")
    message_type = body.get("message_type")
    self_id = body.get("self_id")
    user_id = sender.get("user_id")
    group_id = body.get("group_id")
    nickname = sender.get("nickname")

    if self_id is not None and str(user_id) == str(self_id):
        logger.info(f"[群 {group_id}] 已忽略机器人自身消息: user_id={user_id}, message_id={message_id}")
        return None

    # 日志
    if message_type == "group":
        logger.info(f"[群 {group_id}] [{nickname} {user_id}]: {log_text}")
    elif message_type == "private":
        logger.info(f"[私聊] [{nickname} {user_id}]: {log_text}")
    else:
        logger.info(f"[{message_type or 'unknown'}] [{nickname} {user_id}]: {log_text}")

    # 只处理群消息
    if message_type != "group":
        return None

    # ── 群消息功能分发 ──
    _dispatch_commands(message, group_id, user_id, msg_text, message_id, self_id)
    _record_recent_group_message(group_id, user_id, message)

    return None
