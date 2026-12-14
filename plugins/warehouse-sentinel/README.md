# Warehouse Sentinel

A macOS-first Codex and Claude Code plugin that wraps Snowflake CLI for
interactive analytics. It pins a role per account, caps concurrent wrapper
requests, tags each operation, and keeps per-account instructions on the Mac.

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

```sh
printf '%s\n' 'SELECT CURRENT_ROLE() AS ROLE;' |
  python3 "$guard" sql --account analytics --client terminal

printf '%s\n' 'Which region had the most orders last month?' |
  python3 "$guard" chat --account analytics --client terminal \
    --agent ANALYTICS.REPORTING.SALES_AGENT
```

Use `accounts` to list configured connections. Each SQL request accepts one
statement beginning with SELECT, SHOW, DESCRIBE, or DESC. Put a leading CTE
inside SELECT if needed. For example, use `SELECT * FROM (WITH … SELECT …)`.
Use `chat` with an agent named during setup. It calls
[DATA_AGENT_RUN](https://docs.snowflake.com/en/sql-reference/functions/data_agent_run)
through Snowflake CLI and returns the completed JSON response. To continue,
use the same agent with `--thread-id` and `--parent-message-id` from the prior
response’s `metadata.thread_id` and `metadata.assistant_message_id`.

## Inspect the controls

- A request such as `USE ROLE ACCOUNTADMIN;` fails locally. The wrapper sets
  the primary role, disables secondary roles, then verifies the active account
  and role inside the session before executing the request.
- SQL, chat, and `doctor` share a per-account cap on this Mac. Requests above
  the cap fail immediately so callers can decide when to retry. A slot covers
  the foreground CLI command. Snowflake controls any independent server-side
  work and credits.
- Read the JSON `QUERY_TAG` for the requested statement in Snowflake Query
  History. It has a request ID, host label, operation, and configured workload.
  Match it to the request ID shown on stderr. The host label is supplied by
  the caller. Chat also includes the same fields as Cortex client metadata.
  Agent-generated queries may have their own Snowflake attribution.
- Use role grants and agent tool permissions as the account access boundary.
  This wrapper governs commands routed through it. Direct CLI use, other
  clients, and requests from other machines have their own controls. Review
  which callable functions and tools the dedicated role can access.
