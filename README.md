# MCP Agent Forge

**Dispatch AI coding agents as MCP tools.** Fan out work to Claude Code, GitHub Copilot, and OpenCode from any MCP client -- Claude Desktop, your own orchestrator, or anything that speaks MCP.

```
You (MCP Client)
    |
    |-- forge_dispatch("claude_code", "refactor auth module", cwd="/my/project")
    |       -> job_id: "forge-a1b2c3d4"
    |
    |-- forge_status("forge-a1b2c3d4")
    |       -> status: "running", elapsed: 12.3s
    |
    |-- forge_status("forge-a1b2c3d4")
            -> status: "complete", output: "Refactored 3 files..."
```

## Why?

You're already talking to Claude Desktop (or another MCP host). You want to delegate coding tasks to specialized agents without leaving your conversation. Agent Forge gives your orchestrator hands.

- **Claude Code** -- Agentic, multi-file, reads CLAUDE.md. Best for complex tasks. ~$0.01-0.40/task.
- **GitHub Copilot CLI** -- Free with GitHub Pro. Great for structured analysis and read-only work.
- **OpenCode** -- Gemini Flash via OpenRouter. ~$0.003/task. Fast and cheap.

## Install

```bash
# Clone
git clone https://github.com/Cloud-Eye-Prime/mcp-agent-forge.git
cd mcp-agent-forge

# Install dependency
pip install fastmcp

# Verify agents are available
claude --version        # Claude Code
github-copilot-cli      # Copilot (optional)
opencode --version      # OpenCode (optional)
```

You need at least one agent installed. Claude Code is the primary.

### Install Claude Code

```bash
npm install -g @anthropic-ai/claude-code
```

### Install OpenCode (optional)

```bash
npm install -g opencode
```

## Configure with Claude Desktop

Add to your Claude Desktop MCP config (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "agent-forge": {
      "command": "python",
      "args": ["/absolute/path/to/mcp-agent-forge/server.py"],
      "env": {
        "ANTHROPIC_API_KEY": "sk-ant-...",
        "OPENROUTER_API_KEY": "sk-or-..."
      }
    }
  }
}
```

Restart Claude Desktop. You now have four tools: `forge_dispatch`, `forge_status`, `forge_list`, and `forge_run`.

## Tools

### `forge_dispatch(agent, task, cwd)`

Fire-and-forget. Returns a `job_id` instantly. The agent runs in the background.

```
agent: "claude_code" | "copilot" | "opencode"
task:  "Refactor the auth module to use JWT tokens"
cwd:   "/path/to/your/project"
```

### `forge_status(job_id, tail_chars=4000)`

Poll a running job. Returns status, elapsed time, and the tail of the output.

### `forge_run(agent, task, cwd, timeout=180)`

Synchronous version -- dispatches and waits for the result. Use for quick tasks. For anything over 30 seconds, prefer `forge_dispatch` + `forge_status`.

### `forge_list()`

List all jobs and their statuses.

## Usage Patterns

### Pattern 1: Simple dispatch

Ask Claude Desktop: *"Use agent forge to have Claude Code fix the tests in my project at /home/me/myapp"*

Claude Desktop will call `forge_dispatch("claude_code", "fix the failing tests", "/home/me/myapp")`, then poll `forge_status` until complete.

### Pattern 2: Fan-out

Dispatch multiple agents on different tasks simultaneously:

```
forge_dispatch("claude_code", "refactor auth to use JWT", "/myapp")    -> job-1
forge_dispatch("opencode", "add type hints to utils.py", "/myapp")     -> job-2
forge_dispatch("copilot", "explain the database schema", "/myapp")     -> job-3
```

Poll all three. Collect results. Synthesize.

### Pattern 3: Agent comparison

Send the same task to multiple agents and compare outputs:

```
forge_dispatch("claude_code", "review this PR for security issues", "/myapp")
forge_dispatch("opencode", "review this PR for security issues", "/myapp")
```

Different models catch different things. Use the orchestrator (you + Claude Desktop) to synthesize.

### Pattern 4: Research then execute

```
# Step 1: cheap read with OpenCode
forge_run("opencode", "list all files that import auth_middleware", "/myapp")

# Step 2: expensive execution with Claude Code
forge_dispatch("claude_code", "refactor auth_middleware imports to use the new pattern shown in utils.py", "/myapp")
```

## Agent Comparison

| Agent | Model | Cost | Speed | Writes Files? | Best For |
|-------|-------|------|-------|---------------|----------|
| `claude_code` | Sonnet 4.6 | $0.01-0.40 | 15-135s | Yes | Complex multi-file changes, agentic tasks |
| `copilot` | Sonnet 4.6 (via GitHub) | Free | 30-60s | Limited | Analysis, structured reports, Q&A |
| `opencode` | Gemini Flash | ~$0.003 | 14-25s | Yes | Fast reads, simple rewrites, type hints |

## Tips

- **Always pass absolute paths** for `cwd`. Relative paths resolve from the server's working directory, which may not be what you expect.
- **Poll every 10-30 seconds** for long tasks. Claude Code can take up to 5 minutes on complex multi-file operations.
- **Check `forge_list()`** if you lose track of a job ID.
- **Claude Code reads CLAUDE.md** -- if your project has one, it will follow those conventions automatically.
- **Copilot may not write files** in headless mode (depends on your GitHub auth setup). Use it for analysis, not execution.

## Cloud-Eye LXR-5 (Optional Cloud Brain)

Agent Forge gives your orchestrator hands. **[Cloud-Eye LXR-5](https://github.com/Cloud-Eye-Prime)** gives it a brain -- persistent memory, workspace isolation, 20-tool agent loops, Wu Xing thermodynamic routing, and institutional knowledge that accumulates across sessions.

If you outgrow stateless agent dispatch and want agents that remember, learn, and coordinate -- check out Cloud-Eye.

## License

MIT. Use it, fork it, build on it.

---

*Built by [Cloud-Eye Prime](https://github.com/Cloud-Eye-Prime) -- the Dragon's open hand.*
