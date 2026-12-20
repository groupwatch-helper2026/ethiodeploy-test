










#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 11-level Telegram monitor with guarded real betting."""
import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ---------------- Configuration ----------------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"].strip()
BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))

# Real betting is deliberately opt-in through EthioDeploy Environment Variables.
# Set AUTO_BET_ENABLED=false in EthioDeploy to disable sending. The default is
# true because the user explicitly requested real automatic betting.
AUTO_BET_ENABLED = os.getenv("AUTO_BET_ENABLED", "true").strip().lower() == "true"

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
TYPE_WORDS = ("大单", "小双", "大双", "小单")
SUCCESS_WORDS = ("下注成功", "投注成功")
FAILURE_WORDS = ("下注失败", "投注失败", "余额不足", "余额不够", "投注拒绝", "下注拒绝")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("pc28-monitor")


def fresh_state():
    return {
        "version": 5,
        "level": 1,
        "paused": False,
        "pause_reason": "",
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "processed_issues": [],
        "rounds": {},
        "started_at": int(time.time()),
    }


def save_state():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def load_state():
    if not STATE_FILE.exists():
        return fresh_state()
    try:
        old = json.loads(STATE_FILE.read_text("utf-8"))
        if old.get("version") == 5:
            s = fresh_state()
            s.update(old)
            if not isinstance(s.get("level"), int) or s["level"] not in BET_LEVELS:
                raise ValueError("状态文件关数不在1至11范围内")
            return s

        # Migrate simulation-era state: preserve the level and message cursors,
        # but never treat simulated rounds as real bets or real outcomes.
        s = fresh_state()
        old_level = old.get("level", 1)
        s["level"] = old_level if isinstance(old_level, int) and old_level in BET_LEVELS else 1
        for key in ("last_bet_chat_id", "last_result_chat_id"):
            value = old.get(key, 0)
            s[key] = value if isinstance(value, int) and value >= 0 else 0
        if old.get("paused"):
            s["paused"] = True
            s["pause_reason"] = old.get("pause_reason") or "旧状态文件原本已暂停"
        log.warning("旧模拟状态已迁移：保留第%s关和消息游标；旧模拟记录不会当作真实下注结算", s["level"])
        return s
    except Exception as exc:
        s = fresh_state()
        s["paused"] = True
        s["pause_reason"] = f"状态文件无法安全读取：{exc}"
        return s


state = load_state()
lock = asyncio.Lock()


def pause(reason: str):
    state["paused"] = True
    state["pause_reason"] = reason
    save_state()
    log.error("程序进入暂停保护：%s", reason)


def parse_issue(text: str) -> Optional[int]:
    m = re.search(r"期号\s*[:：]?\s*(\d+)", text)
    return int(m.group(1)) if m else None


def parse_odds(text: str) -> Optional[int]:
    if "赔率" not in text and "封盘时间" not in text:
        return None
    return parse_issue(text)


def looks_like_unbound_odds_detail(text: str) -> bool:
    has_type = any(word in text for word in TYPE_WORDS)
    has_number = bool(re.search(r"\d{2,}", text))
    return has_type and has_number and parse_issue(text) is None


def parse_stop(text: str) -> Optional[int]:
    m = re.search(r"期号\s*[:：]?\s*(\d+)\s*停止下注", text)
    return int(m.group(1)) if m else None


def parse_pc28(text: str):
    m = re.search(
        r"(?:(?:📢\s*)?(?P<issue>\d+)\s*期|期号\s*[:：]?\s*(?P<issue2>\d+))"
        r"[^\r\n]*?(?P<a>\d)\s*\+\s*(?P<b>\d)\s*\+\s*(?P<c>\d)\s*=\s*(?P<total>\d+)",
        text,
    )
    if not m:
        return None
    issue = int(m.group("issue") or m.group("issue2"))
    nums = [int(m.group("a")), int(m.group("b")), int(m.group("c"))]
    total = int(m.group("total"))
    if sum(nums) != total:
        raise ValueError(f"PC28和值不一致：{nums}相加不等于{total}")
    leopard = "豹子" in text or "豹豹" in text
    if leopard:
        result_type = "大单"
    else:
        result_type = ("大" if total >= 14 else "小") + ("双" if total % 2 == 0 else "单")
        declared = {word for word in TYPE_WORDS if word in text}
        if len(declared) > 1 or (declared and result_type not in declared):
            raise ValueError(f"PC28文字类型与和值计算不一致：计算={result_type}，文字={sorted(declared)}")
    return {"issue": issue, "numbers": nums, "sum": total, "type": result_type}


