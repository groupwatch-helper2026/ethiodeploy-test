#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 Telegram follow-betting worker. State is persisted before every send."""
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
TYPE_WORDS = ("大单", "小双", "大双", "小单")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("pc28-monitor")


def fresh_state():
    return {"version": 6, "level": 1, "paused": False, "pause_reason": "", "last_bet_chat_id": 0,
            "last_result_chat_id": 0, "processed_issues": [], "rounds": {}, "started_at": int(time.time())}


def save_state():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def load_state():
    if not STATE_FILE.exists():
        return fresh_state()
    try:
        old = json.loads(STATE_FILE.read_text("utf-8"))
        if not isinstance(old, dict) or not isinstance(old.get("level"), int) or old["level"] not in BET_LEVELS:
            raise ValueError("状态文件结构或关数无效")
        # Preserve version-5 round locks and all message cursors. Never reset silently.
        s = fresh_state(); s.update(old)
        if not isinstance(s.get("rounds"), dict) or not isinstance(s.get("processed_issues"), list):
            raise ValueError("rounds/processed_issues结构无效")
        s["version"] = 6
        for r in s["rounds"].values():
            # Old odds-triggered sends cannot safely be reinterpreted as follow-bets.
            if r.get("bet_status") in ("sending", "sent", "send_uncertain"):
                r["bet_status"] = "send_uncertain"
                s["paused"] = True
                s["pause_reason"] = "旧版本存在未确认投注，防止重启重复下注，需先人工核对群记录"
        return s
    except Exception as exc:
        s = fresh_state(); s["paused"] = True; s["pause_reason"] = f"状态文件无法安全读取：{exc}"; return s


state = load_state()
lock = asyncio.Lock()


def pause(reason):
    state["paused"] = True; state["pause_reason"] = reason; save_state(); log.error("暂停保护：%s", reason)


def parse_issue(text):
    m = re.search(r"期号\s*[:：]?\s*(\d+)", text)
    if m: return int(m.group(1))
    m = re.search(r"(?:📢\s*)?(\d+)\s*期", text)
    return int(m.group(1)) if m else None


def parse_stop(text):
    m = re.search(r"期号\s*[:：]?\s*(\d+)\s*停止下注", text)
    return int(m.group(1)) if m else None


def is_odds_notice(text):
    return ("赔率" in text or "封盘时间" in text) and parse_issue(text) is not None


def round_for(issue):
    key = str(issue)
    if key not in state["rounds"]:
        state["rounds"][key] = {"issue": issue, "odds_seen": False, "stop_message_id": None,
            "winner_message_id": None, "winner_text": None, "bet_level": None, "bet_command": None,
            "bet_status": "not_sent", "send_message_id": None, "receipt_message_id": None,
            "receipt_text": None, "verified": False}
    return state["rounds"][key]


def command_for(level):
    a, b, amount = BET_LEVELS[level]
    return f"{a}{amount}{b}{amount}"


def in_closing_period():
    now = datetime.now(TZ)
    return now.hour == 19 and 0 <= now.minute < 30


def own_winner_status(text):
    """A received complete winner announcement with no own name (even empty) is a loss."""
    if WINNER_TITLE not in text: return "not_a_list", None
    if len(text) >= 4080: return "uncertain", None
    own_lines = [line for line in text.splitlines() if USER_NAME in line]
    if not own_lines: return "absent", None
    # Win is determined by the presence of our name, not by comparing other players.
    return "present", None


def attach_winner_list(message_id, text):
    pending = [r for r in state["rounds"].values() if r.get("stop_message_id") is not None
               and r["stop_message_id"] < message_id and r.get("winner_message_id") is None and not r.get("verified")]
    if not pending:
        log.warning("中奖名单没有可关联的停止下注期号，忽略消息ID=%s", message_id); return
    # A list belongs to the newest stop notice preceding it. Do not fabricate missing lists for older rounds.
    r = max(pending, key=lambda x: x["stop_message_id"])
    r["winner_message_id"] = message_id; r["winner_text"] = text
    r["winner_source"] = "winner_announcement"
    save_state(); log.info("中奖名单已关联第%s期；消息ID=%s", r["issue"], message_id)
    if len(text) >= 4080: pause(f"第{r['issue']}期中奖名单可能被Telegram截断，暂停结算")


