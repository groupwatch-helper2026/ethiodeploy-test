#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 Telegram follow-betting worker.

Implements the user's confirmed follow trigger, one-success-per-round lock,
explicit-failure retry, name-only winner-list settlement, 11 levels, Taiwan
19:00-19:30 no-bet window, and durable state. Real Telegram operation is not
claimed as tested; run with AUTO_BET_ENABLED=false first.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any

VERSION = 11
TZ = ZoneInfo("Asia/Taipei")
BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
AUTO_BET_ENABLED = os.getenv("AUTO_BET_ENABLED", "false").strip().lower() == "true"

BET_LEVELS = {
    1: ("大单", "小双", 215), 2: ("大双", "小单", 543),
    3: ("大单", "小双", 869), 4: ("大双", "小单", 2195),
    5: ("大单", "小双", 3510), 6: ("大双", "小单", 8867),
    7: ("大单", "小双", 14180), 8: ("大双", "小单", 35823),
    9: ("大双", "小单", 57286), 10: ("大双", "小单", 144722),
    11: ("大单", "小双", 231431),
}
SUCCESS_WORDS = ("下注成功", "投注成功")
FAILURE_WORDS = ("下注失败", "投注失败", "余额不足", "余额不够", "投注拒绝", "下注拒绝", "已封盘", "已经封盘")
WINNER_TITLE = "恭喜在Wp28游戏中获胜的用户"

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("pc28-monitor")


def parse_issue(text: str | None) -> int | None:
    text = text or ""
    m = re.search(r"期号\s*[:：]?\s*(\d+)", text)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:📢\s*)?(\d+)\s*期", text)
    return int(m.group(1)) if m else None


def parse_stop(text: str | None) -> int | None:
    m = re.search(r"期号\s*[:：]?\s*(\d+)\s*停止下注", text or "")
    return int(m.group(1)) if m else None


def is_issue_announcement(text: str | None) -> bool:
    t = text or ""
    return parse_issue(t) is not None and any(x in t for x in ("赔率", "封盘时间", "开奖时间", "开始下注", "新一期"))


def command_for(level: int) -> str:
    a, b, amount = BET_LEVELS[level]
    return f"{a}{amount}{b}{amount}"


def in_closing_period(at: datetime | None = None) -> bool:
    now = at.astimezone(TZ) if at else datetime.now(TZ)
    return now.hour == 19 and 0 <= now.minute < 30


def fresh_state() -> dict[str, Any]:
    return {"version": VERSION, "level": 1, "paused": False, "pause_reason": "",
            "active_key": None, "round_sequence": 0, "rounds": {}, "last_bet_chat_id": 0,
            "last_result_chat_id": 0, "started_at": int(time.time())}


def make_round(issue: int | str, level: int) -> dict[str, Any]:
    return {"issue": issue, "bet_level": level, "bet_status": "not_sent",
            "attempts": [], "stop_message_id": None, "winner_message_id": None,
            "winner_text": None, "verified": False, "closing_skipped": False}


def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    if not path.exists():
        return fresh_state()
    try:
        old = json.loads(path.read_text("utf-8"))
        if not isinstance(old, dict) or type(old.get("level")) is not int or old["level"] not in BET_LEVELS:
            raise ValueError("状态文件结构或当前关数无效")
        if old.get("version") == 10:
            # v10 -> v11 is a data-preserving migration. Keep all round locks,
            # attempts, receipts and the current level; never reset a live bet.
            old["version"] = VERSION
            old.setdefault("round_sequence", 0)
            old.setdefault("active_key", None)
            old.setdefault("rounds", {})
        elif old.get("version") != VERSION:
            s = fresh_state()
            s["level"] = old["level"]
            s["paused"] = True
            s["pause_reason"] = f"检测到旧版状态文件(version={old.get('version')})；已保留原关数，需人工核对投注记录后再迁移"
            s["legacy_state"] = old
            return s
        if not isinstance(old.get("rounds"), dict):
            raise ValueError("rounds不是有效对象")
        s = fresh_state(); s.update(old)
        for key, r in s["rounds"].items():
            if not isinstance(r, dict) or r.get("bet_status") not in {
                "not_sent", "sending", "sent", "send_uncertain", "failed_retryable", "confirmed", "settled"
            }:
                raise ValueError(f"期次{key}状态无效")
            if r.get("bet_status") in ("sending", "sent"):
                r["bet_status"] = "send_uncertain"
                s["paused"] = True
                s["pause_reason"] = "重启时发现发送中/已发送但未确认的投注；为防重复已锁定，需人工核对群记录"
        return s
    except Exception as exc:
        s = fresh_state(); s["paused"] = True
        s["pause_reason"] = f"状态文件损坏或无法安全读取：{exc}"
        return s


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


