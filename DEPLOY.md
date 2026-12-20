# Deploy

1. Google Cloud: create a **service account**, enable the *Google Sheets API* and *Google Drive API*,
   download its JSON key.
2. Share the Sheet ("Job Search n8n", tabs `Filter` + `Result`, with a header row in `Result`:
   Title, Company, Location, Link, Score, Description, Cover Letter) and the resume PDF in Drive
   with the service account's `client_email` (Editor for the sheet, Viewer for the PDF).
3. Get a Gemini API key (aistudio.google.com) and a Telegram bot token (@BotFather).
4. Deploy:
   ```
   uv tool install workers-py      # provides `pywrangler`
   uv run pywrangler secret put GOOGLE_SERVICE_ACCOUNT   # paste the whole JSON key
   uv run pywrangler secret put GEMINI_API_KEY
   uv run pywrangler secret put TELEGRAM_BOT_TOKEN
   uv run pywrangler secret put RUN_KEY                  # any password, for manual runs
   uv run pywrangler deploy
   ```
5. Test now: open `https://job-hunter.<your-subdomain>.workers.dev/?key=<RUN_KEY>`
   Logs: `npx wrangler tail`
