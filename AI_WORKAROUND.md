# Getting Workpeg AI to drive Hi-Fi before release

Status: **blocked on the platform** (2026-11-14). The Workpeg team is looking
at why Workpeg AI cannot write to table rows; they believe it is a bug. Pick
this up again when they report back.

## The problem

Hi-Fi declares 21 actions in `workpeg.json` (check in, check out, rotate
password, security audit, kids' protection…). Workpeg AI ("Peggy") cannot
use any of them yet, so the AI side of Hi-Fi cannot be tried in dev.

## What we found

| Question | Answer | How we know |
| --- | --- | --- |
| Where does the platform read the manifest from? | The CDN only: `https://cdn.workpeg.com/pegs/hi-fi/manifest.json`. Never the local `dist/` or the dev server. | `docs/manifest.md`, `ui/build.py` |
| Was it there? | No (403) until we uploaded it. | `curl` |
| Is it there now? | Yes: HTTP 200, 20.5 KB, byte-identical to `ui/dist/manifest.json`, 21 actions, longest tool name 35 chars (cap 64). | `curl` + compare |
| Does Peggy get Hi-Fi tools? | **No.** In the dev business she has `peg_contacts-*`, `peg_drive-*` and `peg_emails-send_email` only. Tool names are `peg_<namespace>-<action>` (a dash, not the dot the docs show). | Asked Peggy to list her tools |
| Why not? | Manifest actions are only given for pegs exposed to the business; a peg in dev/review is not. | Peggy's tool list; the Workpeg team agrees |
| Could the calls run anyway? | Not in dev: all 21 are **phase** actions, which call the *released* function directly. "Phase actions" are on the dev-install "cannot be tested in dev" list. | `docs/dev-install.md` |
| Can Peggy see Hi-Fi's tables? | **Yes**, all eight, by name (these are the dev `dv-` test tables). | Asked Peggy to list tables |
| Can Peggy write to a table row? | **No**: "I have no tool that can update a table row." The Workpeg team is treating this as a bug. | Asked Peggy to set `pending_action = "test"` on the router status row |

Commands used:

```bash
# upload the manifest (done; repeat after changing actions)
workpeg cdn submit hi-fi/ui/dist/manifest.json --path manifest.json --overwrite

# check it is served
curl -s -o /dev/null -w '%{http_code}\n' https://cdn.workpeg.com/pegs/hi-fi/manifest.json
```

Caches to remember: the CDN serves the manifest with `max-age=300`, and a chat
keeps its tool list for 15 minutes (even an empty one). Always test in a
**new** chat, 20 minutes after an upload.

## Ideas we weighed

1. **Publish the manifest.** Done. Necessary, not sufficient: Peggy gets no
   Hi-Fi tools while the peg is unreleased.
2. **Request queue on a table + operation-form actions.** A table
   `hifi-ai-requests` (alias `ai_requests`); declarative `create`/`get`
   actions that need no function; a post-save hook that runs the command and
   writes `status`/`result` back. Sound after release, but in dev the actions
   are still not exposed, so it does not help yet.
3. **Pre/post-save split** (pre-save checks, post-save does slow router work
   and writes the outcome back). Parked: everything fits in pre-save today.
   Worth it later for the batch jobs (Push to Router, Fix All, setup
   protection, the lowercase sweep) and for AI writes, because
   **pre-save does not run on the agent's declarative write path; post-save
   does** (`docs/hooks.md`).
4. **A prepopulated, self-describing command table + a skill.** The chosen
   plan; see below. Option "give Peggy the row/table ids" was rejected: ids
   differ per business and between dev and release.

## The plan, once Peggy can write rows

No manifest actions needed. Peggy uses her built-in table tools, guided by a
skill.

**1. A command table** (`Hi-Fi AI commands`, table namespace
`hifi-ai-commands`), prepopulated with one row per command:

| Column | Meaning |
| --- | --- |
| `command` | `check_in`, `check_out`, `rotate`, `status`, … (fixed list) |
| `description` | Plain English: what it does, when to use it |
| `args_help` | What to fill in, e.g. `room_number, guest_name, nights` |
| `args` | Written by Peggy: the request's arguments (JSON) |
| `invoked_at` | Written by Peggy: now. This is the trigger |
| `status` | Written by Hi-Fi: `working` / `done` / `failed` |
| `result` | Written by Hi-Fi: the plain-language outcome |

Same `760` permission as the rooms table. The hook only accepts commands from
the fixed list and re-checks every argument.

**2. The hook.** Which one depends on how Peggy's writes arrive; test first:

- an ordinary API write: **pre-save** runs, does the work and returns the row
  with `status`/`result` filled, so Peggy reads the answer straight from her
  save (preferred);
- an agent/declarative write: pre-save is skipped, so a **post-save** does
  the work and writes `status`/`result` back with `context["token"]`; Peggy
  reads the row again. The write-back runs the hook again (hop 1), so the
  hook ignores rows that are not newly invoked.

Either way it calls the same `do_check_in`, `do_rotate`, … the pages use.

**3. The skill**, published as a standalone offer document (works for an
unreleased peg; installed per business by link, accepted by an admin):

```bash
workpeg cdn submit hi-fi/skills/ai-commands.json \
  --path skills/ai-commands.json --overwrite
# then open /b/<business>/chats?skill_url=<percent-encoded CDN url>
```

It tells Peggy: find "Hi-Fi AI commands", pick the row by `command`, read
`description`/`args_help`, write `args` and `invoked_at`, then report
`status` and `result` in plain words. No ids in the text.

Known limit: one row per command means two requests for the same command at
the same moment overwrite each other. Fine for one front desk; a row per
request (the queue in idea 2) fixes it if it ever matters.

## When the Workpeg team says it is fixed

1. New chat. Ask Peggy to list her tools and confirm she can update a row.
2. **Zero-code test**, with `project serve --with process` running. Ask her:

   ```text
   In the table "Hi‑Fi router status" there is one row. Update that row,
   setting exactly these two fields and nothing else:
     kind = "router"
     pending_action = "test"
   Then read the row back and tell me, word for word, the values of
   pending_action, reachable, last_result, last_error and checked_at.
   ```

   (`kind` must be `router` or the hook treats the row as a room. `test` only
   reads the router.)

   - Runner prints a `pre_save … router status … 200` line, and she reports
     `pending_action` empty with a fresh `checked_at`: pre-save runs on her
     writes. Build the plan above with a **pre-save** hook.
   - `pending_action` stays `test`, the runner prints nothing: her writes
     skip pre-save. Use the **post-save** variant (and check post-saves reach
     the runner). Press Check Now on the Dashboard to clear the stuck row.
3. Build the command table, the hook and the skill, starting with one
   read-only command (`status`) before any that change the router.

## Meanwhile

- The function's side of every action is tested offline:
  `workpeg function test hi-fi --envelope action --action <name> --payload args.json`,
  and in the function test suite (122 checks).
- After release, the 21 manifest actions work as written. Before releasing,
  set `TEST_ENV = False` in `function/app/main.py`, and remember the released
  function needs a tunnel to reach the router.