def own_winner_status(text: str | None) -> str:
    """Complete received list: own name present=win; absent including empty=loss."""
    text = text or ""
    if WINNER_TITLE not in text:
        return "not_a_list"
    # Telegram single-message text cap: do not treat a possibly truncated list as loss.
    if len(text) >= 4096:
        return "uncertain"
    return "present" if USER_NAME in text else "absent"


def ensure_round(state: dict[str, Any], key: str) -> dict[str, Any]:
    if key not in state["rounds"]:
        state["rounds"][key] = make_round(int(key) if key.isdigit() else key, state["level"])
    return state["rounds"][key]


def bind_unknown_round(state: dict[str, Any], issue: int) -> dict[str, Any]:
    key = str(issue)
    unknown = state["rounds"].get("unknown")
    if unknown and not unknown.get("verified") and unknown.get("bet_status") != "not_sent":
        if key in state["rounds"] and state["rounds"][key] is not unknown:
            raise ValueError("无期号投注记录与已存在期号冲突，无法安全关联")
        state["rounds"].pop("unknown", None)
        unknown["issue"] = issue
        state["rounds"][key] = unknown
        if state.get("active_key") == "unknown":
            state["active_key"] = key
        return unknown
    return ensure_round(state, key)


def begin_or_get_round(state: dict[str, Any], issue: int | None = None) -> tuple[str, dict[str, Any]]:
    """Use local round identity; don't mistake receipt numbers for round IDs."""
    key = state.get("active_key")
    if key and key in state["rounds"]:
        current = state["rounds"][key]
        if current.get("stop_message_id") is None and current.get("bet_status") != "settled":
            return key, current
    seq = int(state.get("round_sequence", 0)) + 1
    state["round_sequence"] = seq
    key = f"round_{seq}"
    r = make_round(issue if issue is not None else key, state["level"])
    r["local_round_key"] = key
    state["rounds"][key] = r
    state["active_key"] = key
    return key, r


def settle_round(state: dict[str, Any], key: str) -> str:
    r = state["rounds"][key]
    if r.get("bet_status") != "confirmed":
        return "not_ready"
    if r.get("stop_message_id") is None or r.get("winner_message_id") is None:
        return "waiting"
    status = own_winner_status(r.get("winner_text"))
    if status == "uncertain":
        state["paused"] = True; state["pause_reason"] = f"第{r.get('issue')}期中奖名单可能被截断，暂停结算"
        return "paused"
    if status not in ("present", "absent"):
        return "waiting"
    level = r.get("bet_level")
    if type(level) is not int or level not in BET_LEVELS:
        state["paused"] = True; state["pause_reason"] = f"第{r.get('issue')}期缺少有效下注关数"
        return "paused"
    if status == "present":
        state["level"] = 1
    else:
        state["level"] = 1 if level == 11 else level + 1
    r["verified"] = True; r["bet_status"] = "settled"; r["decision"] = status
    if state.get("active_key") == key:
        state["active_key"] = None
    return status


