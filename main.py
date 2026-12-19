import os
import asyncio

from telethon import TelegramClient
from telethon.sessions import StringSession

from betting_rules import get_bet
from state_manager import load_state, save_state


API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["TELEGRAM_SESSION"]

TARGET_GROUP = "fgyl20"
RESULT_TITLE = "恭喜在Wp28游戏中获胜的用户"
MY_NAME = "❄️❄️雪雪爆款"

CHECK_INTERVAL = 60


def get_issue(content):
    for line in content.splitlines():
        if "期号" in line:
            parts = line.replace("：", ":").split(":", 1)
            if len(parts) == 2 and parts[1].strip():
                return parts[1].strip()
    return None


def is_result_message(message):
    content = message.message or ""
    return RESULT_TITLE in content and "期号" in content


async def process_new_messages(client, group, state):
    last_id = int(state["last_processed_message_id"])

    messages = []

    async for message in client.iter_messages(
        group,
        limit=None,
        min_id=last_id,
        reverse=True,
        wait_time=1
    ):
        messages.append(message)

    if not messages:
        print("没有发现新消息，当前关数：", state["level"])
        return

    print("本次读取到的新消息数量：", len(messages))

    for msg in messages:
        content = msg.message or ""

        if not is_result_message(msg):
            state["last_processed_message_id"] = msg.id
            save_state(state)
            continue

        issue = get_issue(content)

        if not issue:
            print("开奖消息找不到期号，暂停处理：", msg.id)
            break

        if issue == state["last_processed_issue"]:
            print("跳过重复期号：", issue)
            state["last_processed_message_id"] = msg.id
            save_state(state)
            continue

        current_level = int(state["level"])
        won = MY_NAME in content

        print("--------------------------------")
        print("处理期号：", issue)
        print("自己的名字是否出现：", "是" if won else "否")
        print("当前关数：", current_level)

        if won:
            next_level = 1
            print("本关命中，回到第1关")
        elif current_level == 11:
            next_level = 1
            print("第11关未命中，本轮结束，回到第1关")
        else:
            next_level = current_level + 1
            print("本关未命中，进入第", next_level, "关")

        state["level"] = next_level
        state["last_processed_issue"] = issue
        state["last_processed_message_id"] = msg.id
        save_state(state)

        print("下一注模拟内容：", get_bet(next_level))
        print("仅模拟，不发送真实投注")


async def main():
    client = TelegramClient(
        StringSession(SESSION),
        API_ID,
        API_HASH
    )

    await client.connect()

    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram 登录状态无效")

        group = await client.get_entity(TARGET_GROUP)
        state = load_state()

        # 仅在程序启动时重置一次
        state["level"] = 1
        save_state(state)

        print("Telegram 监控程序已启动")
        print("当前关数：第1关")

        # 首次运行只记录最新消息，不处理历史开奖
        if int(state["last_processed_message_id"]) == 0:
            latest = await client.get_messages(group, limit=1)

            if latest:
                state["last_processed_message_id"] = latest[0].id
                save_state(state)

            print("初始化完成，开始监控新消息")

        while True:
            try:
                await process_new_messages(client, group, state)
            except Exception as error:
                print("检查消息时发生错误：", repr(error))

            await asyncio.sleep(CHECK_INTERVAL)

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
