# Deployment

TAT-C AI runs on a Docker host. This guide covers self-hosting and the project's existing EC2/GitHub Actions deployment. Self-hosting does not require the project's EC2 instance, deploy key, or workflows.

## Self-hosting

### Prerequisites

- Docker Engine with Compose v2.
- A public domain you control.
- DNS records for `<DOMAIN>`, `chat.<DOMAIN>`, `mcp.<DOMAIN>`, and `auth.<DOMAIN>` pointing at the host. Let DNS resolve before the first start; Let's Encrypt validates over the public domain.
- Inbound TCP 80 and 443. Traefik redirects HTTP to HTTPS, and Let's Encrypt uses port 80 for its HTTP challenge.
- Read access to the private `ghcr.io/code-lab-org/tatc-ai-mcp-server` package.

### Environment files

Create the root environment file:

```bash
cp .env.example .env
chmod 600 .env
```

Docker Compose loads this file automatically. Keep it private and untracked.

Set `DOMAIN` and `ACME_EMAIL`. Generate fresh values for the Dex secrets:

- `DEX_DEV_PASSWORD_HASH`: a bcrypt hash of the password for Dex's static `dev@example.com` login.
- `DEX_LIBRECHAT_CLIENT_SECRET` and `DEX_MCP_CLIENT_SECRET`: random secrets shared with the matching Dex clients.

Generate each hex secret with:

```bash
openssl rand -hex 32
```

Run it separately for each secret; do not reuse values.

Generate a bcrypt hash with a trusted tool. If Python's `bcrypt` package is installed:

```bash
python3 -c 'import bcrypt,sys; print(bcrypt.hashpw(sys.argv[1].encode(), bcrypt.gensalt()).decode())' 'choose-a-strong-password'
```

Docker Compose interpolates `$` in `.env` values. Wrap the bcrypt hash in single quotes so Dex receives the complete hash:

```dotenv
DEX_DEV_PASSWORD_HASH='$2b$12$...'
```

Next, create the LibreChat environment file:

```bash
cp apps/librechat/.env.example apps/librechat/.env
chmod 600 apps/librechat/.env
```

Replace every placeholder secret. Generate the values with:

```bash
openssl rand -hex 32
openssl rand -hex 16
```

Run the commands separately for each value and do not reuse them. Use a 32-byte hex value (64 characters) for `JWT_SECRET`, `JWT_REFRESH_SECRET`, `CREDS_KEY`, and `OPENID_SESSION_SECRET`. Use a 16-byte hex value (32 characters) for `CREDS_IV`. The comments in `apps/librechat/.env.example` link to LibreChat's security settings.

If an existing `apps/librechat/.env` still uses `OPENAI_API_KEY` or `OPENAI_REVERSE_PROXY`, rename them to `VOYAGER_API_KEY` and `VOYAGER_BASE_URL`.

ASU Voyager and CreateAI keys are optional. Leave `VOYAGER_API_KEY` and `CREATEAI_API_KEY` as `replace-me` to use another provider; see the [provider guide](providers.md). The ChatGPT-plan bridge is local-only and is not part of this deployment.

### Private image access

The MCP server image is private. If a pull is denied, sign in with a GitHub personal access token that has the `read:packages` scope and access to this repository:

```bash
read -rsp 'GitHub PAT: ' GHCR_PAT
printf '%s\n' "$GHCR_PAT" | docker login ghcr.io -u <github-username> --password-stdin
unset GHCR_PAT
```

Do not put the token in a command argument or commit it.

### Start

```bash
docker compose -f docker-compose.deploy.yml pull
docker compose -f docker-compose.deploy.yml up -d
```

Access the deployment at:

- `https://chat.<DOMAIN>` for LibreChat.
- `https://mcp.<DOMAIN>/mcp` for the MCP server.
- `https://auth.<DOMAIN>` for Dex.

Traefik terminates TLS and obtains Let's Encrypt certificates. Both LibreChat and the MCP server authenticate users through Dex; the deployment disables local registration and auto-creates accounts after OIDC login. Dex is configured with one static login, `dev@example.com`. The `librechat` and `mcp-server` OIDC clients and their redirect URIs are pre-provisioned in `config/dex/start-dex.sh`.

The MCP server enables OIDC only when `MCP_OIDC_ISSUER_URL`, `MCP_OIDC_CLIENT_ID`, `MCP_OIDC_CLIENT_SECRET`, and `MCP_BASE_URL` are set. `docker-compose.deploy.yml` sets them; `docker-compose.dev.yml` does not. The deploy compose file also aliases `auth.<DOMAIN>` on its internal network so OIDC clients and browsers resolve the same issuer URL.

### Image selection and rollback

`MCP_SERVER_IMAGE_TAG` in the root `.env` defaults to `latest`. Leave it there for automatic updates, or set it to a commit SHA for a reproducible deployment. The workflow publishes both `latest` and the commit SHA.

To roll back, set `MCP_SERVER_IMAGE_TAG` to a previously published SHA and run the pull/start commands again, provided that image is still available in GHCR. While pinned, auto-deploy keeps deploying that image. This pins the image, not the repository revision: auto-deploy still fast-forwards `main`, so configuration can be newer than the image. There is no automatic image rollback.

## Automated deployment

This section describes the project's existing EC2 deployment. It is not required for self-hosting.

### Host setup

The EC2 host needs a checkout of this repository, the root `.env` and `apps/librechat/.env` files, and passwordless `docker`/`docker compose` access for the deploy user.

The deploy runs through a restricted SSH key. Generate a dedicated keypair; do not reuse a personal key:

```bash
ssh-keygen -t ed25519 -f deploy_key -N "" -C "tatc-ai-deploy"
```

Add the public key to the deploy user's `~/.ssh/authorized_keys` with a forced command:

```text
command="/path/to/repo/config/deploy/deploy.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 AAAA...
```

This lets the key run only `config/deploy/deploy.sh`. GitHub-hosted runners do not have a small, stable IP range, so this setup relies on opening port 22 broadly instead of allowlisting GitHub; the forced command is what limits the key.

Capture the host key through a trusted channel, such as the EC2 console system log. Do not accept an unverified first connection:

```bash
ssh-keyscan -H <host> > known_hosts
```

### GitHub settings

Add these repository settings under GitHub Actions:

- Variables: `DEPLOY_SSH_HOST`, `DEPLOY_SSH_USER`.
- Secrets: `DEPLOY_SSH_KEY` (the private half of `deploy_key`), `DEPLOY_SSH_KNOWN_HOSTS` (the contents of `known_hosts`).

### What a deploy does

A push to `main`, including a documentation-only push, deploys to EC2 and restarts LibreChat. Manual workflow runs also deploy.

The workflow rebuilds and publishes the MCP image when a push changes `apps/mcp-server/**` or `.github/workflows/deploy.yml`. Manual runs and pushes that cannot be diffed always rebuild. A failed build prevents deployment, and the deploy waits for a successful or skipped build.

On the host, `config/deploy/deploy.sh` runs:

```bash
git fetch origin main
git merge --ff-only origin/main
docker compose -f docker-compose.deploy.yml pull
docker compose -f docker-compose.deploy.yml up -d
docker compose -f docker-compose.deploy.yml restart librechat
docker image prune -f
```

The merge is fast-forward only, so a diverged checkout fails instead of being overwritten. LibreChat restarts on every deploy so config changes are rendered; the compose file does not detect bind-mounted config changes on its own. The shared provider/model catalog in `config/providers.json` and `config/models.json` is part of the checkout and is mounted read-only into LibreChat at startup.
