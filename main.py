







import os
import re
import asyncio
from datetime import datetime, timezone

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession


# ==================================================
# 1. 基本配置
# ==================================================

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"]

TARGET_GROUP = "fgyl20"
RESULT_CHANNEL = "@pc28"

MY_NAME = "❄️❄️雪雪爆款"

HISTORY_LIMIT = 500

# 只读模式
READ_ONLY = True


# ==================================================
# 2. 原来的11关规则：不修改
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
# 3. 全局数据
# ==================================================

issue_records = {}

active_issue = None


# ==================================================
# 4. 创建期号记录
# ==================================================

def get_issue_record(issue):

    issue = str(issue)

    if issue not in issue_records:

        issue_records[issue] = {
            "停止下注期号": None,
            "停止下注时间": None,

            "PC28期号": None,
            "PC28开奖结果": None,

            "中奖名单哈希": None,
            "庄家汇总哈希": None,

            "中奖名单已读取": False,
            "庄家汇总已读取": False,

            "本人名单状态": None,
            "本人中奖类型": None,

            "名单人数": None,

            "关联异常": [],
            "消息数量": 0,
        }

    return issue_records[issue]


# ==================================================
# 5. 提取数字期号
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


# ==================================================
# 6. 提取32位哈希
# ==================================================

def extract_hash_issue(text):

    match = re.search(
        r"期号\s*[:：]\s*([a-fA-F0-9]{32})",
        text
    )

    if match:
        return match.group(1).lower()

    return None


# ==================================================
# 7. 识别中奖名单
# ==================================================

def parse_winner_list(text):

    lines = text.splitlines()

    # 中奖名单的玩家记录通常带有🏆
    winner_lines = [
        line for line in lines
        if "🏆" in line
    ]

    # 没有玩家记录时，检查是否为真正的空名单
    if not winner_lines:

        remaining = []

        for line in lines:

            stripped = line.strip()

            if not stripped:
                continue

            if "恭喜在Wp28游戏中获胜的用户" in stripped:
                continue

            if re.search(
                r"期号\s*[:：]\s*[a-fA-F0-9]{32}",
                stripped
            ):
                continue

            if re.fullmatch(r"[-—_=*·\s]+", stripped):
                continue

            remaining.append(stripped)

        if remaining:

            return {
                "状态": "名单格式无法确认",
                "类型": None,
                "人数": None,
            }

        return {
            "状态": "本人未出现",
            "类型": None,
            "人数": 0,
        }

    # 只检查中奖名单中的玩家行
    personal_lines = [
        line for line in winner_lines
        if MY_NAME in line
    ]

    # 名单有玩家，但没有本人
    if not personal_lines:

        return {
            "状态": "本人未出现",
            "类型": None,
            "人数": len(winner_lines),
        }

    # 名单出现本人，提取本人中奖类型
    if len(personal_lines) != 1:

        return {
            "状态": "本人中奖类型不明确",
            "类型": None,
            "人数": len(winner_lines),
        }

    personal_line = personal_lines[0]

    position = personal_line.find(MY_NAME)

    personal_text = personal_line[
        position + len(MY_NAME):
    ]

    found = [
        bet_type
        for bet_type in BET_TYPES
        if bet_type in personal_text
    ]

    if len(found) != 1:

        return {
            "状态": "本人中奖类型不明确",
            "类型": None,
            "人数": len(winner_lines),
        }

    return {
        "状态": "本人出现",
        "类型": found[0],
        "人数": len(winner_lines),
    }


# ==================================================
# 8. 消息分类
# ==================================================

def classify_message(source, text):

    result = {
        "消息类别": "其他消息",
        "数字期号": None,
        "哈希": None,
        "本人名单状态": None,
        "本人中奖类型": None,
        "名单人数": None,
        "开奖结果": None,
    }

    if not text.strip():
        return result

    if source == "fgyl20":

        if "停止下注" in text:

            result["消息类别"] = "停止下注通知"
            result["数字期号"] = extract_numeric_issue(text)

        elif "恭喜在Wp28游戏中获胜的用户" in text:

            result["消息类别"] = "中奖名单"
            result["哈希"] = extract_hash_issue(text)

            parsed = parse_winner_list(text)

            result["本人名单状态"] = parsed["状态"]
            result["本人中奖类型"] = parsed["类型"]
            result["名单人数"] = parsed["人数"]

        elif "庄家本局输赢与余额汇总" in text:

            result["消息类别"] = "庄家汇总"
            result["哈希"] = extract_hash_issue(text)

        elif "封盘时间" in text and "开奖时间" in text:

            result["消息类别"] = "下一期赔率通知"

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
# 9. 群消息关联
# ==================================================

