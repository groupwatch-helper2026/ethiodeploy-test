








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

# 只读模式：不投注、不发送消息、不写入状态文件
READ_ONLY = True


# ==================================================
# 2. 11关规则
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

issue_records = {}
active_issue = None


# ==================================================
# 3. 创建期号记录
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
            "名单解析状态": None,
            "关联异常": [],
        }

    return issue_records[issue]


# ==================================================
# 4. 提取期号和哈希
# ==================================================

def extract_numeric_issue(text):
    patterns = [
        r"期号\s*[:：]\s*(\d+)",
        r"停止下注.*?期号\s*[:：]?\s*(\d+)",
        r"🚫\s*期号\s*[:：]?\s*(\d+)",
        r"📢\s*(\d+)\s*期",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.S)
        if match:
            return match.group(1)

    return None


def extract_hash(text):
    match = re.search(
        r"期号\s*[:：]\s*([a-fA-F0-9]{32})",
        text
    )

    return match.group(1).lower() if match else None


# ==================================================
# 5. 严格解析中奖名单
# ==================================================

def parse_winner_list(text):
    lines = text.splitlines()

    winner_lines = [
        line.strip()
        for line in lines
        if "🏆" in line
    ]

    # 没有玩家行时，确认是不是完整的空名单
    if not winner_lines:
        remaining = []

        for line in lines:
            value = line.strip()

            if not value:
                continue

            if "恭喜在Wp28游戏中获胜的用户" in value:
                continue

            if re.fullmatch(
                r"期号\s*[:：]\s*[a-fA-F0-9]{32}",
                value
            ):
                continue

            if re.fullmatch(r"[-—_=*·\s]+", value):
                continue

            remaining.append(value)

        if remaining:
            return {
                "状态": "名单格式无法确认",
                "类型": None,
                "人数": None,
                "解析状态": "存在无法识别的名单内容",
            }

        return {
            "状态": "本人未出现",
            "类型": None,
            "人数": 0,
            "解析状态": "空名单已确认：本期无人中奖",
        }

    # 有玩家记录，但没有本人
    personal_lines = [
        line for line in winner_lines
        if MY_NAME in line
    ]

    if not personal_lines:
        return {
            "状态": "本人未出现",
            "类型": None,
            "人数": len(winner_lines),
            "解析状态": "名单已读取，名单中没有本人",
        }

    if len(personal_lines) != 1:
        return {
            "状态": "本人中奖类型不明确",
            "类型": None,
            "人数": len(winner_lines),
            "解析状态": "本人记录重复，暂停判断",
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
            "解析状态": "本人中奖类型无法确认",
        }

    return {
        "状态": "本人出现",
        "类型": found[0],
        "人数": len(winner_lines),
        "解析状态": "已确认本人中奖",
    }


# ==================================================
# 6. 消息分类
# ==================================================

def classify_message(source, text):
    result = {
        "类别": "其他消息",
        "数字期号": None,
        "哈希": None,
        "本人状态": None,
        "本人类型": None,
        "名单人数": None,
        "名单解析状态": None,
        "开奖结果": None,
    }

    if not text.strip():
        return result

    if source == "fgyl20":

        if "停止下注" in text:
            result["类别"] = "停止下注"
            result["数字期号"] = extract_numeric_issue(text)

        elif "恭喜在Wp28游戏中获胜的用户" in text:
            result["类别"] = "中奖名单"
            result["哈希"] = extract_hash(text)

            parsed = parse_winner_list(text)

            result["本人状态"] = parsed["状态"]
            result["本人类型"] = parsed["类型"]
            result["名单人数"] = parsed["人数"]
            result["名单解析状态"] = parsed["解析状态"]

        elif "庄家本局输赢与余额汇总" in text:
            result["类别"] = "庄家汇总"
            result["哈希"] = extract_hash(text)

        elif "封盘时间" in text and "开奖时间" in text:
            result["类别"] = "赔率通知"

    elif source == "@pc28":

        match = re.search(
            r"📢\s*(\d+)\s*期.*?(大单|小双|大双|小单)",
            text,
            re.S
        )

        if match:
            result["类别"] = "PC28开奖结果"
            result["数字期号"] = match.group(1)
            result["开奖结果"] = match.group(2)

    return result


# ==================================================
# 7. 群消息关联
# ==================================================

