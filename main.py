
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 Telegram monitor: other players' successful receipts trigger our bet."""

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


# ==================== Configuration ====================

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
    "下注失败", "投注失败", "余额不足",
    "余额不够", "投注拒绝", "下注拒绝",
)

RECONNECT_SECONDS = 15
SEND_TIMEOUT_SECONDS = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("pc28-monitor")


# ==================== Time ====================

def is_closing_time():
    now = datetime.now(LOCAL_TZ).time()
    return CLOSING_START <= now < CLOSING_END


# ==================== State ====================

def fresh_state():
    return {
        "version": 6,
        "level": 1,
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "rounds": {},
        "processed_issues": [],
        "trigger_open": False,
        "pending_key": None,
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
            raise ValueError("状态文件格式错误")

        level = old.get("level", 1)
        if not isinstance(level, int) or level not in BET_LEVELS:
            raise ValueError("当前关数无效")

        rounds = old.get("rounds", {})
        if not isinstance(rounds, dict):
            raise ValueError("rounds格式错误")

        s = fresh_state()
        s.update(old)
        s["version"] = 6
        s["level"] = level
        s["rounds"] = rounds
        s.setdefault("processed_issues", [])
        s.setdefault("safety_events", [])
        s.setdefault("trigger_open", False)
        s.setdefault("pending_key", None)
        s["_state_valid"] = True

        # 旧版本可能仍保存历史暂停标志；不让它永久锁死程序。
        s.pop("history_gap", None)
        s.pop("paused", None)
        s.pop("pause_reason", None)

        log.info("状态读取成功：当前第%s关", level)
        return s

    except Exception as exc:
        s = fresh_state()
        s["_state_valid"] = False
        s["safety_events"].append(
            f"状态文件读取失败：{exc}"
        )
        log.exception("状态文件损坏，禁止真实下注")
        return s


state = load_state()
lock = asyncio.Lock()


def save_state():
    if not state.get("_state_valid", True):
        log.error("状态文件无效，拒绝覆盖原状态")
        return

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")

    data = {
        k: v for k, v in state.items()
        if not k.startswith("_")
    }

    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, STATE_FILE)


def record_event(reason):
    log.error("记录提示：%s", reason)
    items = state.setdefault("safety_events", [])
    items.append({
        "time": int(time.time()),
        "reason": str(reason),
    })
    state["safety_events"] = items[-100:]
    save_state()


# ==================== Parsing ====================

def parse_issue(text: str) -> Optional[int]:
    patterns = (
        r"期号\s*[:：]?\s*(\d+)(?![0-9A-Za-z])",
        r"(?<![0-9A-Za-z])(\d{5,})\s*期",
    )

    for pattern in patterns:
        m = re.search(pattern, text)
        if m:
            return int(m.group(1))
    return None


def parse_stop(text: str) -> Optional[int]:
    m = re.search(
        r"期号\s*[:：]?\s*(\d+)\s*停止下注",
        text
    )
    return int(m.group(1)) if m else None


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
        raise ValueError("PC28和值计算不一致")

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


def own_winner_status(text: str):
    if WINNER_TITLE not in text:
        return "not_a_list"

    # 过长的名单可能被Telegram截断，不能直接判负。
    if len(text) >= 4080:
        return "uncertain"

    return "present" if USER_NAME in text else "absent"


# ==================== Round data ====================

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


def pending_round():
    key = state.get("pending_key")
    if not key:
        return None
    return state["rounds"].get(key)


# ==================== Betting ====================

def real_bet_command(level):
    a, b, amount = BET_LEVELS[level]
    return f"{a}{amount}{b}{amount}"


