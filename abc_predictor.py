
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
PC28 ABC 独立预测程序 V3
只预测 A、B，不预测 C。
只做模拟盈亏统计，不会真实下注。

环境变量：
API_ID
API_HASH
ABC_TELEGRAM_SESSION

重要：
ABC_TELEGRAM_SESSION 必须是独立 Telegram Session，
不能使用原跟单机器人的 TELEGRAM_SESSION。
"""

import os
import re
import asyncio
import logging
import sqlite3
from datetime import datetime, timezone
from collections import Counter

from telethon import TelegramClient, events
from telethon.sessions import StringSession


# ==================================================
# 配置
# ==================================================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
ABC_SESSION = os.environ["ABC_TELEGRAM_SESSION"]

RESULT_CHANNEL = "@pc28"

DB_FILE = "abc_history.sqlite3"
HISTORY_LIMIT = 5000

# 每个位置每期模拟投注金额
STAKE = 100.0

# 含本金的总返还倍数
GROSS_MULTIPLIER = 9.98

# 命中净盈利：100 × (9.98 - 1) = 898
# 未中净亏损：-100

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("ABC-Predictor")

client = TelegramClient(
    StringSession(ABC_SESSION),
    API_ID,
    API_HASH
)

db = sqlite3.connect(DB_FILE)
db.row_factory = sqlite3.Row

db.execute("""
CREATE TABLE IF NOT EXISTS results (
    issue TEXT PRIMARY KEY,
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    c INTEGER NOT NULL,
    total INTEGER NOT NULL,
    saved_at TEXT
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS predictions (
    issue TEXT PRIMARY KEY,
    pred_a INTEGER NOT NULL,
    pred_b INTEGER NOT NULL,
    score_a REAL NOT NULL,
    score_b REAL NOT NULL,
    actual_a INTEGER,
    actual_b INTEGER,
    hit_a INTEGER,
    hit_b INTEGER,
    pnl_a REAL,
    pnl_b REAL,
    settled INTEGER DEFAULT 0,
    created_at TEXT
)
""")

db.commit()

process_lock = asyncio.Lock()

BOOTSTRAPPING = True
QUEUED_EVENTS = []


# ==================================================
# 开奖消息解析
# ==================================================

RESULT_PATTERN = re.compile(
    r"(\d{6,})\s*期[\s\S]*?"
    r"(\d)\s*\+\s*(\d)\s*\+\s*(\d)\s*=\s*(\d+)"
)


def parse_result(message):
    if not message:
        return None

    match = RESULT_PATTERN.search(message)

    if not match:
        return None

    issue, a, b, c, total = match.groups()

    return {
        "issue": issue,
        "a": int(a),
        "b": int(b),
        "c": int(c),
        "total": int(total)
    }


# ==================================================
# 历史数据
# ==================================================

def get_history(before_issue=None, limit=500):
    if before_issue is None:
        rows = db.execute("""
            SELECT issue, a, b, c
            FROM results
            ORDER BY CAST(issue AS INTEGER) DESC
            LIMIT ?
        """, (limit,)).fetchall()
    else:
        rows = db.execute("""
            SELECT issue, a, b, c
            FROM results
            WHERE CAST(issue AS INTEGER) < CAST(? AS INTEGER)
            ORDER BY CAST(issue AS INTEGER) DESC
            LIMIT ?
        """, (str(before_issue), limit)).fetchall()

    return list(reversed(rows))


# ==================================================
# 预测模型
# ==================================================

def normalize(scores):
    total = sum(scores.values())

    if total <= 0:
        return {i: 0.1 for i in range(10)}

    return {
        i: scores[i] / total
        for i in range(10)
    }


def frequency_score(values):
    counts = Counter(values)
    total = len(values)

    if total == 0:
        return {i: 0.1 for i in range(10)}

    return normalize({
        i: counts.get(i, 0) / total
        for i in range(10)
    })


def recency_score(values):
    scores = {i: 0.0 for i in range(10)}

    for age, number in enumerate(reversed(values)):
        scores[number] += 0.97 ** age

    return normalize(scores)


def omission_score(values):
    """
    计算数字距离上次出现的间隔。
    这只是启发式指标，不代表遗漏越久越容易出现。
    """

    if not values:
        return {i: 0.1 for i in range(10)}

    gaps = {}

    for digit in range(10):
        last_position = None

        for index in range(len(values) - 1, -1, -1):
            if values[index] == digit:
                last_position = index
                break

        if last_position is None:
            gap = len(values)
        else:
            gap = len(values) - 1 - last_position

        gaps[digit] = float(gap + 1)

    return normalize(gaps)


def position_scores(values):
    if not values:
        return {i: 0.1 for i in range(10)}

    long_values = values[-300:]
    medium_values = values[-100:]
    short_values = values[-30:]

    long_score = frequency_score(long_values)
    medium_score = frequency_score(medium_values)
    short_score = frequency_score(short_values)
    recent_score = recency_score(values[-100:])
    gap_score = omission_score(values[-100:])

    combined = {}

    for digit in range(10):
        combined[digit] = (
            long_score[digit] * 0.20
            + medium_score[digit] * 0.25
            + short_score[digit] * 0.25
            + recent_score[digit] * 0.20
            + gap_score[digit] * 0.10
        )

    return normalize(combined)


def make_prediction(before_issue=None):
    history = get_history(before_issue, limit=500)

    if len(history) < 30:
        return None

    a_values = [row["a"] for row in history]
    b_values = [row["b"] for row in history]

    score_a = position_scores(a_values)
    score_b = position_scores(b_values)

    # 同时考虑 A、B 历史组合关系。
    pair_counts = Counter(
        (row["a"], row["b"])
        for row in history[-300:]
    )

    pair_total = sum(pair_counts.values())

    best_pair = None
    best_score = -1

    for a in range(10):
        for b in range(10):
            pair_probability = (
                pair_counts.get((a, b), 0) + 1
            ) / (pair_total + 100)

            combined_score = (
                score_a[a] * 0.45
                + score_b[b] * 0.45
                + pair_probability * 0.10
            )

            if combined_score > best_score:
                best_score = combined_score
                best_pair = (a, b)

    a, b = best_pair

    return {
        "a": a,
        "b": b,
        "score_a": score_a[a] * 100,
        "score_b": score_b[b] * 100
    }


# ==================================================
# 保存预测
# ==================================================

def save_prediction(issue, prediction):
    if prediction is None:
        return False

    cursor = db.execute("""
        INSERT OR IGNORE INTO predictions (
            issue,
            pred_a,
            pred_b,
            score_a,
            score_b,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
    """, (
        str(issue),
        prediction["a"],
        prediction["b"],
        prediction["score_a"],
        prediction["score_b"],
        datetime.now(timezone.utc).isoformat()
    ))

    db.commit()

    return cursor.rowcount == 1


# ==================================================
# 模拟盈亏
# ==================================================

def calculate_pnl(hit):
    if hit:
        return round(
            STAKE * (GROSS_MULTIPLIER - 1),
            2
        )

    return round(-STAKE, 2)


# ==================================================
# 核对开奖结果
# ==================================================

def settle_prediction(issue, actual_a, actual_b):
    row = db.execute("""
        SELECT *
        FROM predictions
        WHERE issue = ? AND settled = 0
    """, (str(issue),)).fetchone()

    if row is None:
        return None

    hit_a = int(row["pred_a"] == actual_a)
    hit_b = int(row["pred_b"] == actual_b)

    pnl_a = calculate_pnl(hit_a)
    pnl_b = calculate_pnl(hit_b)

    db.execute("""
        UPDATE predictions
        SET actual_a = ?,
            actual_b = ?,
            hit_a = ?,
            hit_b = ?,
            pnl_a = ?,
            pnl_b = ?,
            settled = 1
        WHERE issue = ?
    """, (
        actual_a,
        actual_b,
        hit_a,
        hit_b,
        pnl_a,
        pnl_b,
        str(issue)
    ))

    db.commit()

    return {
        "pred_a": row["pred_a"],
        "pred_b": row["pred_b"],
        "hit_a": hit_a,
        "hit_b": hit_b,
        "pnl_a": pnl_a,
        "pnl_b": pnl_b
    }


# ==================================================
# 统计
# ==================================================

def get_statistics():
    row = db.execute("""
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(hit_a), 0) AS hits_a,
            COALESCE(SUM(hit_b), 0) AS hits_b,
            COALESCE(SUM(pnl_a), 0) AS pnl_a,
            COALESCE(SUM(pnl_b), 0) AS pnl_b
        FROM predictions
        WHERE settled = 1
    """).fetchone()

    total = row["total"]

    return {
        "total": total,
        "hits_a": row["hits_a"],
        "hits_b": row["hits_b"],
        "rate_a": row["hits_a"] / total * 100 if total else 0,
        "rate_b": row["hits_b"] / total * 100 if total else 0,
        "pnl_a": row["pnl_a"],
        "pnl_b": row["pnl_b"],
        "total_pnl": row["pnl_a"] + row["pnl_b"]
    }


# ==================================================
# Telegram 发送
# ==================================================

async def send_message(message):
    try:
        await client.send_message("me", message)
    except Exception:
        log.exception("Telegram 私聊发送失败")


def money(value):
    return f"{value:+.2f} 元"


async def send_prediction(issue):
    prediction = make_prediction()

    if prediction is None:
        log.warning("历史数据不足，暂时无法预测")
        return

    created = save_prediction(issue, prediction)

    if not created:
        return

    stats = get_statistics()

    message = (
        f"📊 PC28 A/B 下一期预测\n"
        f"━━━━━━━━━━━━━━\n"
        f"预测期号：{issue}\n\n"
        f"A 位：{prediction['a']}\n"
        f"A 模型分数：{prediction['score_a']:.2f}\n\n"
        f"B 位：{prediction['b']}\n"
        f"B 模型分数：{prediction['score_b']:.2f}\n"
        f"━━━━━━━━━━━━━━\n"
        f"每期 A 模拟投入：100 元\n"
        f"每期 B 模拟投入：100 元\n"
        f"赔率：9.98 倍\n\n"
        f"历史核对：{stats['total']} 期\n"
        f"A 命中率：{stats['rate_a']:.2f}%\n"
        f"B 命中率：{stats['rate_b']:.2f}%\n"
        f"A 累计盈亏：{money(stats['pnl_a'])}\n"
        f"B 累计盈亏：{money(stats['pnl_b'])}\n"
        f"累计合计：{money(stats['total_pnl'])}\n\n"
        f"仅为模拟预测，不会实际下注。"
    )

    await send_message(message)


# ==================================================
# 处理单期开奖
# ==================================================

async def process_result(result, notify=True):
    async with process_lock:
        issue = str(result["issue"])

        existing = db.execute(
            "SELECT issue FROM results WHERE issue = ?",
            (issue,)
        ).fetchone()

        if existing:
            return

        # 必须先用本期之前的数据建立预测。
        # 不能把本期开奖数字用于预测本期。
        old_prediction = db.execute(
            "SELECT issue FROM predictions WHERE issue = ?",
            (issue,)
        ).fetchone()

        if old_prediction is None:
            prediction = make_prediction(before_issue=issue)
            save_prediction(issue, prediction)

        # 保存开奖结果
        db.execute("""
            INSERT OR IGNORE INTO results (
                issue, a, b, c, total, saved_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            issue,
            result["a"],
            result["b"],
            result["c"],
            result["total"],
            datetime.now(timezone.utc).isoformat()
        ))

        db.commit()

        # 核对本期预测
        settled = settle_prediction(
            issue,
            result["a"],
            result["b"]
        )

        log.info(
            "开奖已保存：%s，%s+%s+%s",
            issue,
            result["a"],
            result["b"],
            result["c"]
        )

        # 使用已经保存的历史数据预测下一期
        next_issue = str(int(issue) + 1)
        prediction = make_prediction()

        created = save_prediction(next_issue, prediction)

        if notify:
            stats = get_statistics()

            if settled:
                a_status = "命中" if settled["hit_a"] else "未中"
                b_status = "命中" if settled["hit_b"] else "未中"

                settlement_message = (
                    f"📋 第 {issue} 期预测核对\n"
                    f"A：预测 {settled['pred_a']}，"
                    f"实际 {result['a']}，{a_status}\n"
                    f"B：预测 {settled['pred_b']}，"
                    f"实际 {result['b']}，{b_status}\n\n"
                    f"A 本期盈亏：{money(settled['pnl_a'])}\n"
                    f"B 本期盈亏：{money(settled['pnl_b'])}\n"
                    f"合计本期盈亏："
                    f"{money(settled['pnl_a'] + settled['pnl_b'])}\n\n"
                    f"累计核对：{stats['total']} 期\n"
                    f"A 命中率：{stats['rate_a']:.2f}%\n"
                    f"B 命中率：{stats['rate_b']:.2f}%\n"
                    f"A 累计盈亏：{money(stats['pnl_a'])}\n"
                    f"B 累计盈亏：{money(stats['pnl_b'])}\n"
                    f"总累计盈亏：{money(stats['total_pnl'])}"
                )

                await send_message(settlement_message)

            if created and prediction:
                await send_prediction(next_issue)