def associate_group_message(parsed, message):
    global active_issue

    category = parsed["类别"]

    if category == "停止下注":

        issue = parsed["数字期号"]

        if not issue:
            print("警告：停止下注消息没有数字期号，不能关联。")
            return

        issue = str(issue)

        if active_issue is not None:
            if int(issue) < int(active_issue):
                print("停止下注期号倒退，拒绝关联：", issue)
                return

        record = get_issue_record(issue)

        if record["停止下注期号"] is not None:
            if record["停止下注期号"] != issue:
                record["关联异常"].append("停止下注期号冲突")
            return

        active_issue = issue
        record["停止下注期号"] = issue
        record["停止下注时间"] = message.date

        print("建立停止下注期号锚点：", issue)
        return

    if category == "赔率通知":
        return

    if category not in ("中奖名单", "庄家汇总"):
        return

    if active_issue is None:
        print("没有有效停止下注期号，群消息暂不关联。")
        return

    issue = str(active_issue)
    record = get_issue_record(issue)

    hash_value = parsed["哈希"]

    if not hash_value:
        record["关联异常"].append(
            category + "缺少32位哈希"
        )
        print(category, "缺少哈希，暂停本期核验。")
        return

    if category == "中奖名单":

        old_hash = record["中奖名单哈希"]

        if old_hash and old_hash != hash_value:
            record["关联异常"].append(
                "同一期出现不同中奖名单哈希"
            )
            return

        status = parsed["本人状态"]

        if status not in ("本人出现", "本人未出现"):
            record["关联异常"].append(
                "中奖名单格式无法确认"
            )
            return

        if record["中奖名单已读取"]:
            if (
                record["本人名单状态"] != status
                or record["名单人数"] != parsed["名单人数"]
            ):
                record["关联异常"].append(
                    "重复中奖名单内容不一致"
                )
                return

        record["中奖名单哈希"] = hash_value
        record["中奖名单已读取"] = True
        record["本人名单状态"] = status
        record["本人中奖类型"] = parsed["本人类型"]
        record["名单人数"] = parsed["名单人数"]
        record["名单解析状态"] = parsed["名单解析状态"]

        print("中奖名单关联期号：", issue)
        print("名单人数：", record["名单人数"])
        print("名单解析：", record["名单解析状态"])

    elif category == "庄家汇总":

        old_hash = record["庄家汇总哈希"]

        if old_hash and old_hash != hash_value:
            record["关联异常"].append(
                "同一期出现不同庄家汇总哈希"
            )
            return

        record["庄家汇总哈希"] = hash_value
        record["庄家汇总已读取"] = True

        print("庄家汇总关联期号：", issue)


# ==================================================
# 8. PC28开奖结果关联
# ==================================================

def associate_result_message(parsed):
    if parsed["类别"] != "PC28开奖结果":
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

    print("PC28数字期号：", issue)
    print("PC28开奖结果：", new_result)


# ==================================================
# 9. 整期严格核验
# ==================================================

def verify_issue(issue, record):
    problems = []

    stop_issue = record["停止下注期号"]
    pc_issue = record["PC28期号"]

    if not stop_issue:
        problems.append("缺少停止下注数字期号")

    if not pc_issue:
        problems.append("缺少PC28数字期号")

    if stop_issue and pc_issue:
        if str(stop_issue) != str(pc_issue):
            problems.append("停止下注与PC28期号不一致")

    if not record["中奖名单已读取"]:
        problems.append("缺少中奖名单")

    if record["本人名单状态"] not in (
        "本人出现",
        "本人未出现"
    ):
        problems.append("本人中奖状态未确认")

    if record["名单人数"] is None:
        problems.append("名单人数未确认")

    if (
        record["本人名单状态"] == "本人出现"
        and record["本人中奖类型"] not in BET_TYPES
    ):
        problems.append("本人中奖类型无法确认")

    # 必须读取庄家汇总
    if not record["庄家汇总已读取"]:
        problems.append("缺少庄家汇总")

    if not record["中奖名单哈希"]:
        problems.append("缺少中奖名单哈希")

    if not record["庄家汇总哈希"]:
        problems.append("缺少庄家汇总哈希")

    if (
        record["中奖名单哈希"]
        and record["庄家汇总哈希"]
        and record["中奖名单哈希"]
        != record["庄家汇总哈希"]
    ):
        problems.append("中奖名单与庄家汇总哈希不一致")

    if record["关联异常"]:
        problems.extend(record["关联异常"])

    return len(problems) == 0, problems


# ==================================================
# 10. 逐期核验日志
# ==================================================

