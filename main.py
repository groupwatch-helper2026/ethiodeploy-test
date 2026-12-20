


import os
import re
import asyncio
from datetime import datetime, timezone

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"]

TARGET_GROUP = "fgyl20"
RESULT_CHANNEL = "@pc28"
MY_NAME = "❄️❄️雪雪爆款"

BET_TYPES = ("大单", "小双", "大双", "小单")


def extract_hash_issue(text):
    match = re.search(
        r"期号\s*[:：]\s*([a-fA-F0-9]{32})",
        text
    )
    return match.group(1) if match else None


def extract_numeric_issue(text):
    patterns = [
        r"停止下注.*?期号\s*[:：]\s*(\d+)",
        r"期号\s*[:：]\s*(\d+)",
        r"📢\s*(\d+)\s*期",
        r"👉\s*期号\s*[:：]\s*(\d+)",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.S)
        if match:
            return match.group(1)

    return None


def extract_my_type(text):
    for line in text.splitlines():
        if MY_NAME not in line:
            continue

        position = line.find(MY_NAME)
        personal_line = line[position + len(MY_NAME):]

        found = [
            bet_type
            for bet_type in BET_TYPES
            if bet_type in personal_line
        ]

        if len(found) == 1:
            return found[0]

        return "无法确认"

    return None


def classify_message(source, text):
    result = {
        "消息类别": "其他消息",
        "数字期号": None,
        "哈希期号": None,
        "本人投注类型": None,
    }

    if not text.strip():
        result["消息类别"] = "空消息"
        return result

    if source == "fgyl20":

        if "停止下注" in text:
            result["消息类别"] = "停止下注通知"
            result["数字期号"] = extract_numeric_issue(text)

        elif "恭喜在Wp28游戏中获胜的用户" in text:
            result["消息类别"] = "中奖名单"
            result["哈希期号"] = extract_hash_issue(text)
            result["本人投注类型"] = extract_my_type(text)

        elif "庄家本局输赢与余额汇总" in text:
            result["消息类别"] = "庄家汇总"
            result["哈希期号"] = extract_hash_issue(text)

        elif "封盘时间" in text and "开奖时间" in text:
            result["消息类别"] = "下一期赔率通知"
            result["数字期号"] = extract_numeric_issue(text)

        elif MY_NAME in text and "投注成功" in text:
            result["消息类别"] = "本人投注回执"
            result["哈希期号"] = extract_hash_issue(text)
            result["本人投注类型"] = extract_my_type(text)

        elif MY_NAME in text:
            result["消息类别"] = "出现本人名字，需核对"

    elif source == "@pc28":

        match = re.search(
            r"📢\s*(\d+)\s*期.*?\b(大单|小双|大双|小单)\b",
            text
        )

        if match:
            result["消息类别"] = "PC28开奖结果"
            result["数字期号"] = match.group(1)
            result["开奖结果"] = match.group(2)

    return result


def print_message(source, message):
    text = message.message or ""
    parsed = classify_message(source, text)

    print("=" * 45)
    print("来源：", source)
    print("消息ID：", message.id)
    print("消息时间：", message.date)
    print("消息类别：", parsed["消息类别"])
    print("数字期号：", parsed["数字期号"])
    print("哈希期号：", parsed["哈希期号"])
    print("本人投注类型：", parsed["本人投注类型"])

    if "开奖结果" in parsed:
        print("PC28开奖结果：", parsed["开奖结果"])

    if parsed["消息类别"] == "中奖名单":
        if parsed["本人投注类型"] is None:
            print("本人情况：中奖名单中没有本人名字")
        elif parsed["本人投注类型"] == "无法确认":
            print("本人情况：出现本人名字，但类型不明确")
        else:
            print("本人情况：识别到本人中奖类型")

    print("原始消息：")
    print(text)
    print("=" * 45)


async def print_latest(client, entity, source):
    messages = []

    async for message in client.iter_messages(entity, limit=30):
        messages.append(message)

    messages.reverse()

    print(f"\n========== {source} 最近30条消息识别 ==========")

    if not messages:
        print("没有读取到消息")
        return

    for message in messages:
        print_message(source, message)


async def main():
    client = TelegramClient(
        StringSession(SESSION),
        API_ID,
        API_HASH
    )

    await client.connect()

    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram登录状态无效")

        group = await client.get_entity(TARGET_GROUP)
        channel = await client.get_entity(RESULT_CHANNEL)

        group_id = utils.get_peer_id(group)
        channel_id = utils.get_peer_id(channel)

        print("只读自动识别程序已启动")
        print("监控群组：", TARGET_GROUP)
        print("开奖结果频道：", RESULT_CHANNEL)
        print("启动时间：", datetime.now(timezone.utc).isoformat())
        print("自动投注：关闭")
        print("关数修改：关闭")
        print("状态文件修改：关闭")

        await print_latest(client, group, "fgyl20")
        await print_latest(client, channel, "@pc28")

        @client.on(events.NewMessage(chats=[group, channel]))
        async def on_new_message(event):
            if event.chat_id == group_id:
                source = "fgyl20"
            elif event.chat_id == channel_id:
                source = "@pc28"
            else:
                return

            print("\n收到新消息")
            print_message(source, event.message)

        print("\n历史识别完成，开始实时监听。")

        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())


