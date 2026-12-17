# Warehouse Sentinel

A macOS-first Codex and Claude Code plugin for interactive analytics. It uses
Snowflake CLI for SQL and the Cortex REST API for agent chat and feedback. It
pins a role per account, caps concurrent requests, adds attribution, and keeps
per-account instructions on the Mac.

## Install and authenticate

**Claude Code**

```sh
claude plugin marketplace add ronakmistry/plugin-marketplace
claude plugin install warehouse-sentinel@ronakmistry-plugins
```

Open a new session and ask Warehouse Sentinel to set up a connection.

**Codex**

```sh
codex plugin marketplace add ronakmistry/plugin-marketplace
```

Install **Warehouse Sentinel** from **Ronak Mistry’s Plugins** in the Plugins
Directory and ask it to set up your connection. Refresh the marketplace first
if you already registered it.

**From a terminal checkout**

Install Python 3.9+ and Snowflake CLI with `brew install python snowflake-cli`
if needed. Create a named connection with `snow connection add`, or reuse an
existing one. Use a Snowflake user who already has a dedicated reader or custom
role with warehouse usage and access to the data it needs. For Cortex, grant
that role access to the agent object and the models and data its tools use, per
[Snowflake’s agent access guide](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-setup).

```sh
guard=plugins/warehouse-sentinel/scripts/warehouse_sentinel.py
python3 "$guard" setup --account analytics --connection my_snow_profile \
  --role ANALYTICS_READER --warehouse ANALYTICS_WH --auth oauth \
  --workload analytics --max-concurrency 2 --agent ANALYTICS.REPORTING.SALES_AGENT
python3 "$guard" doctor --account analytics
```

Choose `--auth oauth` for Snowflake’s built-in browser authorization code flow.
Complete sign-in in the browser when prompted. The wrapper asks for a refresh
token scoped to the selected role and lets Snowflake CLI cache it. Use
`--auth profile` for a connection that already handles authentication, including
SSO or key-pair auth. The wrapper stores only connection names and settings.
Setup prints a path such as `~/.config/warehouse-sentinel/analytics.instructions.md`.
Edit it to add metric definitions, schema conventions, and other guidance for
the host. Re-running setup preserves that file. The wrapper keeps the file local
and sends only the SQL or question supplied for each request.

## Run SQL or chat

SQL uses the named Snowflake CLI connection. For Cortex chat and feedback,
provide a Snowflake programmatic access token (PAT) restricted to the configured
role and account in `WAREHOUSE_SENTINEL_CORTEX_PAT`. The previous
`WAREHOUSE_SENTINEL_FEEDBACK_PAT` variable is also supported. The CLI verifies the
configured account and role before the wrapper calls the account's standard
Snowflake REST endpoint with that role. Keep the token in the local environment.

```sh
printf '%s\n' 'SELECT CURRENT_ROLE() AS ROLE;' |
  python3 "$guard" sql --account analytics --client terminal

printf '%s\n' 'Which region had the most orders last month?' |
  python3 "$guard" chat --account analytics --client terminal \
    --agent ANALYTICS.REPORTING.SALES_AGENT --stream
```

Use `accounts` to list configured connections. Each SQL request accepts one
statement beginning with SELECT, SHOW, DESCRIBE, or DESC. Put a leading CTE
inside SELECT if needed. For example, use `SELECT * FROM (WITH … SELECT …)`.
Use `chat` with an agent named during setup. It calls the
[Cortex Agents Run API](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-run)
and returns the completed JSON on stdout. Add `--stream` to display answer text
on stderr as it arrives. A first turn creates a thread. To continue, use the
same agent with `--thread-id` and `--parent-message-id` from the prior response's
`metadata.thread_id` and `metadata.assistant_message_id`. The wrapper includes
Snowflake's native request ID from the HTTP response in `metadata.request_id`
when available.

## Rate a Cortex Agent reply

Use `feedback` with `--rating up` or `--rating down`. Add
`--comment-stdin` to send an optional comment from stdin. Feedback uses the same
REST credential as chat.

```sh
printf '%s\n' 'The answer used the wrong reporting month.' |
  python3 "$guard" feedback --account analytics --client terminal \
    --agent ANALYTICS.REPORTING.SALES_AGENT --rating down \
    --request-id "$cortex_request_id" --comment-stdin
```

Set `cortex_request_id` to `metadata.request_id` from the reply you want to rate.
For replies without that field, pass the reply's `--thread-id` and
`--assistant-message-id`. The wrapper can use them to look up the Cortex request
ID in the agent's observability events. That lookup requires monitoring access
to the agent, and its trace can take time to appear.
The rating and any comment go to the
[Snowflake Feedback REST API](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-feedback-rest-api).

## Inspect the controls

- A request such as `USE ROLE ACCOUNTADMIN;` fails locally. The wrapper sets
  the primary role, disables secondary roles, then verifies the active account
  and role inside the session before executing the request.
- SQL, chat, feedback, and `doctor` share a per-account cap on this Mac. Requests above
  the cap fail immediately so callers can decide when to retry. A slot covers
  the foreground CLI command or the account check and REST call. Snowflake controls any independent server-side
  work and credits.
- In Snowflake Query History, the JSON `QUERY_TAG` includes the app, client,
  operation, and configured workload. The client label is supplied by the
  caller. Chat also includes the same fields as Cortex client metadata.
  Agent-generated queries may have their own Snowflake attribution.
- Use role grants and agent tool permissions as the account access boundary.
  This wrapper governs commands routed through it. Direct CLI use, other
  clients, and requests from other machines have their own controls. Review
  which callable functions and tools the dedicated role can access.
