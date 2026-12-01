# TOP NUMBER Bot (Python)

Telegram virtual-number bot in the style of TOP SMS X: force-join, wallet,
referral, leaderboard, OTP history, live traffic — and a **hidden admin panel**.

## Features
- **/start force join** — first click shows Join buttons for the admin-set
  channel + group; the bot stays locked until the user joins and taps Check.
- **GET NUMBER** — pick service → country → number from the provider API,
  OTP is polled automatically and delivered in chat (Change Number supported).
- **PROFILE** — balance, referral ($ reward after the referred user receives
  the set number of OTPs, anti-fake), leaderboard, OTP history download.
- **STATUS / LIVE TRAFFIC** — live counts and the latest OTP events (masked).
- **ADMIN PANEL (hidden)** — only user IDs in `ADMIN_IDS` see the button or
  can open `/admin`. Everyone else sees nothing. From the panel the admin sets:
  number provider **API key + base URL** (SMS-Activate compatible), price,
  referral reward, required channel/group, user balances, withdrawals on/off,
  broadcast, bot stats, provider balance.

## Run locally
```bash
pip install -r requirements.txt
cp .env.example .env   # fill BOT_TOKEN and ADMIN_IDS
python bot.py
```

## Run 24/7 free (GitHub → Render / Koyeb)
1. Push this folder to a GitHub repo.
2. On Render (or Koyeb): New **Background Worker** from that repo —
   `render.yaml` in this folder is auto-detected.
3. Set env vars `BOT_TOKEN` and `ADMIN_IDS` in the service settings.
4. Deploy — the bot runs 24/7, PC off is fine.

> Never commit your real BOT_TOKEN or API key to GitHub. API key is set
> inside Telegram: Admin Panel → Set Number API Key.