# ==================================================
# 历史补读
# ==================================================

async def load_history():
    log.info("开始读取开奖频道历史记录")

    count = 0

    async for message in client.iter_messages(
        RESULT_CHANNEL,
        limit=HISTORY_LIMIT,
        reverse=True
    ):
        result = parse_result(message.message or "")

        if result is None:
            continue

        await process_result(result, notify=False)
        count += 1

    log.info("历史消息读取完成，识别 %s 条开奖", count)

    latest = db.execute("""
        SELECT issue
        FROM results
        ORDER BY CAST(issue AS INTEGER) DESC
        LIMIT 1
    """).fetchone()

    if latest:
        next_issue = str(int(latest["issue"]) + 1)
        prediction = make_prediction()

        created = save_prediction(next_issue, prediction)

        if created and prediction:
            await send_prediction(next_issue)


# ==================================================
# 实时监听
# ==================================================

@client.on(events.NewMessage(chats=RESULT_CHANNEL))
async def new_result_handler(event):
    result = parse_result(event.message.message or "")

    if result is None:
        return

    if BOOTSTRAPPING:
        QUEUED_EVENTS.append(result)
        return

    await process_result(result, notify=True)


# ==================================================
# 启动
# ==================================================

async def main():
    global BOOTSTRAPPING

    await client.start()

    me = await client.get_me()

    log.info(
        "ABC 程序已连接 Telegram，账号 ID：%s",
        me.id
    )

    await load_history()

    # 处理历史补读期间收到的新消息
    while QUEUED_EVENTS:
        pending = sorted(
            QUEUED_EVENTS,
            key=lambda item: int(item["issue"])
        )
        QUEUED_EVENTS.clear()

        for result in pending:
            await process_result(result, notify=True)

    BOOTSTRAPPING = False

    log.info("开始实时监听：%s", RESULT_CHANNEL)

    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        db.close()
