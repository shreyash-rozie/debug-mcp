# debug-mcp

A debugging MCP server for Claude that works with any project. Your own script logs in and fetches the data. The server saves the result locally, and Claude looks up only the parts it needs. Claude can also test a theory by running your real code on dummy data, and can only confirm a root cause with evidence the server has checked.

```
Claude -> debug-mcp -> your script (holds the login) -> your API / logs / DB
              +-> masked local snapshot -> small slices back to Claude
              +-> probe: your real code + dummy data, no network, no credentials
```

| Part | Job | Has a login? |
|---|---|---|
| debug-mcp (this repo, shared) | Tells Claude what can be fetched and the rules for debugging. Runs your script, masks and stores the result | No |
| Your debug script (one per project) | One function per API or data source. Prints JSON | Yes, from the project's own env file |
| Your guide (one per project) | What to fetch for which kind of problem | No |

## Set up a project with Claude

You need `git`, [`uv`](https://docs.astral.sh/uv/) and Claude Code. Probes need macOS; everything else also works on Linux.

1. Open **your project** in Claude Code (not this repo).
2. Paste the prompt below. Fill in the first two lines if you can; Claude asks about anything missing.
3. Add your login where Claude tells you to. Do not paste credentials into the chat.
4. Start a new Claude Code session, then try: *"Use the debug tools to investigate <order, call or request ID>. The problem is ..."*

### Setup prompt

````text
Set up the debug-mcp debugging server for this project.

What I usually debug, and the ID I start from: <for example: failed orders, by order ID>
Where that data lives, or an existing script that fetches it: <for example: GET /orders/{id}/events on our QA API>

If either line above is not filled in, look through the project for likely answers, then ask me before you continue.

1. GET THE SERVER
   - If ~/debug-mcp does not exist, run: git clone https://github.com/shreyash-rozie/debug-mcp.git ~/debug-mcp
     If HTTPS access fails, try git@github.com:shreyash-rozie/debug-mcp.git. If both fail, stop and tell me I need access.
   - If it exists, check that it is this repo, and do not change local edits in it.
   - Run: uv sync --project ~/debug-mcp
   - Read all of ~/debug-mcp/README.md and look at ~/debug-mcp/examples/shop. The README is the source of truth.
   - Do not modify anything in ~/debug-mcp. Everything you create belongs in this project.

2. SOURCE SCRIPT
   - Reuse an existing fetch script if there is one. Otherwise write a small one that follows "Script contract".
   - Write one function per API or data source, listed in one table, so adding an API means adding one function.
   - It must only read data. Never call anything that creates, changes, sends, books, pays or deletes.
   - The script loads its own login from environment variables, then from a .env file next to the script. Check that git
     ignores that file, commit only a .env.example with empty values, and refuse to run if other users can read it.
     Never ask me to paste a secret into the chat, never print one, and never open my .env file. Tell me which names to
     set and where, and give me Claude Code deny rules for the file to add to .claude/settings.json myself.
   - A failure must exit non-zero with the reason on stderr. Print [] only when there really are no records.

3. CONFIG
   - Create debug-mcp.toml in the project root, using "Config reference". No secrets in it.
   - If the source script is Python, use the project's own interpreter in "command", such as ".venv/bin/python".
     A bare "python3" may be debug-mcp's Python, which does not have this project's packages.
   - If records contain personal data (names, emails, addresses), tell me which fields and propose [redact] rules.
   - Give every parameter a strict pattern or enum. Set type_field and time_field if the records have them.
   - If this project has Python code, add the probe component and a runner that uses the project's own virtualenv.
     If it does not, or this is not macOS, leave the probe component out.
   - For each runner, search the code for functions that take real actions (create, book, cancel, update, send, pay,
     delete, database writes, outgoing requests). Compare them with "Actions never run" and add every one the
     built-in rules would miss to "blocked". Never run those functions. Do not add anything to "safe" without asking me.
   - Prove it without calling them:
     uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml" --is-blocked <runner> <module.function> ...
     Every action function must say "blocked".

   - Write a short guide file and set "guide" to it: for each common kind of problem, which source and records to look at
     first, what the fields mean, and what must never be run. Base it on this project's code, not on guesses.

4. REGISTER, from the project root
   - uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml" --check
   - claude mcp add --transport stdio --scope local debug -- uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml"
   - If a server named "debug" is already registered, show it to me and ask before replacing it.
   - claude mcp get debug   (it must say Connected)

5. TELL CLAUDE WHEN TO USE IT
   - Add the block from "CLAUDE.md block" in the README to this project's CLAUDE.md. Create the file if needed, and
     keep everything already in it.

6. VERIFY AND REPORT
   - During setup only, run the source script directly with an invalid ID. It must exit non-zero.
   - If no login is needed or mine is already set up, ask me for a real ID and fetch it through the server:
     uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml" --fetch <source> <name>=<value> ...
     It prints an overview, not the records. Check that nothing personal or secret shows unmasked.
   - Finish with: files created or changed, what I still have to do (login, new session), the action functions you
     blocked, and anything you could not verify. Do not commit or push anything.
````

### CLAUDE.md block

The server already sends Claude its own instructions. This block makes Claude reach for it without being asked.

```markdown
## Debugging

- Use the `debug` MCP server (tools named `debug_*`) to investigate failures with real data. Start with `debug_sources`, then `debug_fetch`.
- Query for specific records and fields. Do not print whole datasets, and do not run the fetch script directly.
- Never run code that takes actions (create, update, delete, send, book, pay) while debugging, even with dummy data.
- Before calling a root cause confirmed, cite evidence from real records and try to disprove it. Say what is untested.
```

### Joining a project that is already set up

If the project already has a `debug-mcp.toml`, paste this instead:

````text
This project already has a debug-mcp.toml. Connect me to it without changing any project files.
Clone https://github.com/shreyash-rozie/debug-mcp.git to ~/debug-mcp if it is not there, run uv sync --project ~/debug-mcp, and
read its README. Read debug-mcp.toml and the source script, then tell me which login settings I need and where to put
them; never ask for the values. Check that each runner's virtualenv exists. Then follow step 4 (REGISTER) of the README's
setup prompt and report anything that did not work.
````

### Manual setup

```bash
git clone https://github.com/shreyash-rozie/debug-mcp.git ~/debug-mcp
uv sync --project ~/debug-mcp

# In your project: write a source script and debug-mcp.toml (see below), then
uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml" --check
claude mcp add --transport stdio --scope local debug -- \
  uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml"
```

To update, run `git -C ~/debug-mcp pull` and start a new session. To remove it from a project, run `claude mcp remove debug -s local` there.

### If something goes wrong

| Problem | What to do |
|---|---|
| `claude mcp get debug` does not say Connected | Run the `--check` command. It tests the config, paths and runners and prints what is wrong |
| Tools do not appear in Claude | Start a new session, from the same project folder you registered in |
| `FETCH FAILED` | Read the reason shown. It comes from your script, usually an expired or missing login |
| The script cannot import its packages | Start `command` with your project's own Python, such as `.venv/bin/python` |
| Works in the terminal but not in Claude | Your editor may not pass shell variables on. Load the login from a file instead |
| `probe refused` | Probes need macOS. Remove `"probe"` from `components` on other systems |
| Probe says `blocked` | It reached an action or an outgoing call. Test the code around it, or stub it if it only reads |
| Probe cannot import your code | Check the runner's `python` and `import_paths`, and add dummy values to `env` |

## Script contract

- Print JSON to stdout: a list, an object, or `{"summary": "...", "records": [...]}`.
- Add `"allow_values": ["9055550199"]` next to `records` to show phone numbers that are not private, such as the business's own. Other phone numbers stay masked, and it never reveals a secret.
- To mask values yourself but keep them comparable, use labels such as `[phone:7f3a +1]`, `[email:91bc]`, `[SET]`, `[EMPTY]` or `[hidden]`. They pass through unchanged.
- Exit with code 10 and a question on stderr when only the user can supply something. Claude is then told to ask.
- On failure, exit non-zero and explain on stderr. Print `[]` only when there really are no records.
- **Only read data.** The server cannot check this.
- Load credentials inside the script, from the environment, a file or a keychain. Never put them in the config.

## Tools

| Component | Tool | Purpose |
|---|---|---|
| always on | `debug_sources` | List sources and parameters |
| always on | `debug_fetch` | Run a script, save a snapshot, return an overview |
| always on | `debug_query` | Matching records only, with chosen fields |
| always on | `debug_get` | One record or field, in chunks. `find` returns only the parts of a long text around some words |
| `compare` | `debug_compare` | Differences between two snapshots |
| `probe` | `debug_probe` | Run real code on dummy data, isolated |
| `case` | `debug_case` | Theories, verified evidence, final report |

The guide is limited to 6,000 characters because Claude reads all of it in every session. It cannot contain secrets.

Only components listed in `components = [...]` are registered. The rest use no tokens.

## Config reference

```toml
project = "my-app"
guide = "scripts/debug-guide.md"  # optional: your project's debugging knowledge, sent to Claude every session
components = ["compare", "probe", "case"]

[sources.orders]
description = "Events for one order"
command = [".venv/bin/python", "scripts/fetch.py", "{order_id}"]  # your project's Python; no shell
timeout_s = 60
type_field = "type"        # optional: used for counts and comparisons
time_field = "created_at"  # optional: enables since/until

[sources.orders.params]
order_id = { pattern = "[0-9]+", description = "..." }   # the whole value must match
env = { enum = ["dev", "qa"], default = "dev" }

[runners.api]              # where probes may run
python = ".venv/bin/python"
import_paths = ["."]
env = { MODE = "local" }   # dummy values only
timeout_s = 30
blocked = ["*.fire_reminder", "app.db.wipe_*"]  # extra action functions
safe = ["app.text.create_summary"]              # exceptions that you have reviewed

[redact]                   # optional additions to the built-in masking
patterns = ["CUST-[0-9]+"]
keys = ["customer_name"]
```

## Actions never run

A probe stops before an action function's body starts, even with dummy data. A function is blocked if:

- its name contains one of these words anywhere: `book`, `cancel`, `charge`, `confirm`, `create`, `delete`, `dispatch`, `enqueue`, `enroll`, `insert`, `offboard`, `onboard`, `pay`, `persist`, `publish`, `purchase`, `rebook`, `refund`, `remove`, `reschedule`, `resend`, `revoke`, `save`, `send`, `submit`, `transfer`, `unsubscribe`, `update`, `upsert`
- its name starts with one of these words: `add`, `archive`, `assign`, `call`, `checkin`, `checkout`, `commit`, `dial`, `drop`, `edit`, `email`, `end`, `hangup`, `invite`, `make`, `mark`, `modify`, `notify`, `patch`, `post`, `push`, `put`, `register`, `request`, `reserve`, `reset`, `schedule`, `set`, `sms`, `store`, `subscribe`, `sync`, `trigger`, `truncate`, `unregister`, `upload`, `waitlist`, `write`
- it matches the runner's `blocked` list
- it is the sending function of a common HTTP, AWS or database library

`blocked` and `safe` match the full name, `module.Class.function`, and `*` matches anything. So write `*.fire_reminder`, not `fire_reminder`. To see what the rules say about a function without importing or calling it:

```bash
uv run --project ~/debug-mcp debug-mcp --config "$PWD/debug-mcp.toml" --is-blocked api app.sms.fire_reminder
```

Claude cannot turn the block off. You can allow a project function with `safe`. `safe` cannot open the library calls. If code needs data from a read call, stub that call in the probe and declare it in `stubs`.

Name matching can miss an unusual name, so a second barrier sits behind it: no network, no starting programs, no writes outside a temporary folder. When you add a runner, check its action functions against the rules and add any that are missed to `blocked`.

## What this does not protect against

- Claude's own terminal and file tools can still read files on your machine, including your `.env` file. Add Claude Code deny rules for it, and give the script a login that can only read.
- Masking covers common secret formats, secret-looking field names, phone numbers and emails. It does not cover names or addresses unless you add them under `[redact]`.
- Probe inputs reach your code unmasked, so use made-up values. What is shown and saved in snapshots is masked; the input itself is kept in the private probe file so it can be rerun.
- Probes run in a sandbox meant to prevent accidents. It is not built to contain deliberately hostile code.
- The server checks that quotes are real, not that the reasoning is right.

## Storage

Snapshots are kept in `~/.cache/debug-mcp/`, readable only by you. They expire after 24 hours, probes after 7 days; expired files are removed the next time the server starts or fetches. Snapshots cited in a case are kept. Set `DEBUG_MCP_CACHE` to use another folder.

## Development

```bash
uv run pytest
uv run ruff check .
```
