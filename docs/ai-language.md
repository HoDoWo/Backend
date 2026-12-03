# Answer language of the AI (app-kotlin #237)

The app is translated into English, Italian, Spanish and Catalan. The AI must answer in the
language the app shows, also when the user only sends a photo.

## API

| Where | How the language is sent |
|---|---|
| Every request of the app | `Accept-Language: es` (the app language; `en` when the app follows an unsupported system language) |
| `POST /api/chat`, `POST /api/chat/stream` | optional `language` field (JSON body or form), wins over the header |
| `POST /api/ar/scan`, `POST /api/panel/analyze` | `language` form field, unchanged |

`request_language.request_language(headers, explicit)` picks it:

1. the `language` field when it is a supported language (`es-ES` and `ES` count as `es`);
2. otherwise the supported language with the highest `q` in `Accept-Language`;
3. otherwise **English**. Unsupported languages (`fr`, `de`…) always fall back to English.

Supported: `en`, `it`, `es`, `ca` (`request_language.SUPPORTED_LANGUAGES`).

## What follows the language

| Feature | Behaviour |
|---|---|
| Chat agent | The system prompt ends with a `LANGUAGE:` line (`langchain_setup.system_prompt_for`). The answer stays in that language unless the user explicitly asks for another one. |
| Control-panel tool of the agent | Uses the same language by default. |
| Daily tip | Cached per day **and** language, so each language gets its own tip. |
| Sell form price estimate | The `rationale` is in the app language. |
| Sell form polish | Keeps the language the seller wrote in: buyers read the listing as written. |

In every language, brand names, model codes, part numbers, error codes (`E15`) and the texts
printed on the appliance are kept exactly as written, so the user can match them.

## Fixed messages

- The progress steps of `POST /api/chat/stream` (`event: step`) have their `title` and `detail` in
  the app language (`request_language.STREAM_STEPS`). `step` stays an id (`identifying`,
  `analyzing`, `tool`, `generating`) and tool steps add `tool` (`manual_retrieve`…), so a client
  can still map them itself.
- Error `detail` texts stay in English: they are for logs and developers, and the app shows its
  own translated message for each failure.

## Tests

`tests/test_ai_language.py` covers en, es and ca: language picking and fallback, the chat and
chat-stream agent and its progress steps, the daily tip cache and the price rationale.
