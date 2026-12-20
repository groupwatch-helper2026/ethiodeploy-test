



import os
import re
import asyncio
from datetime import datetime, timezone

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession


# =========================
# 基本配置
# =========================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"]

TARGET_GROUP = "fgyl20"
RESULT_CHANNEL = "@pc28"
MY_NAME = "❄️❄️雪雪爆款"

BET_TYPES = ("大单", "小双", "大双", "小单")

# 历史读取数量
HISTORY_LIMIT = 100


# =========================
# 期号提取
# =========================

def extract_hash_issue(text):
    match = re.search(
        r"期号\s*[:：]\s*([a-fA-F0-9]{32})",
        text
    )
    return match.group(1).lower() if match else None


def extract_numeric_issue(text):
    patterns = [
        r"停止下注.*?期号\s*[:：]\s*(\d+)",
        r"👉\s*期号\s*[:：]\s*(\d+)",
        r"期号\s*[:：]\s*(\d+)",
        r"📢\s*(\d+)\s*期",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.S)
        if match:
            return match.group(1)

    return None


# =========================
# 本人信息识别
# =========================

def extract_my_type(text):
    """
    只检查本人名字所在的那一行。
    不根据名字后面的 D 等后缀判断投注类型。
    """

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


# =========================
# 消息分类
# =========================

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

        # 1. 停止下注
        if "停止下注" in text:
            result["消息类别"] = "停止下注通知"
            result["数字期号"] = extract_numeric_issue(text)

        # 2. 中奖名单
        elif "恭喜在Wp28游戏中获胜的用户" in text:
            result["消息类别"] = "中奖名单"
            result["哈希期号"] = extract_hash_issue(text)
            result["本人投注类型"] = extract_my_type(text)

        # 3. 庄家汇总
        elif "庄家本局输赢与余额汇总" in text:
            result["消息类别"] = "庄家汇总"
            result["哈希期号"] = extract_hash_issue(text)

        # 4. 封盘倒计时
        elif (
            "即将封盘" in text
            or re.search(r"剩余\s*\d+\s*秒", text)
        ):
            result["消息类别"] = "封盘倒计时"
            result["倒计时秒数"] = None

            match = re.search(r"剩余\s*(\d+)\s*秒", text)
            if match:
                result["倒计时秒数"] = int(match.group(1))

        # 5. 取消下注成功
        elif "取消下注成功" in text:
            result["消息类别"] = "取消下注成功"
            result["哈希期号"] = extract_hash_issue(text)

        # 6. 取消指令
        elif text.strip() in ("取消", "取消下注"):
            result["消息类别"] = "取消指令"

        # 7. 下一期赔率
        elif "封盘时间" in text and "开奖时间" in text:
            result["消息类别"] = "下一期赔率通知"
            result["数字期号"] = extract_numeric_issue(text)

        # 8. 本人投注回执
        elif MY_NAME in text and "投注成功" in text:
            result["消息类别"] = "本人投注回执"
            result["哈希期号"] = extract_hash_issue(text)

        # 9. 本人名字出现，需要人工核对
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


# =========================
# 跨消息关联记录
# =========================

issue_records = {}

# 当前最近一次停止下注的期号
active_issue = None

# 哈希期号对应的数字期号
hash_to_issue = {}


def get_issue_record(issue):
    if issue not in issue_records:
        issue_records[issue] = {
            "停止下注": False,
            "PC28开奖结果": None,
            "中奖名单哈希": None,
            "庄家汇总哈希": None,
            "本人中奖类型": None,
            "本人名单状态": None,
            "倒计时记录": [],
            "赔率通知": None,
            "关联异常": [],
        }

    return issue_records[issue]


