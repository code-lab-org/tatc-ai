# Model providers

TAT-C AI works with ASU Voyager and CreateAI, your own provider API keys, OpenCode, or a local ChatGPT plan. Requests go only to the provider you select and never fall back to another provider.

| Picker group | Credential | Who pays | Available on |
| --- | --- | --- | --- |
| ASU Voyager, ASU CreateAI | Server admin keys | ASU | Local and deployed |
| OpenAI, Anthropic, Google, OpenRouter | Your API key | Your account | Local and deployed |
| OpenCode Go, OpenCode | Your OpenCode Console key | Go subscription or credits | Local and deployed |
| ChatGPT plan (local only) | Sign in with ChatGPT | Your plan limits | Local only |

## Run locally without ASU credentials

If `apps/librechat/.env` does not exist, copy `apps/librechat/.env.example` to `apps/librechat/.env` and set its permissions with `chmod 600 apps/librechat/.env`. Leave `VOYAGER_API_KEY` and `CREATEAI_API_KEY` as `replace-me`. Run `docker compose -f docker-compose.dev.yml up --build`, open `http://localhost:3080`, and choose a model from another group.

## Use your own API key

1. Open **Settings**, **Data & Privacy**, **Provider API keys**, and select **Manage**.
2. Select **Update** next to the provider, paste your key, and choose an expiry (default 12 hours).
3. Choose a model from that provider's group.

LibreChat encrypts each key per account. LibreChat 0.8.7 displays "Your key will never expire" even before a key is saved; sending a message without one shows "No key found".

## Use an OpenCode key

OpenCode issues one Console key per workspace at [opencode.ai/console](https://opencode.ai/console). Pick **OpenCode Go** for a Go subscription or **OpenCode** for Console credits; the balances do not cross endpoints.

## Use a ChatGPT plan (local only)

1. Start the development stack and open `http://localhost:3080`.
2. Select **ChatGPT plan** in the header, then **Continue with ChatGPT**, and approve access.
3. Return to the panel, select **Use with this account**, and pick a model from **ChatGPT plan (local only)**.

Usage counts toward your ChatGPT plan limits; check [Manage usage](https://chatgpt.com/settings/usage) for credit spillover settings. The local `chatgpt-bridge` holds one ChatGPT sign-in on loopback `127.0.0.1:8788`, supports text, images, and function tools only, and is excluded from `docker-compose.deploy.yml`.

Keep the local bridge connection key private because anyone who has it can use the connected ChatGPT plan.

## VPN

Using an existing ASU Voyager API key does not require the ASU VPN. The VPN is only needed to reach the Voyager account portal for key management.
