# 📚 Atlas MCQ Bot

Telegram MCQ practice bot (@atlasprepbot). MCQ generation is currently off
(no AI API providers); the bot shows a Bengali "temporarily closed" message
for generation requests. Existing cached MCQ sets, polls, bookmarks, exams
and PDFs keep working.

## Features
- Telegram Poll Quiz
- Inline Quiz with Timer
- Website Exam Mode
- Bookmark & PDF Download

## Commands
- /start - Start bot
- /all - View all MCQs
- /bm - Bookmark PDF
- /info - Usage report (Admin)

## Deployment
Single deployment only: Render service `atlasbot-q4f4.onrender.com`.
No other hosting, no proxy, no secondary service, no
switching. The bot reaches `api.telegram.org` directly and registers its
webhook at `{RENDER_URL}/webhook/{BOT_TOKEN}` (`RENDER_URL` env var,
default `https://atlasbot-q4f4.onrender.com`). If the process crashes it
exits nonzero so Render restarts it — there is no fallback server.

`worker.js` is only the D1 query endpoint used by `storage.py`
(`POST /d1/query`, header `X-D1-Token`); it does not proxy Telegram or
serve exams.