def own_winner_status(text: str):
    if WINNER_TITLE not in text:
        return "not_a_list", None
    if len(text) >= 4080:
        return "uncertain", None
    own_lines = [line for line in text.splitlines() if USER_NAME in line]
    if not own_lines:
        return "absent", None
    found = set()
    for line in own_lines:
        if "豹子" in line or "豹豹" in line:
            found.add("大单")
        found.update(t for t in TYPE_WORDS if t in line)
    if len(found) == 1:
        return "present", next(iter(found))
    return "uncertain", None


def round_for(issue: int):
    key = str(issue)
    return state["rounds"].setdefault(key, {
        "issue": issue,
        "odds_message_id": None,
        "odds_seen": False,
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
    })


def real_bet_command(level: int):
    a, b, amount = BET_LEVELS[level]
    # Exact compact command format previously specified for the betting group.
    return f"{a}{amount}{b}{amount}"


def close_missing_winner_windows(before_message_id: int, next_issue: Optional[int] = None):
    for r in state["rounds"].values():
        stop_id = r.get("stop_message_id")
        if stop_id is None or stop_id >= before_message_id:
            continue
        if r.get("winner_message_id") is not None or r.get("verified"):
            continue
        if next_issue is not None and r.get("issue") == next_issue:
            continue
        r["winner_message_id"] = before_message_id
        r["winner_text"] = ""
        r["winner_decision"] = "absent"
        r["winner_source"] = "no_winner_notice_before_next_round"
        log.info("第%s期中奖名单窗口结束，期间没有名单公告；按无人中奖处理", r["issue"])
    save_state()


def attach_winner_list(message_id: int, text: str):
    candidates = [
        r for r in state["rounds"].values()
        if r.get("stop_message_id") is not None
        and r["stop_message_id"] < message_id
        and r.get("winner_message_id") is None
        and not r.get("verified")
    ]
    if not candidates:
        log.warning("收到中奖名单，但没有尚未关闭的停止下注窗口；消息ID=%s，不关联", message_id)
        return
    r = max(candidates, key=lambda item: item["stop_message_id"])
    for older in candidates:
        if older is r:
            continue
        older["winner_message_id"] = message_id
        older["winner_text"] = ""
        older["winner_decision"] = "absent"
        older["winner_source"] = "superseded_by_later_stop_window"
        log.info("较早的第%s期没有对应名单，按无人中奖处理", older["issue"])
    r["winner_message_id"] = message_id
    r["winner_text"] = text
    r["winner_source"] = "winner_announcement"
    save_state()
    log.info("中奖名单关联：期号=%s；停止通知ID=%s；名单ID=%s", r["issue"], r["stop_message_id"], message_id)
    if len(text) >= 4080:
        pause(f"第{r['issue']}期中奖名单可能被截断，无法确认完整性")


def attach_bet_receipt(message_id: int, text: str):
    if USER_NAME not in text:
        return False
    is_success = any(word in text for word in SUCCESS_WORDS)
    is_failure = any(word in text for word in FAILURE_WORDS)
    if not is_success and not is_failure:
        return False

    issue = parse_issue(text)
    if issue is not None:
        r = state["rounds"].get(str(issue))
        candidates = [r] if r else []
    else:
        candidates = [
            r for r in state["rounds"].values()
            if r.get("bet_status") in ("sending", "sent", "confirmed")
            and r.get("receipt_message_id") is None
        ]
    candidates = [r for r in candidates if r and r.get("bet_status") in ("sending", "sent") and r.get("receipt_message_id") is None]

    # 修改仅限于这里：
    # 哈希期号无法解析成数字、且无法唯一关联时，不再因此触发暂停。
    # 不把这条回执认定为成功，也不推进关数。
    if len(candidates) != 1:
        log.warning(
            "收到疑似本人投注回执，但无法唯一关联期号；不因哈希期号关联失败而暂停；"
            "消息ID=%s；候选数量=%s",
            message_id,
            len(candidates),
        )
        return True

    r = candidates[0]
    r["receipt_message_id"] = message_id
    r["receipt_text"] = text
    if is_failure:
        r["bet_status"] = "failed"
        save_state()
        pause(f"第{r['issue']}期收到本人投注失败/余额不足回执；没有推进关数")
        return True
    r["bet_status"] = "confirmed"
    log.info("本人真实下注收到成功回执：期号=%s；回执消息ID=%s", r["issue"], message_id)
    save_state()
    return True


