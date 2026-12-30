# CLAUDE.md

Implementation notes. Product description and setup live in `README.md`; this file
covers what an implementer needs — the invariants, the reasons behind the odd-looking
choices, and the traps.

`epc` is short for *EmailPriorityClassifier*. It is the Python package (`src/epc/`),
the CLI command, and the environment-variable prefix (`EPC__GMAIL__MAX_THREADS`). The
distribution keeps the full name because that is what appears in a lockfile.

---

## Commands

```bash
make install        # uv sync --all-extras + install the git hooks
make check          # ruff + ruff format --check + mypy --strict + pytest
make test           # pytest, excluding the opt-in eval suite
make audit          # pip-audit over the locked dependency set

uv run epc config validate      # parse and print the config; no network
uv run epc labels               # resolve the configured labels against the mailbox
uv run epc login                # OAuth, once; --no-browser on a machine without one
uv run epc prompt render        # the exact prompt a thread produces
uv run epc run --dry-run        # plan everything, write nothing
uv run epc run --every 5m       # do not exit: start a run at that interval
uv run epc apply log/mutations.jsonl
uv run epc failures list        # threads skipped for failing repeatedly
```

`.env` is not read by the application — there is no `python-dotenv`. Use
`uv run --env-file .env …`, or export the variables. Anything that adds a new
entrypoint (Docker, cron, systemd) has to load it explicitly.

Python 3.14, pinned in `.python-version` and `requires-python`.

---

## The two rules everything rests on

**A. The model chooses a priority, never an action.** Its whole output surface is
`{priority: "P1"|"P2"|"P3", reason, confidence, signals}` under a strict JSON schema —
see `classify/prompt.py::response_json_schema`. There is no field for naming a label,
requesting an action, or calling a tool. Actions are derived by `actions/planner.py`
from configuration. **A completely successful prompt injection can therefore do exactly
one thing: mislabel one thread.** Any feature that lets the model pick an action
invalidates the entire security story, not just part of it.

**B. Only newly classified threads are planned.** A thread that already carries a
priority label is counted and skipped (`pipeline.py::_hydrate`); at most, its label is
carried to replies that arrived later. It may have been set by
hand, and now that actions can *remove* labels, re-planning would undo that correction
on every run — silently, forever.

Both are covered by tests. Breaking either should fail the suite, not a mailbox.

---

## Flow

```
epc run
 ├ resolve labels          gmail/labels.py    names → IDs, at startup, fails loud
 ├ list threads            gmail/query.py     quoted label exclusions, every run
 │   less known failures   state.py           threads that keep failing on their own
 │   or mark them failed   actions/planner.py with labels.failed set: label, do not skip
 ├ fetch + parse           gmail/mime.py      ★ recursive MIME walk, charsets, headers
 ├ budget + sanitise       classify/budget.py ★ the only route to a prompt
 ├ classify                classify/*         openai | anthropic | bedrock | local
 ├ plan                    actions/planner.py priority + rules → ThreadMutation
 └ dispatch                dispatch/sink.py   DirectSink applies, JsonlSink is dry-run
```

### Things that look odd and are not

**`classify/budget.py::build_payload` is the sanitisation gate.** It is the only
supported route from a parsed thread to a prompt, and it sanitises on the way through.
That includes what cannot be sent at all: half a surrogate pair, which a header declared
as `unicode_escape` decodes to, is replaced there. Left in, the prompt could not be
serialised, and since that failure was no thread's, a handful of such mails halted every
run in front of everything listed after them. The same string is met twice more outside
the prompt, and replaced where it is used: the raw subject in the history digest
(`report.py::subject_digest`), and the model's own `reason`, which JSON can spell half a
pair into (`classify/base.py::Classification`). Both are handled on the main thread
after classification, where an exception ends the whole run.
Anything reading `EmailMessage.body` directly has skipped that; `tests/injection/`
exists to catch it.

**Nothing is cut from a body on the strength of its shape alone.** A false cut
loses the only copy the model will see; a missed cut costs tokens. So:

- `strip_quoted_reply` finds where quoted history seems to start, then cuts only if
  enough of it (`_SHARED_ENOUGH`, compared in whitespace-free fragments) is found in an
  earlier message of the same thread. A first message is never stripped. A message
  someone was CC'd into halfway keeps its history, and so does a reply whose earlier
  messages were deleted. Quoted lines interleaved with answers are kept, and a forward
  is never stripped.
