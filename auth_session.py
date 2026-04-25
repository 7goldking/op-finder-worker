"""
One-time interactive Telethon login.

Run locally (or once on box). It will:
  1. Ask for phone number (or use TG_PHONE env)
  2. Ask for SMS code (Telegram will send to your phone)
  3. Optionally ask for 2FA password
  4. Print TG_STRING_SESSION — copy this into Fly.io secrets

Usage:
  TG_API_ID=... TG_API_HASH=... TG_PHONE=+7... python3 auth_session.py
"""
import asyncio
import os
import sys
from getpass import getpass

from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    phone = os.environ.get("TG_PHONE") or input("Phone number (international, +7...): ").strip()

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()

    if not await client.is_user_authorized():
        sent = await client.send_code_request(phone)
        print(f"\nSMS code sent. Type prefix: {sent.type}")
        code = input("Enter the code Telegram texted you: ").strip()
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
        except Exception as e:
            if "password" in str(e).lower() or "2fa" in str(e).lower() or "SessionPasswordNeededError" in type(e).__name__:
                pwd = getpass("2FA password: ")
                await client.sign_in(password=pwd)
            else:
                raise

    me = await client.get_me()
    session_str = client.session.save()
    print("\n=========================================================")
    print(f"Authorized as: {me.first_name} (@{me.username}) id={me.id}")
    print("=========================================================")
    print("\nTG_STRING_SESSION (paste into Fly.io secrets):\n")
    print(session_str)
    print("\nfly secrets set TG_STRING_SESSION=\"<paste-above>\"\n")

    await client.disconnect()


if __name__ == "__main__":
    if not os.environ.get("TG_API_ID") or not os.environ.get("TG_API_HASH"):
        print("Set TG_API_ID and TG_API_HASH env vars first.", file=sys.stderr)
        sys.exit(1)
    asyncio.run(main())
