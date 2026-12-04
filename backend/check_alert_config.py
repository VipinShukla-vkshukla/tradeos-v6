from config import get_supabase
sb = get_supabase()
data = sb.table('system_config').select('key,value').in_('key', ['alert_channel', 'discord_webhook_url', 'telegram_bot_token', 'telegram_chat_id']).execute()
for r in data.data or []:
    val = r['value']
    if val:
        print(f'{r["key"]}: {val[:50]}...')
    else:
        print(f'{r["key"]}: NOT SET')