- Signatures are not stripped. Their only marker, a bare `--`, is also a section rule.
  In a real inbox it appeared in a fifth of messages.
- The per-message cap applies *after* stripping, and gives up `>` lines before
  anything else. Otherwise a reply written below a long quote is cut off.
- `extract_body` follows MIME structure. It picks one child of `multipart/alternative`
  and joins every child of any other multipart. A plain-text alternative under a
  third of the HTML's visible length is treated as a stub, and the HTML is used.

These were settled by measuring a real inbox (330 messages), not by reasoning alone.
Change them the same way: before and after, lengths only — no message got shorter.

**Hidden-text removal lives in `gmail/mime.py`, not `security/`.** Text hidden with
`display:none` is a question of what is *visible*, and deciding it needs the markup —
which is gone by the time sanitisation runs. `html_to_text` parses; it does not render,
resolve the CSS cascade, or compute layout. Two kinds of hiding therefore get through
(class selectors in a `<style>` block, and colour matching an inherited background);
both are named cases in `tests/injection/corpus.py` and are held shut by detection
rather than removal. On a real inbox, what the rules remove is preheader text: the
inbox-preview summary, styled `display:none; max-height:0; opacity:0`. None of the
removed text was visible body text. It is a summary of the body, lost on purpose,
because it is also the commonest place to hide an instruction.

**The injection signal is never shown to the model.** Telling it "this thread looks
hostile" would make that judgement itself worth attacking. It travels beside the
payload and is acted on by the planner.

**`actions/` and `dispatch/` must not import `classify/` or `gmail/mime`.** That is
what keeps the apply side's dependencies to `google-api-python-client` plus `boto3`.
`tests/unit/test_layering.py` asserts it against the import graph — a convention nobody
can verify is one that erodes.

**Threads, not processes.** The work is HTTP wait end to end. Processes forced the
classifier to be picklable (hence module-global API clients), paid spawn cost per run,
and had every child open the same rotating log. `ratelimit.py` is a next-slot clock, so
one slow response delays only itself.

**OpenAI goes through the Responses API; local goes through chat completions.** A key
scoped to `api.responses.write` reaches Responses without `model.request`, which is
"call any model on any endpoint". Local servers implement chat completions and mostly
not Responses, so that end cannot follow. `store=False` on every OpenAI request.

**Bedrock uses boto3 Converse, not a vendor client.** Converse is provider-agnostic —
the same request reaches Claude, Nova, Llama, Mistral. Structured output is *requested*
through a tool definition and never depended on: forcing a tool is unsupported on some
models, so a rejection latches and degrades to `toolChoice: auto`, then to reading text.
`parse_classification` is the backstop, which keeps the enum — not the transport — as
the boundary.

**The Claude API backend caches the system prompt, and only that.** The breakpoint is
placed explicitly on the system block. Top-level automatic caching marks the *last*
block, which is the thread: every request would then pay the cache-write premium for an
entry nothing reads. It works because the rendered system prompt is the same bytes for
every thread — the nonce is in the user message — and a test holds that. `Usage`
counts cached tokens inside `input_tokens` and again in `cached_input_tokens`, so totals
compare across backends. Only `stop_reason: end_turn` is parsed. A `refusal` is a
`RejectedByProviderError`, since it is about the thread's content. `max_tokens` and
`schema_enforcement_failed` arrive as HTTP 200 with content that may be cut short, and
are `UnusableResponseError`. No `temperature` and no `thinking` are sent, because
current models answer 400 to a sampling parameter and several to any thinking setting
but adaptive; `llm.reasoning_effort` becomes `output_config.effort`. Unset, the backend
runs `claude-haiku-5-5` at `medium`. Those defaults are filled in by `LlmSettings`, not
where the request is built, so `config validate` and the classifier version that failure
records are kept under both show what is really sent.

**Logging redaction is a backstop, not the policy.** Call sites pass IDs, counts and
enums. `logging.py::redact` replaces content-bearing keys anyway, so a future mistake
leaks a truncated line instead of a mailbox.