def find_receipt_round(state: dict[str, Any], text: str, reply_to_id: int | None) -> tuple[str, dict[str, Any]] | None:
    issue = parse_issue(text)
    candidates = []
    for key, r in state["rounds"].items():
        if r.get("bet_status") not in ("sending", "sent", "send_uncertain"):
            continue
        attempts = r.get("attempts", [])
        if not attempts:
            continue
        last = attempts[-1]
        if issue is not None and str(r.get("issue")) != str(issue):
            continue
        send_id = last.get("send_message_id")
        if reply_to_id is not None:
            if send_id is None or int(reply_to_id) != int(send_id):
                continue
        elif len(attempts) > 1:
            # After a retry, an unthreaded late receipt cannot safely identify which attempt it answers.
            continue
        candidates.append((key, r))
    return candidates[0] if len(candidates) == 1 else None


class Engine:
    """Small deterministic state machine used by runtime and local simulations."""
    def __init__(self, state: dict[str, Any]):
        self.s = state

    def other_success(self, message_id: int, text: str, sender_id: int, my_id: int,
                      now: datetime | None = None) -> str:
        if self.s["paused"]:
            return "paused"
        if sender_id == my_id or USER_NAME in text or not any(w in text for w in SUCCESS_WORDS):
            return "ignored"
        # Issue-like digits in a receipt are not trusted as the round identity.
        key, r = begin_or_get_round(self.s, None)
        # Do not start a different period while a prior successful bet still
        # awaits its stop notice + winner list; the next level is not known yet.
        for old_key, old_round in self.s["rounds"].items():
            if old_key != key and old_round.get("bet_status") == "confirmed" and not old_round.get("verified"):
                return "waiting_previous_settlement"
        if r.get("bet_status") in ("confirmed", "settled", "sending", "sent", "send_uncertain"):
            return "locked"
        if r.get("bet_status") not in ("not_sent", "failed_retryable"):
            return "ignored"
        if r.get("closing_skipped"):
            return "closing_skipped"
        if in_closing_period(now):
            r["closing_skipped"] = True
            return "closing_skipped"
        r["bet_level"] = self.s["level"]
        r["bet_status"] = "sending"
        r.setdefault("attempts", []).append({"number": len(r.get("attempts", [])) + 1,
            "level": r["bet_level"], "command": command_for(r["bet_level"]),
            "trigger_message_id": message_id, "status": "sending", "send_message_id": None,
            "receipt_message_id": None})
        return "send"

    def send_result(self, key: str, sent_message_id: int | None, error: str | None = None) -> str:
        r = self.s["rounds"][key]; a = r["attempts"][-1]
        if error is not None or sent_message_id is None:
            r["bet_status"] = "send_uncertain"; a["status"] = "send_uncertain"
            return "uncertain"
        a["send_message_id"] = sent_message_id; a["status"] = "sent"
        r["bet_status"] = "sent"
        return "sent"

    def personal_receipt(self, message_id: int, text: str, sender_id: int, my_id: int,
                         reply_to_id: int | None = None) -> str:
        if self.s["paused"] or sender_id == my_id:
            return "ignored"
        if not (any(w in text for w in SUCCESS_WORDS + FAILURE_WORDS) and USER_NAME in text):
            return "ignored"
        found = find_receipt_round(self.s, text, reply_to_id)
        if not found:
            return "unmatched"
        key, r = found
        if any(w in text for w in SUCCESS_WORDS):
            r["bet_status"] = "confirmed"; r["receipt_message_id"] = message_id
            r["attempts"][-1]["receipt_message_id"] = message_id
            r["attempts"][-1]["receipt_status"] = "confirmed"
            return "confirmed"
        r["bet_status"] = "failed_retryable"; r["receipt_message_id"] = message_id
        r["attempts"][-1]["receipt_message_id"] = message_id
        r["attempts"][-1]["receipt_status"] = "failed"
        return "failed_retryable"

    def attach_stop(self, issue: int, message_id: int) -> str:
        # A stop notice closes the active locally tracked bet; never create an
        # unrelated empty round keyed only by the notice's issue number.
        candidates = [(k, r) for k, r in self.s["rounds"].items()
                      if r.get("bet_status") == "confirmed"
                      and r.get("stop_message_id") is None and not r.get("verified")]
        if not candidates:
            active = self.s.get("active_key")
            if active and active in self.s["rounds"]:
                r = self.s["rounds"][active]
                if r.get("bet_status") in ("sending", "sent", "send_uncertain") and r.get("stop_message_id") is None:
                    candidates.append((active, r))
        if len(candidates) != 1:
            return "unmatched_stop"
        key, r = candidates[0]
        r["stop_message_id"] = message_id
        r["stop_issue"] = issue
        return key

    def attach_winner(self, message_id: int, text: str) -> str | None:
        # Settlement is name-only. Require one unique confirmed bet with a
        # preceding stop notice; ignore names/types of all other participants.
        candidates = [(k, r) for k, r in self.s["rounds"].items()
                      if r.get("bet_status") == "confirmed"
                      and r.get("stop_message_id") is not None
                      and int(r["stop_message_id"]) < message_id
                      and r.get("winner_message_id") is None and not r.get("verified")]
        if len(candidates) != 1:
            return None
        key, r = candidates[0]
        r["winner_message_id"] = message_id
        r["winner_text"] = text
        return key



