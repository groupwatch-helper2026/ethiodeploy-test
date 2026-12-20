










#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 11-level Telegram monitor. SAFE: simulated bets only; never sends bets."""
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

# Deliberately hard-coded safe mode. This version has NO send_message call.
AUTO_BET_ENABLED = False
TEST_MODE = True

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
HASH_RE = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
TYPE_WORDS = ("大单", "小双", "大双", "小单")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("pc28-monitor")


def fresh_state():
    return {
        "version": 4,
        "level": 1,
        "paused": False,
        "pause_reason": "",
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "processed_issues": [],
        "simulated_issues": [],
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
        s = fresh_state()
        return s
    try:
        old = json.loads(STATE_FILE.read_text("utf-8"))
        # Keep the previously stored level, but never silently trust old state logic.
        if old.get("version") != 4:
            s = fresh_state()
            old_level = old.get("level", 1)
            s["level"] = old_level if isinstance(old_level, int) and old_level in BET_LEVELS else 1
            old_bet_id = old.get("last_bet_chat_id")
            old_result_id = old.get("last_result_chat_id")
            # Migrate only the level and message cursors. Do not carry forward
            # old round decisions because their verification rules differed.
            old_pending = old.get("pending_bet")
            pending_is_safe_test_record = (not old_pending) or (isinstance(old_pending, dict) and old_pending.get("status") == "test_only")
            if isinstance(old_bet_id, int) and old_bet_id > 0 and isinstance(old_result_id, int) and old_result_id > 0 and not old.get("rounds") and pending_is_safe_test_record:
                s["last_bet_chat_id"] = old_bet_id
                s["last_result_chat_id"] = old_result_id
                if old.get("paused"):
                    s["paused"] = True
                    s["pause_reason"] = old.get("pause_reason") or "旧状态文件原本已暂停"
                log.warning("旧状态文件已安全迁移：保留第%s关和消息ID，不继承旧核验结果", s["level"])
                return s
            s["paused"] = True
            s["pause_reason"] = "检测到旧版本状态文件，或缺少可靠消息游标/存在未结算记录；已保留关数并暂停，需按实际中断情况核对历史。"
            return s
        s = fresh_state()
        s.update(old)
        if s["level"] not in BET_LEVELS:
            raise ValueError("状态文件关数不在1至11范围内")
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
    """Recognize only a formal odds notice that contains its numeric issue."""
    has_odds_marker = ("赔率" in text) or ("封盘时间" in text)
    if not has_odds_marker:
        return None
    issue = parse_issue(text)
    return issue


def looks_like_unbound_odds_detail(text: str) -> bool:
    """Detect odds-like/type-price rows for diagnostics, never bind without issue."""
    has_type = any(word in text for word in ("大单", "小双", "大双", "小单"))
    has_number = bool(re.search(r"\d{2,}", text))
    return has_type and has_number and parse_issue(text) is None


def parse_stop(text: str) -> Optional[int]:
    m = re.search(r"期号\s*[:：]?\s*(\d+)\s*停止下注", text)
    return int(m.group(1)) if m else None


def parse_pc28(text: str):
    # Expected examples: 3520776期 7+7+7=21 豹豹 豹子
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


def extract_hash(text: str):
    found = set(HASH_RE.findall(text))
    return next(iter(found)).lower() if len(found) == 1 else None


def own_winner_status(text: str):
    """Only read the user's own winner line; never use other players' lines."""
    if WINNER_TITLE not in text:
        return "not_a_list", None
    if len(text) >= 4080:
        return "uncertain", None
    # No hash or banker summary is required. The existence of this titled,
    # readable message establishes that a winner-list message was received.
    own_lines = [line for line in text.splitlines() if USER_NAME in line]
    if not own_lines:
        # Empty or non-empty complete list: absence is determined only from this full titled message.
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
        "simulated_command": None,
        "stop_message_id": None,
        "winner_message_id": None,
        "winner_text": None,
        "pc28": None,
        "pc28_message_id": None,
        "verified": False,
    })


def simulated_command(level: int):
    a, b, amount = BET_LEVELS[level]
    return f"# {a}{amount} {b}{amount}"


