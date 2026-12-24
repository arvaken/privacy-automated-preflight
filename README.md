# Privacy Automated Preflight

A note on every planned change that touches personal data.

Preflight runs inside your own GitHub each time someone proposes a change. It reads only the lines the change adds,
picks out names, and sends those names to Privacy Automated. Your code never leaves GitHub.

**What leaves GitHub:** the repository's name, the change's number, its commit id, the owners named in your owners
file, and the names it found: names of keys and settings, web addresses (the host only), software packages, field names
(see below) and cloud regions. Never a value, a secret, a file or a line of code. Every run prints the whole request
in its job log.

**Which fields it reads:** every new column it recognizes in a database file, migration or model. Since version 0.6.0
also fields declared in application code (Python, JavaScript, TypeScript, Java, Kotlin, C#, Go, Ruby, PHP, Swift, Rust,
Scala, Dart, GraphQL and Protocol Buffers), but only those whose name points to personal data, such as `date_of_birth`
or `diagnosis`. Any other name in your code stays in GitHub. It skips test files there.

**Which key names it reads:** every one your code reads from the environment, and every one written in a `.env`, YAML,
TOML or other configuration file. Since version 0.7.0 also one written straight into a Python settings file, such as
`MIXPANEL_TOKEN = "..."` in `settings.py`: its name only, never what it is set to. It skips test files there.

**What it needs:** permission to read the proposed change and to write one note on it. Nothing else.

## Set it up

1. Make a Preflight key in Privacy Automated (shown once; it can only send Preflight findings to your workspace).
2. In GitHub, add it to your repository's or organisation's secrets as `PRIVACY_AUTOMATED_KEY`.
3. Add [`privacy-automated-preflight.yml`](privacy-automated-preflight.yml) to each repository as
   `.github/workflows/privacy-automated-preflight.yml`.
4. Tie your repositories to activities in your register with a few rules.
5. The day the file reaches your default branch, Preflight takes a first look at what is already in your code, once,
   on its own. It reads the names in the whole repository, the same way it reads a change, and sends only those
   names. To take it again, open the repository's Actions tab, pick Privacy Automated Preflight, and press Run
   workflow. To turn the automatic first look off, set `skip-first-look: "true"` in the file (it is off by default);
   the job log then says "First look skipped: you turned it off in this file."

This reads the names in a planned change. It does not read your data. It can miss a vendor or a field whose name gives
nothing away. It sees changes proposed after you install it. Each note's last line says whether it has also taken a
first look at what was already in your code, and on which day. Changes proposed
from a fork outside your organisation are not checked: GitHub does not give them your secrets. The check's summary
says so.

## Drill your stop with a change that alters it (optional)

When a change writes the managed policy one of your AI agents names as its stop, Preflight can drill the stop as the
change writes it, before the change goes in. The drill runs the drill kit's quick drill (5 minutes watched) on the
kit's own test agent in your TEST account, never on your agents. The policy's text stays in GitHub: Preflight sends
only its name, and the kit sends its signed result. The note then shows each path before the change and with it.

1. Set up the daily drill in Privacy Automated (Cut-off drill), naming the GitHub repositories whose checks may drill
   a change. Its stack gives their checks a role in the test account, for proposed changes only, holding the drill
   kit's policy and nothing else.
2. In the workflow file, remove the `#` from `id-token: write`, from the step that signs in to your test account (with
   that role), and from `drill: "true"`, and allow the job 30 minutes.

Preflight reads a policy written out in full: a heredoc of JSON or `jsonencode` of a literal in Terraform, or a
CloudFormation template in JSON. A policy built from a document data source, a variable, or a YAML template is named
in the note as not read, and no drill runs. A change from a fork gets no drill.

## GitLab, Bitbucket and Azure DevOps

The same script runs as one step of your pipeline. It reads the change from the pipeline's own checkout, sends the
same names, and writes its note on the merge or pull request. Each file below says which variables to set.

| Host | File | The note is written with |
|---|---|---|
| GitLab | [`ci/gitlab-ci.yml`](ci/gitlab-ci.yml): add the job to your `.gitlab-ci.yml` | a project access token you give it, `PRIVACY_AUTOMATED_GITLAB_TOKEN` |
| Bitbucket | [`ci/bitbucket-pipelines.yml`](ci/bitbucket-pipelines.yml): merge into your `bitbucket-pipelines.yml` | a repository access token you give it, `PRIVACY_AUTOMATED_BITBUCKET_TOKEN` |
| Azure DevOps | [`ci/azure-pipelines.yml`](ci/azure-pipelines.yml): add it as a pipeline and a build validation policy | the pipeline's own token, once its Build Service may contribute to pull requests |

Without a token to write with, the note is in the job log only. Each file fetches this script at a fixed version and
checks its SHA-256 before running it.
