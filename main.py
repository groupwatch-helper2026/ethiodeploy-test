#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 Telegram follow-betting worker. Persistent, guarded state machine."""
from __future__ import annotations
import asyncio, json, logging, os, re, sys, time
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from telethon import TelegramClient, events
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"].strip()
BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
AUTO_BET_ENABLED = os.getenv("AUTO_BET_ENABLED", "true").strip().lower() == "true"
TZ = ZoneInfo("Asia/Taipei")
VERSION = 7

# Amounts and bet types are the user's confirmed 11-level table.
BET_LEVELS = {
    1: ("大单", "小双", 215), 2: ("大双", "小单", 543),
    3: ("大单", "小双", 869), 4: ("大双", "小单", 2195),
    5: ("大单", "小双", 3510), 6: ("大双", "小单", 8867),
    7: ("大单", "小双", 14180), 8: ("大双", "小单", 35823),
    9: ("大双", "小单", 57286), 10: ("大双", "小单", 144722),
    11: ("大单", "小双", 231431),
}
WINNER_TITLE = "恭喜在Wp28游戏中获胜的用户"
SUCCESS_WORDS = ("下注成功", "投注成功")
FAILURE_WORDS = ("下注失败", "投注失败", "余额不足", "余额不够", "投注拒绝", "下注拒绝", "已封盘", "已经封盘")

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("pc28-monitor")


def fresh_state():
    return {"version": VERSION, "level": 1, "paused": False, "pause_reason": "",
            "last_bet_chat_id": 0, "last_result_chat_id": 0,
            "processed_issues": [], "rounds": {}, "started_at": int(time.time()),
            "unknown_round_key": None}


def save_state():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def load_state():
    if not STATE_FILE.exists():
        return fresh_state()
    try:
        old = json.loads(STATE_FILE.read_text("utf-8"))
        if not isinstance(old, dict) or type(old.get("level")) is not int or old["level"] not in BET_LEVELS:
            raise ValueError("状态文件结构或关数无效")
        if not isinstance(old.get("rounds", {}), dict):
            raise ValueError("rounds不是有效对象")
        version = old.get("version")
        s = fresh_state(); s.update(old)
        # This build changes how periods are opened and locked. Never reinterpret
        # v5/v6 state automatically: preserve it and pause for manual reconciliation.
        if version != VERSION:
            s["paused"] = True
            s["pause_reason"] = f"检测到旧版状态(version={version})；已保留原数据，必须人工核对后才能启用新版，禁止自动重置或补下注"
            s["legacy_rounds"] = s.get("rounds", {})
            s["rounds"] = {}
            s["active_round"] = None
        s["version"] = VERSION
        if not isinstance(s.get("processed_issues"), list): raise ValueError("processed_issues结构无效")
        if not isinstance(s.get("rounds"), dict): raise ValueError("rounds结构无效")
        for r in s["rounds"].values():
            if not isinstance(r, dict): raise ValueError("单期状态结构无效")
            if r.get("bet_status") in ("sending", "sent", "send_uncertain"):
                # Keep listening for a late personal receipt, but never resend this attempt.
                r["bet_status"] = "send_uncertain"
        return s
    except Exception as exc:
        s = fresh_state(); s["paused"] = True
        s["pause_reason"] = f"状态文件无法安全读取：{exc}"
        return s


state = load_state()
lock = asyncio.Lock()


def pause(reason):
    state["paused"] = True; state["pause_reason"] = reason
    save_state(); log.error("暂停保护：%s", reason)


def parse_issue(text):
    m = re.search(r"期号\s*[:：]?\s*(\d+)", text or "")
    if m: return int(m.group(1))
    m = re.search(r"(?:📢\s*)?(\d+)\s*期", text or "")
    return int(m.group(1)) if m else None


def parse_stop(text):
    m = re.search(r"期号\s*[:：]?\s*(\d+)\s*停止下注", text or "")
    return int(m.group(1)) if m else None


def is_odds_notice(text):
    return ("赔率" in text or "封盘时间" in text) and parse_issue(text) is not None