def print_issue_summary():
    print("\n")
    print("#" * 55)
    print("========== 每期核验结果 ==========")

    for issue in sorted(issue_records, key=lambda x: int(x)):
        record = issue_records[issue]
        verified, problems = verify_issue(issue, record)

        print("\n数字期号：", issue)
        print("停止下注期号：", record["停止下注期号"])
        print("PC28期号：", record["PC28期号"])
        print("开奖结果：", record["PC28开奖结果"])

        print("中奖名单已读取：", record["中奖名单已读取"])
        print("名单人数：", record["名单人数"])
        print("名单解析状态：", record["名单解析状态"])
        print("本人名单状态：", record["本人名单状态"])
        print("本人中奖类型：", record["本人中奖类型"])

        print("中奖名单哈希：", record["中奖名单哈希"])
        print("庄家汇总哈希：", record["庄家汇总哈希"])

        if (
            record["中奖名单哈希"]
            and record["庄家汇总哈希"]
        ):
            if record["中奖名单哈希"] == record["庄家汇总哈希"]:
                print("哈希核对：一致")
            else:
                print("哈希核对：不一致")

        if verified:
            print("整期核验：完整")
        else:
            print("整期核验：未完成")
            print("暂停原因：", problems)

    print("\n" + "#" * 55)


# ==================================================
# 11. 11关历史模拟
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

        old_level = level
        bet_a, bet_b, amount = BET_LEVELS[level]

        status = record["本人名单状态"]
        winner_count = record["名单人数"]

        if status == "本人出现":
            outcome = "本人中奖"
            next_level = 1

        elif status == "本人未出现":
            if winner_count == 0:
                outcome = "空名单：本期无人中奖"
            else:
                outcome = "名单有其他玩家，但本人未中奖"

            next_level = 1 if level == 11 else level + 1

        else:
            print("本人状态不明确，暂停模拟。")
            break

        level = next_level

        completed.append({
            "期号": issue,
            "原关数": old_level,
            "投注类型": (bet_a, bet_b),
            "金额": amount,
            "名单人数": winner_count,
            "本人结果": outcome,
            "本人中奖类型": record["本人中奖类型"],
            "下一关": level,
        })

    for item in completed:
        print("\n期号：", item["期号"])
        print("模拟关数：", item["原关数"])
        print("模拟投注类型：", item["投注类型"])
        print("模拟金额：", item["金额"])
        print("名单人数：", item["名单人数"])
        print("本人结果：", item["本人结果"])
        print("本人中奖类型：", item["本人中奖类型"])
        print("下一关：", item["下一关"])

    print("\n已完成模拟期数：", len(completed))

    if completed:
        print("模拟最后关数：", level)

    print("=" * 55)


# ==================================================
# 12. 消息处理
# ==================================================

def print_message(source, message):
    text = message.message or ""
    parsed = classify_message(source, text)

    if source == "fgyl20":
        associate_group_message(parsed, message)

    elif source == "@pc28":
        associate_result_message(parsed)

    print("\n" + "=" * 55)
    print("来源：", source)
    print("消息ID：", message.id)
    print("消息时间：", message.date)
    print("消息类别：", parsed["类别"])
    print("数字期号：", parsed["数字期号"])
    print("哈希：", parsed["哈希"])
    print("本人名单状态：", parsed["本人状态"])
    print("本人中奖类型：", parsed["本人类型"])
    print("名单人数：", parsed["名单人数"])
    print("名单解析状态：", parsed["名单解析状态"])
    print("开奖结果：", parsed["开奖结果"])
    print("原始消息：")
    print(text)
    print("=" * 55)


# ==================================================
# 13. 读取历史消息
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
# 14. 主程序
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

        print("\n只读监控程序已启动")
        print("监控群组：", TARGET_GROUP)
        print("开奖结果频道：", RESULT_CHANNEL)
        print("启动时间：", datetime.now(timezone.utc).isoformat())
        print("自动投注：关闭")
        print("发送消息：关闭")
        print("状态文件修改：关闭")
        print("历史核对：开启")
        print("11关模拟：开启")

        # 读取群历史
        group_history = await read_history(client, group)

        # 读取PC28历史
        channel_history = await read_history(client, channel)

        print("\n========== 群组历史识别开始 ==========")

        for message in group_history:
            print_message("fgyl20", message)

        print("\n========== PC28历史识别开始 ==========")

        for message in channel_history:
            print_message("@pc28", message)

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
        print("当前模式：只读，不投注，不发送消息，不修改状态文件。")

        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())



