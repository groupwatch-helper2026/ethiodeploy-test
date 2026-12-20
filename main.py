
import os
import asyncio
from datetime import datetime

from telethon import TelegramClient, events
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
    print("消息来源：", source)
    print("消息ID：", message.id)
    print("消息时间：", message.date)
    print("是否出现自己的名字：", MY_NAME in content)
    print("消息内容：")
    print(content)
    print("=" * 45)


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
        result_channel = await client.get_entity(RESULT_CHANNEL)

        print("只读监控程序已启动")
        print("监控群组：", TARGET_GROUP)
        print("开奖结果频道：", RESULT_CHANNEL)
        print("当前时间：", datetime.now().isoformat())
        print("自动投注：关闭")
        print("关数修改：关闭")

        # 启动时读取最近消息，用于核对格式
        print("\n========== 群组历史消息 ==========")

        async for message in client.iter_messages(
            group,
            limit=10,
            reverse=True
        ):
            print_message("fgyl20", message)

        print("\n========== PC28历史消息 ==========")

        async for message in client.iter_messages(
            result_channel,
            limit=10,
            reverse=True
        ):
            print_message("@pc28", message)

        # 只监听新消息，不发送任何内容
        @client.on(events.NewMessage(chats=[group, result_channel]))
        async def on_new_message(event):
            chat = await event.get_chat()

            if event.chat_id == group.id:
                source = "fgyl20"
            else:
                source = "@pc28"

            print_message(source, event.message)

        print("\n历史读取完成，开始实时监听新消息。")

        await client.run_until_disconnected()

    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