**The log file is the record that stays, so it also gets what a run prints.** A
container's own log is deleted with the container, and `docker compose up -d` after any
change makes a new one. `observability.log_file` sits in the mounted `log/` instead;
`compose.yaml` sets it. Log records alone would not say what the runs did: they are
warnings and errors, and a run's result is printed, not logged. So `cli.py::_say` prints
and hands the same text to `logging.py::copy_to_log_file`, and the error that ends a run
is copied with a timestamp. That text bypasses the processors on purpose. It is the
program's own report, and the cap would cut a summary in half. It goes through one
handler shared with the log records, since two handlers on one file would each rotate
it. Rotated files are gzipped, and only `LOG_FILE_BACKUPS` of them are kept: a disk
that fills stops the runs as well as the log. The rotation compresses first and makes
room afterwards, so one that cannot be done (a full disk) discards nothing and is tried
again later; the stock handler shifts the older files first, and rotated the history
away one failed attempt at a time. The live file is emptied in place, not replaced, so a
one-off run writing to it beside the long-running one keeps writing to the same file.
The file is never coloured, whatever the console is. An error that ends a run before
the configuration has loaded would have no log file to go to, and that is the commonest
reason a service keeps restarting, so for `run` the file named in
`EPC__OBSERVABILITY__LOG_FILE` is used then (`cli.py::_record_fatal`). A validation
error is copied as field and message, without the input pydantic quotes beside them: a
key pasted into the wrong file should not land in a log as well. That is not a promise
that no value appears. An unknown key is named, and this package's own validators quote
what they reject (duplicate label names, say). A YAML error is reported as line, column
and problem for the same reason: given the text, the library quotes the line.
For any of this to be a line and not a traceback, the failure has to be a `ConfigError`.
`load_settings` reads the file itself, so a config the process may not read (a mount
with the wrong owner), one that is not UTF-8 and one that is not a mapping are named
errors, as a bad `EPC__…` variable is, and a policy of the wrong shape is reported as
the policy's and not as the configuration's. Not every case is covered. A `policy.yml`
that cannot be read, a YAML value the parser chokes on (an impossible date), and a log
file that cannot be written are still tracebacks, which name the file and the reason.

**The history file records a subject digest and a sender domain, never the mail.** It
outlives the run, gets copied to S3, and ends up in backups. Default is off. The model's
`reason` is omitted too unless `history_include_reason`: the model writes it about the
mail, so it carries the mail's content. `dispatched_via` says where a change was handed,
not that it landed. `batchModify` reports nothing per thread, so a record cannot know.

**`dry_run` is top level, not inside a section.** It overrides `dispatch`, so it is not
one of dispatch's peers. `Settings.resolve_sink()` holds that precedence in one place:
every command that plans gets it, and a sink added later cannot accidentally become one
that writes during a dry run. It governs planning, not replaying. `epc apply` ignores it
on purpose: applying a reviewed plan is what a dry run is for, and honouring the flag there
would make that impossible without editing the config. The apply Lambda cannot see a dry
run's plan, because a dry run never enqueues. `epc apply` does re-read each thread's
labels first, since a plan can wait hours and a person may have labelled a thread in the
meantime. The Lambda skips that read: its window is seconds, and the read costs quota.

**`epc login --no-browser` pastes a redirect; it is not the device flow.** Google's
device flow does not grant Gmail scopes, and the copy-a-code (OOB) flow was shut down.
What is left for a machine without a browser is the loopback redirect with the browser
somewhere else: the consent URL is printed, the browser lands on
`http://localhost:8914/?code=…` where nothing listens, and that address is pasted back.
The whole address is required, because `state` ties it to this attempt. PKCE keeps the
verifier on the machine that asked, so the code is useless to anything else that sees
it. This is what lets the credential be issued where it is used, with no file to copy.

