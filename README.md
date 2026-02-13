# Agentforce MCP Server 

This is an MCP (Model Context Protocol) server that integrates Salesforce Agentforce with AI assistants like Claude and ChatGPT. It provides a bridge between AI models and Salesforce's Agentforce platform using FastMCP, enabling conversational access to Salesforce data and functionality.

## Development Commands

### Running the Server

```bash
# Quick start (uses run_server.sh script)
./run_server.sh

# Manual start (activate venv first)
source .venv/bin/activate  # or venv/bin/activate
python server.py

# Development with auto-reload
uvicorn server:app --reload
```

### Installation

For Salesforce developers working behind corporate PyPI restrictions:
```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install fastmcp --index-url https://pypi.org/simple/ --no-cache-dir
pip install -r requirements.txt
```

For others:
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Environment Setup

```bash
cp .env.example .env
# Edit .env with your configuration
```

Generate JWT secret:
```bash
openssl rand -hex 32
```

## Architecture

### Core Components

1. **server.py** - Main MCP server with three integration layers:
   - **MCP Protocol (Claude)**: Server-Sent Events endpoint at `/mcp` for Claude Desktop/Code
   - **REST API (ChatGPT)**: Standard REST endpoints at `/api/*` for ChatGPT Actions
   - **OAuth2 Flow**: Complete authorization server at `/oauth/*` for user authentication

2. **auth.py** - Salesforce OAuth2 implementation:
   - Implements OAuth2 Authorization Code flow with PKCE
   - Acts as an OAuth2 proxy: redirects to Salesforce for authentication, then issues its own JWT tokens
   - Supports Dynamic Client Registration (DCR) per the MCP authorization spec
   - Dual PKCE verification: client→server (ChatGPT) and server→Salesforce
   - Handles `resource` parameter for JWT audience (`aud`) binding
   - Uses Redis for state storage (with in-memory fallback)

3. **agentforce.py** - Salesforce Agentforce client:
   - Manages Agentforce session lifecycle (creation, token management, message sequencing)
   - Handles automatic token refresh on 401 errors
   - Maintains conversation context via session IDs and sequence numbers

### Session Management Architecture

The server implements a **two-layer session system** to maintain conversation context:

**Layer 1: MCP Session (x-openai-session header)**
- ChatGPT sends `x-openai-session` header with each request
- Maps to Agentforce session via Redis/in-memory cache
- Key: `mcp_session:{x-openai-session}`
- TTL: 15 minutes (SESSION_EXPIRY_SECONDS = 900)

**Layer 2: Agentforce Session**
- Created by calling Agentforce bootstrap + session creation endpoints
- Stored data: `{agentforce_session_id, access_token, sequence_id}`
- Session persists across MCP tool calls within the same ChatGPT conversation
- Automatically handles 401 token expiry by creating new session

Flow:
1. ChatGPT calls tool → `agentforce_chat` extracts `x-openai-session` from request context
2. Look up cached Agentforce session in Redis using `mcp_session_id`
3. If found, resume with existing `agentforce_session_id`, `access_token`, `sequence_id`
4. If not found, create new Agentforce session
5. After processing, cache updated session data back to Redis with TTL

### OAuth2 Flow Details

The server acts as an **OAuth2 proxy** between ChatGPT and Salesforce, conforming to the [MCP authorization spec](https://developers.openai.com/apps-sdk/build/auth):

```
ChatGPT                        Your Server                      Salesforce
   |                               |                               |
   |-- POST /oauth/register ------>|                               |
   |<-- 201 {client_id} ---------- |                               |
   |                               |                               |
   |-- GET /oauth/authorize ------>|                               |
   |   (code_challenge, resource)  |-- redirect to SF login ------>|
   |                               |   (SF code_challenge)         |
   |                               |<-- GET /oauth/callback -------|
   |                               |   (SF auth code)              |
   |<-- redirect with our code --- |                               |
   |                               |                               |
   |-- POST /oauth/token -------->|                               |
   |   (code_verifier)            |-- exchange SF code + creds --->|
   |                              |<-- SF access_token ----------- |
   |                              |-- GET /userinfo --------------->|
   |                              |<-- user info ------------------|
   |<-- {access_token (JWT)} ---- |                               |
   |                               |                               |
   |-- POST /mcp (Bearer token) ->|                               |
   |   (middleware verifies JWT)   |                               |
```

1. **Dynamic Client Registration** (`POST /oauth/register`):
   - ChatGPT registers itself and receives a `client_id`
   - Required by the MCP authorization spec before initiating OAuth

2. **Authorization** (`GET /oauth/authorize`):
   - Accepts `code_challenge`, `code_challenge_method`, and `resource` from ChatGPT
   - Generates a separate PKCE pair for the Salesforce leg
   - Uses `SALESFORCE_CLIENT_ID` from env vars (falls back to request `client_id`)
   - Redirects to Salesforce with the server's PKCE challenge

3. **Callback** (`GET /oauth/callback`):
   - Receives Salesforce authorization code
   - Creates server's own authorization code (stores SF code, SF code_verifier, client's code_challenge, resource)
   - Redirects to ChatGPT with the server's code

