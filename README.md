# EmailPriorityClassifier

EmailPriorityClassifier intelligently evaluates incoming emails and threads to determine how urgently they require user attention.

By analyzing subjects, senders, message bodies, Gmail's native classifications, and user-assigned labels, it assigns each thread a clear Priority label (P1–P3) directly in Gmail.
The ability to freely configure system prompts allows for flexible labeling and priority logic (e.g., always assigning emails from specific topics or senders to P1).

This application supports OpenAI models, the Claude API (Anthropic), Amazon Bedrock, and OpenAI-compatible local LLMs such as those running through LM Studio, allowing users to choose between high-efficiency cloud models and fully private, on-device inference.
This flexibility enables streamlined inbox triage while meeting diverse performance and privacy requirements.

<img width="756" height="411" alt="email_priority_classifier" src="https://github.com/user-attachments/assets/ed5db17a-f8bb-45d2-94da-9ceae2ae6298" />

---

## Table of Contents

- [Concept](#concept)
- [How It Works](#how-it-works)
- [Design Principles](#design-principles)
- [Priority Levels](#priority-levels)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [Privacy and Data Handling](#privacy-and-data-handling)
- [Operational Notes](#operational-notes)
- [Contributing](#contributing)

---

## Concept

Inbox triage is a ranking problem, not a filtering problem. Traditional Gmail filters answer
"does this match a rule?", which forces you to enumerate every sender and keyword you care
about in advance. This tool instead answers a different question: **"if I only had time for
a few emails today, which ones would they be?"**

The answer is expressed as a single Gmail label per thread. Unless you configure it to do more,
nothing is hidden, archived, or deleted — the mailbox stays exactly as it was, with one extra
dimension of information that you can sort, search, and build filters on top of.

The judgment itself is delegated to an LLM, and the judgment *policy* lives in a prompt that
you own and edit. Adjusting how aggressively academic mail, invoices, or a specific customer
gets escalated is a prompt change, not a code change.

---

## How It Works

One invocation is one batch. The process starts, triages what it finds, applies labels, and exits.
With `--every`, it stays running and starts a new batch at a fixed interval.

```
  config.yml + .env
         │
         ▼
  ┌─────────────────┐
  │ Load config     │  Which labels mean P1/P2/P3, how many threads,
  │ Pick classifier │  how fast, and which LLM backend to use
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ Resolve labels  │  Label names → Gmail's internal label IDs;
  │                 │  a name that does not exist stops the run here
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ List threads    │  in:inbox, excluding anything already labeled P1/P2/P3
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ Fetch + parse   │  Full thread payload → subject, sender, body text,
  │ each thread     │  label IDs
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ Sanitize + trim │  Strip hidden characters, drop quotes the thread
  │                 │  already contains, fit the rest to a token budget
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ Classify        │  Thread JSON → LLM → {"priority": "P1", "reason": "..."}
  │ (concurrent)    │  Run in parallel, throttled to your rate limit
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ Apply labels    │  Add the matching priority label to each thread,
  │                 │  plus any actions configured for that priority
  └─────────────────┘
```

The unit of classification is the **thread**, not the individual message. A reply changes the
urgency of the whole conversation, so the whole conversation is scored together and the label
is applied to the thread.

---

## Design Principles

**Gmail is the database.**
There is no local store of classification state. The presence of a priority label on a thread
*is* the record that it has been handled. This keeps the tool stateless, makes it safe to
interrupt at any point, and means results are visible everywhere Gmail is — phone, web, and
desktop clients alike.

**Re-running is always safe.**
Already-labeled threads are excluded by the Gmail search query itself, and re-checked again
after fetching in case a label was added mid-run. A crashed or killed run costs at most the
work in flight; the next run picks up where it left off without duplicating LLM calls.

**Additive changes by default.**
Out of the box, the tool only ever *adds* a priority label. Rules in `config.yml` can also star
a thread, mark it as important, or move it to the Primary tab. Archiving additionally requires
`allow_destructive`, and the tool never deletes. If you disagree with a classification, changing
the label by hand is permanent — the tool will not overwrite your decision on a later run.

**Policy lives in the prompt, not the code.**
Priority rules — which domains are always urgent, how to treat newsletters, what to do when
the content is ambiguous — are expressed in natural language in a prompt you control. The
Python code decides *what to send* and *what to do with the answer*, never *what counts as
urgent*.

**The LLM backend is swappable.**
Classifiers sit behind one small interface: thread messages in, priority out. Switching
between a hosted OpenAI model and a locally hosted open-weight model is a one-line config
change, with no other part of the system aware of the difference.

**Cost is a first-class constraint.**
Inboxes are large and LLM calls are not free. Thread payloads are trimmed to a fixed
token budget before being sent, concurrency and requests-per-minute are configurable, and
a hard cap on threads per run bounds the worst-case spend of any single invocation.

---

## Priority Levels

| Priority | Meaning | Typical content |
|---|---|---|
| **P1** | Needs attention now | Deadlines within ~48 hours, incidents, security and payment issues, urgent requests from people who matter |
| **P2** | Needs a reply, but not today | Ordinary work correspondence, scheduling, questions, non-urgent personal mail |
| **P3** | Can be deferred or ignored | Promotions, newsletters, social notifications, routine automated updates |

The shipped prompt biases toward **P2 when uncertain** — under-triaging an important mail to
P3 is far more costly than over-triaging a newsletter to P2. It also enforces a floor: mail
that appears to be individually written by a human is never P3.

These definitions are conventions of the prompt, not of the code. The code only requires that
the model return one of the three names.

---

## Requirements

- Python 3.14
    - pyenv (recommended)
    - [uv](https://docs.astral.sh/uv/)
- A Google Cloud project with the Gmail API enabled and an OAuth client of type **Desktop app**
- One of:
    - An OpenAI API key, or
    - An Anthropic (Claude API) API key, or
    - AWS credentials with access to Amazon Bedrock, or
    - A local OpenAI-compatible server (e.g. LM Studio) serving an open-weight model

To use the published container image, you need Docker instead of Python and uv. See
[Running in a container](#running-in-a-container).

---

## Installation

1. (If you use pyenv, and did not install Python 3.14 yet)
   ```bash
   pyenv install 3.14.11
   ```

2. Clone this repository
   ```bash
   git clone https://github.com/KO1231/EmailPriorityClassifier.git
   cd EmailPriorityClassifier
   ```

3. Install dependencies using uv
   ```bash
   make install
   ```

4. Prepare secrets and configuration
    - Create a `.env` file in the project root, based on `.env.example`.
    - Create a `config.yml` file in the project root, based on `config.yml.example`.
    - (If you have rules of your own) Create a `policy.yml` file in the project root, based on
      `policy.yml.example`.
    - Place your Gmail API OAuth client credentials (Desktop application) at
      **`secrets/client_secrets.json`**.

5. Create the three priority labels in Gmail (for example `#/P1`, `#/P2`, `#/P3`), then put
   their display names into `config.yml`. See [Configuration](#configuration).

6. Create OAuth2 tokens
   ```bash
   uv run epc login
   ```
   A browser window opens for consent. The resulting token is cached at `secrets/token.json`
   and refreshed automatically on later runs.

   On a machine without a browser (e.g. a VPS), add `--no-browser`:
   ```bash
   uv run epc login --no-browser
   ```
   Open the printed URL in a browser on your own computer and give consent. The browser is then
   sent to `http://localhost:8914/?...` and shows a connection error, which is expected. Copy the
   whole URL from the address bar and paste it into the terminal.

7. Check that the label names resolve
   ```bash
   uv run epc labels            # add --create to create the ones that do not exist yet
   ```

---

## Configuration

### `config.yml`

```yaml
labels:                       # Display names of the three labels
  p1: "#/P1"
  p2: "#/P2"
  p3: "#/P3"
  # failed: "#/Failed"        # Optional: marks threads that could not be classified

gmail:
  query: "in:inbox"
  max_threads: 1500           # Hard cap on threads classified per run

llm:
  backend: openai             # openai | anthropic | bedrock | local
  model: gpt-5.4-mini
  reasoning_effort: low
  concurrency: 15             # Parallel LLM requests
  requests_per_min: 120       # LLM request rate limit

actions:                      # What to do once the priority is known
  rules:
    - when:   { priority: P1 }
      unless: { any_label: [SPAM, TRASH] }
      do:     [add_star, move_to_primary, mark_important]

dry_run: false                # true: classify but never write to Gmail
```

| Key | Purpose |
|---|---|
| `labels` | The labels written to Gmail, also used to exclude already-classified threads from the search query. Display names only; the internal `Label_...` IDs are looked up at startup. |
| `gmail.max_threads` | Upper bound on threads processed in one invocation. Also bounds the cost of a run. |
| `llm.backend` | Which classifier backend to load. |
| `llm.model` | Which model that backend uses. |
| `llm.concurrency` | Number of classification requests in flight at once. Set to `1` to disable parallelism. |
| `llm.requests_per_min` | Throttle applied to classification requests, to stay inside your provider's rate limit. |
| `actions.rules` | What else to do to a thread of a given priority. The first matching rule wins. |

These are the main keys. `config.yml.example` lists and explains all of them.

Any value can be overridden by an environment variable: prefix it with `EPC__` and put `__`
between levels (e.g. `EPC__GMAIL__MAX_THREADS=50`). The order of precedence is command line,
environment, `config.yml`, defaults.

### `.env`

```bash
# Required when backend: openai
OPENAI_API_KEY=sk-????              # Needs only api.responses.write and api.responses.read

# Required when backend: anthropic
ANTHROPIC_API_KEY=sk-ant-????

# Optional
EPC__DRY_RUN=true                   # Dry run: classify but never write labels to Gmail
EPC__OBSERVABILITY__LOG_FILE=...    # Also write the log to this file (default: none)
```

`backend: bedrock` uses your usual AWS credentials. `backend: local` needs no credentials; set
the address of the server in `llm.base_url`.

`.env` is not loaded automatically. Pass it with `uv run --env-file .env`, or export these
variables yourself.

### Prompts

The prompt is read from `prompts/system.md` and `prompts/user.md`. Both are generic and
committed to this repository. Put rules of your own in `policy.yml`, which is git-ignored; they
are inserted into the system prompt at request time.

```yaml
guidance:
  - "Never rate mail from university or government domains P3."
  - "Newsletters from example-vendor.com are P3 even when the subject says URGENT."
```

`uv run epc prompt render` shows the exact prompt that will be sent.

---

## Usage

Dry run first — classify everything, write nothing:

```bash
uv run --env-file .env epc run --dry-run
```

The planned changes are written to `log/mutations.jsonl`. To apply exactly those, without
classifying again:

```bash
uv run epc apply log/mutations.jsonl
```

Then, once the results look right:

```bash
uv run --env-file .env epc run
```

Per-thread failures and the result of the run are printed to the console. The exit code is `0`
on success, `1` on a fatal error (configuration or credentials), and `2` when some threads failed
but the run completed.

The tool is a batch job, not a daemon. For continuous triage, schedule it with cron, launchd,
or a systemd timer, or let it repeat by itself with `--every`:

```bash
uv run --env-file .env epc run --every 5m      # 45s, 5m, 1h
```

`config.yml` and `policy.yml` are read again on every run. `--every` cannot be combined with a
dry run, and a fatal error ends the process.

Other commands:

```bash
uv run epc config validate    # Check and print the configuration, without network access
uv run epc run --limit 20     # Lower the cap on threads for a single run
uv run epc failures list      # Threads skipped because they keep failing
uv run epc failures clear     # Forget them, so the next run tries them again
```

### Running in a container

The image is published to the GitHub Container Registry for x86 and ARM, so neither Python, uv,
nor a clone of this repository is needed.

| Tag | Image |
|---|---|
| `latest` | The newest release |
| `2.1.0` | That release, and no other |
| `develop` | The head of `develop`, not released yet |

1. Prepare `compose.yaml` and your own files in one directory (on a Linux server)
   ```bash
   mkdir epc && cd epc
   base=https://raw.githubusercontent.com/KO1231/EmailPriorityClassifier/main
   curl -fsSLO "$base/compose.yaml"
   curl -fsSL  "$base/config.yml.example" -o config.yml   # Fill in your own settings
   curl -fsSL  "$base/.env.example"       -o .env         # Fill in your API key
   touch policy.yml                                       # May stay empty
   chmod 600 .env
   chmod 644 config.yml policy.yml
   mkdir -p secrets log .state
   cp /path/to/client_secrets.json secrets/
   sudo chown -R 10001:10001 secrets log .state
   echo 'EPC_IMAGE=ghcr.io/ko1231/emailpriorityclassifier:latest' >> .env
   docker compose pull
   ```
   The container runs as UID 10001, which must be able to read all of these except `.env`, and to
   write to `log/` and `.state/`. `config.yml` and `policy.yml` must exist as files before the
   first start; otherwise the container does not start.

2. Create OAuth2 tokens, with `secrets/` mounted writable for this command only
   ```bash
   docker run --rm -it \
     --mount type=bind,src="$PWD/config.yml",dst=/app/config.yml,readonly \
     --mount type=bind,src="$PWD/secrets",dst=/app/secrets \
     ghcr.io/ko1231/emailpriorityclassifier:latest login --no-browser
   ```

3. Create the labels, then dry run
   ```bash
   docker compose run --rm epc labels --create
   docker compose run --rm epc run --dry-run
   ```

4. Start it, and keep it running
   ```bash
   docker compose up -d          # One run a minute; set EPC_INTERVAL in .env to change it
   docker compose logs -f epc    # See the results
   docker compose stop           # Stop, after writing the labels already decided
   ```

- **It restarts by itself**, both after a reboot and after a fatal error. If `docker compose ps`
  keeps showing `Restarting`, `docker compose logs` has the cause.
- **`dry_run: true` in `config.yml` stops it from starting.** Use a dry run for single runs only.
- **Restart it if an edit has no effect.** Editors that replace the file instead of changing it in
  place (vim, `sed -i`) leave the container with the old `config.yml` or `policy.yml`. Run
  `docker compose restart epc`.
- **The log is kept in `log/epc.log`** (rotating, 5 MB × 20 gzipped backups), so it survives the
  container being recreated.

---

## Privacy and Data Handling

**What leaves your machine.** With `backend: openai`, the subject line, sender, and a truncated
extract of the thread body are sent to the OpenAI API, along with the thread's Gmail label
IDs and a few details taken from the headers and attachment names. Requests are sent with
`store: false`, which asks OpenAI not to keep them. With `backend: anthropic` or
`backend: bedrock`, the same data goes to the Anthropic API or to AWS. Anthropic has no such
option per request: retention depends on your organization's settings and on the model, and some
models, such as `claude-opus-5-6`, require 30 days. With `backend: local`, nothing leaves the
machine as long as the server runs on it.

**What is stored.** Nothing but the OAuth token (`secrets/token.json`), the application
log, and a record of the threads that keep failing (`.state/run.json`). No message bodies are
persisted; the log records thread IDs and counts, not content. A dry run also writes its plan, which includes the model's
one-line reason for each thread. A classification history is kept only if you enable it, with a
hash of the subject and the domain of the sender.

**Gmail permissions requested.** `gmail.modify` only. The `modify` scope is what allows
labels to be applied. Note that this scope technically permits deleting and archiving mail — this
tool never deletes, and archives only if you configure it to, but you are granting the capability.

---

## Operational Notes

- **Cost scales with the number of unlabeled threads.** The first run over a large inbox will
  classify up to `max_threads` threads, including old ones. Consider lowering `max_threads`
  for the first few runs to see costs before committing to a full sweep. Later runs take up the
  rest, and after that only new mail is classified.
- **A run is interruptible.** Labels are written after classification completes, so killing
  the process mid-classification loses the work in flight but corrupts nothing. Stopped with
  Ctrl-C or `SIGTERM`, it writes the labels already decided before it exits.
- **Failures are per-thread.** A thread that fails to parse or classify is logged and skipped;
  the rest of the batch continues. The next run tries it again. After three failures caused by the
  thread itself, such as content the provider refuses, it is left alone until it changes, the
  model or prompt changes, or 5 days pass.
- **Threads that cannot be classified can be labeled.** Set `labels.failed`, and a thread gets
  that label on its third failure. Removing the label in Gmail, or a new reply, makes the next run
  try it again. Avoid spaces and non-ASCII characters in the name: excluding such labels from the
  search is unverified.
- **Manual corrections stick.** Relabeling a thread by hand excludes it from all future runs.
- **Removing a label re-classifies the thread.** After changing the prompt, remove the priority
  label in Gmail, and the next run classifies the thread again, however old it is. A time limit in
  `gmail.extra_query`, such as `newer_than:14d`, prevents this for older mail.
- **New replies inherit the label.** A reply to a labeled thread gets the label the thread already
  has. The thread is not classified again.

---

## Contributing

Branching model:

- `main` — released state. Pull requests targeting `main` are automatically closed unless they
  originate from `develop`, `hotfix`, or `hotfix/*`.
- `develop` — integration branch. Feature work branches from here and merges back here.
- Pull requests *from* `main` are automatically closed.

Both rules are enforced by GitHub Actions workflows in `.github/workflows/`.

Commit messages follow a `type: summary` convention — `add:`, `fix:`, `update:`, `refactor:`,
`remove:`, `change:`.
