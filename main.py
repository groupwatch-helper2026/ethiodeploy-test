
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""PC28 11-level Telegram monitor: retry only after explicit own failure."""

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

# 原来的11关金额和投注类型，不作修改。
BET_LEVELS = {
    1: ("大单", "小双", 215),
    2: ("大双", "小单", 543),
    3: ("大单", "小双", 869),
    4: ("大双", "小单", 2195),
    5: ("大单", "小双", 3510),
    6: ("大双", "小单", 8867),
    7: ("大单", "小双", 14180),
    8: ("大双", "小单", 35823),
    9: ("大双", "小单", 57286),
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
    "已封盘",
)

CLOSED_WORDS = ("已封盘", "已经封盘", "封盘")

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
        "version": 10,
        "level": 1,
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "rounds": {},
        "processed_issues": [],
        "processed_trigger_ids": [],
        "last_stop_issue": 0,
        "triggered_since_stop": False,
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

        s["version"] = 10
        s["level"] = level
        s["rounds"] = rounds

        s.setdefault("processed_issues", [])
        s.setdefault("processed_trigger_ids", [])
        s.setdefault("safety_events", [])
        s.setdefault("last_stop_issue", 0)

        if not isinstance(s["processed_issues"], list):
            raise ValueError("processed_issues数据无效")

        if not isinstance(s["processed_trigger_ids"], list):
            raise ValueError("processed_trigger_ids数据无效")

        if not isinstance(s.get("triggered_since_stop"), bool):
            raise ValueError("triggered_since_stop数据无效")

        # 旧状态中若存在未完成投注尝试，保守地保持锁定。
        pending = any(
            isinstance(r, dict)
            and r.get("bet_status") in (
                "sending", "sent", "send_uncertain"
            )
            for r in rounds.values()
        )

        if pending:
            s["triggered_since_stop"] = True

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
            "状态读取成功：当前第%s关；最后停止期号=%s；触发锁=%s",
            s["level"],
            s["last_stop_issue"],
            s["triggered_since_stop"],
        )

        return s

    except Exception as exc:
        s = fresh_state()
        s["_state_valid"] = False
        s["safety_events"].append(f"状态文件读取失败：{exc}")

        log.exception("状态文件读取失败，禁止真实下注")
        return s


state = load_state()
lock = asyncio.Lock()


def save_state():
    if not state.get("_state_valid", True):
        log.error("状态无效，拒绝覆盖原状态文件")
        return False

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")

    data = {
        k: v
        for k, v in state.items()
        if not k.startswith("_")
    }

    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, STATE_FILE)
    return True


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

    issue = int(m.group("issue") or m.group("issue2"))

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

    if len(text) >= 4080:
        return "uncertain"

    if USER_NAME in text:
        return "present"

    body = text.split(WINNER_TITLE, 1)[1]

    body = re.sub(
        r"期号\s*[:：]?\s*[^\s\n]+",
        "",
        body,
    )

    body = body.strip()

    empty_words = (
        "暂无中奖用户",
        "没有中奖用户",
        "无人中奖",
        "本期无人中奖",
        "无中奖用户",
        "暂无获奖用户",
    )

    if any(word in body for word in empty_words):
        return "absent"

    if not body:
        return "uncertain"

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


def has_pending_attempt():
    return any(
        r.get("bet_status") in (
            "sending", "sent", "send_uncertain"
        )
        and r.get("receipt_message_id") is None
        for r in state["rounds"].values()
        if isinstance(r, dict)
    )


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
    return any(word in text for word in SUCCESS_WORDS)


def is_failure_message(text):
    return any(word in text for word in FAILURE_WORDS)


def is_closed_message(text):
    return any(word in text for word in CLOSED_WORDS)


# ==================================================
# 8. Match our own receipt
# ==================================================

def attach_own_receipt(message_id, text):
    # 必须能确认是本人，不认其他玩家的回执。
    if USER_NAME not in text:
        return False

    success = is_success_message(text)
    failure = is_failure_message(text)

    if not success and not failure:
        return False

    candidates = []

    for r in state["rounds"].values():
        if r.get("bet_status") not in (
            "sending", "sent", "send_uncertain"
        ):
            continue

        if r.get("receipt_message_id") is not None:
            continue

        send_id = r.get("send_message_id")
        trigger_id = r.get("trigger_message_id")

        boundary_id = send_id if send_id is not None else trigger_id

        if boundary_id is not None and message_id <= boundary_id:
            continue

        # 成功回执必须核对两项投注类型和金额。
        if success and not receipt_matches_command(
            text,
            r.get("bet_command") or "",
        ):
            continue

        # 明确的本人失败/封盘回执，按最近一笔待确认尝试匹配。
        candidates.append(r)

    if not candidates:
        log.warning(
            "收到本人回执，但找不到匹配的待确认投注：消息ID=%s",
            message_id,
        )
        return True

    candidates.sort(
        key=lambda r: (
            r.get("send_message_id")
            or r.get("trigger_message_id")
            or 0
        )
    )

    r = candidates[-1]

    r["receipt_message_id"] = message_id
    r["receipt_text"] = text

    if failure:
        if is_closed_message(text):
            r["bet_status"] = "closed"
            log.warning(
                "本人投注被告知已封盘：这笔不算成功，"
                "允许下一条其他玩家成功回执再次触发"
            )
        else:
            r["bet_status"] = "failed"
            log.warning(
                "本人投注失败：这笔不算成功，"
                "允许下一条其他玩家成功回执再次触发"
            )

        # 明确失败/封盘后，才释放触发锁。
        # 发送结果不确定时绝不自动释放。
        if not has_pending_attempt():
            state["triggered_since_stop"] = False

        save_state()
        return True

    r["bet_status"] = "confirmed"

    # 本人成功后保持锁定，等待本期结算。
    state["triggered_since_stop"] = True

    log.info(
        "本人下注成功已确认：期号=%s；关数=%s；"
        "本期不再发送投注",
        r.get("issue"),
        r.get("bet_level"),
    )

    save_state()
    return True


# ==================================================
# 9. Check confirmed unsettled round
# ==================================================

def has_confirmed_unsettled_round():
    for r in state["rounds"].values():
        if r.get("issue") is None:
            continue

        if r.get("verified"):
            continue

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
    if USER_NAME in text:
        return

    if not is_success_message(text):
        return

    processed = state.setdefault(
        "processed_trigger_ids",
        [],
    )

    if message_id in processed:
        return

    processed.append(message_id)
    state["processed_trigger_ids"] = processed[-5000:]

    if not AUTO_BET_ENABLED:
        log.warning("自动下注开关关闭")
        save_state()
        return

    if not state.get("_state_valid", True):
        log.error("状态文件无效，禁止真实下注")
        return

    if is_closing_time():
        log.warning(
            "台湾时间19:00至19:30封盘，本次不发送下注"
        )
        save_state()
        return

    # 本人已经成功但尚未结算，不允许再下注。
    confirmed_round = has_confirmed_unsettled_round()

    if confirmed_round:
        log.warning(
            "本人第%s期下注已成功但尚未结算，忽略后续触发",
            confirmed_round.get("issue"),
        )
        save_state()
        return

    # 上一次发送仍没有明确回执，结果不确定，不能盲目重发。
    if has_pending_attempt():
        log.warning(
            "上一笔投注尚无明确成功/失败回执，"
            "结果不确定；暂不重复发送"
        )
        save_state()
        return

    # 已经成功触发且未收到明确失败/封盘，不再重复发送。
    if state.get("triggered_since_stop", False):
        log.warning(
            "本期触发锁仍然开启，忽略其他玩家后续成功回执"
        )
        save_state()
        return

    level = state["level"]
    command = real_bet_command(level)

    # 发送前先锁定并保存，防止重启造成重复发送。
    state["triggered_since_stop"] = True

    r = new_round(None)

    r["trigger_message_id"] = message_id
    r["bet_level"] = level
    r["bet_command"] = command
    r["bet_status"] = "sending"

    key = f"attempt:{message_id}"
    state["rounds"][key] = r

    if not save_state():
        log.error("触发锁保存失败，取消发送")
        return

    log.warning(
        "开始本次跟单尝试：第%s关；指令=%s；触发消息ID=%s",
        level,
        command,
        message_id,
    )

    if is_closing_time():
        r["bet_status"] = "closed"
        state["triggered_since_stop"] = False
        save_state()

        log.warning("发送前进入封盘时间，本次取消")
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
            "投注指令已发送：第%s关；消息ID=%s；"
            "等待本人明确成功或失败回执",
            level,
            r["send_message_id"],
        )

    except Exception as exc:
        # 发送异常不代表没有发送成功。
        # 必须保持锁定，防止重复投注。
        r["bet_status"] = "send_uncertain"
        save_state()

        record_event(
            f"发送结果不确定：{exc}；"
            "保持锁定，等待人工核对，禁止自动重发"
        )


# ==================================================
# 11. Associate stop notice
# ==================================================

def attach_stop(message_id, issue):
    last_issue = int(state.get("last_stop_issue", 0))

    if issue <= last_issue:
        log.info(
            "忽略重复或旧期停止通知：期号=%s；最后处理期号=%s",
            issue,
            last_issue,
        )
        return

    target = round_for(issue)
    target["stop_message_id"] = message_id

    attached = 0

    for key, r in list(state["rounds"].items()):
        if key == str(issue):
            continue

        if r.get("issue") is not None:
            continue

        trigger_id = r.get("trigger_message_id")

        if trigger_id is None or trigger_id >= message_id:
            continue

        r["issue"] = issue
        r["stop_message_id"] = message_id

        attempt_key = f"{issue}:attempt:{trigger_id}"
        state["rounds"][attempt_key] = r

        del state["rounds"][key]
        attached += 1

    state["last_stop_issue"] = issue

    # 新停止通知开启新的触发窗口。
    # 但若上一笔仍无明确回执，必须继续锁定。
    state["triggered_since_stop"] = has_pending_attempt()

    save_state()

    log.info(
        "停止通知已处理：期号=%s；关联投注尝试=%s；当前触发锁=%s",
        issue,
        attached,
        state["triggered_since_stop"],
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

    issue = r["issue"]

    for item in state["rounds"].values():
        if item.get("issue") != issue:
            continue

        item["winner_message_id"] = message_id
        item["winner_text"] = text

    log.info(
        "中奖名单已关联：期号=%s；消息ID=%s",
        issue,
        message_id,
    )

    status = own_winner_status(text)

    if status == "uncertain":
        record_event(
            f"第{issue}期名单不完整或无法确认，暂不能判定输赢"
        )

    save_state()


# ==================================================
# 13. Settlement: original 11-level progression
# ==================================================

def verify_ready_rounds():
    if not state.get("_state_valid", True):
        return

    issues = sorted({
        int(r["issue"])
        for r in state["rounds"].values()
        if r.get("issue") is not None
    })

    for issue_number in issues:
        issue = str(issue_number)

        if issue in state["processed_issues"]:
            continue

        issue_rounds = [
            r
            for r in state["rounds"].values()
            if r.get("issue") == issue_number
        ]

        if not issue_rounds:
            continue

        confirmed = [
            r
            for r in issue_rounds
            if r.get("bet_status") == "confirmed"
            and r.get("receipt_message_id") is not None
        ]

        if not confirmed:
            continue

        if not any(
            r.get("stop_message_id") is not None
            for r in issue_rounds
        ):
            continue

        winner_messages = [
            r
            for r in issue_rounds
            if r.get("winner_message_id") is not None
            and r.get("winner_text")
        ]

        if not winner_messages:
            continue

        winner_text = winner_messages[-1]["winner_text"]
        status = own_winner_status(winner_text)

        if status not in ("present", "absent"):
            log.warning(
                "第%s期中奖名单不完整或无法确认，暂不结算",
                issue,
            )
            continue

        confirmed.sort(
            key=lambda r: r.get("send_message_id") or 0
        )

        winning_bet = confirmed[-1]
        level = winning_bet.get("bet_level")

        if level not in BET_LEVELS:
            record_event(
                f"第{issue}期关数记录异常，不能结算"
            )
            continue

        if status == "present":
            state["level"] = 1
            decision = "present"

            log.info(
                "第%s期中奖：名单出现本人昵称；下一关重置为第1关",
                issue,
            )
        else:
            state["level"] = (
                1 if level == 11 else level + 1
            )
            decision = "absent"

            log.info(
                "第%s期未中：第%s关；下一关=%s",
                issue,
                level,
                state["level"],
            )

        for r in issue_rounds:
            r["verified"] = True
            r["decision"] = decision

        state["processed_issues"].append(issue)
        state["processed_issues"] = state["processed_issues"][-5000:]

        save_state()


# ==================================================
# 14. Telegram helpers
# ==================================================

async def latest_id(client, entity):
    messages = await client.get_messages(entity, limit=1)

    return int(messages[0].id) if messages else 0


# ==================================================
# 15. Telegram connection
# ==================================================

async def run_session():
    if not SESSION:
        raise RuntimeError("TELEGRAM_SESSION为空")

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

        old_bet_id = int(state.get("last_bet_chat_id", 0))
        old_result_id = int(state.get("last_result_chat_id", 0))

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

        log.info("封盘时间：台湾时间每天19:00至19:30")

        if not state.get("_state_valid", True):
            log.error("状态文件无效：当前只监听，不发送真实投注")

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

                    # 1. 本人成功、失败或已封盘回执。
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

                    # 4. 其他玩家失败不触发。
                    if is_failure_message(text):
                        log.info("检测到失败消息，不作为跟单触发")
                        return

                    # 5. 其他玩家成功回执触发跟单。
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
                    log.exception("投注群消息处理异常，继续监听")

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
                        record_event(f"PC28解析异常：{exc}")
                        return

                    if parsed:
                        r = round_for(parsed["issue"])

                        if r.get("pc28") and r["pc28"] != parsed:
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
                    log.exception("开奖结果处理异常，继续监听")

        client.add_event_handler(
            on_bet,
            events.NewMessage(chats=bet_entity),
        )

        client.add_event_handler(
            on_result,
            events.NewMessage(chats=result_entity),
        )

        log.info("监听器注册完成，开始持续监听")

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
