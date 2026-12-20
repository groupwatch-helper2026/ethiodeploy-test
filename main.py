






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

# 只读：不投注、不修改状态文件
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
# 全局数据
# ==================================================

issue_records = {}

# 当前群内消息窗口对应的数字期号
active_issue = None


# ==================================================
# 创建期号记录
# ==================================================

def get_issue_record(issue):

    issue = str(issue)

    if issue not in issue_records:

        issue_records[issue] = {
            "停止下注": False,
            "PC28开奖结果": None,

            "中奖名单哈希": None,
            "庄家汇总哈希": None,

            "中奖名单已读取": False,
            "庄家汇总已读取": False,

            "本人名单状态": None,
            "本人中奖类型": None,

            "窗口已关闭": False,
            "窗口开始时间": None,
            "窗口结束时间": None,

            "关联依据": "尚未关联",
            "关联异常": [],

            "消息数量": 0,
        }

    return issue_records[issue]


# ==================================================
# 提取数字期号和哈希
# ==================================================

def extract_numeric_issue(text):

    patterns = [
        r"期号\s*[:：]\s*(\d+)",
        r"📢\s*(\d+)\s*期",
    ]

    for pattern in patterns:

        match = re.search(pattern, text, re.S)

        if match:
            return match.group(1)

    return None


def extract_hash_issue(text):

    patterns = [
        r"期号\s*[:：]\s*([a-fA-F0-9]{32})",
        r"期号\s*[:：]\s*([a-fA-F0-9]{32})",
    ]

    for pattern in patterns:

        match = re.search(pattern, text)

        if match:
            return match.group(1).lower()

    return None


# ==================================================
# 识别本人中奖信息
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

        elif "封盘时间" in text and "开奖时间" in text:

            # 赔率通知只识别类别。
            # 不提取数字期号，不创建记录，不切换当前期号。
            result["消息类别"] = "下一期赔率通知"

        elif (
            "即将封盘" in text
            or re.search(r"剩余\s*\d+\s*秒", text)
        ):

            result["消息类别"] = "封盘倒计时"

        elif MY_NAME in text and "投注成功" in text:

            result["消息类别"] = "本人投注回执"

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
# 群内消息窗口关联
# ==================================================

def associate_group_message(parsed, message):

    global active_issue

    category = parsed["消息类别"]
    numeric_issue = parsed["数字期号"]
    hash_issue = parsed["哈希期号"]

    message_time = message.date

    # --------------------------------------------------
    # 真正的停止下注通知：开启新期窗口
    # --------------------------------------------------

    if category == "停止下注通知":

        if not numeric_issue:

            print("警告：停止下注消息没有识别出数字期号。")
            return

        numeric_issue = str(numeric_issue)

        # 新一期开始，关闭上一期窗口
        if active_issue is not None:

            previous = get_issue_record(active_issue)

            previous["窗口已关闭"] = True
            previous["窗口结束时间"] = message_time

        # 同一期重复出现停止下注通知
        if numeric_issue == active_issue:

            record = get_issue_record(numeric_issue)

            record["关联异常"].append(
                "同一期重复收到停止下注通知"
            )

            return

        active_issue = numeric_issue

        record = get_issue_record(numeric_issue)

        if record["停止下注"]:

            record["关联异常"].append(
                "同一期出现重复停止下注通知"
            )

        record["停止下注"] = True
        record["窗口开始时间"] = message_time
        record["窗口已关闭"] = False
        record["消息数量"] += 1

        print(
            "已开启期号窗口：",
            numeric_issue
        )

        return

    # --------------------------------------------------
    # 赔率通知绝不参与期号关联
    # --------------------------------------------------

    if category == "下一期赔率通知":
        return

    # --------------------------------------------------
    # 中奖名单：只能关联当前群消息窗口
    # --------------------------------------------------

    if category == "中奖名单":

        if not hash_issue:
            print("警告：中奖名单缺少哈希期号。")
            return

        if active_issue is None:
            print(
                "警告：收到中奖名单，但当前没有有效停止下注窗口。"
            )
            return

        record = get_issue_record(active_issue)

        old_hash = record["中奖名单哈希"]

        if old_hash and old_hash != hash_issue:

            record["关联异常"].append(
                "同一窗口收到不同中奖名单哈希"
            )

            return

        if record["中奖名单已读取"]:

            if (
                record["本人名单状态"]
                != parsed["本人名单状态"]
                or record["本人中奖类型"]
                != parsed["本人中奖类型"]
            ):

                record["关联异常"].append(
                    "重复中奖名单中的本人信息不一致"
                )

                return

        record["中奖名单哈希"] = hash_issue
        record["中奖名单已读取"] = True

        record["本人名单状态"] = parsed["本人名单状态"]
        record["本人中奖类型"] = parsed["本人中奖类型"]

        record["关联依据"] = (
            "群内停止下注窗口顺序关联，属于推定关联"
        )

        record["消息数量"] += 1

        print(
            "中奖名单哈希已暂时关联到期号：",
            active_issue
        )

        return

    # --------------------------------------------------
    # 庄家汇总：只能关联当前群消息窗口
    # --------------------------------------------------

    if category == "庄家汇总":

        if not hash_issue:
            print("警告：庄家汇总缺少哈希期号。")
            return

        if active_issue is None:
            print(
                "警告：收到庄家汇总，但当前没有有效停止下注窗口。"
            )
            return

        record = get_issue_record(active_issue)

        old_hash = record["庄家汇总哈希"]

        if old_hash and old_hash != hash_issue:

            record["关联异常"].append(
                "同一窗口收到不同庄家汇总哈希"
            )

            return

        record["庄家汇总哈希"] = hash_issue
        record["庄家汇总已读取"] = True

        record["关联依据"] = (
            "群内停止下注窗口顺序关联，属于推定关联"
        )

        record["消息数量"] += 1

        print(
            "庄家汇总哈希已暂时关联到期号：",
            active_issue
        )

        return


