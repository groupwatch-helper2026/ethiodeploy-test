





import os
import re
import asyncio
from datetime import datetime, timezone

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession


# ==================================================
# 基本配置
# ==================================================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"]

TARGET_GROUP = "fgyl20"
RESULT_CHANNEL = "@pc28"

MY_NAME = "❄️❄️雪雪爆款"

HISTORY_LIMIT = 500

# 只读模式：禁止自动投注和状态修改
READ_ONLY = True


# ==================================================
# 11关规则：保持原样
# ==================================================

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

BET_TYPES = ("大单", "小双", "大双", "小单")


# ==================================================
# 数据记录
# ==================================================

issue_records = {}
hash_to_issue = {}
active_issue = None


def get_issue_record(issue):

    if issue not in issue_records:
        issue_records[issue] = {
            "停止下注": False,
            "PC28开奖结果": None,
            "中奖名单哈希": None,
            "庄家汇总哈希": None,
            "本人名单状态": None,
            "本人中奖类型": None,
            "中奖名单已读取": False,
            "庄家汇总已读取": False,
            "倒计时记录": [],
            "关联异常": [],
            "消息数量": 0,
        }

    return issue_records[issue]


# ==================================================
# 期号提取
# ==================================================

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


# ==================================================
# 本人中奖名单识别
# ==================================================

def extract_my_result(text):

    for line in text.splitlines():

        if MY_NAME not in line:
            continue

        position = line.find(MY_NAME)

        personal_line = line[
            position + len(MY_NAME):
        ]

        found = [
            bet_type
            for bet_type in BET_TYPES
            if bet_type in personal_line
        ]

        if len(found) == 1:
            return "本人出现", found[0]

        return "本人出现但类型不明确", None

    return "本人未出现", None


# ==================================================
# 消息分类
# ==================================================

