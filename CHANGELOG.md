# Changelog

## 0.2.0 — 2026-12-30
- OAuth 2.1 (MCP spec profile) when `GEO_PUBLIC_BASE_URL` is set: resource/AS discovery documents,
  RFC 7591 dynamic client registration, authorization-code + PKCE (S256) with login/consent pages,
  rotating refresh tokens (reuse revokes the family), RFC 7009 revocation. The static
  `GEO_MCP_TOKEN` remains valid as an unscoped admin for CLI/cron/report links.
- Accounts (`geo-mcp users add`) each own named **prompt payloads** — the organization profile plus
  every target prompt and variant, saved server-side via the new `save_payload` / `list_payloads` /
  `get_payload` / `delete_payload` tools — so clients provide their prompts once and reference them
  by name in runs.
- Per-account isolation: runs, trends, reports and payloads are visible only to their owner;
  admin accounts and the static token see everything. Server presets are hidden from client accounts.
- Runs are stamped with their owner (existing `runs.db` migrates in place).
- Login throttling (10 failures / 15 min per email); tokens stored SHA-256-hashed; single-use
  60-second authorization codes.
- Optional **Cloudflare Access mode** (`GEO_CF_ACCESS_TEAM`): when the endpoint is published behind
  an Access app, Cloudflare runs the MCP OAuth flow at the edge and geo-mcp validates the presented
  token via `/cdn-cgi/access/get-identity` (cached, fail-closed). Access identities map to accounts
  (auto-provisioned; `GEO_MCP_ADMIN_EMAILS` grants admin) with the same payload/run scoping.

## 0.1.0 — 2026-11-16
- Initial release: `page_audit`, `ai_visibility`, `sentiment`, `full_analysis` tools and matching prompts.
- Agent Plugin v1 package (`plugin.json` / `mcp.json` / `skills/geo-analyzer-mcp`): install with
  `hermes plugins install clance1/geo-analyzer-mcp`; the server launches from the installed plugin
  directory via `uvx`, and the shipped skill teaches the agent the run → poll → report workflow.
- Run history (SQLite + per-run Markdown/HTML/JSON), trends, run comparison, alerts, webhooks.
- stdio and Streamable HTTP transports, bearer auth, REST hooks, CLI for cron/CI, Docker image.
- Page audit: throttled per-bot checks with 429 retry; Cloudflare/Vercel/Akamai challenge detection;
  content checks suppressed when a challenge page is served; compares visible text to visible text
  (fixes the old raw-HTML-vs-rendered-text parity bug).