**`run --every` is the scheduler, because the image has nothing else to be one.** No
cron, and no shell to loop in. A scheduler in a second container would need the Docker
socket, which is root on the host. One process running in turn cannot overlap itself,
which is what `flock` did under cron. Each run is a whole `epc run`: configuration,
policy and every client are built again, so an edit takes effect at the next run, and
nothing is carried from one run to the next but the stop request and, in `logging.py`,
when a log file's rotation may next be tried. The interval is start
to start. The loop carries on only after a run that completed (exit 0 or 2). An error
that ends a run ends the process, and retrying is left to whatever restarts it: in
`compose.yaml`, `restart: unless-stopped`, which is also what brings the service back
after a reboot. A loop that swallowed the error would look alive to `docker compose ps`
while doing nothing. A dry run is refused under `--every`, checked on every run because
`dry_run` can be switched on in a file that is read afresh: a dry run labels nothing,
so nothing leaves the search, and the same mail would be classified and paid for at
every interval, each run replacing the plan file of the last. `on-failure` would stop
retrying, but Docker does not start such a
container after a reboot either. One stop request spans the loop, so `SIGTERM` during
the wait exits at once, and during a run it means what it always meant. Compose passes
the interval as `EPC_INTERVAL`, read from `.env` by Compose and never by the program.
A file bind-mounted by itself is mounted by inode, so an editor that replaces the file
(vim, `sed -i`) leaves the container reading the old one until it is restarted. ECS
does not use any of this: its schedule starts a task per run.

**A stop request means "stop starting work", not "stop".** ECS sends `SIGTERM` and
`SIGKILL` thirty seconds later. `shutdown.py` sets a flag; the pipeline stops beginning
new classifications, lets running ones finish, flushes the sink, and reports
`interrupted`. Classifications already paid for must not die with the process. So what
has been decided is written the moment the stop is seen, before the wait for requests
in flight, and each of those as it comes back: a client's retries, or a `retry-after`
it honours, can outlast the thirty seconds, and a buffer still unwritten then is lost.
A write-out that fails then is logged and does not end the wait. A Gmail write that
fails is counted by the applier and shows in the summary. A send to the queue that
raises does not: the batch has left the buffer by then, so the summary and the exit code
say nothing, and the log line is the only trace. Those threads have no label, and come
round again.
The wait polls for that reason (`pipeline.py::_STOP_POLL_SECONDS`); nothing else would
wake it while every worker is inside a request.
Abandoned threads are counted separately from failures — nothing went wrong — and still
have no label, so they come round again.

**There is no checkpoint, deliberately.** Every run searches the configured query, which
excludes labelled threads, so it returns exactly what still needs a label and costs a page
or two. A History API checkpoint was tried and removed. It could not honour `gmail.query`.
It moved past threads a capped run cut off, and a dry run advanced it too. Worst, it broke
the way the user re-classifies mail after changing their criteria: removing a label from
old threads in Gmail. That has to keep working, which rules out time windows
(`newer_than:`) as well.

**A labelled thread's label is carried to replies that arrive later.** Labels sit on
messages, a new reply does not inherit them, and Gmail search matches messages — so
without this such a thread is listed, fetched and skipped on every run, and with no time
limit they only accumulate (two appeared in a real mailbox in one day).
`planner.py::plan_carry_forward` adds the thread's existing priority label to the
messages lacking it, through the sink like any mutation (`origin: carried_forward`). It
does not break rule B: nothing is classified or planned, and a label a person set is only
extended, never replaced. With two priority labels on the thread it does nothing. A
removed label is still a request to re-classify, because removing a label in Gmail's
conversation view removes it from every message.

**Failures are remembered only when the thread caused them.** `state.py` records parse
failures, `RejectedByProviderError` (HTTP 400/413/422, Bedrock `ValidationException`, a
Claude API `refusal`) and `UnusableResponseError` (asked twice within the run).
Throttling, outages, credentials and bugs are never recorded. Neither is a spend limit
the account's owner set: the Claude API answers that with a 400 too, told apart only by
how its message starts. A prepaid balance that has run out is matched the same way.

**Two failures earn a wait and one more attempt, not a skip.** A provider fault of a few
minutes fails the same thread on two runs, and what it returns can look exactly like the
thread's own doing — a refusal, an answer that will not parse. So after two failed runs
a thread is *held*: not tried, and not paid for, until an hour after its first failure
(`state.py::CONFIRM_AFTER`, `RunState.standing`). Then it is tried once more, and only a
failure in *that* run settles it, so what settles it is the provider as it then is, not
a record of how things were. Holding instead of retrying is what keeps this to three
paid attempts on any schedule (six requests where the answers are unusable, since such
an answer is asked for twice within a run) — for a thread whose record has somewhere to
be kept. A
store holds only so many (`StateStore.capacity`): 18 in an SSM parameter, which is 4 KB,
and 500 in a file or an S3 object. A thread that fails with no room left is new again on
every run, and paid for on every run, so on SSM more than 18 failing threads at once
still cost a request each per run until the first ones are settled. A fault that
outlasts the hour can still be mistaken for the thread's; that is the price of ever
giving up on a thread at all.