def round_for(issue):
    key = str(issue)
    if key not in state["rounds"]:
        state["rounds"][key] = {
            "issue": issue, "odds_seen": False, "stop_message_id": None,
            "winner_message_id": None, "winner_text": None,
            "bet_level": None, "bet_command": None, "bet_status": "not_sent",
            "send_message_id": None, "receipt_message_id": None,
            "receipt_text": None, "attempts": [], "verified": False,
        }
    return state["rounds"][key]


def current_unknown_round():
    key = state.get("unknown_round_key")
    if key and key in state["rounds"]:
        return state["rounds"][key]
    # When the successful receipt itself contains no period number, use one
    # persistent unknown-period bucket. Never create a fresh bucket per receipt.
    key = "unknown"
    if key not in state["rounds"]:
        state["rounds"][key] = {
            "issue": key, "odds_seen": False, "stop_message_id": None,
            "winner_message_id": None, "winner_text": None,
            "bet_level": None, "bet_command": None, "bet_status": "not_sent",
            "send_message_id": None, "receipt_message_id": None,
            "receipt_text": None, "attempts": [], "verified": False,
        }
    state["unknown_round_key"] = key
    return state["rounds"][key]


def command_for(level):
    a, b, amount = BET_LEVELS[level]
    return f"{a}{amount}{b}{amount}"


def in_closing_period():
    now = datetime.now(TZ)
    return now.hour == 19 and 0 <= now.minute < 30


def own_winner_status(text):
    """A received complete winner-list announcement with no own name is a loss."""
    if WINNER_TITLE not in (text or ""): return "not_a_list"
    if len(text) >= 4080: return "uncertain"
    return "present" if USER_NAME in text else "absent"


def attach_winner_list(message_id, text):
    pending = [r for r in state["rounds"].values()
               if r.get("stop_message_id") is not None
               and int(r["stop_message_id"]) < int(message_id)
               and r.get("winner_message_id") is None and not r.get("verified")]
    if not pending:
        log.warning("中奖名单没有可关联的停止下注期号，忽略消息ID=%s", message_id); return
    r = max(pending, key=lambda x: int(x["stop_message_id"]))
    r["winner_message_id"] = int(message_id); r["winner_text"] = text
    save_state(); log.info("中奖名单已关联第%s期；消息ID=%s", r["issue"], message_id)
    if len(text) >= 4080:
        pause(f"第{r['issue']}期中奖名单可能被Telegram截断，暂停结算")


def verify_ready_rounds():
    if state["paused"]: return
    for r in sorted(state["rounds"].values(), key=lambda x: str(x.get("issue", ""))):
        issue = str(r.get("issue"))
        if r.get("verified") or issue in state["processed_issues"]: continue
        if r.get("bet_status") != "confirmed": continue
        if r.get("stop_message_id") is None or r.get("winner_message_id") is None: continue
        status = own_winner_status(r.get("winner_text") or "")
        if status not in ("present", "absent"):
            pause(f"第{issue}期中奖名单无法确认完整，不能结算"); return
        level = r.get("bet_level")
        if level not in BET_LEVELS:
            pause(f"第{issue}期缺少有效下注关数，不能结算"); return
        if status == "present":
            state["level"] = 1
            log.info("第%s期名单出现本人昵称：中奖，关数回到第1关", issue)
        else:
            state["level"] = 1 if level == 11 else level + 1
            log.info("第%s期名单没有本人昵称（包括空名单）：未中奖，下一关=%s", issue, state["level"])
        r["verified"] = True; r["decision"] = status
        state["processed_issues"].append(issue)
        state["processed_issues"] = state["processed_issues"][-5000:]
        save_state()


def is_personal_receipt(text):
    return USER_NAME in (text or "") and any(w in text for w in SUCCESS_WORDS + FAILURE_WORDS)


def match_personal_receipt(text, reply_to_id=None):
    issue = parse_issue(text)
    candidates = []
    for r in state["rounds"].values():
        if r.get("bet_status") not in ("sending", "sent", "send_uncertain"):
            continue
        attempts = r.get("attempts", [])
        current = attempts[-1] if attempts else {}
        send_id = current.get("send_message_id") or r.get("send_message_id")
        if issue is not None and str(r.get("issue")) != str(issue): continue
        if reply_to_id and send_id and int(reply_to_id) != int(send_id): continue
        candidates.append(r)
    if len(candidates) == 1: return candidates[0]
    return None


