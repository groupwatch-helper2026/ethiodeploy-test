








#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, List

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError

# ===================== 配置 =====================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TELEGRAM_SESSION = os.environ["TELEGRAM_SESSION"].strip()

BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")

# 安全默认：禁止真实下注
AUTO_BET_ENABLED = os.getenv("AUTO_BET_ENABLED", "false").lower() == "true"
TEST_MODE = os.getenv("TEST_MODE", "true").lower() == "true"

BET_COMMAND_PREFIX = os.getenv("BET_COMMAND_PREFIX", "#")
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "3000"))
STATE_FILE = Path(os.getenv("STATE_FILE", "/tmp/pc28_state/state.json"))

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
BANKER_TITLE = "庄家本局输赢与余额汇总"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger("pc28-monitor")


# ===================== 状态管理 =====================

def fresh_state():
    return {
        "level": 1,
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "processed_issues": [],
        "rounds": {},
        "pending_bet": None,
        "paused": False,
        "pause_reason": "",
        "started_at": int(time.time()),
    }


def load_state():
    try:
        if STATE_FILE.exists():
            data = json.loads(STATE_FILE.read_text("utf-8"))
            s = fresh_state()
            s.update(data)

            if not isinstance(s["level"], int) or s["level"] not in BET_LEVELS:
                raise ValueError("关数无效")

            return s

    except Exception as e:
        log.exception("状态文件读取失败")
        s = fresh_state()
        s["paused"] = True
        s["pause_reason"] = f"状态文件异常：{e}"
        return s

    return fresh_state()


state = load_state()


def save_state():
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )
        tmp.replace(STATE_FILE)
    except Exception as e:
        log.exception("状态保存失败")
        state["paused"] = True
        state["pause_reason"] = f"状态保存失败：{e}"


def pause(reason):
    state["paused"] = True
    state["pause_reason"] = reason
    save_state()
    log.error("程序暂停：%s", reason)


# ===================== 消息解析 =====================

HASH_RE = re.compile(
    r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])"
)

STOP_RE = re.compile(
    r"(?:🚫\s*)?期号\s*[:：]?\s*(\d+)\s*停止下注"
)

PC28_PATTERNS = (
    re.compile(
        r"(?:📢\s*)?(?P<issue>\d+)\s*期\s*"
        r"(?P<a>\d)\s*\+\s*(?P<b>\d)\s*\+\s*(?P<c>\d)"
        r"\s*=\s*(?P<total>\d+)\s*(?P<label>[^\r\n]*)"
    ),
    re.compile(
        r"(?:📢\s*)?期号\s*[:：]?\s*(?P<issue>\d+)[^\r\n]*?"
        r"(?P<a>\d)\s*\+\s*(?P<b>\d)\s*\+\s*(?P<c>\d)"
        r"\s*=\s*(?P<total>\d+)\s*(?P<label>[^\r\n]*)"
    ),
)

ODDS_ISSUE_RE = re.compile(r"期号\s*[:：]?\s*(\d+)")

TYPE_WORDS = ("大单", "小双", "大双", "小单")


def normalize_type(text):
    text = text.replace(" ", "")

    if "豹子" in text or "豹豹" in text:
        return "大单"

    for t in TYPE_WORDS:
        if t in text:
            return t

    return None


def parse_stop(text):
    m = STOP_RE.search(text)
    return int(m.group(1)) if m else None