def close_missing_winner_windows(before_message_id: int, next_issue: Optional[int] = None):
    """
    A stop round's winner-list window ends when the next round's formal odds
    notice or next numeric stop notice arrives. If no winner-title message
    appeared in that window, the user-defined rule treats it as no winners.
    """
    for r in state["rounds"].values():
        stop_id = r.get("stop_message_id")
        if stop_id is None or stop_id >= before_message_id:
            continue
        if r.get("winner_message_id") is not None or r.get("verified"):
            continue
        # Do not close a round with the same issue's own odds notice.
        if next_issue is not None and r.get("issue") == next_issue:
            continue
        r["winner_message_id"] = before_message_id
        r["winner_text"] = ""
        r["winner_decision"] = "absent"
        r["winner_source"] = "no_winner_notice_before_next_round"
        log.info(
            "中奖名单窗口已结束，期间没有收到中奖名单；按无人中奖判输：期号=%s；停止通知ID=%s",
            r["issue"], stop_id
        )
    save_state()


def attach_winner_list(message_id: int, text: str):
    """Attach a winner announcement to the latest open stop-notice window."""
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

    # A list belongs to the most recent stop window before it, not every
    # older unfilled stop round. Older windows are closed as no-winner rounds.
    r = max(candidates, key=lambda item: item["stop_message_id"])
    for older in candidates:
        if older is r:
            continue
        older["winner_message_id"] = message_id
        older["winner_text"] = ""
        older["winner_decision"] = "absent"
        older["winner_source"] = "superseded_by_later_stop_window"
        log.info(
            "较早停止下注期在下一停止窗口前没有中奖名单，按无人中奖判输：期号=%s",
            older["issue"]
        )

    r["winner_message_id"] = message_id
    r["winner_text"] = text
    r["winner_source"] = "winner_announcement"
    save_state()
    log.info(
        "中奖名单已关联：期号=%s；停止通知ID=%s；名单ID=%s",
        r["issue"], r["stop_message_id"], message_id
    )
    if len(text) >= 4080:
        pause(f"第{r['issue']}期中奖名单消息可能被截断，不能判断名单是否完整")