async def main():
    if not SESSION: raise RuntimeError("TELEGRAM_SESSION为空")
    if state["paused"]: raise RuntimeError("状态文件暂停保护：" + state["pause_reason"])
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
    await client.start()
    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)
    me = await client.get_me(); my_id = int(me.id)

    async def latest_id(entity):
        msgs = await client.get_messages(entity, limit=1)
        return int(msgs[0].id) if msgs else 0

    current_bet, current_result = await asyncio.gather(latest_id(bet_entity), latest_id(result_entity))
    old_bet = int(state.get("last_bet_chat_id", 0)); old_result = int(state.get("last_result_chat_id", 0))
    if old_bet and current_bet > old_bet:
        pause(f"Worker重启期间投注群有未处理消息（{old_bet}->{current_bet}），先人工核对，禁止补发")
        await client.disconnect(); raise RuntimeError(state["pause_reason"])
    if old_result and current_result > old_result:
        pause(f"Worker重启期间开奖结果频道有未处理消息（{old_result}->{current_result}），先人工核对")
        await client.disconnect(); raise RuntimeError(state["pause_reason"])
    state["last_bet_chat_id"] = current_bet
    state["last_result_chat_id"] = current_result
    save_state()
    log.info("登录成功；投注群=%s；结果频道=%s；本人ID=%s；当前第%s关；自动下注=%s",
             BET_CHAT, RESULT_CHAT, my_id, state["level"], AUTO_BET_ENABLED)

    async def on_bet(event):
        async with lock:
            msg = event.message; text = msg.message or ""; mid = int(msg.id or 0)
            state["last_bet_chat_id"] = max(int(state.get("last_bet_chat_id", 0)), mid)
            if state["paused"]:
                save_state(); return
            sender_id = int(event.sender_id or 0)
            reply_to_id = getattr(msg, "reply_to_msg_id", None)
            success = any(w in text for w in SUCCESS_WORDS)
            failure = any(w in text for w in FAILURE_WORDS)

            # Personal receipt first. It must name the user or reply to our own send.
            replied_to_our_send = bool(reply_to_id and any(
                (a.get("send_message_id") and int(a["send_message_id"]) == int(reply_to_id))
                for rr in state["rounds"].values() for a in rr.get("attempts", [])
            ))
            if (success or failure) and (USER_NAME in text or replied_to_our_send):
                r = match_personal_receipt(text, reply_to_id)
                if r is None:
                    log.warning("本人回执无法唯一匹配当前投注尝试，忽略并保持保护；消息ID=%s", mid)
                    save_state(); return
                if success:
                    r["bet_status"] = "confirmed"
                    r["receipt_message_id"] = mid; r["receipt_text"] = text
                    if r.get("attempts"):
                        r["attempts"][-1]["receipt_message_id"] = mid
                        r["attempts"][-1]["receipt_status"] = "confirmed"
                    log.info("本人收到成功回执，第%s期已锁定；本期不再跟单", r["issue"])
                    save_state(); verify_ready_rounds(); return
                if failure:
                    # A failure can unlock only the current attempt; an old failure
                    # without reply/issue context cannot be safely attributed.
                    if r.get("attempts"):
                        r["attempts"][-1]["receipt_message_id"] = mid
                        r["attempts"][-1]["receipt_status"] = "failed"
                    r["bet_status"] = "failed_retryable"
                    r["receipt_message_id"] = mid; r["receipt_text"] = text
                    log.warning("本人收到明确失败/封盘回执，第%s期等待下一位玩家成功后重试", r["issue"])
                    save_state(); return

            # Odds messages only record an issue. They never trigger a bet.
            if is_odds_notice(text):
                issue = parse_issue(text); rr = round_for(issue); rr["odds_seen"] = True
                save_state(); log.info("记录第%s期赔率通知；不触发下注", issue)
            stop_issue = parse_stop(text)
            if stop_issue is not None:
                # If a successful receipt had no readable issue number, bind the
                # single persistent unknown round to this stop notice for settlement.
                unknown = state.get("rounds", {}).get("unknown")
                target_key = str(stop_issue)
                if unknown and unknown.get("stop_message_id") is None and unknown.get("bet_status") != "not_sent":
                    if target_key in state["rounds"] and state["rounds"][target_key] is not unknown:
                        pause("无期号跟单记录与已登记期号同时存在，无法安全关联停止通知；需人工核对")
                        return
                    state["rounds"].pop("unknown", None)
                    unknown["issue"] = stop_issue
                    state["rounds"][target_key] = unknown
                    state["unknown_round_key"] = None
                    rr = unknown
                else:
                    rr = round_for(stop_issue)
                rr["stop_message_id"] = mid
                save_state(); log.info("第%s期停止下注通知已记录", stop_issue)
            if WINNER_TITLE in text:
                attach_winner_list(mid, text); verify_ready_rounds(); return

            # Follow another participant's successful receipt. The receipt itself
            # is sufficient: do NOT require an earlier odds notice or pre-created issue.
            # Own account's messages and own-name receipts are excluded.
            other_success = sender_id != my_id and success and USER_NAME not in text
            if not other_success:
                save_state(); return

            issue = parse_issue(text)
            r = round_for(issue) if issue is not None else current_unknown_round()
            if r.get("stop_message_id") is not None:
                log.info("第%s期已停止下注，忽略其他玩家成功回执", r["issue"])
                save_state(); return
            if r.get("bet_status") in ("confirmed", "sending", "sent", "send_uncertain"):
                log.info("第%s期已有成功/发送中/不确定锁，本次忽略，防止重复", r["issue"])
                save_state(); return
            if r.get("bet_status") not in ("not_sent", "failed_retryable"):
                save_state(); return
            if not AUTO_BET_ENABLED:
                log.warning("自动下注开关关闭；不发送。触发已记录，第%s期", r["issue"])
                save_state(); return
            if r.get("closing_skipped"):
                log.info("第%s期此前在封盘保护时段错过触发，本期不补发", r["issue"])
                save_state(); return
            if in_closing_period():
                r["closing_skipped"] = True
                log.warning("台湾时间19:00至19:30封盘保护；本期触发作废，不补发")
                save_state(); return

            level = int(state["level"]); command = command_for(level)
            attempt_no = len(r.get("attempts", [])) + 1
            attempt = {"number": attempt_no, "level": level, "command": command,
                       "trigger_message_id": mid, "started_at": int(time.time()),
                       "status": "sending", "send_message_id": None,
                       "receipt_message_id": None, "receipt_status": None}
            r.setdefault("attempts", []).append(attempt)
            r["bet_level"] = level; r["bet_command"] = command
            r["bet_status"] = "sending"; r["send_message_id"] = None
            r["receipt_message_id"] = None; r["receipt_text"] = None
            save_state()  # durable lock before network call; no duplicate after crash
            try:
                sent = await client.send_message(bet_entity, command)
            except Exception as exc:
                attempt["status"] = "send_uncertain"
                r["bet_status"] = "send_uncertain"
                save_state()
                log.error("第%s期第%s次发送结果不确定：%s；已锁定，不会自动重发，继续监听本人回执",
                          r["issue"], attempt_no, exc)
                return
            send_id = int(sent.id) if sent else None
            attempt["send_message_id"] = send_id; attempt["status"] = "sent"
            r["send_message_id"] = send_id; r["bet_status"] = "sent"
            save_state()
            log.info("已发送第%s期第%s关跟单：%s；等待本人明确成功/失败回执", r["issue"], level, command)

    async def on_result(event):
        async with lock:
            mid = int(event.message.id or 0)
            state["last_result_chat_id"] = max(int(state.get("last_result_chat_id", 0)), mid)
            # Result channel itself is not used to decide win/loss.
            log.info("收到开奖结果频道消息ID=%s（只记录，不作为结算依据）", mid)
            save_state()

    client.add_event_handler(on_bet, events.NewMessage(chats=bet_entity))
    client.add_event_handler(on_result, events.NewMessage(chats=result_entity))
    log.info("监听已启动：他人成功回执直接触发；不要求赔率预登记；本人成功锁定；明确失败才重试")
    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()

if __name__ == "__main__":
    try: asyncio.run(main())
    except KeyboardInterrupt: log.info("收到退出信号")
