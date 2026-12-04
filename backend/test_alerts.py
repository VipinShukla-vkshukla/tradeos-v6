from alerts.send_alerts import send_message

# Test sending to all channels
result = send_message(
    text="<b>TEST ALERT</b> — This is a test message from TradeOS to verify both Telegram and Discord delivery.",
)
print(f"Alert result: {result}")