async def run_worker() -> None:
    try:
        from telethon import TelegramClient, events
        from telethon.sessions import StringSession
    except Exception as exc:
        raise RuntimeError("缺少Telethon依赖，请安装 requirements.txt") from exc
    api_id = int(os.environ["API_ID"]); api_hash = os.environ["API_HASH"]
    session = os.environ.get("TELEGRAM_SESSION", "").strip()
    if not session:
        raise RuntimeError("TELEGRAM_SESSION为空")
    state = load_state()
    if state["paused"]:
        save_state(state)
        raise RuntimeError("状态保护暂停：" + state["pause_reason"])
    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.start()
    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)
    me = await client.get_me(); my_id = int(me.id)
    lock = asyncio.Lock()

    async def latest_id(entity) -> int:
        msgs = await client.get_messages(entity, limit=1)
        return int(msgs[0].id) if msgs else 0

    current_bet, current_result = await asyncio.gather(latest_id(bet_entity), latest_id(result_entity))
    old_bet = int(state.get("last_bet_chat_id", 0)); old_result = int(state.get("last_result_chat_id", 0))
    if (old_bet and current_bet > old_bet) or (old_result and current_result > old_result):
        state["paused"] = True
        state["pause_reason"] = "Worker离线期间群/频道出现新消息；为避免漏掉触发或开奖结算，先人工核对历史消息"
        save_state(state); await client.disconnect(); raise RuntimeError(state["pause_reason"])
    state["last_bet_chat_id"] = current_bet; state["last_result_chat_id"] = current_result
    save_state(state)
    log.info("登录成功；投注群=%s；结果频道=%s；本人ID=%s；当前第%s关；AUTO_BET_ENABLED=%s",
             BET_CHAT, RESULT_CHAT, my_id, state["level"], AUTO_BET_ENABLED)

    async def on_bet(event):
        async with lock:
            msg = event.message; text = msg.message or ""; mid = int(msg.id or 0)
            state["last_bet_chat_id"] = max(int(state.get("last_bet_chat_id", 0)), mid)
            if state["paused"]:
                save_state(state); return
            sender_id = int(event.sender_id or 0)
            reply_to = getattr(msg, "reply_to_msg_id", None)
            sender_obj = await event.get_sender()
            sender_is_bot = bool(getattr(sender_obj, "bot", False))
            eng = Engine(state)
            # Our own receipt must contain our configured nickname and answer this attempt.
            if sender_is_bot and USER_NAME in text and any(w in text for w in SUCCESS_WORDS + FAILURE_WORDS):
                result = eng.personal_receipt(mid, text, sender_id, my_id, reply_to)
                save_state(state)
                if result == "confirmed":
                    log.info("本人收到成功回执：本期已锁定，不再下注")
                elif result == "failed_retryable":
                    log.warning("本人收到明确失败/封盘：只允许后续他人成功回执触发重试")
                else:
                    log.warning("本人回执未能唯一匹配当前尝试，保持原锁定：%s", result)
                return

            stop_issue = parse_stop(text)
            if stop_issue is not None:
                key = eng.attach_stop(stop_issue, mid)
                save_state(state)
                if key == "unmatched_stop":
                    log.warning("收到第%s期停止下注通知，但找不到唯一的本人已成功投注期次；不擅自关联", stop_issue)
                else:
                    log.info("第%s期停止下注通知已关联到本人已成功投注期次", stop_issue)
                    r = state["rounds"][key]
                    if r.get("winner_message_id"):
                        decision = settle_round(state, key); save_state(state)
                        if decision in ("present", "absent"):
                            log.info("第%s期结算完成：%s；当前第%s关", stop_issue, decision, state["level"])

            if WINNER_TITLE in text:
                await process_winner_list(mid, text, "投注群")
                return

            # Explicit issue announcements establish the period boundary, but are
            # NOT a prerequisite for the other player's success receipt trigger.
            if is_issue_announcement(text):
                issue = parse_issue(text)
                key, _ = begin_or_get_round(state, issue)
                state["active_key"] = key
                save_state(state)

            if sender_id == my_id or not sender_is_bot or USER_NAME in text or not any(w in text for w in SUCCESS_WORDS):
                save_state(state); return

            # Any bot-issued explicit success notice for another participant triggers immediately;
            # no odds notice or pre-known issue is required.
            result = eng.other_success(mid, text, sender_id, my_id)
            if result == "send":
                key = state.get("active_key") or (str(parse_issue(text)) if parse_issue(text) is not None else "unknown")
                r = state["rounds"][key]
                save_state(state)  # persist pre-send lock before network call
                if not AUTO_BET_ENABLED:
                    r["bet_status"] = "not_sent"
                    r["attempts"][-1]["status"] = "dry_run"
                    save_state(state)
                    log.info("模拟触发：第%s期第%s关命令=%s（未发送）", r["issue"], r["bet_level"], r["attempts"][-1]["command"])
                    return
                try:
                    sent = await client.send_message(bet_entity, r["attempts"][-1]["command"])
                except Exception as exc:
                    eng.send_result(key, None, str(exc)); save_state(state)
                    log.error("发送结果不确定，已锁定，绝不自动重发：%s", exc); return
                eng.send_result(key, int(sent.id) if sent else None); save_state(state)
                log.info("已发送第%s期第%s关跟单，等待本人明确回执", r["issue"], r["bet_level"])
            else:
                save_state(state)
                if result not in ("ignored", "locked"):
                    log.info("他人成功回执处理结果：%s", result)

    async def process_winner_list(mid: int, text: str, source: str) -> None:
        eng = Engine(state)
        key = eng.attach_winner(mid, text)
        if key is None:
            log.warning("%s收到中奖名单，但没有唯一一笔已成功且已停止的投注可关联；不擅自判输", source)
            save_state(state)
            return
        decision = settle_round(state, key)
        save_state(state)
        r = state["rounds"][key]
        if decision in ("present", "absent"):
            log.info("第%s期中奖名单结算：%s；当前第%s关", r.get("stop_issue", r.get("issue")), decision, state["level"])
        elif decision == "paused":
            log.error("中奖名单无法确认完整，已暂停")

    async def on_result(event):
        async with lock:
            msg = event.message
            mid = int(msg.id or 0)
            text = msg.message or ""
            state["last_result_chat_id"] = max(int(state.get("last_result_chat_id", 0)), mid)
            if WINNER_TITLE in text:
                await process_winner_list(mid, text, "结果频道")
            else:
                save_state(state)
                log.info("收到结果频道消息ID=%s", mid)

    client.add_event_handler(on_bet, events.NewMessage(chats=bet_entity))
    client.add_event_handler(on_result, events.NewMessage(chats=result_entity))
    log.info("监听启动：他人成功回执触发；本人成功锁定；本人明确失败才可重试")
    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        log.info("收到退出信号")
