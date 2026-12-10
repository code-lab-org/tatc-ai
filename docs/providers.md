# Model providers

TATC AI works with ASU Voyager and CreateAI, your own API keys, or a ChatGPT plan on a local install. You do not need ASU credentials to use the other providers.

Every model in the picker names who runs it and who pays. Each request goes only to the provider you selected. If that provider fails, you see its error, and TATC AI never switches to another provider.

| Picker group | Credential | Who pays | Available on |
| --- | --- | --- | --- |
| ASU Voyager, ASU CreateAI | Keys set by whoever runs the install | ASU | Local and deployed |
| OpenAI, Anthropic, Google, and OpenRouter API key | Your own API key | Your account with that provider | Local and deployed |
| OpenCode Go, OpenCode | Your OpenCode Console key | Your Go subscription or Console credits | Local and deployed |
| ChatGPT plan (local only) | Sign in with ChatGPT | Your plan limits | Local only |

## Run locally without ASU credentials

```bash
cp apps/librechat/.env.example apps/librechat/.env
chmod 600 apps/librechat/.env
docker compose -f docker-compose.dev.yml up --build
```

Leave `VOYAGER_API_KEY` and `CREATEAI_API_KEY` as `replace-me`. ASU models stay in the picker and return an authentication error if you select them, so choose a model from another group. Open `http://localhost:3080` and create an account.

## Use your own API key

1. Open **Settings**, then **Data & Privacy**, then **Provider API keys**, and select **Manage**.
2. Select **Update** next to the provider and paste your key.
3. Choose how long to keep it. The default is 12 hours. When a key expires, chat shows an error until you add it again.
4. Choose a model from that provider's group.

LibreChat encrypts each key and keeps it with your account, so other accounts cannot use it. LibreChat 0.8.7 shows "Your key will never expire" even when no key is saved. If no key is saved, sending a message shows "No key found".

The model lists are short and chosen by hand. To offer another model, add it once to the provider's model list in `config/models.json`, including its LibreChat modelSpec under the `ui` object; the renderer derives the LibreChat endpoint list, modelSpecs, and built-in model environment values from that catalog. For OpenAI, Anthropic, and Google, do not add separate `*_MODELS` settings: the startup renderer exports them. The renderer derives each spec preset's `endpoint`, `model`, and `maxContextTokens` from the provider endpoint, model ID, and `context_window`; it omits the context field when the window is null. Author other preset settings under `ui.model_spec.preset`, including explicit overrides when needed. ASU models need a `context_window`. LibreChat does not recognize the ASU model IDs, so it falls back to 32,000 tokens and keeps 5% in reserve; the TATC tool definitions alone are close to that, and a request with no room left for the user's message fails with `empty_messages`.

OpenAI model specs set `useResponsesApi: true` because `/v1/chat/completions` rejects function tools on models that reason by default, such as GPT-6 Astra, GPT-6.1 Sol, and GPT-6 Luna.

Claude Haiku 5.5 is not offered as a chat model because LibreChat 0.8.7 sends it a thinking setting that Anthropic's newer models do not accept. It does write conversation titles for Anthropic chats, because LibreChat's title requests send `thinking: disabled`, which Claude Opus 5.5 and Sonnet 5.5 reject and Haiku 5.5 accepts. Your Anthropic key pays for those title requests.

## Use an OpenCode key

OpenCode issues one Console key per workspace at [opencode.ai/console](https://opencode.ai/console). The endpoint decides which balance pays, so the picker has a group for each:

- **OpenCode Go** uses a Go, Go Plus, or Go Teams subscription.
- **OpenCode** bills Console credits.

Add the key under **Settings**, **Data & Privacy**, **Provider API keys**, then choose a model from the matching group. A key with only a Go subscription fails on the credit endpoint with "Insufficient balance", and credits do not pay for the Go endpoint, so pick the group that matches the plan.

See `config/models.json` for the models in both OpenCode groups. OpenCode asks every client for a stable `x-opencode-session`, and Go rejects requests without one. LibreChat fills it from the user and conversation IDs. Title requests have no conversation ID and rely on the user ID. OpenCode Go is meant for coding-agent traffic and monitors for other use, so heavy research use may be limited.

## Use a ChatGPT plan

This uses OpenAI's [Sign in with ChatGPT](https://developers.openai.com/siwc) for locally hosted open-source apps. It is available to eligible ChatGPT Plus and Pro subscribers. It does not read your Codex CLI login.

1. Start the development stack and open a chat at `http://localhost:3080`.
2. Select **ChatGPT plan** in the header, then **Continue with ChatGPT**, and approve access in the new tab.
3. Return to the panel and select **Use with this account**.
4. Choose a model from **ChatGPT plan (local only)**.

The panel only appears on local installs. To disconnect, select **Manage connection** in the panel. You can also connect at `http://127.0.0.1:8788` and paste the connection key under **Provider API keys**.

Usage counts toward your existing plan limits. When a limit is reached, chat shows an error with a link to [Manage usage](https://chatgpt.com/settings/usage). In that page, the setting "Allow other apps to use credits after reaching your usage limit" decides whether connected apps can spend credits, so check it if you do not want that.

### Limits

- **Local only.** OpenAI requires an [interest form](https://developers.openai.com/siwc/token-sharing-open-source) for remotely hosted apps, so `docker-compose.deploy.yml` does not include this service.
- **One ChatGPT account per install.** The `chatgpt-bridge` service holds one sign-in. Anyone with the connection key can use that plan, so keep the key private. To use a different account, disconnect first.
- **Text, images, and function tools only.** OpenAI's plan route does not accept other input or hosted tools, and it [rejects settings](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) such as temperature and maximum output tokens, so the service does not send them.

### How it works

`apps/chatgpt-bridge` runs the sign-in page, keeps the OAuth tokens in an owner-only file in the `chatgpt-bridge-data` volume, and translates LibreChat's Chat Completions requests into streaming Responses requests. LibreChat only holds the connection key, never the OAuth tokens. The port is published on `127.0.0.1` only.

To run its tests:

```bash
pip install -r apps/chatgpt-bridge/requirements.txt pytest
cd apps/chatgpt-bridge && PYTHONPATH=. python -m pytest tests
```

## VPN

ASU documents the VPN as a requirement for the Voyager account portal, where keys are managed. Using an existing key does not need it: on 2026-11-04, listing models, chat, and a tool call all worked through a local install with no VPN connected. The other providers do not involve ASU or its VPN.