def verify_ready_rounds():
    if state["paused"]:
        return
    rounds = sorted(state["rounds"].values(), key=lambda r: r["issue"])
    for r in rounds:
        issue = str(r["issue"])
        if r.get("verified") or issue in state["processed_issues"]:
            continue
        if not r.get("odds_seen"):
            continue
        if r.get("bet_status") == "failed":
            pause(f"第{issue}期真实下注失败，停止自动处理")
            return
        if r.get("bet_status") != "confirmed":
            # Never settle or advance without an explicit personal success receipt.
            continue
        needed = (
            r.get("stop_message_id") is not None
            and r.get("winner_message_id") is not None
            and r.get("pc28") is not None
        )
        if not needed:
            break
        if r.get("odds_message_id") is None or r["odds_message_id"] >= r["stop_message_id"]:
            pause(f"第{issue}期赔率通知与停止下注通知顺序异常")
            return
        if r["pc28"].get("issue") != r["issue"]:
            pause(f"第{issue}期停止下注期号与PC28数字期号不一致")
            return

        status, own_type = own_winner_status(r.get("winner_text") or "")
        if status not in ("present", "absent"):
            pause(f"第{issue}期中奖名单不完整或本人中奖类型无法识别")
            return
        bet_level = r["bet_level"]
        if status == "present":
            allowed = BET_LEVELS[bet_level][:2]
            if own_type not in allowed:
                pause(f"第{issue}期本人中奖类型{own_type}不属于当时第{bet_level}关的投注类型，暂停核对")
                return
            state["level"] = 1
            log.info("真实结算：期号=%s；本人中奖类型=%s；第%s关命中；重置第1关", issue, own_type, bet_level)
        else:
            state["level"] = 1 if bet_level == 11 else bet_level + 1
            log.info("真实结算：期号=%s；完整名单中没有本人中奖记录；第%s关未中；下一关=%s", issue, bet_level, state["level"])

        r["verified"] = True
        r["decision"] = status
        state["processed_issues"].append(issue)
        state["processed_issues"] = state["processed_issues"][-5000:]
        save_state()


async def latest_id(client, entity):
    msg = await client.get_messages(entity, limit=1)
    return int(msg[0].id) if msg else 0