def verify_ready_rounds():
    if state["paused"]:
        return

    # Only rounds with an actual simulated odds record affect the 11-level
    # progression. Stop/results without a simulated bet are tracked but skipped.
    rounds = sorted(state["rounds"].values(), key=lambda r: r["issue"])
    for r in rounds:
        issue = str(r["issue"])
        if r.get("verified") or issue in state["processed_issues"]:
            continue
        if not r.get("odds_seen") or r.get("bet_level") not in BET_LEVELS:
            continue

        needed = (
            r.get("stop_message_id") is not None
            and r.get("winner_message_id") is not None
            and r.get("pc28") is not None
        )
        if not needed:
            # Do not leapfrog an earlier simulated round that is still pending.
            break

        if r.get("odds_message_id") is None:
            pause(f"第{issue}期缺少有效赔率通知消息ID")
            return
        if r["odds_message_id"] >= r["stop_message_id"]:
            pause(f"第{issue}期赔率通知与停止下注通知的消息顺序异常")
            return
        if r["pc28"].get("issue") != r["issue"]:
            pause(f"第{issue}期停止下注期号与PC28数字期号不一致")
            return

        status = r.get("winner_decision")
        own_type = None
        if status not in ("present", "absent"):
            status, own_type = own_winner_status(r.get("winner_text") or "")
        elif status == "present":
            status, own_type = own_winner_status(r.get("winner_text") or "")

        if status not in ("present", "absent"):
            pause(f"第{issue}期中奖名单内容不完整或本人中奖类型无法识别")
            return

        bet_level = r["bet_level"]
        if status == "present":
            allowed = BET_LEVELS[bet_level][:2]
            if own_type not in allowed:
                pause(f"第{issue}期本人中奖类型{own_type}不属于当时第{bet_level}关的两项模拟投注，暂停核对")
                return
            state["level"] = 1
            log.info(
                "整期核验完成：期号=%s；本人中奖类型=%s；第%s关模拟命中；关数重置为第1关",
                issue, own_type, bet_level
            )
        else:
            state["level"] = 1 if bet_level == 11 else bet_level + 1
            log.info(
                "整期核验完成：期号=%s；本期没有本人中奖记录/没有中奖名单公告；第%s关模拟失败，下一关=%s",
                issue, bet_level, state["level"]
            )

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

    # Establish a startup baseline. Old history is deliberately NOT used to
    # advance levels. If messages arrived while the worker was offline, pause.
    current_bet_id, current_result_id = await asyncio.gather(
        latest_id(client, bet_entity), latest_id(client, result_entity)
    )
    old_bet_id = int(state.get("last_bet_chat_id", 0))
    old_result_id = int(state.get("last_result_chat_id", 0))
    if old_bet_id and current_bet_id > old_bet_id:
        pause(f"重启期间投注群有未处理消息：保存ID={old_bet_id}，当前最新ID={current_bet_id}；需按实际中断时间核对历史")
        await client.disconnect()
        raise RuntimeError(state["pause_reason"])
    if old_result_id and current_result_id > old_result_id:
        pause(f"重启期间开奖结果频道有未处理消息：保存ID={old_result_id}，当前最新ID={current_result_id}；需核对历史")
        await client.disconnect()
        raise RuntimeError(state["pause_reason"])

    state["last_bet_chat_id"] = current_bet_id
    state["last_result_chat_id"] = current_result_id
    save_state()

    log.info("Telegram登录成功；监控群=%s；开奖结果频道=%s", BET_CHAT, RESULT_CHAT)
    log.info("安全模式：AUTO_BET_ENABLED=%s TEST_MODE=%s；当前第%s关", AUTO_BET_ENABLED, TEST_MODE, state["level"])
    log.info("启动消息基线：投注群ID=%s；开奖结果频道ID=%s", current_bet_id, current_result_id)
    log.warning("历史消息不会自动推进关数；只处理启动基线之后新收到的消息")

    async def on_bet(event):
        async with lock:
            msg = event.message
            text = msg.message or ""
            mid = int(msg.id or 0)
            log.info("收到投注群新消息：ID=%s；文本前120字=%r", mid, text[:120])
            state["last_bet_chat_id"] = max(state["last_bet_chat_id"], mid)
            if state["paused"]:
                log.error("程序已暂停，忽略业务处理")
                save_state()
                return

            odds_issue = parse_odds(text)
            if odds_issue is not None:
                close_missing_winner_windows(mid, next_issue=odds_issue)
                r = round_for(odds_issue)
                if not r["odds_seen"]:
                    r["odds_seen"] = True
                    r["odds_message_id"] = mid
                    r["bet_level"] = state["level"]
                    command = simulated_command(state["level"])
                    r["simulated_command"] = command
                    state["simulated_issues"].append(str(odds_issue))
                    state["simulated_issues"] = state["simulated_issues"][-5000:]
                    log.info("[模拟投注，不会发送到Telegram] 期号=%s；第%s关；指令=%s", odds_issue, state["level"], command)
                else:
                    log.info("重复赔率通知：期号=%s；不重复生成模拟投注", odds_issue)
                save_state()
            elif "赔率" in text or "封盘时间" in text:
                log.warning("发现赔率通知标记，但没有解析到数字期号；不生成模拟投注、不绑定期号。消息ID=%s", mid)
            elif looks_like_unbound_odds_detail(text):
                log.warning("发现疑似赔率/类型金额明细，但消息没有数字期号；不生成模拟投注、不绑定期号。消息ID=%s", mid)

            stop_issue = parse_stop(text)
            if stop_issue is None and ("已经封盘" in text or "暂停投注" in text):
                log.warning("收到不带数字期号的封盘/暂停投注通知，无法绑定具体期号；消息ID=%s", mid)
            if stop_issue is not None:
                close_missing_winner_windows(mid, next_issue=stop_issue)
                r = round_for(stop_issue)
                if r["stop_message_id"] is not None and r["stop_message_id"] != mid:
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
            log.info("收到开奖结果频道新消息：ID=%s；文本前120字=%r", mid, text[:120])
            state["last_result_chat_id"] = max(state["last_result_chat_id"], mid)
            if state["paused"]:
                log.error("程序已暂停，忽略业务处理")
                save_state()
                return
            try:
                parsed = parse_pc28(text)
            except Exception as exc:
                pause(f"PC28结果解析异常：{exc}")
                return
            if parsed:
                r = round_for(parsed["issue"])
                if r["pc28"] and r["pc28"] != parsed:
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
    log.info("消息监听器已注册，开始持续监听新消息")
    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("收到退出信号")
