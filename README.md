# Zepto Hot Wheels Monitor

Tracks Hot Wheels stock across multiple Zepto dark stores and displays live results on a local dashboard.

## Setup

1. Install dependencies:
   - python3 -m venv venv
   - source venv/bin/activate
   - pip install -r requirements.txt
   - playwright install chromium

2. Configure settings:
   - Rename zeptoconfig.yaml to config.yaml
   - Add your delivery coordinates and Telegram bot_token / chat_id

3. Run the monitor:
   - python zepto_monitor.py
   - Use --once for a single check, or --show to open the browser window.

4. Run the live dashboard (in a second terminal tab):
   - source venv/bin/activate
   - python zepto_dashboard_server.py
   - Open http://localhost:8080