def associate_group_message(parsed, message):

    global active_issue

    category = parsed["消息类别"]

    # ----------------------------------------------
    # 停止下注通知：建立数字期号锚点
    # ----------------------------------------------

    if category == "停止下注通知":

        issue = parsed["数字期号"]

        if not issue:

            print("警告：停止下注消息没有数字期号。")
            return

        issue = str(issue)

        if active_issue == issue:

            print("同一期重复停止下注通知，忽略：", issue)
            return

        if active_issue is not None:

            if int(issue) < int(active_issue):

                print("停止下注期号倒退，拒绝关联：", issue)
                return

        record = get_issue_record(issue)

        if record["停止下注期号"] is not None:

            record["关联异常"].append(
                "重复出现停止下注期号"
            )

            return

        active_issue = issue

        record["停止下注期号"] = issue
        record["停止下注时间"] = message.date
        record["消息数量"] += 1

        print("停止下注期号：", issue)

        return

    # ----------------------------------------------
    # 赔率通知不参与核对
    # ----------------------------------------------

    if category == "下一期赔率通知":
        return

    # ----------------------------------------------
    # 中奖名单
    # ----------------------------------------------

    if category == "中奖名单":

        if active_issue is None:

            print("没有有效停止下注期号，中奖名单暂不关联。")
            return

        issue = active_issue
        record = get_issue_record(issue)

        hash_value = parsed["哈希"]

        if not hash_value:

            record["关联异常"].append(
                "中奖名单缺少哈希"
            )

            return

        old_hash = record["中奖名单哈希"]

        if old_hash and old_hash != hash_value:

            record["关联异常"].append(
                "同一期收到不同中奖名单哈希"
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
                    "重复中奖名单内容不一致"
                )

                return

        status = parsed["本人名单状态"]

        if status not in (
            "本人出现",
            "本人未出现",
        ):

            record["关联异常"].append(
                "中奖名单格式或本人中奖类型无法确认"
            )

            return

        record["中奖名单哈希"] = hash_value
        record["中奖名单已读取"] = True

        record["本人名单状态"] = status
        record["本人中奖类型"] = parsed["本人中奖类型"]
        record["名单人数"] = parsed["名单人数"]

        record["消息数量"] += 1

        if parsed["名单人数"] == 0:

            print("本期中奖名单为空：无人中奖。")

        elif status == "本人出现":

            print(
                "本人中奖：",
                parsed["本人中奖类型"]
            )

        else:

            print("中奖名单有其他玩家，但没有本人名字。")

        print("中奖名单暂时关联期号：", issue)

        return

    # ----------------------------------------------
    # 庄家汇总
    # ----------------------------------------------

    if category == "庄家汇总":

        if active_issue is None:
            return

        issue = active_issue
        record = get_issue_record(issue)

        hash_value = parsed["哈希"]

        if not hash_value:

            record["关联异常"].append(
                "庄家汇总缺少哈希"
            )

            return

        old_hash = record["庄家汇总哈希"]

        if old_hash and old_hash != hash_value:

            record["关联异常"].append(
                "同一期收到不同庄家汇总哈希"
            )

            return

        record["庄家汇总哈希"] = hash_value
        record["庄家汇总已读取"] = True
        record["消息数量"] += 1

        print("庄家汇总暂时关联期号：", issue)


# ==================================================
# 10. PC28开奖结果关联
# ==================================================

def associate_result_message(parsed, message):

    if parsed["消息类别"] != "PC28开奖结果":
        return

    issue = parsed["数字期号"]

    if not issue:
        return

    record = get_issue_record(issue)

    old_result = record["PC28开奖结果"]
    new_result = parsed["开奖结果"]

    if old_result and old_result != new_result:

        record["关联异常"].append(
            "同一期出现不同PC28开奖结果"
        )

        return

    record["PC28期号"] = str(issue)
    record["PC28开奖结果"] = new_result
    record["消息数量"] += 1

    print(
        "PC28期号和开奖结果：",
        issue,
        new_result
    )


# ==================================================
# 11. 整期核验
# ==================================================

def verify_issue(issue, record):

    problems = []

    # 群停止下注数字期号
    if record["停止下注期号"] is None:

        problems.append("缺少停止下注期号")

    # PC28数字期号
    if record["PC28期号"] is None:

        problems.append("缺少PC28数字期号")

    # 两边必须一致
    if (
        record["停止下注期号"] is not None
        and record["PC28期号"] is not None
    ):

        if (
            str(record["停止下注期号"])
            != str(record["PC28期号"])
        ):

            problems.append("停止下注与PC28期号不一致")

    # 必须有中奖名单
    if not record["中奖名单已读取"]:

        problems.append("缺少中奖名单")

    if record["本人名单状态"] is None:

        problems.append("本人中奖状态未确认")

    # 如果本人中奖，类型必须能读取
    if record["本人名单状态"] == "本人出现":

        if record["本人中奖类型"] not in BET_TYPES:

            problems.append("本人中奖类型无法确认")

    # 如果庄家汇总存在，则进行哈希核对
    if (
        record["庄家汇总已读取"]
        and record["中奖名单哈希"]
        and record["庄家汇总哈希"]
    ):

        if (
            record["中奖名单哈希"]
            != record["庄家汇总哈希"]
        ):

            problems.append("中奖名单与庄家汇总哈希不一致")

    # 任何关联异常都暂停
    if record["关联异常"]:

        problems.extend(record["关联异常"])

    return len(problems) == 0, problems