**That third failure needs proof that classification works** (`RunState.proves`) — a
misconfiguration that refuses every request looks thread-specific one thread at a time.
Another thread classified in the same run is proof for any failure. A parse failure, a
refusal and an unusable answer are *conclusive*, something only the thread could have
caused, so for them a success at any time under the same model and prompt will do as
well; otherwise one bad thread in a quiet mailbox is paid for on every run. An HTTP
rejection gets no such allowance, because an account-level fault rejects requests the
same way: in a quiet mailbox such a thread is retried on every run and never given up
on. Nothing is settled in a run that halted. A refusal does not count towards the ten
failures in a row that halt a run, since it is the provider working. Nor does a
rejection or an unusable answer from a thread on its one more attempt, which is
expected: those attempts come due together, an hour after whatever failed them, so
counted, ten of them halted the run, the halted run settled nothing, and the same ten
were due on every run after it. A timeout or a refused key on that attempt is the
service failing, and counts like any other. Those failures are counted in the order the
requests finish (`pipeline.py::_classify_all`); in any other order a success stops
separating the failures either side of it. A record is dropped
when the thread's `historyId` moves, when backend, model or the prompt fingerprint
changes, or 5 days after the thread last failed. The program version is part of that
fingerprint, so an upgrade retries everything once.

**The failure label is a result, not bookkeeping.** With `labels.failed` set, a thread
that fails its third attempt is given that label in the same run
(`pipeline.py::_confirm_failures`, `planner.py::plan_failed`, `origin: failed`), through
the sink, so a dry run plans it and writes nothing. The label goes on the messages the
thread had when it was fetched for that attempt, so a reply arriving meanwhile is not
swept in with it. The search excludes the label like a priority label, so the mailbox
does the remembering and the record is dropped — which is what keeps a flood of
unclassifiable mail from filling a store that holds few. It is dropped only if the write
was handed over without error; otherwise the thread is tried and labelled again. Taking
the label off in Gmail asks for another attempt, the same gesture as for a priority
label. A reply does too, since it arrives without the label; if the thread then
classifies, the label comes off. A thread listed although every message carries the
label is left alone, whatever the query was supposed to exclude. What the user does not
want is a label on mail that has no result yet: nothing is labelled "pending" or
"unclassified". A failure mutation has no priority, which is the one place
`ThreadMutation.priority` is `None`. Unset, the record marks the thread instead and it
is skipped for as long as the record lasts.

**Labels are read from the raw response, before anything is parsed.** `_hydrate` decides
"already prioritised" and "already failed" from `labelIds` alone and only then parses.
Carrying a priority label to a reply needs no content, and must not depend on the
content being readable: a labelled thread whose newest reply the parser cannot read is
still a labelled thread, and parsed first it failed on every run without end.

---

## Container

One image for every deployment; only environment variables and mounts differ.
`make docker-build`, then `make docker-run` (compose, with the local config mounted).

Baked in: the package and the generic prompts. Mounted: `config.yml`, `policy.yml`,
`secrets/`, `log/`, `.state/`.

On ECS nothing is mounted. `config.yml` and `policy.yml` live in SecureString parameters
and arrive as `EPC_CONFIG_YAML` / `EPC_POLICY_YAML` through the task's `secrets` block,
beside `OPENAI_API_KEY`. The order is the usual one: a `--config` or `--policy` given on the
command line, then the variable, then the default file. A variable picked up from
`--env-file` therefore cannot replace a file someone named, and a stray `config.yml` cannot
replace what the deployment delivered. `EPC__…` variables still override single keys on top. Those `secrets` are resolved by the
**execution** role before the program starts, so that role needs `ssm:GetParameters` and
`kms:Decrypt` on them. The task role deliberately cannot read them. The root filesystem is
read-only and Fargate adds no tmpfs, so an ephemeral volume is mounted at `/tmp`. A dry
run there writes its plan to `/tmp` and, with `dispatch.log_planned`, to CloudWatch, since
the file is gone when the task stops.