def associate_message(source, parsed):

    global active_issue

    category = parsed["消息类别"]
    numeric_issue = parsed["数字期号"]
    hash_issue = parsed["哈希期号"]

    # 停止下注：建立当前期号
    if category == "停止下注通知":

        if numeric_issue:
            active_issue = numeric_issue

            record = get_issue_record(numeric_issue)
            record["停止下注"] = True

    # 下一期赔率：记录下一期号码
    elif category == "下一期赔率通知":

        if numeric_issue:
            record = get_issue_record(numeric_issue)
            record["赔率通知"] = True

    # 封盘倒计时
    elif category == "封盘倒计时":

        if active_issue:
            record = get_issue_record(active_issue)
            record["倒计时记录"].append(
                parsed.get("倒计时秒数")
            )

    # PC28开奖结果
    elif category == "PC28开奖结果":

        if numeric_issue:
            record = get_issue_record(numeric_issue)
            record["PC28开奖结果"] = parsed.get("开奖结果")

    # 中奖名单
    elif category == "中奖名单":

        if not active_issue:
            return

        record = get_issue_record(active_issue)

        if hash_issue:
            record["中奖名单哈希"] = hash_issue

            previous = hash_to_issue.get(hash_issue)

            if previous and previous != active_issue:
                record["关联异常"].append(
                    "中奖名单哈希重复对应不同数字期号"
                )
            else:
                hash_to_issue[hash_issue] = active_issue

        personal_type = parsed["本人投注类型"]

        if personal_type is None:
            record["本人名单状态"] = "本人未出现在中奖名单"
        elif personal_type == "无法确认":
            record["本人名单状态"] = "本人出现，但中奖类型无法确认"
        else:
            record["本人名单状态"] = "本人出现在中奖名单"
            record["本人中奖类型"] = personal_type

    # 庄家汇总
    elif category == "庄家汇总":

        if not active_issue:
            return

        record = get_issue_record(active_issue)

        if hash_issue:
            record["庄家汇总哈希"] = hash_issue

            previous = hash_to_issue.get(hash_issue)

            if previous and previous != active_issue:
                record["关联异常"].append(
                    "庄家汇总哈希重复对应不同数字期号"
                )
            else:
                hash_to_issue[hash_issue] = active_issue

    # 检查中奖名单和庄家汇总哈希是否一致
    if active_issue:
        record = get_issue_record(active_issue)

        winner_hash = record["中奖名单哈希"]
        banker_hash = record["庄家汇总哈希"]

        if winner_hash and banker_hash:
            if winner_hash != banker_hash:
                if "中奖名单与庄家汇总哈希不一致" not in record["关联异常"]:
                    record["关联异常"].append(
                        "中奖名单与庄家汇总哈希不一致"
                    )


# =========================
# 打印消息
# =========================

def print_message(source, message):

    text = message.message or ""
    parsed = classify_message(source, text)

    associate_message(source, parsed)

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

    if "倒计时秒数" in parsed:
        print("倒计时秒数：", parsed["倒计时秒数"])

    if parsed["消息类别"] == "中奖名单":

        if parsed["本人投注类型"] is None:
            print("本人情况：本人未出现在中奖名单")

        elif parsed["本人投注类型"] == "无法确认":
            print("本人情况：出现本人名字，但类型不明确")

        else:
            print(
                "本人情况：识别到本人中奖类型",
                parsed["本人投注类型"]
            )

    print("原始消息：")
    print(text)
    print("=" * 45)


# =========================
# 打印整期关联结果
# =========================

def print_issue_summary():

    print("\n")
    print("#" * 50)
    print("========== 跨消息期号关联汇总 ==========")

    for issue in sorted(issue_records, key=lambda x: int(x)):

        record = issue_records[issue]

        print("\n数字期号：", issue)
        print("停止下注：", record["停止下注"])
        print("PC28开奖结果：", record["PC28开奖结果"])
        print("中奖名单哈希：", record["中奖名单哈希"])
        print("庄家汇总哈希：", record["庄家汇总哈希"])
        print("本人中奖类型：", record["本人中奖类型"])
        print("本人名单状态：", record["本人名单状态"])
        print("倒计时记录：", record["倒计时记录"])

        if (
            record["中奖名单哈希"]
            and record["庄家汇总哈希"]
        ):
            if (
                record["中奖名单哈希"]
                == record["庄家汇总哈希"]
            ):
                print("哈希核对：一致")
            else:
                print("哈希核对：不一致")

        if record["关联异常"]:
            print("关联异常：", record["关联异常"])

    print("\n")
    print("#" * 50)


# =========================
# 历史消息读取
# =========================

async def read_history(client, entity, source):

    messages = []

    async for message in client.iter_messages(
        entity,
        limit=HISTORY_LIMIT
    ):
        messages.append(message)

    messages.reverse()

    return [
        (source, message)
        for message in messages
    ]


# =========================
# 主程序
# =========================

async def main():

    global active_issue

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
        print("历史关联：开启")
        print("本人名单核对：开启")

        # 读取两个来源的历史消息
        group_history = await read_history(
            client,
            group,
            "fgyl20"
        )

        channel_history = await read_history(
            client,
            channel,
            "@pc28"
        )

        # 按消息时间合并，尽量还原真实消息顺序
        all_history = group_history + channel_history

        all_history.sort(
            key=lambda item: (
                item[1].date or datetime.min.replace(
                    tzinfo=timezone.utc
                ),
                item[1].id
            )
        )

        print("\n========== 历史消息识别开始 ==========")

        for source, message in all_history:
            print_message(source, message)

        print("\n========== 历史识别完成 ==========")

        print_issue_summary()

        # 实时监听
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

            print_issue_summary()

        print("\n历史识别完成，开始实时监听。")

        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())