def classify_message(source, text):

    result = {
        "消息类别": "其他消息",
        "数字期号": None,
        "哈希期号": None,
        "本人名单状态": None,
        "本人中奖类型": None,
        "倒计时秒数": None,
        "开奖结果": None,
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

            status, personal_type = extract_my_result(text)

            result["本人名单状态"] = status
            result["本人中奖类型"] = personal_type

        elif "庄家本局输赢与余额汇总" in text:

            result["消息类别"] = "庄家汇总"
            result["哈希期号"] = extract_hash_issue(text)

        elif (
            "即将封盘" in text
            or re.search(r"剩余\s*\d+\s*秒", text)
        ):

            result["消息类别"] = "封盘倒计时"

            match = re.search(
                r"剩余\s*(\d+)\s*秒",
                text
            )

            if match:
                result["倒计时秒数"] = int(match.group(1))

        elif "取消下注成功" in text:

            result["消息类别"] = "取消下注成功"
            result["哈希期号"] = extract_hash_issue(text)

        elif text.strip() in ("取消", "取消下注"):

            result["消息类别"] = "取消指令"

        elif "封盘时间" in text and "开奖时间" in text:

            # 赔率通知只记录类别。
            # 绝不提取期号，也绝不创建开奖记录。
            result["消息类别"] = "下一期赔率通知"

        elif MY_NAME in text and "投注成功" in text:

            result["消息类别"] = "本人投注回执"
            result["哈希期号"] = extract_hash_issue(text)

        elif MY_NAME in text:

            result["消息类别"] = "出现本人名字，需核对"

    elif source == "@pc28":

        match = re.search(
            r"📢\s*(\d+)\s*期.*?(大单|小双|大双|小单)",
            text,
            re.S
        )

        if match:

            result["消息类别"] = "PC28开奖结果"
            result["数字期号"] = match.group(1)
            result["开奖结果"] = match.group(2)

    return result


# ==================================================
# 哈希关联
# ==================================================

def get_hash_record(hash_issue):

    if hash_issue in hash_to_issue:
        return hash_to_issue[hash_issue]

    if active_issue is None:
        return None

    hash_to_issue[hash_issue] = active_issue

    return active_issue


# ==================================================
# 跨消息关联
# ==================================================

def associate_message(source, parsed):

    global active_issue

    category = parsed["消息类别"]
    numeric_issue = parsed["数字期号"]
    hash_issue = parsed["哈希期号"]

    # 停止下注：建立真实开奖期号
    if category == "停止下注通知":

        if numeric_issue:

            active_issue = numeric_issue

            record = get_issue_record(numeric_issue)

            record["停止下注"] = True
            record["消息数量"] += 1

    # 赔率通知：绝不创建期号记录
    elif category == "下一期赔率通知":

        return

    # 倒计时
    elif category == "封盘倒计时":

        if active_issue:

            record = get_issue_record(active_issue)

            record["倒计时记录"].append(
                parsed["倒计时秒数"]
            )

            record["消息数量"] += 1

    # PC28开奖结果
    elif category == "PC28开奖结果":

        if numeric_issue:

            record = get_issue_record(numeric_issue)

            new_result = parsed["开奖结果"]
            old_result = record["PC28开奖结果"]

            if old_result and old_result != new_result:

                record["关联异常"].append(
                    "同一期出现不同PC28开奖结果"
                )

            else:

                record["PC28开奖结果"] = new_result

            record["消息数量"] += 1

    # 中奖名单
    elif category == "中奖名单":

        if not hash_issue:
            return

        target_issue = get_hash_record(hash_issue)

        if not target_issue:
            return

        record = get_issue_record(target_issue)

        old_hash = record["中奖名单哈希"]

        if old_hash and old_hash != hash_issue:

            record["关联异常"].append(
                "同一期出现不同中奖名单哈希"
            )

        if record["中奖名单已读取"]:

            if (
                record["本人名单状态"]
                != parsed["本人名单状态"]
                or record["本人中奖类型"]
                != parsed["本人中奖类型"]
            ):
                record["关联异常"].append(
                    "同一期重复中奖名单内容不一致"
                )

        record["中奖名单哈希"] = hash_issue
        record["中奖名单已读取"] = True

        record["本人名单状态"] = parsed["本人名单状态"]
        record["本人中奖类型"] = parsed["本人中奖类型"]

        record["消息数量"] += 1

    # 庄家汇总
    elif category == "庄家汇总":

        if not hash_issue:
            return

        target_issue = get_hash_record(hash_issue)

        if not target_issue:
            return

        record = get_issue_record(target_issue)

        old_hash = record["庄家汇总哈希"]

        if old_hash and old_hash != hash_issue:

            record["关联异常"].append(
                "同一期出现不同庄家汇总哈希"
            )

        record["庄家汇总哈希"] = hash_issue
        record["庄家汇总已读取"] = True

        record["消息数量"] += 1


# ==================================================
# 完整期号核验
# ==================================================

def verify_issue(issue, record):

    problems = []

    if not record["停止下注"]:
        problems.append("缺少停止下注记录")

    if not record["PC28开奖结果"]:
        problems.append("缺少PC28开奖结果")

    if not record["中奖名单已读取"]:
        problems.append("缺少中奖名单")

    if not record["庄家汇总已读取"]:
        problems.append("缺少庄家汇总")

    winner_hash = record["中奖名单哈希"]
    banker_hash = record["庄家汇总哈希"]

    if not winner_hash:
        problems.append("缺少中奖名单哈希")

    if not banker_hash:
        problems.append("缺少庄家汇总哈希")

    if winner_hash and banker_hash:

        if winner_hash != banker_hash:
            problems.append(
                "中奖名单和庄家汇总哈希不一致"
            )

    if record["本人名单状态"] is None:
        problems.append("本人名单状态尚未确认")

    if record["本人名单状态"] == "本人出现但类型不明确":
        problems.append("本人中奖类型不明确")

    if record["本人名单状态"] == "本人出现":
        if record["本人中奖类型"] not in BET_TYPES:
            problems.append("本人中奖类型无效")

    if record["关联异常"]:
        problems.extend(record["关联异常"])

    return len(problems) == 0, problems


# ==================================================
# 11关历史模拟
# ==================================================

def simulate_levels():

    level = 1
    completed = []

    # 只以真实停止下注记录作为历史模拟起点。
    # 之前只有PC28结果、没有停止下注记录的期号，
    # 视为历史读取窗口的前置残留，不参与模拟。

    stop_issues = sorted(
        [
            int(issue)
            for issue, record in issue_records.items()
            if record["停止下注"]
        ]
    )

    print("\n")
    print("=" * 55)
    print("========== 11关历史模拟 ==========")
    print("注意：从第一期有停止下注记录的期号开始。")
    print("这不是正式关数恢复。")

    if not stop_issues:

        print("没有找到停止下注记录，不能模拟。")
        print("=" * 55)
        return

    first_issue = stop_issues[0]

    all_issue_numbers = sorted(
        int(issue)
        for issue in issue_records
        if int(issue) >= first_issue
    )

    if not all_issue_numbers:

        print("没有足够完整的数据进行模拟。")
        print("=" * 55)
        return

    last_issue = all_issue_numbers[-1]

    # 从第一个真实停止下注期号开始，
    # 必须逐期核验，不允许跳过中间缺失期号。

    for number in range(first_issue, last_issue + 1):

        issue = str(number)

        if issue not in issue_records:

            print("\n发现缺失期号：", issue)
            print("无法确认这一期的完整记录，暂停模拟。")
            break

        record = issue_records[issue]

        verified, problems = verify_issue(
            issue,
            record
        )

        if not verified:

            print(
                "\n期号",
                issue,
                "未完成核验，暂停关数模拟。"
            )

            print("原因：", problems)
            break

        bet_a, bet_b, amount = BET_LEVELS[level]

        personal_status = record["本人名单状态"]
        personal_type = record["本人中奖类型"]

        if personal_status == "本人未出现":

            outcome = "未中奖"

        elif personal_status == "本人出现":

            if personal_type in (bet_a, bet_b):
                outcome = "中奖"
            else:
                outcome = "未中奖"

        else:

            print(
                "\n期号",
                issue,
                "无法判断本人结果，暂停模拟。"
            )
            break

        old_level = level

        if outcome == "中奖":
            level = 1
        else:
            level = 1 if level == 11 else level + 1

        completed.append({
            "期号": issue,
            "原关数": old_level,
            "投注类型": (bet_a, bet_b),
            "金额": amount,
            "本人结果": outcome,
            "下一关": level,
        })

    for item in completed:

        print("\n期号：", item["期号"])
        print("模拟投注关数：", item["原关数"])
        print("模拟投注类型：", item["投注类型"])
        print("模拟金额：", item["金额"])
        print("本人结果：", item["本人结果"])
        print("下一关：", item["下一关"])

    if completed:
        print("\n模拟最后关数：", level)
    else:
        print("\n没有足够完整的数据进行关数模拟。")

    print("=" * 55)


# ==================================================
# 输出消息
# ==================================================

def print_message(source, message):

    text = message.message or ""

    parsed = classify_message(source, text)

    associate_message(source, parsed)

    print("\n" + "=" * 55)
    print("来源：", source)
    print("消息ID：", message.id)
    print("消息时间：", message.date)
    print("消息类别：", parsed["消息类别"])
    print("数字期号：", parsed["数字期号"])
    print("哈希期号：", parsed["哈希期号"])
    print("本人名单状态：", parsed["本人名单状态"])
    print("本人中奖类型：", parsed["本人中奖类型"])

    if parsed["开奖结果"]:
        print("PC28开奖结果：", parsed["开奖结果"])

    if parsed["倒计时秒数"] is not None:
        print("倒计时秒数：", parsed["倒计时秒数"])

    print("原始消息：")
    print(text)
    print("=" * 55)


# ==================================================
# 输出整期汇总
# ==================================================

def print_issue_summary():

    print("\n")
    print("#" * 55)
    print("========== 跨消息期号核对结果 ==========")

    for issue in sorted(
        issue_records,
        key=lambda x: int(x)
    ):

        record = issue_records[issue]

        verified, problems = verify_issue(
            issue,
            record
        )

        print("\n数字期号：", issue)
        print("停止下注：", record["停止下注"])
        print("PC28开奖结果：", record["PC28开奖结果"])
        print("中奖名单哈希：", record["中奖名单哈希"])
        print("庄家汇总哈希：", record["庄家汇总哈希"])
        print("本人名单状态：", record["本人名单状态"])
        print("本人中奖类型：", record["本人中奖类型"])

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

        if verified:
            print("整期核验：完整")
        else:
            print("整期核验：未完成")
            print("未完成原因：", problems)

        if record["关联异常"]:
            print("关联异常：", record["关联异常"])

    print("\n")
    print("#" * 55)


# ==================================================
# 历史消息读取
# ==================================================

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


# ==================================================
# 主程序
# ==================================================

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
            raise RuntimeError(
                "Telegram登录状态无效，请检查环境变量"
            )

        group = await client.get_entity(TARGET_GROUP)
        channel = await client.get_entity(RESULT_CHANNEL)

        group_id = utils.get_peer_id(group)
        channel_id = utils.get_peer_id(channel)

        print("\n只读自动核对程序已启动")
        print("监控群组：", TARGET_GROUP)
        print("开奖结果频道：", RESULT_CHANNEL)

        print(
            "启动时间：",
            datetime.now(timezone.utc).isoformat()
        )

        print("自动投注：关闭")
        print("关数修改：关闭")
        print("状态文件修改：关闭")
        print("历史核对：开启")
        print("11关模拟：开启")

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
        simulate_levels()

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
            simulate_levels()

        print("\n历史识别完成，开始实时监听。")
        print("当前模式：只读，不投注，不修改关数。")

        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())


