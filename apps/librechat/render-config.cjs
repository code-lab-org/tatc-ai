#!/usr/bin/env node
'use strict';

// Render the shared LibreChat config for one stack. Provider and model data
// comes from config/providers.json and config/models.json so the eval and the
// UI read one catalog. Only the marked blocks and local-only UI pieces differ
// between development and deployment. Output goes to stdout so the container
// command can write /app/librechat.yaml and stop startup when this fails.

const fs = require('node:fs');
const path = require('node:path');

const SLOTS = {
  mcp: '# @@TATC_MCP_SETTINGS_AND_SERVER@@',
  chatgptEndpoint: '# @@CHATGPT_PLAN_ENDPOINT@@',
  modelSpecs: '    # @@MODEL_SPECS@@',
};

const ENDPOINT_PROVIDERS = [
  'voyager',
  'createai',
  'opencode',
  'opencode-go',
  'openrouter',
];

const ENV_PROVIDERS = ['openai', 'anthropic', 'google'];

const DEV_MCP = [
  'mcpSettings:',
  '  allowedDomains:',
  '    - "mcp-server"',
  '',
  'mcpServers:',
  '  tatc:',
  '    type: streamable-http',
  '    url: http://mcp-server:8000/mcp',
  '    timeout: 600000',
  '    initTimeout: 15000',
  '    serverInstructions: true',
  '    chatMenu: true',
  '    startup: true',
].join('\n');

const DEPLOY_MCP = [
  'mcpSettings:',
  '  allowedDomains:',
  "    # Both the MCP connection itself and OIDCProxy's OAuth endpoints",
  '    # (authorize/token/register/metadata) live on this public hostname.',
  "    # LibreChat's OAuth client requires the connection URL to match the",
  '    # resource declared in protected-resource metadata (RFC 9728 §3.3), so',
  '    # this can\'t be the internal "mcp-server" service name/port.',
  '    - "mcp.__DOMAIN__"',
  '',
  'mcpServers:',
  '  tatc:',
  '    type: streamable-http',
  '    url: https://mcp.__DOMAIN__/mcp',
  '    requiresOAuth: true',
  '    timeout: 600000',
  '    initTimeout: 15000',
  '    serverInstructions: true',
  '    chatMenu: true',
  '    startup: true',
].join('\n');

const DOMAIN_PATTERN = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/i;

function fail(message) {
  process.stderr.write(`render-config: ${message}\n`);
  process.exit(1);
}

function parseArgs(argv) {
  const mode = argv[0];
  if (mode !== 'dev' && mode !== 'deploy' && mode !== 'env') {
    fail('usage: render-config.cjs <dev|deploy|env> [--domain DOMAIN]');
  }
  let domain = process.env.DOMAIN;
  for (let i = 1; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--domain') {
      if (i + 1 >= argv.length) fail('--domain needs a value');
      domain = argv[i + 1];
      i += 1;
    } else if (arg.startsWith('--domain=')) {
      domain = arg.slice('--domain='.length);
    } else {
      fail(`unknown argument: ${arg}`);
    }
  }
  if (mode === 'deploy') {
    if (!domain) fail('deploy mode needs DOMAIN or --domain');
    if (!DOMAIN_PATTERN.test(domain)) fail(`invalid domain: ${domain}`);
  }
  return { mode, domain };
}

function replaceSlot(source, marker, replacement) {
  const parts = source.split(marker);
  if (parts.length !== 2) {
    fail(`slot ${marker} must appear exactly once`);
  }
  return parts.join(replacement);
}

function sourcePath() {
  const candidates = [
    path.join(__dirname, 'librechat.yaml.template'),
    path.join(__dirname, 'librechat.yaml'),
  ];
  const found = candidates.find((candidate) => fs.existsSync(candidate));
  if (!found) fail(`shared config not found next to ${__filename}`);
  return found;
}

function catalogDir() {
  const candidates = [
    process.env.TATC_CATALOG_DIR,
    path.join(__dirname, 'config'),
    path.join(__dirname, '..', '..', 'config'),
  ].filter(Boolean);
  const found = candidates.find(
    (candidate) =>
      fs.existsSync(path.join(candidate, 'providers.json')) &&
      fs.existsSync(path.join(candidate, 'models.json')),
  );
  if (!found) fail(`provider/model catalog not found (looked in ${candidates.join(', ')})`);
  return found;
}