# ==================================================
# 12. 11关历史模拟
# ==================================================

def simulate_levels():

    level = 1
    completed = []

    stop_issues = sorted(
        int(issue)
        for issue, record in issue_records.items()
        if record["停止下注期号"] is not None
    )

    print("\n")
    print("=" * 55)
    print("========== 11关历史模拟 ==========")

    if not stop_issues:

        print("没有停止下注期号，不能模拟。")
        return

    first_issue = stop_issues[0]
    last_issue = stop_issues[-1]

    print("模拟起点：", first_issue)
    print("模拟终点：", last_issue)
    print("起始关数：第1关")
    print("模式：历史假设模拟，不恢复正式状态")

    for number in range(first_issue, last_issue + 1):

        issue = str(number)

        if issue not in issue_records:

            print("\n缺失期号：", issue)
            print("历史不连续，暂停模拟。")
            break

        record = issue_records[issue]

        verified, problems = verify_issue(issue, record)

        if not verified:

            print("\n期号：", issue)
            print("核验未通过，暂停模拟。")
            print("原因：", problems)

            break

        bet_a, bet_b, amount = BET_LEVELS[level]

        personal_status = record["本人名单状态"]
        personal_type = record["本人中奖类型"]

        if personal_status == "本人出现":

            outcome = "中奖"

        elif personal_status == "本人未出现":

            outcome = "未中奖"

        else:

            print("本人状态无法判断，暂停模拟。")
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
            "本人中奖类型": personal_type,
            "下一关": level,
        })

    for item in completed:

        print("\n期号：", item["期号"])
        print("模拟关数：", item["原关数"])
        print("模拟投注类型：", item["投注类型"])
        print("模拟金额：", item["金额"])
        print("本人结果：", item["本人结果"])
        print("本人中奖类型：", item["本人中奖类型"])
        print("下一关：", item["下一关"])

    print("\n已完成模拟期数：", len(completed))

    if completed:

        print("模拟最后关数：", level)

    print("=" * 55)


# ==================================================
# 13. 输出消息
# ==================================================

def print_message(source, message):

    text = message.message or ""

    parsed = classify_message(source, text)

    if source == "fgyl20":

        associate_group_message(parsed, message)

    elif source == "@pc28":

        associate_result_message(parsed, message)

    print("\n" + "=" * 55)
    print("来源：", source)
    print("消息ID：", message.id)
    print("消息时间：", message.date)
    print("消息类别：", parsed["消息类别"])
    print("数字期号：", parsed["数字期号"])
    print("哈希：", parsed["哈希"])
    print("本人名单状态：", parsed["本人名单状态"])
    print("本人中奖类型：", parsed["本人中奖类型"])

    if parsed["开奖结果"]:

        print("PC28开奖结果：", parsed["开奖结果"])

    print("原始消息：")
    print(text)

    print("=" * 55)


# ==================================================
# 14. 输出所有期号核验结果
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

        verified, problems = verify_issue(issue, record)

        print("\n期号：", issue)

        print(
            "停止下注期号：",
            record["停止下注期号"]
        )

        print(
            "PC28期号：",
            record["PC28期号"]
        )

        print(
            "PC28开奖结果：",
            record["PC28开奖结果"]
        )

        print(
            "中奖名单已读取：",
            record["中奖名单已读取"]
        )

        print(
            "中奖名单哈希：",
            record["中奖名单哈希"]
        )

        print(
            "庄家汇总哈希：",
            record["庄家汇总哈希"]
        )

        print(
            "本人名单状态：",
            record["本人名单状态"]
        )

        print(
            "本人中奖类型：",
            record["本人中奖类型"]
        )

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
            print("原因：", problems)

    print("\n")
    print("#" * 55)


# ==================================================
# 15. 读取历史消息
# ==================================================

async def read_history(client, entity):

    messages = []

    async for message in client.iter_messages(
        entity,
        limit=HISTORY_LIMIT
    ):

        messages.append(message)

    messages.reverse()

    return messages


# ==================================================
# 16. 主程序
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

        # 读取群历史
        group_history = await read_history(
            client,
            group
        )

        # 读取PC28历史
        channel_history = await read_history(
            client,
            channel
        )

        print("\n========== 群组历史识别开始 ==========")

        for message in group_history:

            print_message(
                "fgyl20",
                message
            )

        print("\n========== PC28历史识别开始 ==========")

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
        print("当前模式：只读，不投注，不修改状态文件。")

        await client.run_until_disconnected()

    finally:

        await client.disconnect()


if __name__ == "__main__":

    asyncio.run(main())


