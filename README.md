# fastmail-cli

A command-line interface for Fastmail. Read mail, search, send, schedule, watch
for new messages — all from your terminal. Built on **JMAP** (Fastmail's
modern API; no IMAP).

By design, **no `delete` command**. Archive, move, and mark are non-destructive.

## Install

System-wide (recommended) via [pipx](https://pipx.pypa.io):

```sh
pipx install git+https://github.com/digitaljavelina/fastmail-cli.git
```

Or from a local clone:

```sh
git clone https://github.com/digitaljavelina/fastmail-cli.git
cd fastmail-cli
pipx install .
```

For development (editable install in a project venv):

```sh
uv venv
uv pip install -e .
```

## Authenticate

1. Sign in to Fastmail web → **Settings → Privacy & Security → API tokens**
2. Create a token with at least `Mail`, `Submission`, and `Identities` scopes.
3. Run:

```sh
fastmail auth login
# Fastmail username (e.g. you@fastmail.com): ...
# API token: <paste, hidden>
```

The token is stored in the **macOS Keychain** (`fastmail-cli` service). To override
without storing, set `FASTMAIL_TOKEN` and `FASTMAIL_USER` in your env.

```sh
fastmail auth status      # show session info
fastmail auth logout      # remove the keychain entry
```

## Read

```sh
fastmail mailboxes ls
fastmail mail ls --mailbox inbox --unread -n 50
fastmail mail show <ID>
fastmail mail show <ID> --html         # prefer HTML body
fastmail mail thread <ID>              # all messages in the same thread
fastmail mail download <ID> -o ~/Downloads
```

## Search

```sh
fastmail mail search "invoice"
fastmail mail search "from:amgen.com subject:trial Q3"
fastmail mail search "regulatory -has:attachment"
fastmail mail search --from fda.gov --since "30 days ago" --has-attachment
```

The query string supports `from:`, `to:`, `subject:`, `body:`, `has:attachment`,
and a `-` prefix for negation. Any leftover words become a free-text search.

## Mark / move / archive (no delete)

```sh
fastmail mail read   <ID> [<ID>...]
fastmail mail unread <ID> [<ID>...]
fastmail mail flag   <ID>            # star
fastmail mail unflag <ID>
fastmail mail archive <ID>           # → mailbox role=archive
fastmail mail move    <ID> --to "Receipts"
```

## Send

```sh
# Inline
fastmail compose --to alice@x.com --subject "Hi" --body "..."

# From a file or stdin
fastmail compose --to alice@x.com -s "Report" --body-file report.txt
cat report.txt | fastmail compose --to alice@x.com -s "Report" -f -

# Open $EDITOR
fastmail compose --to alice@x.com

# Attachments + send-as
fastmail compose --to ... -s "Patch" -a patch.diff -a notes.md \
  --from "michael@digitaljavelina.com"

# Save without sending
fastmail compose --to ... -s "..." --body "..." --save-only

# Scheduled send
fastmail compose --to ... -s "..." -b "..." --at "2026-04-30T09:00"
fastmail compose --to ... -s "..." -b "..." --at "tomorrow 8am"
```

## Drafts & identities

```sh
fastmail identities ls
fastmail drafts ls
fastmail drafts create --to ... -s ... -b ...
fastmail drafts send <DRAFT_ID>
```

## Live push

```sh
fastmail watch                           # email + mailbox state changes
fastmail watch --types Email             # email only
fastmail watch --raw                     # raw JMAP StateChange JSON
```

## Output as JSON

Pass `--json` (before the subcommand) or pipe the output. Useful for scripting:

```sh
fastmail --json mail ls -n 100 | jq '.[] | {from, subject}'
fastmail --json mailboxes ls | jq '.[] | select(.unread > 0) | .name'
```

## Environment variables

| Var              | Purpose                                                |
| ---------------- | ------------------------------------------------------ |
| `FASTMAIL_USER`  | Override stored default username                       |
| `FASTMAIL_TOKEN` | Use this token instead of the Keychain (CI / one-offs) |
| `EDITOR`         | Editor for `compose` with no body args (default: `vi`) |

## Architecture notes

- **JMAP request batching with result references** (`jmap.py:Ref`): `mail thread`
  fetches the message → its thread → all messages in the thread in **one HTTP
  POST** using server-side `#param` references.
- **Search filter compiler** (`search.py`): translates CLI flags + freeform query
  into a JMAP filter tree. Easy to extend with new shortcuts.
- **No delete by design**: there is no `Email/destroy` call anywhere in the
  codebase. The most destructive operation available is `move` to Trash, which
  the CLI never invokes implicitly.
