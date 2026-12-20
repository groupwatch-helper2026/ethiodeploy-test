








#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram PC28 11-level monitor.
SAFE DEFAULT: AUTO_BET_ENABLED=false. Do not enable real betting until the
message formats and account permissions have been validated in read-only mode.

Chats:
  BET_CHAT = fgyl20
  RESULT_CHAT = @pc28

Round verification:
  * stop-betting numeric issue must equal PC28 numeric issue
  * winner-list and banker-summary 32-hex hashes must match
  * winner/banker pair is associated to a stop notice only inside the
    interval from that stop notice to the next stop notice in BET_CHAT
  * ambiguous/missing/incomplete evidence => pause; never guess
  * only the configured user's own name/type is used
  * empty complete winner list => user absent (loss)
  * "豹子"/"豹豹" PC28 result => 大单
  * no historical backfill message can trigger a bet
"""
import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional, List, Dict, Tuple

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError

# ------------------------- configuration -------------------------

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TELEGRAM_SESSION = os.environ["TELEGRAM_SESSION"]

BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")

# Deliberately OFF. Set true only after reviewing read-only logs.
AUTO_BET_ENABLED = os.getenv("AUTO_BET_ENABLED", "false").lower() == "true"
TEST_MODE = os.getenv("TEST_MODE", "true").lower() == "true"
BET_COMMAND_PREFIX = os.getenv("BET_COMMAND_PREFIX", "#")
ACK_TIMEOUT_SECONDS = int(os.getenv("ACK_TIMEOUT_SECONDS", "35"))
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "3000"))
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))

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

# ------------------------- state -------------------------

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
    if not STATE_FILE.exists():
        return fresh_state()
    try:
        data = json.loads(STATE_FILE.read_text("utf-8"))
        s = fresh_state()
        s.update(data)
        if not isinstance(s.get("level"), int) or s["level"] not in BET_LEVELS:
            raise ValueError("invalid level")
        return s
    except Exception as e:
        log.error("状态文件读取失败，进入暂停保护：%s", e)
        s = fresh_state()
        s["paused"] = True
        s["pause_reason"] = "状态文件损坏或不兼容，禁止下注"
        return s

state = load_state()

def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE_FILE)

def pause(reason):
    state["paused"] = True
    state["pause_reason"] = reason
    save_state()
    log.error("程序暂停：%s", reason)

# ------------------------- parsers -------------------------

HASH_RE = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
STOP_RE = re.compile(r"(?:🚫\s*)?期号\s*[:：]?\s*(\d+)\s*停止下注")
# PC28 result formats vary slightly between posts. Accept both "3520776期"
# and "期号: 3520776", tolerate spaces/emoji around separators, and capture
# the result label without requiring it to be a single uninterrupted token.
PC28_PATTERNS = (
    re.compile(r"(?:📢\s*)?(?P<issue>\d+)\s*期\s*(?P<a>\d)\s*\+\s*(?P<b>\d)\s*\+\s*(?P<c>\d)\s*=\s*(?P<total>\d+)\s*(?P<label>[^\r\n]*)"),
    re.compile(r"(?:📢\s*)?期号\s*[:：]?\s*(?P<issue>\d+)[^\r\n]*?(?P<a>\d)\s*\+\s*(?P<b>\d)\s*\+\s*(?P<c>\d)\s*=\s*(?P<total>\d+)\s*(?P<label>[^\r\n]*)"),
)

ODDS_ISSUE_RE = re.compile(r"期号\s*[:：]?\s*(\d+)")
TYPE_WORDS = ("大单", "小双", "大双", "小单")

def normalize_type(s: str) -> Optional[str]:
    s = s.replace(" ", "")
    if "豹子" in s or "豹豹" in s:
        return "大单"
    for t in TYPE_WORDS:
        if t in s:
            return t
    return None

def parse_stop(text: str):
    m = STOP_RE.search(text)
    return int(m.group(1)) if m else None

def parse_pc28(text: str):
    m = None
    for pattern in PC28_PATTERNS:
        m = pattern.search(text)
        if m:
            break
    if not m:
        return None

    issue = m.group("issue")
    nums = [int(m.group("a")), int(m.group("b")), int(m.group("c"))]
    total = int(m.group("total"))
    label = (m.group("label") or "").strip()

    if sum(nums) != total:
        raise ValueError(f"PC28和值不一致：{nums} != {total}")

    # User's explicit rule: any leopard wording is always 大单.
    if "豹子" in label or "豹豹" in label or "豹子" in text or "豹豹" in text:
        category = "大单"
    else:
        category = ("大" if total >= 14 else "小") + ("双" if total % 2 == 0 else "单")

    declared = normalize_type(label)
    # A leopard label is a special override, not a contradictory ordinary label.
    if declared and declared != category:
        raise ValueError(f"PC28文字类型与和值矛盾：{declared} != {category}；原文={text!r}")
    return {"issue": int(issue), "numbers": nums, "sum": total, "type": category,
            "raw_label": label, "leopard_override": ("豹子" in label or "豹豹" in label or "豹子" in text or "豹豹" in text)}

def extract_hash(text: str):
    hashes = HASH_RE.findall(text)
    return hashes[0].lower() if len(set(hashes)) == 1 and hashes else None

def is_winner_message(text: str):
    return WINNER_TITLE in text

def is_banker_message(text: str):
    return BANKER_TITLE in text

def parse_own_winner(text: str):
    """
    Returns:
      ("present", type) when own name and one type are confidently on same line
      ("absent", None) when a complete titled roster has no own-name occurrence
      ("uncertain", None) when own name appears but type cannot be identified
    """
    if not is_winner_message(text):
        return ("uncertain", None)
    own_lines = [ln for ln in text.splitlines() if USER_NAME in ln]
    if not own_lines:
        return ("absent", None)
    found = set()
    for line in own_lines:
        # Do not infer from another player's line; only this own-name line.
        for t in TYPE_WORDS:
            if t in line:
                found.add(t)
        if "豹子" in line or "豹豹" in line:
            found.add("大单")
    if len(found) == 1:
        return ("present", next(iter(found)))
    return ("uncertain", None)

def parse_odds(text: str):
    # The odds notice announces the NEXT period. It is used only for a live
    # new-message trigger, never during historical backfill.
    m = ODDS_ISSUE_RE.search(text)
    if not m:
        return None
    return int(m.group(1))

# ------------------------- event collection -------------------------

@dataclass
class Msg:
    id: int
    date: float
    text: str

async def get_messages(client, entity, limit):
    out = []
    async for m in client.iter_messages(entity, limit=limit, reverse=True):
        if m.id and m.message:
            out.append(Msg(m.id, m.date.timestamp(), m.message))
    return out

def pair_rounds(bet_msgs: List[Msg], result_msgs: List[Msg]):
    """Build stop windows and attach exactly one winner/banker pair by hash."""
    stops = []
    for m in bet_msgs:
        issue = parse_stop(m.text)
        if issue is not None:
            stops.append((m, issue))
    stops.sort(key=lambda x: x[0].id)

    pc_results = {}
    for m in result_msgs:
        try:
            r = parse_pc28(m.text)
            if r:
                if r["issue"] in pc_results and pc_results[r["issue"]]["data"] != r:
                    raise ValueError(f"同一期出现冲突PC28结果：{r['issue']}")
                pc_results[r["issue"]] = {"data": r, "msg": m}
            elif any(token in m.text for token in ("+", "豹子", "豹豹")):
                log.warning("PC28消息未能解析期号/和值，请人工核对：消息ID=%s 原文=%r", m.id, m.text)
        except ValueError:
            raise

    completed = []
    for i, (stop_msg, issue) in enumerate(stops):
        start_id = stop_msg.id
        end_id = stops[i + 1][0].id if i + 1 < len(stops) else None
        window = [m for m in bet_msgs if m.id > start_id and (end_id is None or m.id < end_id)]
        winners = [m for m in window if is_winner_message(m.text)]
        bankers = [m for m in window if is_banker_message(m.text)]
        if len(winners) != 1 or len(bankers) != 1:
            continue
        wh = extract_hash(winners[0].text)
        bh = extract_hash(bankers[0].text)
        if not wh or not bh or wh != bh:
            continue
        if issue not in pc_results:
            continue
        own_status, own_type = parse_own_winner(winners[0].text)
        if own_status == "uncertain":
            continue
        completed.append({
            "issue": issue,
            "stop_message_id": stop_msg.id,
            "winner_message_id": winners[0].id,
            "banker_message_id": bankers[0].id,
            "hash": wh,
            "pc28": pc_results[issue]["data"],
            "pc28_message_id": pc_results[issue]["msg"].id,
            "own_status": own_status,
            "own_type": own_type,
            "association": "stop-message-window + matching-hash + exact-PC28-issue",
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
            log.info("第%s期：本人命中当前第%s关，重置第1关", issue, state["level"])
            state["level"] = 1
        else:
            log.info("第%s期：本人中奖类型不在当前关两项内，暂停核对", issue)
            pause(f"{issue}期本人中奖类型与当前关投注类型矛盾")
            return
    elif round_data["own_status"] == "absent":
        state["level"] = 1 if state["level"] == 11 else state["level"] + 1
        log.info("第%s期：完整中奖名单没有本人名字，进入第%s关", issue, state["level"])
    else:
        pause(f"{issue}期本人中奖状态不明确")
        return
    state["processed_issues"].append(issue)
    state["rounds"][issue] = round_data
    state["processed_issues"] = state["processed_issues"][-5000:]
    save_state()

# ------------------------- live betting -------------------------

def build_bet_command(level: int):
    a, b, amount = BET_LEVELS[level]
    return f"{BET_COMMAND_PREFIX} {a}{amount} {b}{amount}"

async def send_bet(client, odds_issue: int):
    if state["paused"]:
        log.warning("程序处于暂停状态，不下注")
        return
    if state["pending_bet"]:
        log.warning("存在未确认下注，禁止重复发送")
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
    # Persist intent before sending to reduce crash/restart duplicate risk.
    state["pending_bet"] = record
    save_state()

    if TEST_MODE or not AUTO_BET_ENABLED:
        log.info("[测试/只读] 本应发送：%s；赔率通知期号=%s；当前第%s关",
                 command, odds_issue, level)
        state["pending_bet"]["status"] = "test_only"
        save_state()
        return

    try:
        sent = await client.send_message(BET_CHAT, command)
        state["pending_bet"]["status"] = "sent_waiting_ack"
        state["pending_bet"]["outgoing_message_id"] = sent.id
        save_state()
        log.warning("已发送投注指令，等待机器人明确成功回执；不会因发送成功就推进关数")
    except FloodWaitError as e:
        state["pending_bet"]["status"] = "send_uncertain"
        save_state()
        pause(f"Telegram FloodWait {e.seconds}s；发送状态需人工核对，禁止自动重发")
    except Exception as e:
        state["pending_bet"]["status"] = "send_uncertain"
        save_state()
        pause(f"下注发送结果不确定：{e}；为防重复下注已暂停")

def looks_like_success(text: str):
    return ("下注成功" in text) or ("投注成功" in text)

async def handle_ack(event):
    pending = state.get("pending_bet")
    if not pending or pending.get("status") != "sent_waiting_ack":
        return
    text = event.raw_text or ""
    if not looks_like_success(text):
        return
    # A generic success text is not enough unless it refers to this user's
    # account/name and the current pending round in the same message.
    if USER_NAME not in text:
        return
    issue = str(pending["odds_issue"])
    # Hash-format round IDs are not treated as numeric issue IDs.
    if issue not in text and not re.search(r"\b[0-9a-f]{32}\b", text, re.I):
        return
    pending["acknowledged"] = True
    pending["status"] = "acknowledged"
    pending["ack_message_id"] = event.id
    save_state()
    log.info("收到包含本人名称和成功字样的回执；已记录，不自动推进关数")

# ------------------------- startup and live handlers -------------------------

async def main():
    client = TelegramClient(TELEGRAM_SESSION, API_ID, API_HASH)
    await client.start()
    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)
    log.info("只读/测试监控已启动；群=%s；开奖结果=%s", BET_CHAT, RESULT_CHAT)
    log.info("AUTO_BET_ENABLED=%s TEST_MODE=%s 当前关数=%s", AUTO_BET_ENABLED, TEST_MODE, state["level"])

    # Historical backfill is strictly read-only: it never calls send_bet().
    try:
        bet_hist, result_hist = await asyncio.gather(
            get_messages(client, bet_entity, HISTORY_LIMIT),
            get_messages(client, result_entity, HISTORY_LIMIT),
        )
        rounds = pair_rounds(bet_hist, result_hist)
        for rd in rounds:
            apply_verified_round(rd)
        log.info("历史扫描结束：群消息=%s，结果消息=%s，可核验整期=%s",
                 len(bet_hist), len(result_hist), len(rounds))
        if not rounds:
            log.warning("没有找到可完整核验的历史期；不猜测、不推进")
    except Exception as e:
        pause(f"历史核验异常：{e}")

    @client.on(events.NewMessage(chats=bet_entity))
    async def on_bet_message(event):
        text = event.raw_text or ""
        msg_id = event.id or 0
        state["last_bet_chat_id"] = max(state["last_bet_chat_id"], msg_id)
        save_state()
        # Odds trigger only for newly arriving messages, not backfill.
        odds_issue = parse_odds(text)
        if odds_issue and ("赔率" in text or "封盘时间" in text):
            await send_bet(client, odds_issue)
        # New messages may complete a round. Re-scan a bounded recent window.
        try:
            bh, rh = await asyncio.gather(
                get_messages(client, bet_entity, min(HISTORY_LIMIT, 1000)),
                get_messages(client, result_entity, min(HISTORY_LIMIT, 1000)),
            )
            for rd in pair_rounds(bh, rh):
                apply_verified_round(rd)
        except Exception as e:
            pause(f"实时整期核验异常：{e}")

    @client.on(events.NewMessage(chats=result_entity))
    async def on_result_message(event):
        state["last_result_chat_id"] = max(state["last_result_chat_id"], event.id or 0)
        save_state()
        try:
            bh, rh = await asyncio.gather(
                get_messages(client, bet_entity, min(HISTORY_LIMIT, 1000)),
                get_messages(client, result_entity, min(HISTORY_LIMIT, 1000)),
            )
            for rd in pair_rounds(bh, rh):
                apply_verified_round(rd)
        except Exception as e:
            pause(f"开奖结果核验异常：{e}")

    @client.on(events.NewMessage(chats=bet_entity))
    async def on_possible_ack(event):
        await handle_ack(event)

    await client.run_until_disconnected()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("收到退出信号")