def verify_ready_rounds():
    if state["paused"]: return
    for r in sorted(state["rounds"].values(), key=lambda x: x["issue"]):
        issue = str(r["issue"])
        if r.get("verified") or issue in state["processed_issues"]: continue
        if r.get("bet_status") != "confirmed": continue
        if r.get("stop_message_id") is None or r.get("winner_message_id") is None: continue
        status, _ = own_winner_status(r.get("winner_text") or "")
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
        state["processed_issues"].append(issue); state["processed_issues"] = state["processed_issues"][-5000:]
        save_state()


def is_personal_receipt(text):
    return USER_NAME in text and (any(w in text for w in SUCCESS_WORDS) or any(w in text for w in FAILURE_WORDS))


def match_personal_receipt(text, reply_to_id=None):
    issue = parse_issue(text)
    if issue is not None:
        r = state["rounds"].get(str(issue))
        if not r or r.get("bet_status") not in ("sending", "sent", "send_uncertain"):
            return None
        if reply_to_id and r.get("send_message_id") and int(reply_to_id) != int(r["send_message_id"]):
            return None
        return r
    candidates = [r for r in state["rounds"].values() if r.get("bet_status") in ("sending", "sent", "send_uncertain")
                  and r.get("receipt_message_id") is None
                  and (not reply_to_id or not r.get("send_message_id") or int(reply_to_id) == int(r["send_message_id"]))]
    return candidates[0] if len(candidates) == 1 else None