- **The base is a Docker Hardened Image, pinned by digest.** `dhi.io/python`: the `-dev`
  variant to build in, the plain one to run in. The runtime image has no shell and no
  package manager, and its Python, OpenSSL included, is built and patched by the
  publisher. A tag is mutable, and a base that changes under a build is the same hole
  `uv.lock` closes on the dependency side. The digest is also the only way a fix
  arrives, since nothing in the image can run an upgrade: both digests are moved with
  every dependency update, together, because the virtualenv built in one has to find
  its interpreter in the other. pip stays in the base image's Python and is patched
  there; the virtualenv the program runs from has none. Pulling a base takes
  `docker login dhi.io`, with any Docker account. A build needs that. Pulling the
  published image from GHCR does not.
- **What would need a shell is made in the builder.** The runtime stage has no
  `useradd`, `mkdir` or `chown`. The `epc` account is appended to a copy of the runtime
  image's own `/etc/passwd` and `/etc/group`, the mount points are created, and both
  are copied across. `/tmp` is the base image's own, already 1777.
- **uv is installed from PyPI, not copied from `ghcr.io/astral-sh/uv`.** One registry,
  one credential path. uv never reaches the runtime layer anyway, and what actually
  ships is pinned by `uv.lock`'s per-package hashes.
- **`uv sync --no-editable`.** The default editable install points the runtime layer at
  a `/build/src` that only exists in the builder — the image builds and then fails to
  import.
- **`secrets/` is mounted read-only.** A consequence of storing only the durable
  credential fields: a token refresh needs no write. `epc login` runs on the host, or in
  a one-off `docker run` that mounts `secrets/` writable. Storing the access token would
  change that.
- The root filesystem is read-only, `/tmp` is tmpfs, and the process runs as UID 10001
  so a bind-mounted `log/` has predictable ownership.

`.github/actions/check_image` checks these rather than assuming them: non-root, a
writable `/tmp`, no shell, package manager or build toolchain in the runtime layer, no
personal file under `/app`, and no prompt but the two generic templates. The last two
catch the Dockerfile being loosened to a `COPY .`; they do not test `.dockerignore`,
since a checkout holds none of the files it is there to keep out. The image has no shell to ask, so its files are listed
from outside with `docker export`. Those checks pass when a pattern is absent, so a file
known to be there is looked for first: an empty listing would pass them all, which is
what running `sh` in an image without one amounted to. It is a composite action, so
`ci.yml` runs it on every pull request into `develop` or `main`, as the `container` job, and the release runs
the same steps on the tree it publishes. The rulesets on `develop` and `main` name the
required checks, so a job renamed here has to be renamed there in the same breath, or
no pull request can be merged.

**A push to `develop` publishes an image, and nothing else.** `release_develop.yml`
builds it, checks it, and pushes it to GHCR as `develop`, for amd64 and arm64. It makes no
Git tag and no GitHub release, and leaves the tags a release moves alone. Lint, types and
tests are not repeated there: `develop` only changes through a pull request, and the
ruleset has them pass on that first. `develop` is one moving tag. Which commit an image is
from is in its `revision` label, not in `epc --version`, which repeats the last release
until `pyproject.toml` is bumped; the digest of each build is in the run's summary.
Earlier builds stay in GHCR untagged; nothing deletes them.

**A release is two workflows, each started by hand, and only the second publishes.**
The shape is Gitea's. `release_create_tag.yml` puts `v2.1.0` on the head of `main`.
`release_tag_version.yml` checks that tag out, builds, checks, pushes the image to GHCR
and publishes a GitHub release. Both take the version without the `v`. A push to `main`
publishes nothing. Gitea starts the second from the tag push, with a personal token,
because a tag pushed with the workflow's own token starts no workflow. Here it is
started by hand, so no such token exists.

