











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

# 安全模式：只模拟，不发送真实投注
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
        return fresh_state()

    try:
        old = json.loads(STATE_FILE.read_text("utf-8"))

        if old.get("version") != 4:
            s = fresh_state()
            old_level = old.get("level", 1)
            s["level"] = (
                old_level
                if isinstance(old_level, int) and old_level in BET_LEVELS
                else 1
            )

            old_bet_id = old.get("last_bet_chat_id")
            old_result_id = old.get("last_result_chat_id")
            old_pending = old.get("pending_bet")

            pending_is_safe_test_record = (
                not old_pending
                or (
                    isinstance(old_pending, dict)
                    and old_pending.get("status") == "test_only"
                )
            )

            if (
                isinstance(old_bet_id, int)
                and old_bet_id > 0
                and isinstance(old_result_id, int)
                and old_result_id > 0
                and not old.get("rounds")
                and pending_is_safe_test_record
            ):
                s["last_bet_chat_id"] = old_bet_id
                s["last_result_chat_id"] = old_result_id

                if old.get("paused"):
                    s["paused"] = True
                    s["pause_reason"] = (
                        old.get("pause_reason") or "旧状态文件原本已暂停"
                    )

                log.warning(
                    "旧状态文件已安全迁移：保留第%s关和消息ID",
                    s["level"],
                )
                return s

            s["paused"] = True
            s["pause_reason"] = (
                "检测到旧版本状态文件，或缺少可靠消息游标/存在未结算记录；"
                "已保留关数并暂停，需按实际中断情况核对历史。"
            )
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
    if "赔率" not in text and "封盘时间" not in text:
        return None
    return parse_issue(text)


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
    nums = [
        int(m.group("a")),
        int(m.group("b")),
        int(m.group("c")),
    ]
    total = int(m.group("total"))

    if sum(nums) != total:
        raise ValueError(
            f"PC28和值不一致：{nums}相加不等于{total}"
        )

    leopard = "豹子" in text or "豹豹" in text

    if leopard:
        result_type = "大单"
    else:
        result_type = (
            ("大" if total >= 14 else "小")
            + ("双" if total % 2 == 0 else "单")
        )

        declared = {
            word for word in TYPE_WORDS if word in text
        }

        if len(declared) > 1 or (
            declared and result_type not in declared
        ):
            raise ValueError(
                f"PC28文字类型与和值计算不一致："
                f"计算={result_type}，文字={sorted(declared)}"
            )

    return {
        "issue": issue,
        "numbers": nums,
        "sum": total,
        "type": result_type,
    }


def own_winner_status(text: str):
    """只识别用户自己的中奖记录，不读取其他玩家的中奖类型。"""

    if WINNER_TITLE not in text:
        return "not_a_list", None

    # Telegram消息可能被截断，不能把截断内容当成完整名单。
    if len(text) >= 4080:
        return "uncertain", None

    own_lines = [
        line
        for line in text.splitlines()
        if USER_NAME in line
    ]

    # 重点规则：
    # 收到标题明确的中奖名单消息，但名单内容为空，
    # 或名单中没有用户本人名字，都代表本人没有中奖。
    if not own_lines:
        return "absent", None

    found = set()

    for line in own_lines:
        if "豹子" in line or "豹豹" in line:
            found.add("大单")

        found.update(
            t for t in TYPE_WORDS if t in line
        )

    if len(found) == 1:
        return "present", next(iter(found))

    return "uncertain", None


def round_for(issue: int):
    key = str(issue)

    return state["rounds"].setdefault(
        key,
        {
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
        },
    )


def simulated_command(level: int):
    a, b, amount = BET_LEVELS[level]
    return f"# {a}{amount} {b}{amount}"