async def main():
    if not SESSION: raise RuntimeError("TELEGRAM_SESSION为空")
    if state["paused"]: raise RuntimeError("状态文件暂停保护：" + state["pause_reason"])
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
    await client.start()
    bet_entity = await client.get_entity(BET_CHAT); result_entity = await client.get_entity(RESULT_CHAT)
    me = await client.get_me(); my_id = int(me.id)
    async def latest_id(entity):
        msgs = await client.get_messages(entity, limit=1); return int(msgs[0].id) if msgs else 0
    current_bet, current_result = await asyncio.gather(latest_id(bet_entity), latest_id(result_entity))
    old_bet, old_result = int(state.get("last_bet_chat_id", 0)), int(state.get("last_result_chat_id", 0))
    if old_bet and current_bet > old_bet:
        pause(f"Worker重启期间投注群有未处理消息（{old_bet}->{current_bet}），先人工核对，禁止补发"); await client.disconnect(); raise RuntimeError(state["pause_reason"])
    if old_result and current_result > old_result:
        pause(f"Worker重启期间开奖结果频道有未处理消息（{old_result}->{current_result}），先人工核对"); await client.disconnect(); raise RuntimeError(state["pause_reason"])
    state["last_bet_chat_id"] = current_bet; state["last_result_chat_id"] = current_result; save_state()
    log.info("登录成功；投注群=%s；结果频道=%s；本人ID=%s；当前第%s关；自动下注=%s", BET_CHAT, RESULT_CHAT, my_id, state["level"], AUTO_BET_ENABLED)

    async def on_bet(event):
        async with lock:
            msg = event.message; text = msg.message or ""; mid = int(msg.id or 0)
            state["last_bet_chat_id"] = max(state["last_bet_chat_id"], mid)
            if state["paused"]: save_state(); return
            sender_id = int(event.sender_id or 0)
            # Handle our own explicit bot receipt first. Other users' receipts never unlock our attempt.
            reply_to_id = getattr(msg, "reply_to_msg_id", None)
            replied_to_our_send = bool(reply_to_id and any(
                x.get("send_message_id") and int(x["send_message_id"]) == int(reply_to_id)
                and x.get("bet_status") in ("sending", "sent", "send_uncertain")
                for x in state["rounds"].values()))
            receipt_word = any(w in text for w in SUCCESS_WORDS + FAILURE_WORDS)
            if receipt_word and (USER_NAME in text or replied_to_our_send):
                r = match_personal_receipt(text, reply_to_id)
                if r is None:
                    log.warning("回执无法匹配当前本人投注尝试，忽略以免误判；消息ID=%s", mid); save_state(); return
                if r.get("bet_status") in ("confirmed", "verified"):
                    save_state(); return
                if any(w in text for w in SUCCESS_WORDS):
                    r["bet_status"] = "confirmed"; r["receipt_message_id"] = mid; r["receipt_text"] = text
                    log.info("本人收到成功回执，第%s期本期锁定，不再跟单", r["issue"])
                    save_state(); verify_ready_rounds(); return
                if any(w in text for w in FAILURE_WORDS):
                    r["bet_status"] = "failed_retryable"; r["receipt_message_id"] = mid; r["receipt_text"] = text
                    log.warning("本人收到明确失败/封盘回执，第%s期允许等待下一位玩家成功后重试", r["issue"])
                    save_state(); return
            # Odds notice only opens/records an issue; it NEVER sends a bet.
            if is_odds_notice(text):
                issue = parse_issue(text); r = round_for(issue); r["odds_seen"] = True; save_state()
                log.info("识别当前期号=%s；赔率消息不触发下注", issue)
            stop_issue = parse_stop(text)
            if stop_issue is not None:
                r = round_for(stop_issue); r["stop_message_id"] = mid; save_state()
                log.info("第%s期停止下注通知已记录", stop_issue)
            if WINNER_TITLE in text:
                attach_winner_list(mid, text); verify_ready_rounds(); return
            # Follow only another participant's successful receipt. Never follow our own messages.
            other_success = sender_id != my_id and USER_NAME not in text and any(w in text for w in SUCCESS_WORDS)
            if not other_success: save_state(); return
            issue = parse_issue(text)
            if issue is None:
                open_rounds = [r for r in state["rounds"].values() if r.get("odds_seen") and r.get("stop_message_id") is None]
                if len(open_rounds) != 1:
                    log.warning("其他玩家成功回执没有期号且当前期无法唯一确定，不下注；消息ID=%s", mid); save_state(); return
                r = open_rounds[0]
            else:
                r = state["rounds"].get(str(issue))
                if r is None:
                    log.warning("其他玩家成功回执期号%s尚未识别，不下注", issue); save_state(); return
            if r.get("stop_message_id") is not None:
                log.info("第%s期已停止下注，忽略其他玩家成功回执", r["issue"]); save_state(); return
            if r.get("bet_status") in ("confirmed", "sending", "sent", "send_uncertain"):
                log.info("第%s期已有成功/待确认/不确定投注锁，本次忽略，防止重复", r["issue"]); save_state(); return
            if r.get("bet_status") not in ("not_sent", "failed_retryable"):
                save_state(); return
            if not AUTO_BET_ENABLED:
                log.warning("自动下注开关关闭；不发送。第%s期触发仅记录", r["issue"]); save_state(); return
            if in_closing_period():
                log.warning("台湾时间19:00至19:30封盘保护，忽略本次触发，不补发"); save_state(); return
            # Save the lock BEFORE network send. If send outcome is ambiguous, never auto-retry.
            level = state["level"]; command = command_for(level)
            r["bet_level"] = level; r["bet_command"] = command; r["bet_status"] = "sending"
            r["receipt_message_id"] = None; r["receipt_text"] = None; r["send_message_id"] = None
            r["trigger_message_id"] = mid; r["attempts"] = int(r.get("attempts", 0)) + 1
            save_state()
            try:
                sent = await client.send_message(bet_entity, command)
            except Exception as exc:
                r["bet_status"] = "send_uncertain"; save_state()
                pause(f"第{r['issue']}期发送结果不确定：{exc}。为防重复，禁止自动重发"); return
            r["send_message_id"] = int(sent.id) if sent else None; r["bet_status"] = "sent"; save_state()
            log.info("已发送第%s期第%s关跟单：%s；等待本人成功/失败回执", r["issue"], level, command)

    async def on_result(event):
        async with lock:
            msg = event.message; mid = int(msg.id or 0)
            state["last_result_chat_id"] = max(state["last_result_chat_id"], mid)
            # Result channel is deliberately not used to decide win/loss; only the winner list is authoritative.
            log.info("收到开奖结果频道消息ID=%s（仅记录，不作为中奖结算依据）", mid); save_state()

    client.add_event_handler(on_bet, events.NewMessage(chats=bet_entity))
    client.add_event_handler(on_result, events.NewMessage(chats=result_entity))
    log.info("监听已启动：只跟随其他玩家成功回执；本人成功一次即锁定；失败/封盘才允许重试")
    try: await client.run_until_disconnected()
    finally: await client.disconnect()

if __name__ == "__main__":
    try: asyncio.run(main())
    except KeyboardInterrupt: log.info("收到退出信号")