4. **Token Exchange** (`POST /oauth/token`):
   - Verifies ChatGPT's PKCE: `SHA256(code_verifier) == stored code_challenge`
   - Exchanges Salesforce code using server-side credentials (`SALESFORCE_CLIENT_ID`/`SALESFORCE_CLIENT_SECRET`)
   - Fetches user info from Salesforce
   - Returns JWT access token with `aud` set to the `resource` parameter

### MCP Endpoint Authentication

The `/mcp` endpoint operates in **permissive mode**:
- **No token**: requests pass through (anonymous/noauth mode)
- **Valid token**: requests pass through (authenticated mode)
- **Invalid/expired token**: returns `401` with `WWW-Authenticate` header pointing to `/.well-known/oauth-protected-resource`

This allows the MCP tools to work for both unauthenticated and authenticated clients.

### Redis Integration

Redis serves two purposes (both have in-memory fallbacks for local development):

1. **OAuth2 State Storage**:
   - Stores PKCE state, authorization codes, DCR client registrations
   - Critical for OAuth2 security (CSRF protection)
   - Prefix: `oauth_state:`, `auth_code:`, `dcr_client:`

2. **Session Caching**:
   - Caches Agentforce sessions mapped to `x-openai-session` headers
   - Prefix: `mcp_session:`
   - Survives dyno restarts on Heroku
   - Falls back to in-memory dict (`_local_sessions`) for local development

## Environment Variables

Critical variables:

```bash

# Salesforce MIAW / Agentforce (Required)
SALESFORCE_SCRT_URL=""                    # Your Salesforce SCRT URL
SALESFORCE_ORG_ID=""                      # Your Salesforce Organization ID
SALESFORCE_ES_DEVELOPER_NAME=""           # Embedded Service Deployment Developer Name
SALESFORCE_CAPABILITIES_VERSION="258"     # Default is 258

# OAuth2 (Optional — for MCP auth spec / DCR flow)
SALESFORCE_CLIENT_ID=""                   # Connected App consumer key
SALESFORCE_CLIENT_SECRET=""               # Connected App consumer secret

# Server URL (for OAuth callback redirect_uri)
# Local: http://localhost:8000
# Heroku: https://your-app.herokuapp.com
SERVER_URL=http://localhost:8000

# JWT Settings (for signing access tokens)
# Generate with: openssl rand -hex 32
JWT_SECRET=your-secret-key-change-this
ACCESS_TOKEN_EXPIRATION_HOURS=24
```

Redis is optional — the server falls back to in-memory storage for local development. On Heroku, set `REDIS_URL` via the Redis add-on.

## Endpoints Reference

**Health & Discovery:**
- `GET /` - Dashboard UI with uptime and status
- `GET /health` - JSON health check

**OAuth2 Discovery (MCP auth spec):**
- `GET /.well-known/oauth-authorization-server` - OAuth2 server metadata (RFC 8414)
- `GET /.well-known/openid-configuration` - OpenID Connect discovery
- `GET /.well-known/oauth-protected-resource` - Protected resource metadata

**OAuth2 Flow:**
- `POST /oauth/register` - Dynamic Client Registration (DCR)
- `GET /oauth/authorize` - Start OAuth2 flow (supports PKCE + `resource` param)
- `GET /oauth/callback` - Salesforce callback
- `POST /oauth/token` - Exchange code for token (verifies client PKCE)
- `GET /oauth/status` - Check OAuth2 configuration

**REST API (ChatGPT):**
- `POST /api/agentforce` - Direct Agentforce chat (requires OAuth2)
- `GET /api/tools` - List available MCP tools
- `GET /api/me` - Get authenticated user info (requires OAuth2)

**MCP Protocol:**
- `POST /mcp` - MCP Streamable HTTP endpoint (works with and without auth)

**Documentation:**
- `GET /openapi.yaml` - OpenAPI specification for ChatGPT integration

## Deployment

**Heroku:**
- Uses Procfile: `web: uvicorn server:app --host 0.0.0.0 --port $PORT`
- Requires Heroku Redis add-on for production use
- Set environment variables in Heroku dashboard or use `.heroku-deploy.sh` script

**Local:**
- Runs on `0.0.0.0:8000` by default (configurable via HOST/PORT env vars)
- Redis is optional for local development (falls back to in-memory storage)

## Salesforce Connected App Setup

When using OAuth2, your Salesforce Connected App must have these **Callback URLs** configured:

```
https://your-server.com/oauth/callback
```

The callback URL must exactly match `{SERVER_URL}/oauth/callback`. If you're also using ChatGPT's connector, add its redirect URI as well:

```
https://chatgpt.com/connector_platform_oauth_redirect
```

## Security Notes

- Rotate JWT_SECRET regularly
- OAuth2 implements dual PKCE: client→server (ChatGPT) and server→Salesforce
- Access tokens expire after 24 hours (configurable via ACCESS_TOKEN_EXPIRATION_HOURS)
- JWT tokens include an `aud` claim bound to the `resource` parameter when present
- The `/mcp` endpoint allows anonymous access; invalid tokens are rejected with 401