function loadCatalog() {
  const directory = catalogDir();
  const providers = JSON.parse(
    fs.readFileSync(path.join(directory, 'providers.json'), 'utf8'),
  );
  const models = JSON.parse(
    fs.readFileSync(path.join(directory, 'models.json'), 'utf8'),
  );
  if (providers.schema_version !== 'provider-catalog-v1') {
    fail('unsupported provider catalog schema_version');
  }
  if (models.schema_version !== 'model-catalog-v1') {
    fail('unsupported model catalog schema_version');
  }
  return { providers: providers.providers, models: models.models };
}

function modelsFor(catalog, providerId) {
  return catalog.models.filter((model) => model.provider === providerId);
}

function endpointModels(catalog, providerId) {
  const lines = modelsFor(catalog, providerId).map(
    (model) => `          - ${JSON.stringify(model.id)}`,
  );
  if (!lines.length) fail(`no models for provider ${providerId}`);
  return lines.join('\n');
}

function chatgptEndpoint(catalog) {
  const provider = catalog.providers['chatgpt-plan'];
  if (!provider || !provider.local_only || !provider.ui_endpoint) {
    fail('chatgpt-plan provider must be catalogued with local_only and ui_endpoint');
  }
  const endpoint = JSON.parse(JSON.stringify(provider.ui_endpoint));
  endpoint.models = {
    ...endpoint.models,
    default: modelsFor(catalog, 'chatgpt-plan').map((model) => model.id),
  };
  if (!endpoint.models.default.length) fail('chatgpt-plan has no models');
  return `    - ${JSON.stringify(endpoint)}`;
}

function modelSpecs(catalog, mode) {
  return catalog.models.map((model) => {
    const provider = Object.hasOwn(catalog.providers, model.provider)
      ? catalog.providers[model.provider] : null;
    if (!provider) fail(`unknown provider for model ${model.id}: ${model.provider}`);
    if (typeof provider.librechat_endpoint !== 'string' || !provider.librechat_endpoint.trim()) {
      fail(`provider ${model.provider} has no LibreChat endpoint`);
    }
    const spec = model.ui?.model_spec;
    if (!spec || typeof spec !== 'object' || Array.isArray(spec)) {
      fail(`model ${model.id} has no valid UI spec`);
    }
    if (spec.preset !== undefined && (!spec.preset || typeof spec.preset !== 'object' || Array.isArray(spec.preset))) {
      fail(`model ${model.id} has an invalid preset`);
    }
    if (model.context_window !== null && (!Number.isInteger(model.context_window) || model.context_window <= 0)) {
      fail(`model ${model.id} has an invalid context window`);
    }
    const preset = {
      endpoint: provider.librechat_endpoint,
      model: model.id,
      ...(model.context_window === null ? {} : { maxContextTokens: model.context_window }),
      ...spec.preset,
    };
    return { provider, spec: { ...spec, preset } };
  }).filter(({ provider }) => mode === 'dev' || !provider.local_only)
    .map(({ spec }) => `    - ${JSON.stringify(spec)}`).join('\n');
}

function shellQuote(value) {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

function envExports(catalog) {
  return ENV_PROVIDERS.map((providerId) => {
    const provider = catalog.providers[providerId];
    if (!provider || !provider.models_env) {
      fail(`provider ${providerId} is missing models_env`);
    }
    if (!/^[A-Z_][A-Z0-9_]*$/.test(provider.models_env)) {
      fail(`invalid environment variable name: ${provider.models_env}`);
    }
    const models = modelsFor(catalog, providerId).map((model) => model.id);
    if (!models.length) fail(`provider ${providerId} has no models`);
    return `export ${provider.models_env}=${shellQuote(models.join(','))}`;
  }).join('\n');
}

const { mode, domain } = parseArgs(process.argv.slice(2));
const catalog = loadCatalog();

if (mode === 'env') {
  process.stdout.write(envExports(catalog) + '\n');
  process.exit(0);
}

let output = fs.readFileSync(sourcePath(), 'utf8');
output = replaceSlot(
  output,
  SLOTS.mcp,
  (mode === 'dev' ? DEV_MCP : DEPLOY_MCP).split('__DOMAIN__').join(domain || ''),
);
if (mode === 'dev') {
  output = replaceSlot(output, SLOTS.chatgptEndpoint, chatgptEndpoint(catalog));
} else {
  output = replaceSlot(output, SLOTS.chatgptEndpoint, '');
}
for (const providerId of ENDPOINT_PROVIDERS) {
  output = replaceSlot(
    output,
    `          # @@MODELS:${providerId}@@`,
    endpointModels(catalog, providerId),
  );
}
output = replaceSlot(output, SLOTS.modelSpecs, modelSpecs(catalog, mode));

process.stdout.write(output);
