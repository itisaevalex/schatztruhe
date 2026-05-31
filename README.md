# schatztruhe

> One central key store for every shell, every agent, every script you run.

A local-first credential vault that ends "paste the key into chat again."
Built so that:

- **Keys never enter your chat history** — agents reference by name (`OPENAI_API_KEY`), never by value.
- **One file, every shell** — `~/.schatztruhe/env` is sourced into every shell at startup. New agent processes inherit everything.
- **The popup catches new ones** — when an agent needs a key it doesn't have, `schatz request KEY` fires a tmux popup; you paste once, it's stored, every future shell + agent inherits it.
- **Import what you already have** — `schatz import` sweeps `~/.aws/credentials`, `~/.honcho/config.json`, `~/.pgpass`, `.env` files, and `~/.bashrc`/`~/.zshrc` export lines into one place.

## Install

```bash
git clone git@github.com:itisaevalex/schatztruhe.git ~/code/schatztruhe
~/code/schatztruhe/install.sh
```

That:

1. Symlinks `schatz` into `~/.local/bin/`.
2. Appends a one-line hook to `~/.bashrc` (and `~/.zshrc` if present) that sources the central key file into every shell.
3. Creates `~/.schatztruhe/` (chmod 700).

Open a new shell and you're ready.

## First-run import

```bash
schatz import               # dry-run — shows what would be imported, masked
schatz import --commit      # actually write the keys into ~/.schatztruhe/env
```

After commit, the old locations are still on disk. Delete them when you're confident the import covered everything:

```bash
schatz list                 # confirm everything is in the store
schatz test --all           # run provider tests where supported
# then, manually:
rm ~/.aws/credentials       # only if you've moved off the AWS CLI
sed -i '/_API_KEY=/d' ~/.bashrc
```

## Daily flow

```bash
schatz list                 # see what's stored (names only)
schatz has GITHUB_TOKEN     # exit 0 if set, 1 if not — for agent scripts
schatz describe OPENAI_API_KEY
                            # metadata + how to use, NO value
schatz request GEMINI_API_KEY "to call gemini SDK from this script"
                            # tmux popup; paste once; saved
schatz run -- python my.py  # exec with all stored vars loaded
```

Agents call `schatz` through whatever Bash-tool surface they have. Their code references `os.environ['OPENAI_API_KEY']` like always.

## The model

```
                                        ┌───────────────────────┐
   ~/.schatztruhe/env  ← sourced by ─→  │  every new shell      │
   (chmod 600)                          │  every agent process  │
        ▲                               │  every `schatz run`   │
        │                               └───────────────────────┘
        │
        │ writes via tmp+replace
        │
        │           ┌──────────────────┐
        ├─────────  │ schatz request   │  ← tmux popup → masked paste
        ├─────────  │ schatz add       │  ← terminal stdin
        ├─────────  │ schatz import    │  ← sweep ~/.aws, ~/.honcho, etc.
        ├─────────  │ schatz remove    │
        └─────────  │ schatz reveal    │  ← escape hatch, audited
                    └──────────────────┘

   meta.toml   ← per-key description, provider hint, last_tested
   audit.jsonl ← append-only log of add/remove/reveal/import/test
   providers/  ← user-overridable YAML plugins (shadow bundled)
```

## CLI reference

| Command | What it does |
|---|---|
| `schatz list` | show key names + provider hints, no values |
| `schatz has KEY` | exit 0 if set, 1 if not — for agent gating |
| `schatz describe KEY` | metadata + how-to-use hint, NO value |
| `schatz add KEY [--reason ...]` | terminal-stdin masked add |
| `schatz request KEY [reason]` | popup (tmux → zenity → tty) masked add |
| `schatz remove KEY` | delete (audited) |
| `schatz reveal KEY <reason>` | print raw value to stdout (heavily audited) |
| `schatz run -- cmd...` | exec cmd with all stored vars loaded |
| `schatz import [--commit]` | sweep known locations; dry-run by default |
| `schatz test [KEY \| --all]` | re-run provider tests |
| `schatz providers` | list known providers + their env vars |
| `schatz audit [-n N]` | tail the audit log |

## Provider plugins

Each provider is a YAML file under `providers/` (bundled) or `~/.schatztruhe/providers/` (user override). Schema:

```yaml
provider: openai
env_vars: [OPENAI_API_KEY]
key_format: '^sk-[A-Za-z0-9_-]{20,}$'
signup_url: https://platform.openai.com/api-keys
test:
  url: https://api.openai.com/v1/models
  method: GET
  expect_status: 200
  auth_header: "Authorization: Bearer {key}"
```

v0 ships: openai, anthropic, github, aws, brightdata, resend, firecrawl. Adding one is one file.

## What this explicitly does NOT do (v0 minimalism)

- **No encryption at rest.** chmod 600 only. Threat model: anyone who can run code as you can read `~/.schatztruhe/env`. That's also true of `~/.aws/credentials`, your shell rc files, etc.
- **No per-agent allowlist.** Every process running as you can read every key. Same threat model.
- **No multi-machine sync.** Local-only. `rsync ~/.schatztruhe/env over.tailscale.example:` is a one-liner when you want it.
- **No rotation hooks.** `schatz request KEY` overwrites the existing entry; that's the rotation flow.
- **No MCP server.** Agents call `schatz` through the standard Bash tool. MCP can be a thin wrapper later.

## Layout

```
schatztruhe/
├── bin/schatz                    # CLI wrapper
├── lib/
│   ├── store.py                  # env file + meta.toml ops
│   ├── prompt.py                 # tmux / zenity / tty masked prompt
│   ├── providers.py              # YAML loader + validator + HTTP test
│   ├── importers.py              # sweep ~/.aws, .honcho, .pgpass, .env, shell rc
│   ├── audit.py                  # append-only ~/.schatztruhe/audit.jsonl
│   └── cli.py                    # argparse + dispatch
├── providers/                    # bundled YAMLs (7)
├── tests/                        # unittest + tempdir fixtures
├── install.sh                    # symlink + bashrc hook
└── README.md
```

## License

MIT.
