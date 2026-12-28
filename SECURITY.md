# Security policy

## Supported versions

Security fixes go into the latest release on PyPI.

| Version | Supported |
|---|---|
| 0.4.x | Yes |
| Older | No |

## What to report privately

Sandrail runs code written by a model, so the boundaries it documents need to hold. Report these
privately:

- a command run with `--sandbox docker` that reaches the host, the network or files outside its
  container;
- an agent tool (`list_files`, `search`, `read_file`, `edit_file`, `write_file`) that reads or writes outside
  the task workspace;
- an environment variable outside the allowlist in `sandrail/sandbox.py`, such as
  `ANTHROPIC_API_KEY`, that reaches a command the agent runs.

## What to report in public

- **Ways to pass grading without fixing the bug.** Use the
  [grading bypass template](https://github.com/KaranPatel001/sandrail/issues/new?template=grading-bypass.yml).
  They affect the scores rather than your machine, and a public record helps everyone who relies on
  those scores.
- **Anything that happens under `LocalSandbox`.** It runs commands as your user with network access
  and is documented as not being a security boundary.

## How to report

Open a private report with
[Report a vulnerability](https://github.com/KaranPatel001/sandrail/security/advisories/new) on the
Security tab. Include the Sandrail version, the sandbox you used and the steps or patch that
reproduce it. Please don't open a public issue for these.

You should get a reply within 7 days. Once a fix is released, the advisory is published with
credit to you, unless you'd rather stay anonymous.