def command_bet_items(command):
    return [
        (m.group(1), int(m.group(2)))
        for m in re.finditer(
            r"(大单|小双|大双|小单)(\d+)",
            command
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


# ==================== Own receipt ====================

def attach_own_receipt(message_id, text):
    if USER_NAME not in text:
        return False

    success = is_success_message(text)
    failure = is_failure_message(text)

    if not success and not failure:
        return False

    candidates = []

    for key, r in state["rounds"].items():
        if r.get("bet_status") not in ("sending", "sent"):
            continue
        if r.get("receipt_message_id") is not None:
            continue
        if not receipt_matches_command(
            text, r.get("bet_command") or ""
        ):
            continue
        candidates.append((key, r))

    if len(candidates) != 1:
        log.warning(
            "本人回执无法唯一关联：消息ID=%s；候选数量=%s",
            message_id,
            len(candidates)
        )
        return True

    key, r = candidates[0]
    r["receipt_message_id"] = message_id
    r["receipt_text"] = text

    if failure:
        r["bet_status"] = "failed"
        record_event(
            "本人收到投注失败回执；本轮不会被当作成功"
        )
        save_state()
        return True

    r["bet_status"] = "confirmed"

    log.info(
        "本人下注成功已确认：关数=%s；期号=%s；消息ID=%s",
        r.get("bet_level"),
        r.get("issue"),
        message_id
    )
    save_state()
    return True


# ==================== Trigger from other players ====================

async def trigger_bet(client, bet_entity, message_id, text):
    # 本人的回执不能再次触发自己下注。
    if USER_NAME in text:
        return

    if not is_success_message(text):
        return

    # 同一轮只触发一次，直到收到停止下注通知。
    if state.get("trigger_open"):
        log.info(
            "同一轮已触发过下注，忽略其他玩家后续成功回执；消息ID=%s",
            message_id
        )
        return

    if not AUTO_BET_ENABLED:
        log.warning("自动下注开关关闭，只监听不下注")
        return

    if not state.get("_state_valid", True):
        log.error("状态文件无效，不发送真实投注")
        return

    if is_closing_time():
        log.warning("台湾时间19:00至19:30封盘，跳过本次触发")
        return

    # 前一期未结算时不冒险推进关数。
    unresolved = []
    for r in state["rounds"].values():
        if (
            r.get("issue") is not None
            and not r.get("verified")
            and r.get("bet_status") in (
                "sending", "sent", "confirmed", "failed",
                "send_uncertain"
            )
        ):
            unresolved.append(r)

    if unresolved:
        oldest = min(unresolved, key=lambda x: x["issue"])
        log.error(
            "前一期%s尚未结算，本次不发送新投注",
            oldest["issue"]
        )
        return

    level = state["level"]
    command = real_bet_command(level)

    # 先保存发送状态，避免断线后误以为没有发送过。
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
        "看到其他玩家投注成功，开始跟随下注：第%s关；指令=%s",
        level,
        command
    )

    # 发送前再次检查封盘时间。
    if is_closing_time():
        r["bet_status"] = "closed"
        state["trigger_open"] = False
        state["pending_key"] = None
        save_state()
        log.warning("发送前进入封盘时间，取消本次投注")
        return

    try:
        sent = await asyncio.wait_for(
            client.send_message(bet_entity, command),
            timeout=SEND_TIMEOUT_SECONDS
        )

        r["send_message_id"] = int(sent.id) if sent else None
        r["bet_status"] = "sent"
        save_state()

        log.info(
            "自己的投注指令已发送，等待本人成功回执；消息ID=%s",
            r["send_message_id"]
        )

    except Exception as exc:
        r["bet_status"] = "send_uncertain"
        save_state()
        record_event(
            f"发送结果不确定：{exc}；不会自动重复发送"
        )


# ==================== Stop notice association ====================

def attach_stop(message_id, issue):
    key = state.get("pending_key")
    pending = state["rounds"].get(key) if key else None

    target = round_for(issue)

    if target.get("stop_message_id") is not None:
        log.warning("第%s期重复收到停止下注通知", issue)
        return

    # 把刚才由其他玩家成功回执触发的临时轮次关联到实际期号。
    if pending and pending.get("issue") is None:
        target.update(pending)
        target["issue"] = issue
        target["stop_message_id"] = message_id

        del state["rounds"][key]
        state["pending_key"] = None
        state["trigger_open"] = False

        log.info(
            "本轮投注已关联实际期号：%s",
            issue
        )
    else:
        target["stop_message_id"] = message_id
        log.warning(
            "收到第%s期停止下注通知，但没有待关联的触发投注",
            issue
        )

        # 停止通知是下一轮边界；允许后续新一轮的成功消息触发。
        state["trigger_open"] = False
        state["pending_key"] = None

    save_state()


# ==================== Winner list ====================

def attach_winner_list(message_id, text):
    candidates = [
        r for r in state["rounds"].values()
        if r.get("issue") is not None
        and r.get("stop_message_id") is not None
        and r["stop_message_id"] < message_id
        and r.get("winner_message_id") is None
        and not r.get("verified")
    ]

    if not candidates:
        log.warning("收到中奖名单，但没有可关联的停止下注期")
        return

    r = max(candidates, key=lambda x: x["stop_message_id"])
    r["winner_message_id"] = message_id
    r["winner_text"] = text

    log.info("中奖名单已关联：期号=%s", r["issue"])

    if len(text) >= 4080:
        record_event(
            f"第{r['issue']}期名单可能不完整，暂不结算"
        )

    save_state()


# ==================== Settlement ====================

def verify_ready_rounds():
    if not state.get("_state_valid", True):
        return

    rounds = sorted(
        [
            r for r in state["rounds"].values()
            if r.get("issue") is not None
        ],
        key=lambda x: x["issue"]
    )

    for r in rounds:
        issue = str(r["issue"])

        if r.get("verified") or issue in state["processed_issues"]:
            continue

        if r.get("bet_status") != "confirmed":
            continue

        if (
            r.get("stop_message_id") is None
            or r.get("winner_message_id") is None
            or r.get("pc28") is None
        ):
            continue

        if r["pc28"].get("issue") != r["issue"]:
            record_event(
                f"第{issue}期PC28结果期号不一致"
            )
            continue

        status = own_winner_status(r.get("winner_text") or "")

        if status not in ("present", "absent"):
            log.warning("第%s期中奖名单不完整，暂不结算", issue)
            continue

        level = r.get("bet_level")
        if level not in BET_LEVELS:
            record_event(f"第{issue}期下注关数异常")
            continue

        if status == "present":
            state["level"] = 1
            log.info(
                "第%s期结算：名单出现本人昵称，下一关重置为第1关",
                issue
            )
        else:
            state["level"] = 1 if level == 11 else level + 1
            log.info(
                "第%s期结算：完整名单没有本人昵称；"
                "原第%s关未中；下一关=%s",
                issue,
                level,
                state["level"]
            )

        r["verified"] = True
        r["decision"] = status

        state["processed_issues"].append(issue)
        state["processed_issues"] = state["processed_issues"][-5000:]
        save_state()


# ==================== Telegram ====================

async def latest_id(client, entity):
    messages = await client.get_messages(entity, limit=1)
    return int(messages[0].id) if messages else 0


async def run_session():
    if not SESSION:
        raise RuntimeError("TELEGRAM_SESSION为空")

    client = TelegramClient(
        StringSession(SESSION),
        API_ID,
        API_HASH
    )

    try:
        await client.start()

        bet_entity = await client.get_entity(BET_CHAT)
        result_entity = await client.get_entity(RESULT_CHAT)

        current_bet_id, current_result_id = await asyncio.gather(
            latest_id(client, bet_entity),
            latest_id(client, result_entity)
        )

        old_bet_id = int(state.get("last_bet_chat_id", 0))
        old_result_id = int(state.get("last_result_chat_id", 0))

        if old_bet_id and current_bet_id > old_bet_id:
            log.warning(
                "重连期间投注群有新消息：旧游标=%s；当前=%s；"
                "不自动补发历史投注",
                old_bet_id,
                current_bet_id
            )

        if old_result_id and current_result_id > old_result_id:
            log.warning(
                "重连期间开奖结果频道有新消息：旧游标=%s；当前=%s；"
                "继续监听后续消息",
                old_result_id,
                current_result_id
            )

        state["last_bet_chat_id"] = current_bet_id
        state["last_result_chat_id"] = current_result_id
        save_state()

        log.info(
            "Telegram登录成功；投注群=%s；开奖结果频道=%s",
            BET_CHAT,
            RESULT_CHAT
        )
        log.info(
            "自动下注=%s；当前第%s关；台湾时间19:00至19:30封盘",
            AUTO_BET_ENABLED,
            state["level"]
        )

        if not state.get("_state_valid", True):
            log.error("状态文件无效：只监听，不会发送投注")

        # ---------------- Bet chat ----------------

        async def on_bet(event):
            async with lock:
                try:
                    msg = event.message
                    text = msg.message or ""
                    mid = int(msg.id or 0)

                    state["last_bet_chat_id"] = max(
                        state.get("last_bet_chat_id", 0),
                        mid
                    )

                    log.info(
                        "投注群消息：ID=%s；内容=%r",
                        mid,
                        text[:160]
                    )

                    # 首先识别本人回执，不能把自己的回执当成触发信号。
                    if attach_own_receipt(mid, text):
                        verify_ready_rounds()
                        save_state()
                        return

                    # 停止下注通知：将待处理投注关联到数字期号。
                    stop_issue = parse_stop(text)
                    if stop_issue is not None:
                        attach_stop(mid, stop_issue)
                        verify_ready_rounds()
                        save_state()
                        return

                    # 中奖名单。
                    if WINNER_TITLE in text:
                        attach_winner_list(mid, text)
                        verify_ready_rounds()
                        save_state()
                        return

                    # 其他玩家的成功回执触发自己的投注。
                    if is_failure_message(text):
                        log.info("检测到失败回执，不触发下注")
                        return

                    if is_success_message(text):
                        await trigger_bet(
                            client,
                            bet_entity,
                            mid,
                            text
                        )

                    verify_ready_rounds()
                    save_state()

                except Exception:
                    log.exception("投注群消息处理异常，继续监听")

        # ---------------- Result channel ----------------

        async def on_result(event):
            async with lock:
                try:
                    msg = event.message
                    text = msg.message or ""
                    mid = int(msg.id or 0)

                    state["last_result_chat_id"] = max(
                        state.get("last_result_chat_id", 0),
                        mid
                    )

                    log.info(
                        "开奖结果频道消息：ID=%s；内容=%r",
                        mid,
                        text[:160]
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
                                f"第{parsed['issue']}期出现不同的开奖结果"
                            )
                            return

                        r["pc28"] = parsed
                        r["pc28_message_id"] = mid

                        log.info(
                            "开奖结果已识别：期号=%s；和值=%s；类型=%s",
                            parsed["issue"],
                            parsed["sum"],
                            parsed["type"]
                        )

                        save_state()
                        verify_ready_rounds()

                    else:
                        log.info("这条消息不是可识别的PC28开奖结果")

                    save_state()

                except Exception:
                    log.exception("开奖结果处理异常，继续监听")

        client.add_event_handler(
            on_bet,
            events.NewMessage(chats=bet_entity)
        )
        client.add_event_handler(
            on_result,
            events.NewMessage(chats=result_entity)
        )

        log.info("监听器已注册，开始持续监听")
        await client.run_until_disconnected()

    finally:
        await client.disconnect()


# ==================== Reconnect ====================

async def main():
    while True:
        try:
            await run_session()
            log.warning(
                "Telegram连接断开，%s秒后重新连接",
                RECONNECT_SECONDS
            )

        except asyncio.CancelledError:
            raise

        except KeyboardInterrupt:
            raise

        except Exception:
            log.exception(
                "连接或监听异常，%s秒后自动重试",
                RECONNECT_SECONDS
            )

        await asyncio.sleep(RECONNECT_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("程序退出")
