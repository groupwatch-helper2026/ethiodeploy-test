

import os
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


def print_message(source, message):
    content = message.message or ""

    print("=" * 45)
    print("来源：", source)
    print("消息ID：", message.id)
    print("消息时间：", message.date)
    print("是否出现自己的名字：", MY_NAME in content)
    print("消息内容：")
    print(content)
    print("=" * 45)


async def print_latest(client, entity, source):
    messages = []

    async for message in client.iter_messages(entity, limit=10):
        messages.append(message)

    messages.reverse()

    print(f"\n========== {source} 最新10条消息 ==========")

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
            raise RuntimeError("Telegram 登录状态无效")

        group = await client.get_entity(TARGET_GROUP)
        channel = await client.get_entity(RESULT_CHANNEL)

        group_id = utils.get_peer_id(group)
        channel_id = utils.get_peer_id(channel)

        print("只读监控程序已启动")
        print("监控群组：", TARGET_GROUP)
        print("开奖结果频道：", RESULT_CHANNEL)
        print("当前时间：", datetime.now(timezone.utc).isoformat())
        print("自动投注：关闭")
        print("关数修改：关闭")

        @client.on(events.NewMessage(chats=[group, channel]))
        async def on_new_message(event):
            if event.chat_id == group_id:
                source = "fgyl20"
            elif event.chat_id == channel_id:
                source = "@pc28"
            else:
                source = "未知来源"

            print("收到新消息")
            print_message(source, event.message)

        await print_latest(client, group, "fgyl20")
        await print_latest(client, channel, "@pc28")

        print("\n历史读取完成，开始实时监听。")

        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())