def attach_winner_list(message_id: int, text: str):
    # 只关联中奖名单。
    # 不核对庄家汇总，不核对哈希。

    open_rounds = [
        r
        for r in state["rounds"].values()
        if r.get("stop_message_id")
    ]

    if not open_rounds:
        log.warning(
            "收到中奖名单，但此前没有对应的停止下注通知；不关联。消息ID=%s",
            message_id,
        )
        return

    eligible = [
        r for r in open_rounds
        if r["stop_message_id"] < message_id
    ]

    eligible.sort(
        key=lambda item: item["stop_message_id"]
    )

    if not eligible:
        pause(
            f"消息ID={message_id}的中奖名单无法关联到停止下注窗口"
        )
        return

    r = eligible[-1]

    later_stops = [
        x["stop_message_id"]
        for x in open_rounds
        if x["stop_message_id"] > r["stop_message_id"]
    ]

    if later_stops and message_id > min(later_stops):
        pause(
            f"消息ID={message_id}跨越了下一期停止下注通知，"
            "无法确定期号归属"
        )
        return

    if (
        r["winner_message_id"] is not None
        and r["winner_message_id"] != message_id
    ):
        pause(
            f"第{r['issue']}期出现多条中奖名单，"
            "无法确定哪条是完整名单"
        )
        return

    r["winner_message_id"] = message_id
    r["winner_text"] = text

    save_state()

    if len(text) >= 4080:
        pause(
            f"第{r['issue']}期中奖名单消息可能被截断，"
            "不能判断名单是否完整"
        )


def verify_ready_rounds():
    if state["paused"]:
        return

    # 按数字期号顺序处理。
    # 前一期资料不完整时，不跳过前一期处理后一期。
    rounds = sorted(
        state["rounds"].values(),
        key=lambda r: r["issue"],
    )

    for r in rounds:
        issue = str(r["issue"])

        if (
            r["verified"]
            or issue in state["processed_issues"]
        ):
            continue

        # 只需要赔率通知、停止下注通知、中奖名单、PC28结果。
        # 不需要庄家汇总，也不需要哈希。
        needed = (
            r["odds_seen"]
            and r["stop_message_id"]
            and r["winner_message_id"]
            and r["pc28"]
        )

        if not needed:
            break

        if (
            r["odds_message_id"] is None
            or r["issue"] != int(issue)
        ):
            pause(
                f"第{issue}期缺少有效赔率通知或期号关联"
            )
            return

        if r["odds_message_id"] >= r["stop_message_id"]:
            pause(
                f"第{issue}期赔率通知与停止下注通知的消息顺序异常"
            )
            return

        if r["pc28"].get("issue") != r["issue"]:
            pause(
                f"第{issue}期停止下注期号与PC28数字期号不一致"
            )
            return

        status, own_type = own_winner_status(
            r["winner_text"] or ""
        )

        if status not in ("present", "absent"):
            pause(
                f"第{issue}期中奖名单内容不完整，"
                "或本人中奖类型无法识别"
            )
            return

        bet_level = r.get("bet_level")

        if bet_level not in BET_LEVELS:
            pause(
                f"第{issue}期没有保存当时的模拟关数，不能判断输赢"
            )
            return

        if status == "present":
            allowed = BET_LEVELS[bet_level][:2]

            if own_type not in allowed:
                pause(
                    f"第{issue}期本人中奖类型{own_type}不属于"
                    f"当时第{bet_level}关的两项模拟类型，暂停核对"
                )
                return

            state["level"] = 1

            log.info(
                "整期核验完成：期号=%s；本人中奖类型=%s；"
                "当时第%s关命中；关数重置为第1关",
                issue,
                own_type,
                bet_level,
            )

        else:
            state["level"] = (
                1 if bet_level == 11 else bet_level + 1
            )

            log.info(
                "整期核验完成：期号=%s；完整中奖名单没有本人名字"
                "（包括空白名单）；第%s关失败，下一关=%s",
                issue,
                bet_level,
                state["level"],
            )

        r["verified"] = True
        r["decision"] = status

        state["processed_issues"].append(issue)
        state["processed_issues"] = (
            state["processed_issues"][-5000:]
        )

        save_state()


async def latest_id(client, entity):
    msg = await client.get_messages(
        entity,
        limit=1,
    )
    return int(msg[0].id) if msg else 0


