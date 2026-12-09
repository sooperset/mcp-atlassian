# MCP Atlassian Helm Chart

This Helm chart deploys the [MCP Atlassian](https://github.com/sooperset/mcp-atlassian) server to Kubernetes, providing a Model Context Protocol (MCP) server for Jira and Confluence integration.

## Prerequisites

- Kubernetes 1.19+
- Helm 3.0+
- Atlassian Cloud or Server/Data Center instance
- API tokens or OAuth credentials

## Installation

### Quick Start (Cloud with API Tokens)

```bash
# Create values file
cat > my-values.yaml <<YAML
confluence:
  url: "https://your-company.atlassian.net/wiki"
  username: "your.email@company.com"
  apiToken: "your_confluence_api_token"

jira:
  url: "https://your-company.atlassian.net"
  username: "your.email@company.com"
  apiToken: "your_jira_api_token"
YAML

# Install the chart
helm install mcp-atlassian ./mcp-atlassian -f my-values.yaml
```

### Validate the chart

```bash
helm lint mcp-atlassian/
```

### Test installation

```bash
helm install mcp-atlassian ./mcp-atlassian \
  --set confluence.url="https://your-company.atlassian.net/wiki" \
  --set confluence.username="user@example.com" \
  --set confluence.apiToken="token" \
  --set jira.url="https://your-company.atlassian.net" \
  --set jira.username="user@example.com" \
  --set jira.apiToken="token" \
  --dry-run --debug
```

## Configuration

See the `values.yaml` file for all configuration options.

### Key Configuration Options

- **authMode**: `api-token`, `personal-token`, `oauth`, `byot`, or `external`
- **transport**: `stdio`, `sse`, or `streamable-http`
- **confluence/jira.enabled**: Enable/disable Confluence or Jira integration
- **config.readOnlyMode**: Disable all write operations
- **persistence.enabled**: Enable OAuth token persistence
- **oauthProxy.enabled**: Expose MCP OAuth discovery + DCR routes (opt-in)
- **oauthClientStorage.mode**: `default` (FastMCP storage) or `factory` (custom)

### External proxy authentication

Use `authMode: external` only behind a trusted gateway that authenticates every
MCP request and overwrites the configured passthrough headers. The chart enables
`ATLASSIAN_EXTERNAL_AUTH_ENABLE` and `IGNORE_HEADER_AUTH` for this mode.

```yaml
authMode: external
transport: streamable-http
jira:
  url: "https://your-company.atlassian.net"
  passthroughHeaders: "Cookie"
confluence:
  url: "https://your-company.atlassian.net/wiki"
  passthroughHeaders: "Cookie"
```

For dynamic service URLs, add `MCP_ALLOWED_URL_DOMAINS` through `extraEnv`. The
server rejects dynamic external-auth destinations without this allowlist.

### Proxy + PAC/WPAD

Proxy values can also enable optional PAC/WPAD auto-configuration.

```yaml
proxy:
  enabled: true
  https: "https://proxy.example.com:8443"
  noProxy: "localhost,127.0.0.1,.internal.example.com"
  wpad:
    enabled: true
    url: "http://wpad/wpad.dat"
  jira:
    wpad:
      enabled: false
  confluence:
    wpad:
      enabled: true
      url: "http://confluence-wpad.example.com/wpad.dat"
```

This configures the related proxy environment variables when set, including:

- `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `SOCKS_PROXY`
- `ATLASSIAN_PROXY_WPAD_ENABLE`, `ATLASSIAN_PROXY_WPAD_URL`
- `JIRA_PROXY_WPAD_ENABLE`, `JIRA_PROXY_WPAD_URL`
- `CONFLUENCE_PROXY_WPAD_ENABLE`, `CONFLUENCE_PROXY_WPAD_URL`

PAC/WPAD remains opt-in and is only used when no explicit proxy is configured.

### OAuth Proxy + DCR (opt-in)

Enable OAuth proxy/DCR endpoints:

```yaml
oauthProxy:
  enabled: true
  requireConsent: true
  allowedClientRedirectUris: "https://chatgpt.com/connector_platform_oauth_redirect,http://localhost:*"
  allowedGrantTypes: "authorization_code,refresh_token"
  enableCimd: true
```

This sets:

- `ATLASSIAN_OAUTH_PROXY_ENABLE`
- `ATLASSIAN_OAUTH_REQUIRE_CONSENT`
- `ATLASSIAN_OAUTH_ALLOWED_CLIENT_REDIRECT_URIS`
- `ATLASSIAN_OAUTH_ALLOWED_GRANT_TYPES`
- `ATLASSIAN_OAUTH_ENABLE_CIMD`

Set `oauthProxy.enableCimd: false` for air-gapped or restricted-egress
deployments: the server can't fetch a client's CIMD (Client ID Metadata
Document) URL there, and FastMCP also blocks fetching one hosted on a
private address, so advertising CIMD support only breaks MCP clients that
try it before falling back to DCR. DCR itself is unaffected.

### Custom OAuth Client Storage (factory mode)

For advanced deployments, you can provide a custom storage backend factory
without changing core chart API:

```yaml
oauthClientStorage:
  mode: factory
  factory:
    importPath: "key_value.aio.stores.redis:RedisStore"
    configJsonSecret:
      name: mcp-atlassian-storage-config
      key: config.json
```

This sets:

- `ATLASSIAN_OAUTH_CLIENT_STORAGE_MODE=factory`
- `ATLASSIAN_OAUTH_CLIENT_STORAGE_FACTORY`
- `ATLASSIAN_OAUTH_CLIENT_STORAGE_CONFIG_JSON` (optional)

The factory callable should return an async key/value compatible storage object
used by FastMCP OAuth proxy client registration storage. If its constructor
takes individual keyword arguments (as `RedisStore` above does — `host`,
`port`, `password`, etc., not one `config` dict), the configured JSON object
is spread as keyword arguments automatically, as long as every key names a
real parameter.

`importPath` is only imported when its module is under the `key_value.*`
namespace (the storage library this image already depends on — its Redis
backend works with no extra install; other backends such as PostgreSQL or
MongoDB need their own optional extra, e.g. `py-key-value-aio[postgresql]`,
installed into the image) or `mcp_atlassian.storage.*` (reserved for this
project's own factories; nothing ships there yet). The callable itself must
also be defined in one of those namespaces, so a name that such a module
only imports from another package is refused. A factory in your own
package instead needs `ATLASSIAN_OAUTH_CLIENT_STORAGE_ALLOW_ARBITRARY_FACTORY=true`,
set through `extraEnv` — deliberately not a value next to `importPath`, so
enabling it is a separate, visible step:

```yaml
oauthClientStorage:
  mode: factory
  factory:
    importPath: "my_pkg.storage:create_store"

extraEnv:
  - name: ATLASSIAN_OAUTH_CLIENT_STORAGE_ALLOW_ARBITRARY_FACTORY
    value: "true"
```

### Health Checks and Readiness Probe

The MCP server exposes a `/healthz` endpoint that returns `{"status": "ok"}` for Kubernetes health checks. This endpoint is automatically used for the readiness probe when using HTTP transport modes (`sse` or `streamable-http`).

> **Note:** The readiness probe is only enabled for HTTP transports. When using `stdio` transport, no HTTP server is exposed, so the probe is disabled.

Default readiness probe configuration in `values.yaml`:

```yaml
readinessProbe:
  httpGet:
    path: /healthz
    port: http
  initialDelaySeconds: 10
  periodSeconds: 5
  timeoutSeconds: 3
  failureThreshold: 3
```

You can customize these values in your `values.yaml` file:

```yaml
readinessProbe:
  httpGet:
    path: /healthz
    port: http
  initialDelaySeconds: 15
  periodSeconds: 10
  timeoutSeconds: 5
  failureThreshold: 5
```

## Upgrading

```bash
helm upgrade mcp-atlassian ./mcp-atlassian -f my-values.yaml
```

## Uninstalling

```bash
helm uninstall mcp-atlassian
```

## Support

For issues with the MCP Atlassian server, see https://github.com/sooperset/mcp-atlassian

## License

MIT License
