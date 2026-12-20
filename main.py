









#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Telegram PC28 11关监控程序

安全模式：
AUTO_BET_ENABLED=false
TEST_MODE=true

本版本只进行测试/只读监控，不发送真实投注。

主要修复：
1. 使用 StringSession。
2. 历史消息只在启动时扫描一次。
3. 不在每条新消息到来时重复扫描几千条历史。
4. 历史读取改为顺序执行，避免并发触发 FloodWait。
5. 只处理启动后新产生、且已经被下一条停止下注通知关闭的期数。
6. 缺少中奖名单、庄家汇总、哈希或PC28结果时不推进关数。
7. 期号不连续时暂停。
8. 豹子/豹豹统一归类为大单。
9. 只识别自己的名字和对应中奖类型。
10. 同一期测试投注只记录一次。
"""

import asyncio
import json
import logging
import os
import re
import sys
import time

from pathlib import Path
from dataclasses import dataclass
from typing import Optional

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError


# ============================================================
# 一、配置
# ============================================================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TELEGRAM_SESSION = os.environ["TELEGRAM_SESSION"].strip()

BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")

USER_NAME = os.getenv(
    "USER_NAME",
    "❄️❄️雪雪爆款"
)

AUTO_BET_ENABLED = (
    os.getenv("AUTO_BET_ENABLED", "false").lower() == "true"
)

TEST_MODE = (
    os.getenv("TEST_MODE", "true").lower() == "true"
)

BET_COMMAND_PREFIX = os.getenv("BET_COMMAND_PREFIX", "#")

HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "3000"))

STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))

# 实时消息缓存上限
CACHE_LIMIT = 5000


# ============================================================
# 二、11关投注表
# ============================================================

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

TYPE_WORDS = ("大单", "小双", "大双", "小单")

WINNER_TITLE = "恭喜在Wp28游戏中获胜的用户"

BANKER_TITLE = "庄家本局输赢与余额汇总"


# ============================================================
# 三、日志
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

log = logging.getLogger("pc28-monitor")


# ============================================================
# 四、状态管理
# ============================================================

def fresh_state():
    return {
        "level": 1,
        "paused": False,
        "pause_reason": "",
        "last_verified_issue": None,
        "processed_issues": [],
        "tested_odds_issues": [],
        "rounds": {},
        "pending_bet": None,
        "started_at": int(time.time()),
    }


def load_state():

    if not STATE_FILE.exists():
        log.info("没有旧状态文件，初始关数为第1关")
        return fresh_state()

    try:
        data = json.loads(
            STATE_FILE.read_text("utf-8")
        )

        s = fresh_state()
        s.update(data)

        if (
            not isinstance(s["level"], int)
            or s["level"] not in BET_LEVELS
        ):
            raise ValueError("关数不合法")

        if not isinstance(s["processed_issues"], list):
            raise ValueError("processed_issues 格式错误")

        if not isinstance(s["tested_odds_issues"], list):
            raise ValueError("tested_odds_issues 格式错误")

        # 旧版本遗留的未确认投注不能自动忽略
        old_pending = s.get("pending_bet")

        if old_pending:
            s["paused"] = True
            s["pause_reason"] = (
                "发现旧版本未确认投注记录，"
                "需要人工核对，禁止自动继续"
            )

        log.info("状态文件读取成功，当前关数=%s", s["level"])

        return s

    except Exception as e:

        log.exception("状态文件读取失败")

        s = fresh_state()
        s["paused"] = True
        s["pause_reason"] = f"状态文件异常：{e}"

        return s


state = load_state()


def save_state():

    STATE_FILE.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    tmp = STATE_FILE.with_suffix(".tmp")

    tmp.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    tmp.replace(STATE_FILE)


def pause(reason):

    state["paused"] = True
    state["pause_reason"] = reason

    save_state()

    log.error("程序暂停：%s", reason)


# ============================================================
# 五、消息结构
# ============================================================

@dataclass
class Msg:
    id: int
    date: float
    text: str


bet_messages = []
result_messages = []

startup_bet_max_id = 0
startup_result_max_id = 0

history_ready = False

processing_lock = asyncio.Lock()


# ============================================================
# 六、消息解析
# ============================================================

HASH_RE = re.compile(
    r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])"
)

STOP_RE = re.compile(
    r"(?:🚫\s*)?期号\s*[:：]?\s*(\d+)\s*停止下注"
)

ODDS_ISSUE_RE = re.compile(
    r"期号\s*[:：]?\s*(\d+)"
)

PC28_PATTERNS = (

    re.compile(
        r"(?:📢\s*)?"
        r"(?P<issue>\d+)\s*期\s*"
        r"(?P<a>\d)\s*\+\s*"
        r"(?P<b>\d)\s*\+\s*"
        r"(?P<c>\d)\s*=\s*"
        r"(?P<total>\d+)\s*"
        r"(?P<label>[^\r\n]*)"
    ),

    re.compile(
        r"(?:📢\s*)?"
        r"期号\s*[:：]?\s*(?P<issue>\d+)"
        r"[^\r\n]*?"
        r"(?P<a>\d)\s*\+\s*"
        r"(?P<b>\d)\s*\+\s*"
        r"(?P<c>\d)\s*=\s*"
        r"(?P<total>\d+)\s*"
        r"(?P<label>[^\r\n]*)"
    ),
)


def parse_stop(text):

    m = STOP_RE.search(text)

    if not m:
        return None

    return int(m.group(1))


def normalize_type(text):

    text = text.replace(" ", "")

    if "豹子" in text or "豹豹" in text:
        return "大单"

    found = [
        t for t in TYPE_WORDS
        if t in text
    ]

    if len(found) == 1:
        return found[0]

    return None


def parse_pc28(text):

    m = None

    for pattern in PC28_PATTERNS:

        m = pattern.search(text)

        if m:
            break

    if not m:
        return None

    issue = int(m.group("issue"))

    nums = [
        int(m.group("a")),
        int(m.group("b")),
        int(m.group("c")),
    ]

    total = int(m.group("total"))

    label = (m.group("label") or "").strip()

    if sum(nums) != total:
        raise ValueError(
            f"PC28和值不一致：{nums}，和值={total}"
        )

    leopard = (
        "豹子" in text
        or "豹豹" in text
    )

    if leopard:

        category = "大单"

    else:

        size = "大" if total >= 14 else "小"

        parity = "双" if total % 2 == 0 else "单"

        category = size + parity

    declared = normalize_type(label)

    if declared and declared != category:

        if not leopard:

            raise ValueError(
                f"PC28文字类型与计算结果不一致："
                f"{declared} != {category}"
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

    values = HASH_RE.findall(text)

    values = list(set(
        x.lower() for x in values
    ))

    if len(values) != 1:
        return None

    return values[0]


def parse_own_winner(text):

    if WINNER_TITLE not in text:
        return "uncertain", None

    own_lines = [
        line
        for line in text.splitlines()
        if USER_NAME in line
    ]

    # 标题存在，完整消息内容中没有本人名字
    # 按用户规则：完整名单无人中奖或没有本人名字，视为未中奖
    if not own_lines:
        return "absent", None

    found = set()

    for line in own_lines:

        if "豹子" in line or "豹豹" in line:
            found.add("大单")

        for t in TYPE_WORDS:

            if t in line:
                found.add(t)

    if len(found) == 1:

        return "present", next(iter(found))

    return "uncertain", None


def parse_odds(text):

    if "赔率" not in text and "封盘时间" not in text:
        return None

    m = ODDS_ISSUE_RE.search(text)

    if not m:
        return None

    return int(m.group(1))


# ============================================================
# 七、历史消息读取
# ============================================================

async def get_messages_once(client, entity, limit):

    output = []

    async for m in client.iter_messages(
        entity,
        limit=limit,
        reverse=True
    ):

        if not m.id or not m.message:
            continue

        output.append(
            Msg(
                id=m.id,
                date=m.date.timestamp(),
                text=m.message
            )
        )

    return output


async def initial_history_scan(client, bet_entity, result_entity):

    global bet_messages
    global result_messages
    global startup_bet_max_id
    global startup_result_max_id
    global history_ready

    log.info("开始一次性历史扫描")

    try:

        # 重要：顺序读取，不使用 gather 并发请求
        bet_messages = await get_messages_once(
            client,
            bet_entity,
            HISTORY_LIMIT
        )

        log.info(
            "投注群历史读取完成：%s条",
            len(bet_messages)
        )

        result_messages = await get_messages_once(
            client,
            result_entity,
            HISTORY_LIMIT
        )

        log.info(
            "开奖结果历史读取完成：%s条",
            len(result_messages)
        )

        startup_bet_max_id = max(
            (m.id for m in bet_messages),
            default=0
        )

        startup_result_max_id = max(
            (m.id for m in result_messages),
            default=0
        )

        # 历史数据只作为启动前消息基线。
        # 不根据不完整历史直接恢复关数。
        history_ready = True

        log.info(
            "历史扫描完成：投注群=%s，开奖结果=%s",
            len(bet_messages),
            len(result_messages)
        )

        log.info(
            "启动消息基线：群ID=%s，结果ID=%s",
            startup_bet_max_id,
            startup_result_max_id
        )

        log.warning(
            "启动历史不自动推进关数；"
            "只从启动后完整收到的新期数开始核验"
        )

    except FloodWaitError as e:

        pause(
            f"历史扫描触发Telegram限流：需要等待{e.seconds}秒。"
            "本次不重复发起历史扫描"
        )

    except Exception as e:

        pause(f"历史扫描失败：{e}")

    finally:

        if not history_ready:
            log.error("历史基线未建立，程序保持暂停保护")


# ============================================================
# 八、缓存新消息
# ============================================================

def add_message(cache, msg):

    if any(x.id == msg.id for x in cache):
        return

    cache.append(msg)

    cache.sort(key=lambda x: x.id)

    if len(cache) > CACHE_LIMIT:

        del cache[:-CACHE_LIMIT]


# ============================================================
# 九、整期配对
# ============================================================

def build_closed_rounds():

    stops = []

    for m in bet_messages:

        issue = parse_stop(m.text)

        if issue is not None:
            stops.append((m, issue))

    stops.sort(key=lambda x: x[0].id)

    pc_results = {}

    for m in result_messages:

        try:

            parsed = parse_pc28(m.text)

            if not parsed:
                continue

            issue = parsed["issue"]

            if issue in pc_results:

                old = pc_results[issue]["data"]

                if old != parsed:

                    raise ValueError(
                        f"同一期出现冲突PC28结果：{issue}"
                    )

            pc_results[issue] = {
                "data": parsed,
                "msg": m
            }

        except ValueError:
            raise

    completed = []

    # 只有下一条停止下注通知出现后，
    # 上一期的消息窗口才算关闭。
    for i in range(len(stops) - 1):

        stop_msg, issue = stops[i]

        next_stop_msg, _ = stops[i + 1]

        # 只处理程序启动后的新期数
        if stop_msg.id <= startup_bet_max_id:
            continue

        window = [
            m for m in bet_messages
            if stop_msg.id < m.id < next_stop_msg.id
        ]

        winners = [
            m for m in window
            if WINNER_TITLE in m.text
        ]

        bankers = [
            m for m in window
            if BANKER_TITLE in m.text
        ]

        # 缺少消息时不能当作无人中奖
        if len(winners) != 1 or len(bankers) != 1:
            log.warning(
                "第%s期尚不能核验：中奖名单=%s，庄家汇总=%s",
                issue,
                len(winners),
                len(bankers)
            )
            continue

        winner_msg = winners[0]
        banker_msg = bankers[0]

        wh = extract_hash(winner_msg.text)
        bh = extract_hash(banker_msg.text)

        if not wh or not bh:

            log.warning(
                "第%s期哈希无法唯一读取，暂停该期核验",
                issue
            )
            continue

        if wh != bh:

            log.error(
                "第%s期中奖名单哈希与庄家汇总哈希不一致",
                issue
            )
            continue

        # PC28数字期号必须与停止下注期号相同
        if issue not in pc_results:

            log.warning(
                "第%s期缺少相同数字期号的PC28结果",
                issue
            )
            continue

        own_status, own_type = parse_own_winner(
            winner_msg.text
        )

        if own_status == "uncertain":

            log.warning(
                "第%s期本人中奖状态无法唯一确认",
                issue
            )
            continue

        completed.append({

            "issue": issue,

            "stop_message_id": stop_msg.id,

            "winner_message_id": winner_msg.id,

            "banker_message_id": banker_msg.id,

            "hash": wh,

            "pc28": pc_results[issue]["data"],

            "pc28_message_id": pc_results[issue]["msg"].id,

            "own_status": own_status,

            "own_type": own_type,

        })

    completed.sort(
        key=lambda x: x["issue"]
    )

    return completed


# ============================================================
# 十、连续期号核验和关数推进
# ============================================================

def apply_verified_round(rd):

    if state["paused"]:
        return

    issue = int(rd["issue"])

    issue_text = str(issue)

    if issue_text in state["processed_issues"]:
        return

    last_issue = state["last_verified_issue"]

    # 后续期号必须连续，不能跳过中间期数
    if last_issue is not None:

        expected = int(last_issue) + 1

        if issue != expected:

            pause(
                f"期号不连续：上一期={last_issue}，"
                f"当前期={issue}，应为{expected}。"
                "禁止跳过期数"
            )

            return

    current_level = state["level"]

    if rd["own_status"] == "present":

        allowed_types = BET_LEVELS[current_level][:2]

        own_type = rd["own_type"]

        if own_type not in allowed_types:

            pause(
                f"{issue}期本人中奖类型={own_type}，"
                f"但当前第{current_level}关投注类型为"
                f"{allowed_types}，需要人工核对"
            )

            return

        state["level"] = 1

        log.info(
            "第%s期：本人命中，当前第%s关，重置为第1关",
            issue,
            current_level
        )

    elif rd["own_status"] == "absent":

        if current_level == 11:

            state["level"] = 1

            log.info(
                "第%s期：第11关未命中，重新回到第1关",
                issue
            )

        else:

            state["level"] = current_level + 1

            log.info(
                "第%s期：本人未中奖，第%s关进入第%s关",
                issue,
                current_level,
                state["level"]
            )

    else:

        pause(
            f"{issue}期本人中奖状态不明确"
        )

        return

    state["last_verified_issue"] = issue

    state["processed_issues"].append(issue_text)

    state["rounds"][issue_text] = rd

    state["processed_issues"] = (
        state["processed_issues"][-5000:]
    )

    save_state()

    log.info(
        "本期核验完成：期号=%s，下一关=%s",
        issue,
        state["level"]
    )


async def process_closed_rounds():

    async with processing_lock:

        if state["paused"]:
            return

        try:

            rounds = build_closed_rounds()

            if not rounds:
                return

            for rd in rounds:

                if state["paused"]:
                    break

                apply_verified_round(rd)

        except Exception as e:

            pause(f"整期核验异常：{e}")


# ============================================================
# 十一、测试投注指令
# ============================================================

def build_bet_command(level):

    a, b, amount = BET_LEVELS[level]

    return (
        f"{BET_COMMAND_PREFIX} "
        f"{a}{amount} {b}{amount}"
    )


async def test_bet(odds_issue):

    if state["paused"]:

        log.warning(
            "程序处于暂停状态，不生成投注指令"
        )

        return

    issue_text = str(odds_issue)

    if issue_text in state["tested_odds_issues"]:

        log.info(
            "期号%s已经生成过测试指令，不重复生成",
            odds_issue
        )

        return

    level = state["level"]

    command = build_bet_command(level)

    # 本版本不执行真实发送
    log.info(
        "[测试/只读] 本应发送：%s；期号=%s；第%s关",
        command,
        odds_issue,
        level
    )

    state["tested_odds_issues"].append(issue_text)

    state["tested_odds_issues"] = (
        state["tested_odds_issues"][-5000:]
    )

    save_state()


# ============================================================
# 十二、实时消息监听
# ============================================================

async def handle_new_message(event, bet_entity, result_entity):

    if not history_ready:
        return

    text = event.raw_text or ""

    if not text:
        return

    chat_id = event.chat_id

    msg = Msg(
        id=event.id,
        date=event.date.timestamp(),
        text=text
    )

    # 投注群消息
    if chat_id == bet_entity.id:

        add_message(
            bet_messages,
            msg
        )

        odds_issue = parse_odds(text)

        if odds_issue is not None:

            await test_bet(odds_issue)

        # 新停止下注通知可能关闭上一期窗口
        if parse_stop(text) is not None:

            await process_closed_rounds()

        # 新中奖名单/庄家消息到来时重新检查缓存
        if (
            WINNER_TITLE in text
            or BANKER_TITLE in text
        ):

            await process_closed_rounds()

    # PC28开奖结果频道消息
    elif chat_id == result_entity.id:

        add_message(
            result_messages,
            msg
        )

        if parse_pc28(text):

            await process_closed_rounds()


# ============================================================
# 十三、主程序
# ============================================================

async def main():

    if not TELEGRAM_SESSION:

        raise RuntimeError(
            "TELEGRAM_SESSION为空，请检查EthioDeploy环境变量"
        )

    log.info(
        "程序启动，正在检查Telegram Session"
    )

    client = TelegramClient(
        StringSession(TELEGRAM_SESSION),
        API_ID,
        API_HASH,
        flood_sleep_threshold=60
    )

    await client.start()

    log.info("Telegram登录连接成功")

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

    # 注册一个统一的新消息监听器
    @client.on(
        events.NewMessage(
            chats=[bet_entity, result_entity]
        )
    )
    async def on_new_message(event):

        try:

            await handle_new_message(
                event,
                bet_entity,
                result_entity
            )

        except FloodWaitError as e:

            pause(
                f"实时消息处理触发Telegram限流：{e.seconds}秒"
            )

        except Exception as e:

            pause(
                f"实时消息处理异常：{e}"
            )

            log.exception("实时消息处理错误")

    # 只在启动时扫描一次历史
    try:

        await initial_history_scan(
            client,
            bet_entity,
            result_entity
        )

    except FloodWaitError as e:

        pause(
            f"启动历史扫描限流：{e.seconds}秒"
        )

    if history_ready:

        log.info(
            "消息监听器已注册，等待Telegram新消息"
        )

    else:

        log.error(
            "历史基线未成功建立，程序保持保护状态"
        )

    await client.run_until_disconnected()


# ============================================================
# 十四、启动入口
# ============================================================

if __name__ == "__main__":

    try:

        asyncio.run(main())

    except KeyboardInterrupt:

        log.info("程序收到退出信号")

    except Exception:

        log.exception("程序发生致命错误")