async def main():
    if not SESSION:
        raise RuntimeError(
            "TELEGRAM_SESSION为空，请检查EthioDeploy环境变量"
        )

    if state["paused"]:
        raise RuntimeError(
            "状态文件处于暂停保护：" + state["pause_reason"]
        )

    client = TelegramClient(
        StringSession(SESSION),
        API_ID,
        API_HASH,
    )

    await client.start()

    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)

    # 启动时建立消息基线。
    # 不擅自使用启动前历史消息推进关数。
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
        pause(
            f"重启期间投注群有未处理消息："
            f"保存ID={old_bet_id}，当前最新ID={current_bet_id}；"
            "需按实际中断时间核对历史"
        )

        await client.disconnect()
        raise RuntimeError(state["pause_reason"])

    if old_result_id and current_result_id > old_result_id:
        pause(
            f"重启期间开奖结果频道有未处理消息："
            f"保存ID={old_result_id}，当前最新ID={current_result_id}；"
            "需核对历史"
        )

        await client.disconnect()
        raise RuntimeError(state["pause_reason"])

    state["last_bet_chat_id"] = current_bet_id
    state["last_result_chat_id"] = current_result_id

    save_state()

    log.info(
        "Telegram登录成功；监控群=%s；开奖结果频道=%s",
        BET_CHAT,
        RESULT_CHAT,
    )

    log.info(
        "安全模式：AUTO_BET_ENABLED=%s TEST_MODE=%s；当前第%s关",
        AUTO_BET_ENABLED,
        TEST_MODE,
        state["level"],
    )

    log.info(
        "启动消息基线：投注群ID=%s；开奖结果频道ID=%s",
        current_bet_id,
        current_result_id,
    )

    log.warning(
        "历史消息不会自动推进关数；只处理启动基线之后新收到的消息"
    )

    async def on_bet(event):
        async with lock:
            msg = event.message
            text = msg.message or ""
            mid = int(msg.id or 0)

            log.info(
                "收到投注群新消息：ID=%s；文本前120字=%r",
                mid,
                text[:120],
            )

            state["last_bet_chat_id"] = max(
                state["last_bet_chat_id"],
                mid,
            )

            if state["paused"]:
                log.error("程序已暂停，忽略业务处理")
                save_state()
                return

            odds_issue = parse_odds(text)

            if odds_issue is not None:
                r = round_for(odds_issue)

                if not r["odds_seen"]:
                    r["odds_seen"] = True
                    r["odds_message_id"] = mid
                    r["bet_level"] = state["level"]

                    command = simulated_command(
                        state["level"]
                    )

                    r["simulated_command"] = command

                    state["simulated_issues"].append(
                        str(odds_issue)
                    )

                    state["simulated_issues"] = (
                        state["simulated_issues"][-5000:]
                    )

                    log.info(
                        "[模拟投注，不会发送到Telegram] "
                        "期号=%s；第%s关；指令=%s",
                        odds_issue,
                        state["level"],
                        command,
                    )

                else:
                    log.info(
                        "重复赔率通知：期号=%s；不重复生成模拟投注",
                        odds_issue,
                    )

                save_state()

            stop_issue = parse_stop(text)

            if stop_issue is not None:
                r = round_for(stop_issue)

                if (
                    r["stop_message_id"] is not None
                    and r["stop_message_id"] != mid
                ):
                    pause(
                        f"第{stop_issue}期出现重复停止下注通知"
                    )
                    return

                r["stop_message_id"] = mid

                log.info(
                    "识别停止下注通知：期号=%s；消息ID=%s",
                    stop_issue,
                    mid,
                )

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

            log.info(
                "收到开奖结果频道新消息：ID=%s；文本前120字=%r",
                mid,
                text[:120],
            )

            state["last_result_chat_id"] = max(
                state["last_result_chat_id"],
                mid,
            )

            if state["paused"]:
                log.error("程序已暂停，忽略业务处理")
                save_state()
                return

            try:
                parsed = parse_pc28(text)

            except Exception as exc:
                pause(
                    f"PC28结果解析异常：{exc}"
                )
                return

            if parsed:
                r = round_for(parsed["issue"])

                if r["pc28"] and r["pc28"] != parsed:
                    pause(
                        f"第{parsed['issue']}期出现互相矛盾的PC28开奖结果"
                    )
                    return

                r["pc28"] = parsed
                r["pc28_message_id"] = mid

                log.info(
                    "识别PC28开奖结果：期号=%s；和值=%s；类型=%s",
                    parsed["issue"],
                    parsed["sum"],
                    parsed["type"],
                )

                save_state()
                verify_ready_rounds()

            else:
                log.info(
                    "这条新消息不是可识别的PC28开奖结果"
                )

            save_state()

    client.add_event_handler(
        on_bet,
        events.NewMessage(chats=bet_entity),
    )

    client.add_event_handler(
        on_result,
        events.NewMessage(chats=result_entity),
    )

    log.info(
        "消息监听器已注册，开始持续监听新消息"
    )

    try:
        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        log.info("收到退出信号")



