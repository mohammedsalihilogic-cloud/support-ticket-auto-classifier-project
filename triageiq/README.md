# TriageIQ

AI-assisted customer support intake, routing, response delivery, and conservative auto-resolution.

## Features

- Classifies tickets with xAI Grok, calculates priority and SLA, and flags uncertain or suspicious input for an agent.
- Creates tickets immediately, then runs AI triage in a background worker with up to three attempts and a manual-review fallback.
- Supports Grok by default and optional OpenAI-compatible chat completions via `AI_PROVIDER`.
- Retrieves at most three relevant knowledge-base articles, links open same-outlet duplicates, and highlights sentiment and urgent human-review signals.
- Supports English, Tamil, Tanglish, Malay, Chinese, and Hindi ticket text.
- Provides opt-in guarded auto-replies, priority team alerts, an SLA watchdog, and incident alerts.
- Generates a persisted daily operations digest and tracks agent-reviewed agreement with AI triage.
- Sends agent notifications through SMTP and approved customer replies through email and opted-in WhatsApp.
- Accepts WhatsApp messages through a Twilio webhook and creates tickets in the same workflow.
- Can automatically answer a narrow set of high-confidence, non-blocking requests. Auto-resolution is disabled until explicitly enabled.
- Includes a Render deployment blueprint in `render.yaml`.

## Run locally on Windows

1. Create a MongoDB Atlas database and allow network access from the machine running the app.
2. Create a virtual environment and install dependencies:

   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env`, then fill in MongoDB, a private dashboard passcode, a random Flask secret, and the API key for the selected AI provider. The app also loads `.env.local` for local-only overrides.
4. Start the app with `python app.py` and open `http://127.0.0.1:5000`. Agent dashboard: `/dashboard`.

Ticket creation returns before AI triage begins. The confirmation page polls ticket status and displays the result when triage completes. The worker retries up to three times with exponential delays, then saves conservative fallback triage and flags the ticket for an agent. The built-in `ThreadPoolExecutor` is process-local and not durable: a process restart can leave queued tickets in `NEW`; use a durable job queue before relying on this worker across production restarts.

Ticket intake uses an in-memory per-process rate limiter by default, so limits are not shared across multiple workers or app instances. Set `MONGODB_RATE_LIMIT_ENABLED=true` to use MongoDB-backed fixed-window counters and TTL cleanup for a shared limit. MongoDB indexes for ticket lookup, SLA checks, rate-limit expiry, and daily digests are created automatically when the app connects.

## AI provider

`AI_PROVIDER` accepts `grok` (default) or `openai`. Configure `GROK_API_KEY` and optionally `GROK_MODEL` for Grok, or `OPENAI_API_KEY` and optionally `OPENAI_MODEL` for OpenAI. Tickets are retained for manual review when the selected provider is unavailable or returns invalid data.

## Email

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, and `AGENT_EMAIL`. Agent notification mail is sent after triage. Optionally set `AGENT_WHATSAPP` to notify the on-call agent through Twilio too. The agent dashboard's **Approve & send reply** action sends the final reply to the customer's email and opted-in WhatsApp numbers. Provider-specific app passwords or SMTP credentials should be stored only in environment variables.

## WhatsApp with Twilio

Set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_WHATSAPP_FROM`. Configure the Twilio WhatsApp inbound webhook as:

```text
https://<your-public-host>/webhooks/whatsapp
```

Use POST and set `PUBLIC_BASE_URL` to the public origin, without a trailing slash. The webhook validates Twilio's request signature. Website customers must enter an international-format phone number and opt in before WhatsApp delivery; a customer who starts a WhatsApp conversation is treated as having initiated that channel. Twilio may require approved templates for messages outside its active conversation window.

## Auto-resolution

Auto-resolution is disabled by default. If explicitly enabled, it requires confidence at or above `AUTO_RESOLVE_CONFIDENCE`, a non-suspicious AI result, a single-user scope, a non-blocking issue, an available workaround, an allowed category, and successful delivery through a configured customer channel. Otherwise the ticket remains in the agent queue.

Defaults are `AUTO_RESOLVE_ENABLED=false`, `AUTO_RESOLVE_CONFIDENCE=0.92`, and categories `How-to,Access and Licence`. Review the knowledge base and monitor resolved tickets; the AI model can still make mistakes. Auto-resolution only occurs when a customer reply is successfully delivered.

## Automated replies and alerts

`AUTO_REPLY_ENABLED` defaults to `false`. When explicitly enabled, a reply is sent only if confidence meets `AUTO_REPLY_MIN_CONFIDENCE` (default `0.85`), the ticket is unflagged, has a matched KB article, is P3/P4, and sentiment is not angry. P1/P2 tickets are never auto-replied to. A successful delivery changes the ticket to `REPLIED`; otherwise the draft stays in the agent queue and delivery errors are recorded. When SMTP or a consented WhatsApp channel is unavailable, the app logs that no reply was sent.

Set `TEAM_NOTIFY_WEBHOOKS` to a JSON object mapping team names to HTTPS Slack webhook URLs to send one notification for P1/P2 tickets. Set `INCIDENT_NOTIFY_WEBHOOK` to an HTTPS Slack webhook URL for one alert when an Incident Radar group forms. `TZ_NAME` (default `Asia/Singapore`) sets meal-rush calculations and the scheduler timezone. The SLA watchdog runs once per minute, flags tickets near or past their deadline, and escalates a breached, business-blocking P2 to P1 once. Notification attempts are recorded to avoid duplicates.

A daily digest for the previous local calendar day is generated at 09:00 in `TZ_NAME`, saved to MongoDB, and shown on the authenticated dashboard. Set `DIGEST_EMAIL` to an optional recipient; SMTP must also be configured. The dashboard's **Mark triage reviewed** action records an agent's explicit review of AI reply, team, priority, product, and category predictions. `/api/metrics/accuracy` requires agent authentication and reports agreement only for reviewed fields; this is a human-review proxy, not independently verified ground-truth accuracy.

## Evaluation

Run `python eval.py --offline` to validate the golden-test dataset and local priority/timezone rules without contacting an AI provider. To evaluate the configured provider against every case, use `python eval.py --live`; this makes real provider requests and may incur API charges. The golden corpus is in `data/golden-tests.json`.

## Deploy on Render

1. Push this project to a private Git repository.
2. In Render, create a new Blueprint from that repository and review `render.yaml`.
3. Set the requested secrets and URLs in the Render service environment: `DASHBOARD_PASSCODE`, `MONGODB_URI`, the API key for the selected AI provider, `PUBLIC_BASE_URL`, SMTP values, and Twilio values.
4. Deploy, then set the Twilio webhook URL to the Render service URL plus `/webhooks/whatsapp`.
5. Keep auto-resolution disabled while you verify intake, notification, and reply delivery. Enable it only after reviewing real classifications and KB content.

Render hosting, MongoDB Atlas, Grok, SMTP, and Twilio may have separate pricing. Configure credentials directly in each provider's secure settings; never commit `.env`.