def parse_pc28(text):
    match = None

    for pattern in PC28_PATTERNS:
        match = pattern.search(text)
        if match:
            break

    if not match:
        return None

    issue = int(match.group("issue"))
    nums = [
        int(match.group("a")),
        int(match.group("b")),
        int(match.group("c"))
    ]
    total = int(match.group("total"))
    label = (match.group("label") or "").strip()

    if sum(nums) != total:
        raise ValueError(
            f"PC28和值不一致：{nums} != {total}"
        )

    # 用户明确规则：豹子、豹豹一律大单
    leopard = "豹子" in text or "豹豹" in text

    if leopard:
        category = "大单"
    else:
        category = (
            ("大" if total >= 14 else "小")
            + ("双" if total % 2 == 0 else "单")
        )

    declared = normalize_type(label)

    if declared and declared != category and not leopard:
        raise ValueError(
            f"PC28文字类型与和值矛盾：{declared} != {category}"
        )

    return {
        "issue": issue,
        "numbers": nums,
        "sum": total,
        "type": category,
        "raw_label": label,
        "leopard_override": leopard,
    }


def extract_hash(text):
    hashes = HASH_RE.findall(text)

    if len(set(hashes)) == 1 and hashes:
        return hashes[0].lower()

    return None


def is_winner_message(text):
    return WINNER_TITLE in text


def is_banker_message(text):
    return BANKER_TITLE in text


def parse_own_winner(text):
    if not is_winner_message(text):
        return "uncertain", None

    own_lines = [
        line for line in text.splitlines()
        if USER_NAME in line
    ]

    if not own_lines:
        return "absent", None

    found = set()

    for line in own_lines:
        for t in TYPE_WORDS:
            if t in line:
                found.add(t)

        if "豹子" in line or "豹豹" in line:
            found.add("大单")

    if len(found) == 1:
        return "present", next(iter(found))

    return "uncertain", None


def parse_odds(text):
    m = ODDS_ISSUE_RE.search(text)

    if not m:
        return None

    return int(m.group(1))


# ===================== Telegram 消息读取 =====================

@dataclass
class Msg:
    id: int
    date: float
    text: str


async def get_messages(client, entity, limit):
    messages = []

    async for m in client.iter_messages(
        entity,
        limit=limit,
        reverse=True
    ):
        if m.id and m.message:
            messages.append(
                Msg(
                    m.id,
                    m.date.timestamp(),
                    m.message
                )
            )

    return messages


# ===================== 整期核验 =====================

def pair_rounds(bet_msgs: List[Msg], result_msgs: List[Msg]):
    stops = []

    for msg in bet_msgs:
        issue = parse_stop(msg.text)

        if issue is not None:
            stops.append((msg, issue))

    stops.sort(key=lambda x: x[0].id)

    pc_results = {}

    for msg in result_msgs:
        try:
            result = parse_pc28(msg.text)

            if result:
                issue = result["issue"]

                if issue in pc_results:
                    old = pc_results[issue]["data"]

                    if old != result:
                        raise ValueError(
                            f"同一期出现冲突PC28结果：{issue}"
                        )

                pc_results[issue] = {
                    "data": result,
                    "msg": msg
                }

            elif any(x in msg.text for x in ("+", "豹子", "豹豹")):
                log.warning(
                    "PC28消息无法解析：消息ID=%s 原文=%r",
                    msg.id,
                    msg.text
                )

        except ValueError:
            raise

    completed = []

    for i, (stop_msg, issue) in enumerate(stops):
        start_id = stop_msg.id

        end_id = (
            stops[i + 1][0].id
            if i + 1 < len(stops)
            else None
        )

        window = [
            m for m in bet_msgs
            if m.id > start_id
            and (end_id is None or m.id < end_id)
        ]

        winners = [
            m for m in window
            if is_winner_message(m.text)
        ]

        bankers = [
            m for m in window
            if is_banker_message(m.text)
        ]

        if len(winners) != 1 or len(bankers) != 1:
            continue

        winner_hash = extract_hash(winners[0].text)
        banker_hash = extract_hash(bankers[0].text)

        if (
            not winner_hash
            or not banker_hash
            or winner_hash != banker_hash
        ):
            continue

        if issue not in pc_results:
            continue

        own_status, own_type = parse_own_winner(
            winners[0].text
        )

        if own_status == "uncertain":
            continue

        completed.append({
            "issue": issue,
            "stop_message_id": stop_msg.id,
            "winner_message_id": winners[0].id,
            "banker_message_id": bankers[0].id,
            "hash": winner_hash,
            "pc28": pc_results[issue]["data"],
            "pc28_message_id": pc_results[issue]["msg"].id,
            "own_status": own_status,
            "own_type": own_type,
        })

    return completed


