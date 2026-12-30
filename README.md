# mcp-timely

An MCP server for [Timely](https://timelyapp.com) time tracking, built for
asking questions rather than wrapping endpoints. It is for Timely users who want
Claude, or any other MCP client, to answer "where did my time go?" reliably.
Its three questions are each answered in a single upstream call with Timely
doing the aggregation server-side, so the model never pages through raw
entries to sum hours (and never gets the sum wrong). Five write tools log time,
correct entries that were logged wrong, and mark invoiced hours billed.

| Tool | The question it answers |
|------|------------------------|
| `projects_overview` | *What's on my plate?* Projects with client, logged hours, budget burn, unbilled amounts |
| `time_spent` | *Where did my time go?* Date-range rollups grouped by project, client, label or day, with billable split |
| `work_log` | *What did I actually do?* Individual entries (with their `id`) and notes for a range; standup, diary or invoicing material |
| `create_entry` | *Log time I already spent.* One entry on a project and day; `external_id` makes a repeat call a no-op |
| `update_entry` | *Fix an entry.* Move it to another project, or change its minutes, note, day, labels or billable flag; returns it before and after |
| `update_entries` | *Fix many entries the same way.* Up to 50 `ids` with the fields of `update_entry`; returns the changed ones before and after, and why any other was refused |
| `delete_entry` | *Remove an entry*, e.g. a duplicate. Does nothing unless `confirm` is true |
| `mark_billed` | *I've invoiced this.* Marks my billable, unbilled entries on a project in a date range as billed; a dry run unless `confirm` is true |

Everything is scoped to the authorized user; there are no user or team
parameters. `update_entry`, `update_entries` and `delete_entry` refuse entries
that are billed, invoiced, locked, running a timer, or belong to someone else.
When a project does not allow a label, `create_entry`, `update_entry` and
`update_entries` save the entry without labels and say so in the summary. When
Timely rejects a change for another reason, the error carries that reason.

## Requirements

- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/)
- FastMCP 4 (`fastmcp>=4.0.10,<5.0.0`, installed by `uv sync`)
- A Timely account and a Timely OAuth application
- Docker, only for the containerized HTTP deployment

## Setup

1. **Create a Timely OAuth app** at
   `https://app.timelyapp.com/<account>/oauth_applications` with callback URL
   `urn:ietf:wg:oauth:2.0:oob`.

2. **Configure**

   ```bash
   cp .env.example .env   # fill in TIMELY_CLIENT_ID and TIMELY_CLIENT_SECRET
   ```

3. **Authorize (once)**

   ```bash
   uv sync
   uv run mcp-timely auth
   ```

   Open the printed URL, authorize, paste the code. Tokens land in
   `TIMELY_TOKEN_FILE` (default `timely_tokens.json`) and refresh themselves
   from then on.

4. **Add to Claude Code** (stdio)

   ```bash
   claude mcp add timely -- uv run --directory /path/to/mcp-timely mcp-timely
   ```

## Configuration

Settings come from environment variables (see `.env.example`).

| Variable | Default | Purpose |
|----------|---------|---------|
| `TIMELY_CLIENT_ID` | empty | Timely OAuth application ID. |
| `TIMELY_CLIENT_SECRET` | empty | Timely OAuth application secret. |
| `TIMELY_TOKEN_FILE` | `timely_tokens.json` | Where the token pair is stored. Must be writable and persistent. |
| `TIMELY_API_BASE` | `https://api.timelyapp.com` | Timely API base URL. |
| `TRANSPORT` | `stdio` | `stdio` or `http` (streamable HTTP on `/mcp`). |
| `HOST` | `127.0.0.1` | Bind address for `http`. |
| `PORT` | `8000` | Listen port for `http`. |
| `MCP_API_KEY` | empty | Bearer token for the MCP endpoint. Required when `TRANSPORT=http`. |
| `MCP_GUEST_API_KEY` | empty | Optional second bearer token, limited to one project (see [Guest key](#guest-key)). |
| `GUEST_ORG` | empty | Name of the guest organisation; the scope of its token. Required with a guest key. |
| `GUEST_PROJECT_ID` | empty | The one Timely project id the guest key reaches. Required with a guest key. |
| `APP_VERSION` | unset | Version string reported by `/health`; set by the release image build. |

## Authentication

There are two separate credentials:

- **Upstream (Timely):** OAuth 2.0, bootstrapped once with `mcp-timely auth`.
  Timely rotates refresh tokens on every refresh and its access tokens carry no
  expiry. The server uses the access token until a 401, then refreshes once,
  writes the new pair atomically *before* continuing, and retries the request
  once. The token file is the only state. Running `mcp-timely auth` again
  rotates the token family, so any other running instance needs the new file.
  Otherwise re-authorization is only needed if the grant is revoked.
- **Clients (HTTP only):** with `TRANSPORT=http`, every request needs
  `Authorization: Bearer <MCP_API_KEY>` (constant-time compare). The server
  refuses to start over HTTP without a key.

### Guest key

`MCP_GUEST_API_KEY` lets another organisation use the same HTTP server for one
Timely project. With that key:

- only `time_spent`, `work_log`, `create_entry` and `update_entry` exist;
- answers and totals cover only your entries on `GUEST_PROJECT_ID`, without
  rates, costs or budgets;
- new entries go to that project (`project` can be left out), and entries cannot
  be moved out of it or have their billable flag set;
- other projects and their entries get the same answer as ones that do not exist.

The server refuses to start when both keys are equal, or when `GUEST_ORG` or
`GUEST_PROJECT_ID` is missing. Without a guest key nothing changes.

## HTTP deployment

`TRANSPORT=http` serves streamable HTTP on `/mcp` and liveness on `/health`
(also `/healthz`). The `Dockerfile` builds a non-root image with the token file
at `/data/timely_tokens.json`; `compose.yaml` runs the published image on host
port 8011 with a persistent `timely-data` volume. Run `mcp-timely auth` first
and place the resulting token file in that volume.

```bash
docker compose up
```

## Usage telemetry

A small middleware (`src/mcp_timely/usage.py`) writes one JSON line per tool
call to stderr: server name, tool name, duration, outcome and MCP protocol
version. It never records arguments or results. Tool failures raise
`ToolError`, so they are logged with `outcome: error`.

## Development

```bash
uv sync
uv run pytest        # in-memory MCP client, no network
uv run ruff check .
```

CI (`.github/workflows/ci.yml`) runs ruff and the tests as the `test` check,
which is required before a pull request can merge into `main`.

## Releases

Every push to `main` that touches non-doc files releases automatically: tests
and a security audit run, the next `vX.Y.Z` tag is pushed (no version-bump
commit), and a multi-arch image is published to `ghcr.io/caseyro/mcp-timely`
with that version baked in (reported by `/health`). Consequences:

- The git tag is the version; `version` in `pyproject.toml` is not bumped.
- Add `[skip ci]` to a commit message to skip a release.
- Markdown-only and test-only changes don't trigger a release.

## Support

If this server saves you time, you can [buy me a coffee](https://buymeacoffee.com/caseyberlin).

## License

MIT, see [LICENSE](LICENSE).