# ==================================================
# PC28开奖结果关联
# ==================================================

def associate_result_message(parsed):

    if parsed["消息类别"] != "PC28开奖结果":
        return

    numeric_issue = parsed["数字期号"]

    if not numeric_issue:
        return

    record = get_issue_record(numeric_issue)

    new_result = parsed["开奖结果"]
    old_result = record["PC28开奖结果"]

    if old_result and old_result != new_result:

        record["关联异常"].append(
            "同一期出现不同PC28开奖结果"
        )

        return

    record["PC28开奖结果"] = new_result
    record["消息数量"] += 1


# ==================================================
# 整期核验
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
                "中奖名单与庄家汇总哈希不一致"
            )

    if not record["窗口已关闭"]:

        problems.append(
            "本期群消息窗口尚未关闭，等待下一期停止下注通知"
        )

    if record["本人名单状态"] is None:

        problems.append(
            "本人名单状态尚未确认"
        )

    if record["本人名单状态"] == "本人出现但类型不明确":

        problems.append(
            "本人中奖类型不明确"
        )

    if record["本人名单状态"] == "本人出现":

        if record["本人中奖类型"] not in BET_TYPES:

            problems.append(
                "本人中奖类型无效"
            )

    if record["关联异常"]:
        problems.extend(record["关联异常"])

    return len(problems) == 0, problems


# ==================================================
# 11关历史模拟
# ==================================================

def simulate_levels():

    level = 1
    completed = []

    stop_issues = sorted(
        int(issue)
        for issue, record in issue_records.items()
        if record["停止下注"]
    )

    print("\n")
    print("=" * 55)
    print("========== 11关历史模拟 ==========")
    print("模拟起点：第一期有停止下注记录的期号")
    print("注意：这是从第1关开始的假设模拟，不是正式恢复。")

    if not stop_issues:

        print("没有找到停止下注记录，不能模拟。")
        print("=" * 55)
        return

    first_issue = stop_issues[0]

    all_numbers = sorted(
        int(issue)
        for issue in issue_records
        if int(issue) >= first_issue
    )

    if not all_numbers:

        print("没有足够数据。")
        print("=" * 55)
        return

    last_issue = all_numbers[-1]

    for number in range(first_issue, last_issue + 1):

        issue = str(number)

        if issue not in issue_records:

            print("\n缺失期号：", issue)
            print("无法确认连续历史，暂停模拟。")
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
                "未完成核验，暂停模拟。"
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
                "\n本人结果无法判断，暂停模拟。"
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
        print("模拟关数：", item["原关数"])
        print("模拟投注类型：", item["投注类型"])
        print("模拟金额：", item["金额"])
        print("本人结果：", item["本人结果"])
        print("下一关：", item["下一关"])

    if completed:

        print("\n模拟最后关数：", level)

    else:

        print("\n没有足够完整的数据进行模拟。")

    print("=" * 55)


# ==================================================
# 输出消息
# ==================================================

def print_message(source, message):

    text = message.message or ""

    parsed = classify_message(source, text)

    if source == "fgyl20":

        associate_group_message(
            parsed,
            message
        )

    elif source == "@pc28":

        associate_result_message(parsed)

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

    print("原始消息：")
    print(text)
    print("=" * 55)


# ==================================================
# 输出整期核验结果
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

        print("窗口已关闭：", record["窗口已关闭"])
        print("关联依据：", record["关联依据"])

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
# 读取历史消息
# ==================================================

async def read_history(client, entity, source):

    messages = []

    async for message in client.iter_messages(
        entity,
        limit=HISTORY_LIMIT
    ):

        messages.append(message)

    messages.reverse()

    return messages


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
                "Telegram登录状态无效，请检查环境变量。"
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
        print("状态文件修改：关闭")
        print("历史核对：开启")
        print("11关模拟：开启")

        # 分别读取两个来源的历史消息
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

        print("\n========== 群组历史识别开始 ==========")

        # 先按群内自身顺序处理。
        # 停止下注、中奖名单、庄家汇总都来自同一个群。
        for message in group_history:

            print_message(
                "fgyl20",
                message
            )

        print("\n========== PC28历史识别开始 ==========")

        # PC28结果按消息中的数字期号直接关联。
        for message in channel_history:

            print_message(
                "@pc28",
                message
            )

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

            print_message(
                source,
                event.message
            )

            print_issue_summary()
            simulate_levels()

        print("\n历史识别完成，开始实时监听。")
        print("当前模式：只读，不投注，不修改关数。")

        await client.run_until_disconnected()

    finally:

        await client.disconnect()


if __name__ == "__main__":

    asyncio.run(main())