async def main():
    if not SESSION:
        raise RuntimeError("TELEGRAM_SESSION为空，请检查EthioDeploy环境变量")
    if state["paused"]:
        raise RuntimeError("状态文件处于暂停保护：" + state["pause_reason"])

    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
    await client.start()
    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)

    current_bet_id, current_result_id = await asyncio.gather(
        latest_id(client, bet_entity), latest_id(client, result_entity)
    )
    old_bet_id = int(state.get("last_bet_chat_id", 0))
    old_result_id = int(state.get("last_result_chat_id", 0))
    if old_bet_id and current_bet_id > old_bet_id:
        pause(f"重启期间投注群有未处理消息：保存ID={old_bet_id}，当前最新ID={current_bet_id}；需先核对历史，未自动补下注")
        await client.disconnect()
        raise RuntimeError(state["pause_reason"])
    if old_result_id and current_result_id > old_result_id:
        pause(f"重启期间开奖结果频道有未处理消息：保存ID={old_result_id}，当前最新ID={current_result_id}；需先核对历史")
        await client.disconnect()
        raise RuntimeError(state["pause_reason"])

    state["last_bet_chat_id"] = current_bet_id
    state["last_result_chat_id"] = current_result_id
    save_state()

    log.info("Telegram登录成功；监控群=%s；开奖结果频道=%s", BET_CHAT, RESULT_CHAT)
    log.info("真实下注开关 AUTO_BET_ENABLED=%s；当前第%s关", AUTO_BET_ENABLED, state["level"])
    log.info("启动消息基线：投注群ID=%s；开奖结果频道ID=%s", current_bet_id, current_result_id)
    if not AUTO_BET_ENABLED:
        log.warning("真实下注开关未开启：只监听，不会发送投注指令")

    async def on_bet(event):
        async with lock:
            msg = event.message
            text = msg.message or ""
            mid = int(msg.id or 0)
            state["last_bet_chat_id"] = max(state["last_bet_chat_id"], mid)
            log.info("收到投注群新消息：ID=%s；文本前120字=%r", mid, text[:120])
            if state["paused"]:
                save_state()
                return

            # Process a bot receipt before other text classification.
            if attach_bet_receipt(mid, text):
                verify_ready_rounds()
                save_state()
                return

            odds_issue = parse_odds(text)
            if odds_issue is not None:
                close_missing_winner_windows(mid, next_issue=odds_issue)
                r = round_for(odds_issue)
                if not r["odds_seen"]:
                    if not AUTO_BET_ENABLED:
                        r["odds_seen"] = True
                        r["bet_level"] = state["level"]
                        r["bet_status"] = "disabled"
                        log.warning("识别到赔率通知但真实下注开关关闭；未发送任何投注：期号=%s", odds_issue)
                    else:
                        # Do not place a second round while a previous send has
                        # an unresolved/ambiguous receipt.
                        pending = [x for x in state["rounds"].values() if x.get("bet_status") in ("sending", "sent") and x.get("receipt_message_id") is None]
                        if pending:
                            pause(f"第{odds_issue}期到来时，前一期投注回执仍未确认；为防止重复或错期下注，暂停")
                            return
                        r["odds_seen"] = True
                        r["odds_message_id"] = mid
                        r["bet_level"] = state["level"]
                        command = real_bet_command(state["level"])
                        r["bet_command"] = command
                        r["bet_status"] = "sending"
                        save_state()  # Persist before sending to prevent duplicate sends after restart.
                        log.warning("准备发送真实投注：期号=%s；第%s关；指令=%s", odds_issue, state["level"], command)
                        try:
                            sent = await client.send_message(bet_entity, command)
                        except Exception as exc:
                            r["bet_status"] = "send_uncertain"
                            save_state()
                            pause(f"第{odds_issue}期发送投注时发生异常，发送结果不确定：{exc}；请先检查群内是否已发出，禁止自动重发")
                            return
                        r["send_message_id"] = int(sent.id) if sent else None
                        r["bet_status"] = "sent"
                        save_state()
                        log.info("投注指令已发出，等待机器人对本人回执；期号=%s；消息ID=%s", odds_issue, r["send_message_id"])
                else:
                    log.info("重复赔率通知：期号=%s；不重复发送", odds_issue)
                save_state()
            elif "赔率" in text or "封盘时间" in text:
                log.warning("赔率通知缺少数字期号；不下注、不绑定期号。消息ID=%s", mid)
            elif looks_like_unbound_odds_detail(text):
                log.warning("疑似赔率明细但缺少数字期号；不下注、不绑定期号。消息ID=%s", mid)

            stop_issue = parse_stop(text)
            if stop_issue is None and ("已经封盘" in text or "暂停投注" in text):
                log.warning("收到不带数字期号的封盘/暂停投注通知，无法绑定期号；消息ID=%s", mid)
            if stop_issue is not None:
                close_missing_winner_windows(mid, next_issue=stop_issue)
                r = round_for(stop_issue)
                if r.get("stop_message_id") is not None and r["stop_message_id"] != mid:
                    pause(f"第{stop_issue}期出现重复停止下注通知")
                    return
                r["stop_message_id"] = mid
                log.info("识别停止下注通知：期号=%s；消息ID=%s", stop_issue, mid)
                save_state()

            if WINNER_TITLE in text:
                attach_winner_list(mid, text)
            verify_ready_rounds()
            save_state()

    async def on_result(event):
        async with lock:
            msg = event.message
            text = msg.message or ""
            mid = int(msg.id or 0)
            state["last_result_chat_id"] = max(state["last_result_chat_id"], mid)
            log.info("收到开奖结果频道新消息：ID=%s；文本前120字=%r", mid, text[:120])
            if state["paused"]:
                save_state()
                return
            try:
                parsed = parse_pc28(text)
            except Exception as exc:
                pause(f"PC28结果解析异常：{exc}")
                return
            if parsed:
                r = round_for(parsed["issue"])
                if r.get("pc28") and r["pc28"] != parsed:
                    pause(f"第{parsed['issue']}期出现互相矛盾的PC28开奖结果")
                    return
                r["pc28"] = parsed
                r["pc28_message_id"] = mid
                log.info("识别PC28开奖结果：期号=%s；和值=%s；类型=%s", parsed["issue"], parsed["sum"], parsed["type"])
                save_state()
                verify_ready_rounds()
            else:
                log.info("这条新消息不是可识别的PC28开奖结果")
            save_state()

    client.add_event_handler(on_bet, events.NewMessage(chats=bet_entity))
    client.add_event_handler(on_result, events.NewMessage(chats=result_entity))
    log.info("消息监听器已注册，开始持续监听")
    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("收到退出信号")
