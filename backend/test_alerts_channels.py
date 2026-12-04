from alerts.send_alerts import _send_telegram, _send_discord, _send_email, _ch

# Check the channel config
print(f"alert_channel: {_ch('alert_channel', 'telegram')}")
print(f"discord_webhook_url: {_ch('discord_webhook_url')[:50]}...")
print(f"telegram_bot_token: {_ch('telegram_bot_token')[:20] if _ch('telegram_bot_token') else 'NOT SET'}...")
print(f"telegram_chat_id: {_ch('telegram_chat_id')}")

# Test each channel individually
text = "<b>TEST ALERT</b> — Channel test"

print("\n--- Testing Telegram ---")
tg_result = _send_telegram(text)
print(f"Telegram: {tg_result}")

print("\n--- Testing Discord ---")
dc_result = _send_discord(text)
print(f"Discord: {dc_result}")

print("\n--- Testing Email ---")
em_result = _send_email(text, "Test")
print(f"Email: {em_result}")