def apply_verified_round(round_data):
    issue = str(round_data["issue"])

    if issue in state["processed_issues"]:
        return

    if state["paused"]:
        return

    if round_data["own_status"] == "present":
        bet_types = BET_LEVELS[state["level"]][:2]

        if round_data["own_type"] in bet_types:
            log.info(
                "%s期：本人命中第%s关，重置第1关",
                issue,
                state["level"]
            )
            state["level"] = 1
        else:
            pause(
                f"{issue}期本人中奖类型与当前关投注类型矛盾"
            )
            return

    elif round_data["own_status"] == "absent":
        state["level"] = (
            1 if state["level"] == 11
            else state["level"] + 1
        )

        log.info(
            "%s期：完整名单没有本人名字，进入第%s关",
            issue,
            state["level"]
        )

    else:
        pause(f"{issue}期本人中奖状态不明确")
        return

    state["processed_issues"].append(issue)
    state["rounds"][issue] = round_data
    state["processed_issues"] = state["processed_issues"][-5000:]

    save_state()


# ===================== 投注指令 =====================

def build_bet_command(level):
    a, b, amount = BET_LEVELS[level]

    return (
        f"{BET_COMMAND_PREFIX} "
        f"{a}{amount} {b}{amount}"
    )


async def send_bet(client, odds_issue):
    if state["paused"]:
        log.warning("程序已暂停，不发送投注")
        return

    if state["pending_bet"]:
        log.warning("存在未确认投注，禁止重复发送")
        return

    level = state["level"]
    command = build_bet_command(level)

    record = {
        "odds_issue": odds_issue,
        "level": level,
        "command": command,
        "created_at": time.time(),
        "status": "prepared",
        "outgoing_message_id": None,
        "acknowledged": False,
    }

    state["pending_bet"] = record
    save_state()

    if TEST_MODE or not AUTO_BET_ENABLED:
        log.info(
            "[测试/只读] 本应发送：%s；期号=%s；第%s关",
            command,
            odds_issue,
            level
        )

        state["pending_bet"]["status"] = "test_only"
        save_state()
        return

    try:
        sent = await client.send_message(
            BET_CHAT,
            command
        )

        state["pending_bet"]["status"] = "sent_waiting_ack"
        state["pending_bet"]["outgoing_message_id"] = sent.id

        save_state()

        log.warning("投注指令已发送，等待机器人回执")

    except FloodWaitError as e:
        state["pending_bet"]["status"] = "send_uncertain"
        save_state()

        pause(
            f"Telegram FloodWait {e.seconds}s，发送状态需人工核对"
        )

    except Exception as e:
        state["pending_bet"]["status"] = "send_uncertain"
        save_state()

        pause(f"投注发送状态不确定：{e}")


def looks_like_success(text):
    return (
        "下注成功" in text
        or "投注成功" in text
    )


async def handle_ack(event):
    pending = state.get("pending_bet")

    if (
        not pending
        or pending.get("status") != "sent_waiting_ack"
    ):
        return

    text = event.raw_text or ""

    if not looks_like_success(text):
        return

    if USER_NAME not in text:
        return

    issue = str(pending["odds_issue"])

    if issue not in text:
        log.warning("成功回执没有明确匹配投注期号，暂不确认")
        return

    pending["acknowledged"] = True
    pending["status"] = "acknowledged"
    pending["ack_message_id"] = event.id

    save_state()

    log.info("收到包含本人名称及期号的成功回执")


# ===================== 主程序 =====================