**Everything that could make a tag wrong is refused before the tag exists.** The
repository is meant to have immutable releases switched on (a repository setting, not
something a workflow can do). Publishing a release then locks its tag: it cannot be
moved or deleted, and its name cannot be used again even after the release is deleted.
So the first workflow refuses a version that is not three plain numbers, one that
`pyproject.toml` on `main` does not declare, and a tag that already exists. The second
refuses a tag that is not on `main` and one already released, and its publishing job
refuses a tag that no longer names the commit the checks ran on. It publishes the release
last, after the image is pushed, so a run that fails before that can be started again
with the same version; a draft left by one that failed while publishing is deleted and
remade. Two things cannot be retried. A tag, once pushed, stays: a ruleset on `v*`
forbids moving or deleting it, so if the tagged tree itself is what fails (the
Dockerfile, or the image checks, which are read from the tag), that version number is
spent and the fix is released as the next one. And a published release is never deleted
to be made again: its name cannot be reused, GitHub refuses it only when the new release
is published, and by then the image has been pushed over the old `2.1.0`. Gitea guards
against neither; releases are run by a maintainer, here as there.

**The release is what fixes the image, because the registry does not.** GHCR lets any
tag be pushed over. The image's digest is written to `image-digest.txt` and attached to
the release while it is still a draft: an asset of a published immutable release cannot
be changed, and notes can. The notes are created empty and written by hand. The
image gets `2.1.0`, and `2.1`, `2` and `latest` only when this version is the highest
they could mean, so a fix to an older line does not take them back. Highest among the
published releases, not among Git tags: a tag whose release was never finished would
otherwise hold `latest` for a version nobody can pull. Gitea moves the major tag on
every release. Git gets `v2.1.0` only; no tag in Git ever moves.

**The release workflow is `main`'s, and what it builds is the tag's.** The version is
typed, not picked from the "Run workflow" menu: a tag picked there runs the workflow
file as it was at that tag, so a fix to the workflow would never reach an older tag.
The image checks are the exception. A local action is read from the checkout, so they
run as they were at the tag. The image's `revision` label is set by hand for the same
reason: the action that writes labels would record the commit the workflow was started
on. The checks run on a build of their own, for one architecture: what is pushed is
built again for amd64 and arm64, and the arm64 image is never run. No layer cache:
what the image is made of is pinned, the base images by digest and the packages by
`uv.lock`, so there is nothing for one to keep fresh. What builds it is not all pinned:
BuildKit, the Dockerfile frontend (`# syntax=`) and the build backend come as they are.
`packages: write` and `contents: write` are granted to the publishing job alone
(the one in `release_develop.yml` gets the first and not the second). The one
long-lived credential is the Docker token that pulls the base images (`DHI_USERNAME`,
`DHI_TOKEN`): read-only, public repositories. A pull request from a fork is not given
it, and its `container` job fails. `compose.yaml` takes the image from `EPC_IMAGE` and falls back
to the locally built `epc:local`. Nothing in AWS pulls from GHCR: Lambda can only run an
image from ECR, so that path still pushes its own.

## Conventions

**Language.** `README.md` is English, and its text is reviewed: the wording comes from
`26fd51e`. Leave a sentence as it is while it is still true, and when behaviour changes,
change only what became wrong, in the same style and with the same terms. It describes the
app to the people who use it; release procedure and the reasons behind the implementation
belong in this file. This file is English too, as are log messages, exception messages,
prompts, and the comments and docstrings that sit next to code an English-speaking model
or contributor will read. Code comments are Japanese where the surrounding code is.

**Commits.** `type: summary` — `add:`, `fix:`, `update:`, `refactor:`, `remove:`,
`change:`. Summaries are usually Japanese. No attribution or co-author trailers.

**Branches.** `main` is released state, `develop` integrates, features branch from
`develop`. Two GitHub Actions workflows auto-close PRs that violate this. Never commit
to `main` (a pre-commit hook enforces it). A release is a tag on `main`, made and
published by `release_create_tag.yml` and `release_tag_version.yml`; the version bump has
to be in `main` first.

**The remote is public.** `.gitignore` denies by default where it matters: `prompts/*`
is excluded and the two generic templates are allow-listed by name, so a new file there
stays out until someone lists it. `config.yml`, `.env`, `policy.yml`, `secrets/**`,
`log/**` and `.state/` are excluded. gitleaks runs in pre-commit only: nothing on GitHub's side runs it,
so a clone without the hooks installed is unguarded. Test fixtures
are **generated**, never captured — `tests/fixtures/gmail.py` builds Gmail JSON from
synthetic MIME, which is also why hostile shapes are cheap to author.

