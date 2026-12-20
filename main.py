
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""PC28 11-level Telegram monitor with repeated follow-betting."""

import asyncio
import json
import logging
import os
import re
import sys
import time

from datetime import datetime, time as datetime_time
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telethon import TelegramClient, events
from telethon.sessions import StringSession


# ==================================================
# 1. Configuration
# ==================================================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"].strip()

BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")

STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))

AUTO_BET_ENABLED = (
    os.getenv("AUTO_BET_ENABLED", "true").strip().lower() == "true"
)

LOCAL_TZ = ZoneInfo("Asia/Taipei")

CLOSING_START = datetime_time(19, 0)
CLOSING_END = datetime_time(19, 30)

# 11关投注金额和类型，保持原规则不变。
BET_LEVELS = {
    1: ("大单", "小双", 215),
    2: ("大双", "小单", 543),
    3: ("大单", "小双", 869),
    4: ("大双", "小单", 2195),
    5: ("大单", "小双", 3510),
    6: ("大双", "小单", 8867),
    7: ("大单", "小双", 14180),
    8: ("大双", "小单", 35823),
    9: ("大单", "小双", 57286),
    10: ("大双", "小单", 144722),
    11: ("大单", "小双", 231431),
}

WINNER_TITLE = "恭喜在Wp28游戏中获胜的用户"

SUCCESS_WORDS = ("下注成功", "投注成功")

FAILURE_WORDS = (
    "下注失败",
    "投注失败",
    "余额不足",
    "余额不够",
    "投注拒绝",
    "下注拒绝",
)

RECONNECT_SECONDS = 15
SEND_TIMEOUT_SECONDS = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

log = logging.getLogger("pc28-monitor")


# ==================================================
# 2. Time rules
# ==================================================

def is_closing_time():
    now = datetime.now(LOCAL_TZ).time()
    return CLOSING_START <= now < CLOSING_END


# ==================================================
# 3. State management
# ==================================================

def fresh_state():
    return {
        "version": 8,
        "level": 1,
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "rounds": {},
        "processed_issues": [],
        "trigger_open": False,
        "pending_key": None,
        "last_stop_issue": 0,
        "safety_events": [],
        "started_at": int(time.time()),
    }


def load_state():
    if not STATE_FILE.exists():
        s = fresh_state()
        s["_state_valid"] = True
        return s

    try:
        old = json.loads(STATE_FILE.read_text("utf-8"))

        if not isinstance(old, dict):
            raise ValueError("状态文件不是有效对象")

        level = old.get("level", 1)

        if not isinstance(level, int) or level not in BET_LEVELS:
            raise ValueError("当前关数无效")

        rounds = old.get("rounds", {})

        if not isinstance(rounds, dict):
            raise ValueError("rounds数据无效")

        s = fresh_state()
        s.update(old)

        s["version"] = 8
        s["level"] = level
        s["rounds"] = rounds

        s.setdefault("processed_issues", [])
        s.setdefault("safety_events", [])
        s.setdefault("trigger_open", False)
        s.setdefault("pending_key", None)
        s.setdefault("last_stop_issue", 0)

        # 从已有停止通知恢复最后处理的期号。
        if not s.get("last_stop_issue"):
            old_issues = [
                int(r["issue"])
                for r in rounds.values()
                if isinstance(r, dict)
                and r.get("issue") is not None
                and r.get("stop_message_id") is not None
            ]

            if old_issues:
                s["last_stop_issue"] = max(old_issues)

        s["_state_valid"] = True

        log.info(
            "状态读取成功：当前第%s关；最后停止期号=%s",
            s["level"],
            s["last_stop_issue"],
        )

        return s

    except Exception as exc:
        s = fresh_state()
        s["_state_valid"] = False

        s["safety_events"].append(
            f"状态文件读取失败：{exc}"
        )

        log.exception("状态文件读取失败，禁止真实下注")

        return s


state = load_state()
lock = asyncio.Lock()


def save_state():
    if not state.get("_state_valid", True):
        log.error("状态无效，拒绝覆盖原状态文件")
        return

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    tmp = STATE_FILE.with_suffix(
        STATE_FILE.suffix + ".tmp"
    )

    data = {
        k: v
        for k, v in state.items()
        if not k.startswith("_")
    }

    with tmp.open("w", encoding="utf-8") as f:
        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
        )

        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, STATE_FILE)


def record_event(reason):
    log.error("异常记录：%s", reason)

    items = state.setdefault("safety_events", [])

    items.append({
        "time": int(time.time()),
        "reason": str(reason),
    })

    state["safety_events"] = items[-100:]

    save_state()


# ==================================================
# 4. Message parsing
# ==================================================

def parse_issue(text: str) -> Optional[int]:

    patterns = (
        r"期号\s*[:：]?\s*(\d+)",
        r"(?<![0-9A-Za-z])(\d{5,})\s*期",
    )

    for pattern in patterns:
        m = re.search(pattern, text)

        if m:
            return int(m.group(1))

    return None


def parse_stop(text: str) -> Optional[int]:

    patterns = (
        r"期号\s*[:：]?\s*(\d+)[\s\S]{0,80}?停止下注",
        r"(?<![0-9A-Za-z])(\d{5,})\s*期[\s\S]{0,80}?停止下注",
        r"停止下注[\s\S]{0,80}?期号\s*[:：]?\s*(\d+)",
        r"停止下注[\s\S]{0,80}?(\d{5,})\s*期",
    )

    for pattern in patterns:
        m = re.search(pattern, text)

        if m:
            return int(m.group(1))

    return None


def parse_pc28(text: str):

    m = re.search(
        r"(?:(?:📢\s*)?(?P<issue>\d+)\s*期|"
        r"期号\s*[:：]?\s*(?P<issue2>\d+))"
        r"[^\r\n]*?"
        r"(?P<a>\d)\s*\+\s*(?P<b>\d)\s*\+\s*(?P<c>\d)"
        r"\s*=\s*(?P<total>\d+)",
        text,
    )

    if not m:
        return None

    issue = int(
        m.group("issue") or m.group("issue2")
    )

    nums = [
        int(m.group("a")),
        int(m.group("b")),
        int(m.group("c")),
    ]

    total = int(m.group("total"))

    if sum(nums) != total:
        raise ValueError(
            f"开奖结果和值不一致：{nums}，文本和值={total}"
        )

    if "豹子" in text or "豹豹" in text:
        result_type = "大单"
    else:
        result_type = (
            ("大" if total >= 14 else "小")
            + ("双" if total % 2 == 0 else "单")
        )

    return {
        "issue": issue,
        "numbers": nums,
        "sum": total,
        "type": result_type,
    }


# ==================================================
# 5. Winner list recognition
# ==================================================

def own_winner_status(text: str):

    if WINNER_TITLE not in text:
        return "not_a_list"

    # 长消息可能被截断，不能直接判定本人未中奖。
    if len(text) >= 4080:
        return "uncertain"

    if USER_NAME in text:
        return "present"

    return "absent"


# ==================================================
# 6. Round records
# ==================================================

def new_round(issue=None):

    return {
        "issue": issue,

        "trigger_message_id": None,

        "bet_level": None,
        "bet_command": None,
        "bet_status": "not_sent",

        "send_message_id": None,

        "receipt_message_id": None,
        "receipt_text": None,

        "stop_message_id": None,

        "winner_message_id": None,
        "winner_text": None,

        "pc28": None,
        "pc28_message_id": None,

        "verified": False,
    }


def round_for(issue):

    key = str(issue)

    if key not in state["rounds"]:
        state["rounds"][key] = new_round(issue)

    return state["rounds"][key]


# ==================================================
# 7. Betting command
# ==================================================

def real_bet_command(level):

    a, b, amount = BET_LEVELS[level]

    return f"{a}{amount}{b}{amount}"


def command_bet_items(command):

    return [
        (m.group(1), int(m.group(2)))
        for m in re.finditer(
            r"(大单|小双|大双|小单)(\d+)",
            command,
        )
    ]


def receipt_matches_command(receipt_text, command):

    expected = command_bet_items(command)

    if len(expected) != 2:
        return False

    for bet_type, amount in expected:

        pattern = (
            re.escape(bet_type)
            + r"\s*[-−:]?\s*"
            + str(amount)
            + r"(?!\d)"
        )

        if not re.search(pattern, receipt_text):
            return False

    return True


def is_success_message(text):

    return any(
        word in text
        for word in SUCCESS_WORDS
    )


def is_failure_message(text):

    return any(
        word in text
        for word in FAILURE_WORDS
    )


# ==================================================
# 8. Match our own receipt
# ==================================================

def attach_own_receipt(message_id, text):

    if USER_NAME not in text:
        return False

    success = is_success_message(text)
    failure = is_failure_message(text)

    if not success and not failure:
        return False

    candidates = []

    for r in state["rounds"].values():

        if r.get("bet_status") not in (
            "sending",
            "sent",
            "send_uncertain",
        ):
            continue

        if r.get("receipt_message_id") is not None:
            continue

        if not receipt_matches_command(
            text,
            r.get("bet_command") or "",
        ):
            continue

        send_id = r.get("send_message_id")

        # 如果有发送消息ID，回执必须在发送之后。
        if send_id is not None and message_id <= send_id:
            continue

        candidates.append(r)

    if not candidates:

        log.warning(
            "收到本人回执，但找不到匹配的投注记录：消息ID=%s",
            message_id,
        )

        return True

    # 如果存在多次未确认尝试，优先匹配最近一次发送。
    candidates.sort(
        key=lambda r: r.get("send_message_id") or 0
    )

    r = candidates[-1]

    r["receipt_message_id"] = message_id
    r["receipt_text"] = text

    if failure:

        r["bet_status"] = "failed"

        log.warning(
            "本人投注失败：期号=%s；关数=%s；"
            "下一期继续使用当前关数尝试",
            r.get("issue"),
            r.get("bet_level"),
        )

        save_state()

        return True

    r["bet_status"] = "confirmed"

    log.info(
        "本人下注成功已确认：期号=%s；关数=%s",
        r.get("issue"),
        r.get("bet_level"),
    )

    save_state()

    return True


# ==================================================
# 9. Check whether a confirmed round is unsettled
# ==================================================

def has_confirmed_unsettled_round():

    for r in state["rounds"].values():

        if r.get("issue") is None:
            continue

        if r.get("verified"):
            continue

        # 只有本人成功的投注才阻止进入下一次尝试。
        if r.get("bet_status") == "confirmed":
            return r

    return None


# ==================================================
# 10. Trigger follow-betting
# ==================================================

async def trigger_bet(
    client,
    bet_entity,
    message_id,
    text,
):

    # 自己的回执不能触发自己的下一笔下注。
    if USER_NAME in text:
        return

    if not is_success_message(text):
        return

    # 本轮已经触发过，忽略同轮其他人的成功回执。
    if state.get("trigger_open"):

        log.info(
            "本轮已经触发过，忽略其他成功回执：消息ID=%s",
            message_id,
        )

        return

    if not AUTO_BET_ENABLED:

        log.warning("自动下注开关关闭")
        return

    if not state.get("_state_valid", True):

        log.error("状态文件无效，禁止真实下注")
        return

    if is_closing_time():

        log.warning(
            "台湾时间19:00至19:30封盘，本次不发送下注"
        )

        return

    # 如果本人上一笔已经成功，必须等开奖结算。
    confirmed_round = has_confirmed_unsettled_round()

    if confirmed_round:

        log.warning(
            "本人第%s期下注已成功，但尚未结算；"
            "暂不发送下一笔",
            confirmed_round.get("issue"),
        )

        return

    level = state["level"]
    command = real_bet_command(level)

    key = f"pending:{message_id}"

    r = new_round(None)

    r["trigger_message_id"] = message_id
    r["bet_level"] = level
    r["bet_command"] = command
    r["bet_status"] = "sending"

    state["rounds"][key] = r

    state["pending_key"] = key
    state["trigger_open"] = True

    save_state()

    log.warning(
        "检测到其他玩家成功回执，开始跟随下注："
        "当前第%s关；投注指令=%s",
        level,
        command,
    )

    # 发送前再次检查封盘。
    if is_closing_time():

        r["bet_status"] = "closed"

        state["trigger_open"] = False
        state["pending_key"] = None

        save_state()

        log.warning("发送前进入封盘时间，取消本次下注")

        return

    try:

        sent = await asyncio.wait_for(
            client.send_message(
                bet_entity,
                command,
            ),
            timeout=SEND_TIMEOUT_SECONDS,
        )

        r["send_message_id"] = (
            int(sent.id) if sent else None
        )

        r["bet_status"] = "sent"

        save_state()

        log.info(
            "自己的投注指令已发送：第%s关；消息ID=%s；"
            "等待本人成功回执",
            level,
            r["send_message_id"],
        )

    except Exception as exc:

        # 发送结果不确定，不能盲目重复发送。
        r["bet_status"] = "send_uncertain"

        save_state()

        record_event(
            f"发送结果不确定：{exc}；等待后续确认，不自动重发"
        )


# ==================================================
# 11. Associate stop notice with the current attempt
# ==================================================

def attach_stop(message_id, issue):

    last_issue = int(
        state.get("last_stop_issue", 0)
    )

    # 旧期或重复停止通知不能清除当前轮的触发锁。
    if issue <= last_issue:

        log.info(
            "忽略重复或旧期停止通知：期号=%s；"
            "最后已处理期号=%s",
            issue,
            last_issue,
        )

        return

    key = state.get("pending_key")

    pending = (
        state["rounds"].get(key)
        if key
        else None
    )

    target = round_for(issue)

    if pending and pending.get("issue") is None:

        copy_fields = (
            "trigger_message_id",
            "bet_level",
            "bet_command",
            "bet_status",
            "send_message_id",
            "receipt_message_id",
            "receipt_text",
        )

        for field in copy_fields:
            target[field] = pending.get(field)

        target["issue"] = issue
        target["stop_message_id"] = message_id

        if key in state["rounds"]:
            del state["rounds"][key]

        log.info(
            "停止通知已关联本次投注：期号=%s；"
            "本人投注状态=%s",
            issue,
            target.get("bet_status"),
        )

    else:

        target["stop_message_id"] = message_id

        log.warning(
            "识别到第%s期停止通知，但没有待关联投注",
            issue,
        )

    state["last_stop_issue"] = issue

    # 新期停止通知到达后，开放下一轮触发。
    state["trigger_open"] = False
    state["pending_key"] = None

    save_state()

    log.info(
        "新一轮触发已开放：下一条其他玩家成功回执可以触发"
    )


# ==================================================
# 12. Associate winner list
# ==================================================

def attach_winner_list(message_id, text):

    candidates = [
        r
        for r in state["rounds"].values()
        if r.get("issue") is not None
        and r.get("stop_message_id") is not None
        and r["stop_message_id"] < message_id
        and r.get("winner_message_id") is None
        and not r.get("verified")
    ]

    if not candidates:

        log.warning(
            "收到中奖名单，但没有可关联的停止下注期号"
        )

        return

    r = max(
        candidates,
        key=lambda x: x["stop_message_id"],
    )

    r["winner_message_id"] = message_id
    r["winner_text"] = text

    log.info(
        "中奖名单已关联：期号=%s；消息ID=%s",
        r["issue"],
        message_id,
    )

    if len(text) >= 4080:

        record_event(
            f"第{r['issue']}期名单可能被截断，暂不能判定输赢"
        )

    save_state()


# ==================================================
# 13. Settlement
# ==================================================

def verify_ready_rounds():

    if not state.get("_state_valid", True):
        return

    rounds = sorted(
        [
            r
            for r in state["rounds"].values()
            if r.get("issue") is not None
        ],
        key=lambda x: x["issue"],
    )

    for r in rounds:

        issue = str(r["issue"])

        if r.get("verified"):
            continue

        if issue in state["processed_issues"]:
            continue

        # 必须是本人明确成功的投注。
        if r.get("bet_status") != "confirmed":
            continue

        if r.get("stop_message_id") is None:
            continue

        if r.get("winner_message_id") is None:
            continue

        if r.get("pc28") is None:
            continue

        if r["pc28"].get("issue") != r["issue"]:

            record_event(
                f"第{issue}期PC28结果期号不一致"
            )

            continue

        status = own_winner_status(
            r.get("winner_text") or ""
        )

        if status not in ("present", "absent"):

            log.warning(
                "第%s期中奖名单不完整，不能结算",
                issue,
            )

            continue

        level = r.get("bet_level")

        if level not in BET_LEVELS:

            record_event(
                f"第{issue}期关数记录异常"
            )

            continue

        if status == "present":

            state["level"] = 1

            log.info(
                "第%s期结算：名单出现本人昵称；"
                "下一关重置为第1关",
                issue,
            )

        else:

            state["level"] = (
                1 if level == 11
                else level + 1
            )

            log.info(
                "第%s期结算：完整名单没有本人昵称；"
                "原第%s关未中；下一关=%s",
                issue,
                level,
                state["level"],
            )

        r["verified"] = True
        r["decision"] = status

        state["processed_issues"].append(issue)

        state["processed_issues"] = (
            state["processed_issues"][-5000:]
        )

        save_state()


# ==================================================
# 14. Telegram helpers
# ==================================================

async def latest_id(client, entity):

    messages = await client.get_messages(
        entity,
        limit=1,
    )

    return (
        int(messages[0].id)
        if messages
        else 0
    )


# ==================================================
# 15. Telegram connection
# ==================================================

async def run_session():

    if not SESSION:
        raise RuntimeError(
            "TELEGRAM_SESSION为空"
        )

    client = TelegramClient(
        StringSession(SESSION),
        API_ID,
        API_HASH,
    )

    try:

        await client.start()

        bet_entity = await client.get_entity(BET_CHAT)
        result_entity = await client.get_entity(RESULT_CHAT)

        current_bet_id, current_result_id = await asyncio.gather(
            latest_id(client, bet_entity),
            latest_id(client, result_entity),
        )

        old_bet_id = int(
            state.get("last_bet_chat_id", 0)
        )

        old_result_id = int(
            state.get("last_result_chat_id", 0)
        )

        if old_bet_id and current_bet_id > old_bet_id:

            log.warning(
                "重连期间投注群出现新消息：旧ID=%s；当前ID=%s；"
                "不会自动补发历史投注",
                old_bet_id,
                current_bet_id,
            )

        if old_result_id and current_result_id > old_result_id:

            log.warning(
                "重连期间开奖结果频道出现新消息：旧ID=%s；当前ID=%s",
                old_result_id,
                current_result_id,
            )

        state["last_bet_chat_id"] = current_bet_id
        state["last_result_chat_id"] = current_result_id

        save_state()

        log.info(
            "Telegram登录成功；投注群=%s；开奖结果频道=%s",
            BET_CHAT,
            RESULT_CHAT,
        )

        log.info(
            "自动下注=%s；当前第%s关；最后停止期号=%s",
            AUTO_BET_ENABLED,
            state["level"],
            state.get("last_stop_issue", 0),
        )

        log.info(
            "封盘时间：台湾时间每天19:00至19:30"
        )

        if not state.get("_state_valid", True):

            log.error(
                "状态文件无效：当前只监听，不发送真实投注"
            )

        # ------------------------------------------
        # Bet chat
        # ------------------------------------------

        async def on_bet(event):

            async with lock:

                try:

                    msg = event.message
                    text = msg.message or ""
                    mid = int(msg.id or 0)

                    state["last_bet_chat_id"] = max(
                        state.get("last_bet_chat_id", 0),
                        mid,
                    )

                    log.info(
                        "投注群消息：ID=%s；内容=%r",
                        mid,
                        text[:160],
                    )

                    # 1. 本人下注成功或失败回执。
                    if attach_own_receipt(mid, text):

                        verify_ready_rounds()
                        save_state()

                        return

                    # 2. 停止下注通知。
                    stop_issue = parse_stop(text)

                    if stop_issue is not None:

                        attach_stop(mid, stop_issue)

                        verify_ready_rounds()
                        save_state()

                        return

                    # 3. 中奖名单。
                    if WINNER_TITLE in text:

                        attach_winner_list(mid, text)

                        verify_ready_rounds()
                        save_state()

                        return

                    # 4. 失败消息不能触发跟随下注。
                    if is_failure_message(text):

                        log.info(
                            "检测到失败回执，不作为跟随触发"
                        )

                        return

                    # 5. 其他玩家成功回执触发自己的下注。
                    if is_success_message(text):

                        await trigger_bet(
                            client,
                            bet_entity,
                            mid,
                            text,
                        )

                    verify_ready_rounds()
                    save_state()

                except Exception:

                    log.exception(
                        "投注群消息处理异常，继续监听"
                    )

        # ------------------------------------------
        # Result channel
        # ------------------------------------------

        async def on_result(event):

            async with lock:

                try:

                    msg = event.message
                    text = msg.message or ""
                    mid = int(msg.id or 0)

                    state["last_result_chat_id"] = max(
                        state.get("last_result_chat_id", 0),
                        mid,
                    )

                    log.info(
                        "开奖结果消息：ID=%s；内容=%r",
                        mid,
                        text[:160],
                    )

                    try:

                        parsed = parse_pc28(text)

                    except Exception as exc:

                        record_event(
                            f"PC28解析异常：{exc}"
                        )

                        return

                    if parsed:

                        r = round_for(parsed["issue"])

                        if (
                            r.get("pc28")
                            and r["pc28"] != parsed
                        ):

                            record_event(
                                f"第{parsed['issue']}期出现不同开奖结果"
                            )

                            return

                        r["pc28"] = parsed
                        r["pc28_message_id"] = mid

                        log.info(
                            "识别开奖结果：期号=%s；和值=%s；类型=%s",
                            parsed["issue"],
                            parsed["sum"],
                            parsed["type"],
                        )

                        save_state()

                        verify_ready_rounds()

                    else:

                        log.info(
                            "这条消息不是可识别的PC28开奖结果"
                        )

                    save_state()

                except Exception:

                    log.exception(
                        "开奖结果处理异常，继续监听"
                    )

        client.add_event_handler(
            on_bet,
            events.NewMessage(chats=bet_entity),
        )

        client.add_event_handler(
            on_result,
            events.NewMessage(chats=result_entity),
        )

        log.info(
            "监听器注册完成，开始持续监听"
        )

        await client.run_until_disconnected()

    finally:

        await client.disconnect()


# ==================================================
# 16. Reconnect loop
# ==================================================

async def main():

    while True:

        try:

            await run_session()

            log.warning(
                "Telegram连接断开，%s秒后重新连接",
                RECONNECT_SECONDS,
            )

        except asyncio.CancelledError:

            raise

        except KeyboardInterrupt:

            raise

        except Exception:

            log.exception(
                "连接或监听异常，%s秒后自动重试",
                RECONNECT_SECONDS,
            )

        await asyncio.sleep(RECONNECT_SECONDS)


if __name__ == "__main__":

    try:

        asyncio.run(main())

    except KeyboardInterrupt:

        log.info("程序退出")
