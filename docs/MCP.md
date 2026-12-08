# MCP: let a local agent run the AI curation

The server can speak the [Model Context Protocol](https://modelcontextprotocol.io) at `/mcp`, so an agent (Claude Code,
Claude Desktop, any MCP client) can do what the control room's AI curation does. For example: *"Create me a new library
of UK pop music from 1995 to 2010."* The agent creates the library, starts a curation job, reviews what was found, and
imports it.

It is **off** until you set `MCP_TOKEN`.

**OpenAI is optional.** The agent can name the songs itself with `submit_tracks`. The server then finds each one on
YouTube, scores it and queues it for review, the same as a model's suggestions. No `OPENAI_API_KEY` or model is needed,
and the agent's own knowledge replaces the server's model. `start_curation` (the server's model) is only for when you
have set one up and want to use it.

## Turn it on

1. Make a long random token: `openssl rand -hex 32`.
2. Set `MCP_TOKEN` (or `MCP_TOKEN_FILE`) in `.env` and recreate the container.
3. Only `start_curation` needs `OPENAI_API_KEY` and a model ([AI_CURATION.md](AI_CURATION.md)); `curation_status` tells
   the agent whether that is set up. `submit_tracks` needs neither.

Add it to Claude Code:

```
claude mcp add --transport http kerrang http://localhost:8088/mcp --header "Authorization: Bearer <token>"
```

Any other client: Streamable HTTP, URL `http://<host>:<port>/mcp`, header `Authorization: Bearer <token>`.

## Tools

| Tool | What it does |
|---|---|
| `list_libraries`, `create_library`, `list_tracks` | See and create libraries; look inside one |
| `curation_status` | Is AI curation set up, and with which model |
| `submit_tracks` | **No OpenAI needed.** The agent names the tracks (`tracks: [{artist, title, year?, genre?}]`, up to 500, `library`, `controls`); pass `job_id` to add more to a finished job |
| `start_curation` | Have the server's own model suggest tracks from a description (`prompt`, `target`, `library`, `controls`). Needs OpenAI set up |
| `list_curation_jobs`, `get_curation_job` | Progress, plan, token usage, candidate counts |
| `cancel_curation`, `resume_curation` | Stop a job, or carry on / ask for more |
| `list_candidates` | What was found, best first, with confidence and warnings |
| `approve_verified`, `set_candidate_status` | Approve clean matches, or approve/reject by id |
| `edit_candidate`, `find_alternatives`, `use_alternative` | Fix names, or pick a different YouTube video |
| `import_approved` | Add the approved tracks to a library. The only step that changes a library's contents |

Typical flow: `create_library` → `submit_tracks` (with that library; or `start_curation`) → poll `get_curation_job` until `completed` →
`list_candidates` → `approve_verified` and deal with the rest → `import_approved`.

## Security

- The token is an administrator credential for library curation. Treat it like a password and keep `/mcp` off the public
  internet (it is not behind the control-room login). Over plain HTTP outside localhost, put it behind TLS.
- Requests need the bearer token (compared in constant time). A browser `Origin` that is not this host is refused. There
  is no cookie, so no CSRF surface.
- The agent has no more power than the web API: the language model still only supplies names, YouTube decides the video,
  and nothing is imported before approval. The tools cannot delete libraries or tracks, change channels or schedules, or
  read settings and keys.
- Agent-named tracks are treated like a model's: only artist, title, year and genre are read, so the agent cannot supply a
  video id, and a song that does not exist is listed as rejected. `max_per_artist` still applies (default 3).
- `start_curation` spends the OpenAI tokens described in AI_CURATION.md; `submit_tracks` spends none. Only one job runs at a time.