async def main():
    log.info("程序启动，正在检查 Telegram Session")

    if not TELEGRAM_SESSION:
        raise RuntimeError("TELEGRAM_SESSION 为空")

    # 关键修复：使用 StringSession 读取长字符串
    client = TelegramClient(
        StringSession(TELEGRAM_SESSION),
        API_ID,
        API_HASH
    )

    log.info("Telegram Session 初始化完成，正在连接")

    await client.start()

    log.info("Telegram 登录连接成功")

    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)

    log.info(
        "监控启动：投注群=%s，开奖结果频道=%s",
        BET_CHAT,
        RESULT_CHAT
    )

    log.info(
        "AUTO_BET_ENABLED=%s TEST_MODE=%s 当前关数=%s",
        AUTO_BET_ENABLED,
        TEST_MODE,
        state["level"]
    )

    # 历史读取只读，不发送投注
    try:
        bet_hist, result_hist = await asyncio.gather(
            get_messages(client, bet_entity, HISTORY_LIMIT),
            get_messages(client, result_entity, HISTORY_LIMIT)
        )

        rounds = pair_rounds(bet_hist, result_hist)

        log.info(
            "历史扫描：投注群消息=%s，开奖结果消息=%s，可核验期数=%s",
            len(bet_hist),
            len(result_hist),
            len(rounds)
        )

        # 不允许跳过缺失的数字期号
        rounds.sort(key=lambda x: x["issue"])

        if rounds:
            previous_issue = None

            for rd in rounds:
                current_issue = rd["issue"]

                if previous_issue is not None:
                    if current_issue != previous_issue + 1:
                        pause(
                            f"历史期号不连续："
                            f"{previous_issue}之后缺少"
                            f"{previous_issue + 1}，"
                            f"发现{current_issue}，停止历史推进"
                        )
                        break

                apply_verified_round(rd)

                if state["paused"]:
                    break

                previous_issue = current_issue

        else:
            log.warning("没有找到可完整核验的历史期")

    except Exception as e:
        pause(f"历史核验异常：{e}")

    @client.on(events.NewMessage(chats=bet_entity))
    async def on_bet_message(event):
        text = event.raw_text or ""

        state["last_bet_chat_id"] = max(
            state["last_bet_chat_id"],
            event.id or 0
        )
        save_state()

        odds_issue = parse_odds(text)

        if odds_issue and (
            "赔率" in text or "封盘时间" in text
        ):
            await send_bet(client, odds_issue)

        try:
            bh, rh = await asyncio.gather(
                get_messages(
                    client,
                    bet_entity,
                    min(HISTORY_LIMIT, 1000)
                ),
                get_messages(
                    client,
                    result_entity,
                    min(HISTORY_LIMIT, 1000)
                )
            )

            rounds = pair_rounds(bh, rh)

            for rd in sorted(rounds, key=lambda x: x["issue"]):
                apply_verified_round(rd)

                if state["paused"]:
                    break

        except Exception as e:
            pause(f"实时整期核验异常：{e}")

    @client.on(events.NewMessage(chats=result_entity))
    async def on_result_message(event):
        state["last_result_chat_id"] = max(
            state["last_result_chat_id"],
            event.id or 0
        )
        save_state()

        try:
            bh, rh = await asyncio.gather(
                get_messages(
                    client,
                    bet_entity,
                    min(HISTORY_LIMIT, 1000)
                ),
                get_messages(
                    client,
                    result_entity,
                    min(HISTORY_LIMIT, 1000)
                )
            )

            rounds = pair_rounds(bh, rh)

            for rd in sorted(rounds, key=lambda x: x["issue"]):
                apply_verified_round(rd)

                if state["paused"]:
                    break

        except Exception as e:
            pause(f"开奖结果核验异常：{e}")

    @client.on(events.NewMessage(chats=bet_entity))
    async def on_possible_ack(event):
        await handle_ack(event)

    log.info("消息监听器已注册，等待 Telegram 新消息")

    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("程序收到退出信号")
    except Exception:
        log.exception("程序启动或运行失败")
        raise