**Every dependency admits exactly one breaking line.** Floored at what `uv.lock` pins,
capped below the next major — or the next *minor* for 0.x, where `<1` is as loose as no
ceiling. This is an application with a lockfile: there is no downstream consumer who
needs a wide range, so the range says what is tested. A range spanning two majors claims
compatibility nobody checked, and turns a resolver failure into a run-time one.
`[tool.uv] add-bounds = "major"` makes `uv add` write ranges this way;
`tests/unit/test_dependency_bounds.py` enforces it anyway, because that option is marked
preview and a hand-edited requirement never goes through `uv add`. Crossing a major is
therefore always a deliberate edit to `pyproject.toml`, which is exactly the review point.

**Personal rules go in `policy.yml`, not in `prompts/`.** The committed prompts have to
stay publishable. A guard test asserts they contain no personal context.

---

## AWS

Terraform laid out like `KO1231/Delibird-priv`: `environments/<env>/` wires
`modules/aws_*` together. `dev/` and `prod/` stay git-ignored; only `sample/` is committed.

- **Secrets never pass through Terraform state.** Parameters are created holding a
  placeholder and filled out of band (`terraform output next_steps`). The placeholder is
  written through the write-only `value_wo`, and that is what makes the claim true. With
  the ordinary `value` it was not: every refresh reads the parameter back, decrypted,
  into state, and `ignore_changes = [value]` only hides the difference from the plan.
  `value_wo_version` stays at 1. Raising it rewrites the placeholder, so the value has
  to be filled in again. Changing any other argument of those resources without raising
  it makes the apply fail: an update re-sends the value, and there is none to send. So
  such a change raises the version too, and is followed by a refill. Moving an existing
  parameter from `value` to `value_wo` is the same: **the apply that introduces this
  overwrites every filled-in secret with its placeholder.** The policy placeholder is
  `{}`, which is valid, so a forgotten refill there runs without personal rules and says
  nothing. A value passed through a variable still ends up in plaintext in the state
  file and in every plan.
- **SQS dispatch** is FIFO with `MessageGroupId = thread_id`. The per-thread ordering is
  what matters. The five-minute dedup window is a cost optimisation, not a correctness
  mechanism: re-applying a label is a no-op. The apply Lambda reports partial batch
  failures, and anything that keeps failing lands in the DLQ.
- **Backends.** Credentials: `local`, `ssm`, `secrets_manager`. State: `local`, `ssm`,
  `s3`. `service_account` is accepted by the schema and refused at startup; it needs a
  Workspace domain to delegate from.

## Not done yet

- **Quoted label names in search are unverified.** A probe returned no hits for
  `label:"name"` and hits for the bare `label:name`. `query.py::quote_label` quotes names
  with spaces or non-ASCII characters. If Gmail does not accept the quotes, `-label:"…"`
  excludes nothing, and every run re-lists the whole inbox. The configured labels need
  no quotes, so nothing is affected today. Confirming it needs a throwaway label with a
  space in its name.
- **Eval harness.** A golden set and `epc eval`, so prompt changes are measured rather
  than guessed at. `report.py` already writes what it needs. Deferred by choice — worth
  building when the priority criteria are still being tuned, not before.

  Three design decisions are already settled, and they came out of noticing that a
  golden set is not simply built once and reused:

  - **The set is the specification; the prompt is the implementation.** A prompt change
    has two causes. Either the criteria are unchanged and the prompt expressed them
    badly — the set is right, the prompt was wrong, and eval measures the fix. Or the
    criteria themselves changed, in which case editing the set *is* how the new
    criterion gets stated, and the prompt follows. Framing the edit as overhead gets
    the order backwards.
  - **A criteria change touches the affected entries, not the set.** "OTPs are P3 now"
    moves three rows; how CloudWatch alarms or newsletters are rated has not changed.
  - **A stale set actively misleads** — it asserts criteria you no longer hold and
    reports a good change as a regression. So each entry carries a one-line reason for
    the verdict plus the date and prompt version it was made under, and `epc eval`
    reports *which cases changed* rather than only a score. Distinguishing an intended
    flip from collateral damage is the main thing the set is for.
- **Notification.** Deferred deliberately; revisit once the run summary is something
  worth sending.
