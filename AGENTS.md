# Madd Technologies Repository Rules

This repository belongs to the `Madd-Technologies` GitHub organization.
Repository governance is defined in the private organization repository:

`https://github.com/Madd-Technologies/.github`

## Repository identity

- Apply the canonical naming and topic taxonomy before creating, renaming,
  transferring, classifying, or archiving a repository.
- Use lowercase ASCII kebab-case; never use spaces, underscores, PascalCase,
  framework names, hosting providers, years, or lifecycle states in names.
- New repositories are private unless the repository owner explicitly approves public
  visibility.
- Required topics are `madd-technologies`, exactly one `portfolio-*`, exactly one
  `surface-*`, exactly one `lifecycle-*`, and an identity topic beginning with
  `brand-`, `product-`, `tool-`, or `internal-`, or the literal
  `governance-repository`. Do not use the retired `class-*` taxonomy.
- Customer repositories use `customer-*`, Madd SaaS products use `saas-*`,
  developer and operator tools use `tool-*`, and corporate capabilities use
  `internal-*`. `.github` is reserved for organization governance.
- Topic names are public even when repository contents are private. Do not put
  secrets, private customer facts, contract terms, incidents, or internal
  codenames in topics.
- Never rename this repository without explicit authorization and a migration check
  covering deployments, GitHub Apps, CI, package/action consumers, local
  remotes, documentation, stable repository identity, live health, and old-name
  redirects. Never reuse an old repository name.

## Branch and pull request workflow

- Ordinary feature, bugfix, maintenance, and release work targets `dev`.
- Promote `dev` to `qa`, then `qa` to `main`.
- Only the repository owner may create, retarget, or authorize a pull request into `main`.
- Direct `main` pull requests require explicit emergency-hotfix authorization,
  a `Hotfix:` or `hotfix(...)` title, and the `hotfix` label.
- New pull requests are draft unless explicitly authorized as ready for review.
- Pull request titles and bodies must state the complete scope, motivation,
  user and operational impact, migrations, configuration or data operations,
  exact validation evidence, deployment state, exclusions, risks, blockers,
  rollout steps, and follow-up gates.

## This repository

- **Branch exception (owner-approved on 2026-12-08):** this repository has one
  environment, `main`, which is also the default branch. There are no `dev` or
  `qa` branches, and the organization's `dev` and `qa` rulesets exclude it. Work
  goes on a short-lived branch and lands on `main` by pull request. This
  overrides the `dev` → `qa` → `main` workflow above for this repository only.

- `wsm-sim` drives the iOS Simulator inside WSM's macOS VM over SSH: a CLI
  (`wsm_sim/cli.py`), a stdio MCP server (`wsm_sim/mcp.py`), the host library
  (`wsm_sim/core.py`) and the guest agent (`wsm_sim/guest/simagent.js`), which
  runs in macOS through `osascript`.
- Standard library only; Python 3.10 or later. Keep it dependency-free.
- Validate on a running WSM guest: `python -m wsm_sim doctor`, then `ui`,
  `screenshot`, and an MCP handshake (`python -m wsm_sim mcp`). Simulators may
  be shared with other sessions and hold real accounts: keep checks read-only,
  and never commit or publish screenshots.
- Child processes stay hidden on Windows (`CREATE_NO_WINDOW`). Never print the
  guest password, and never kill `qemu-system-x86_64`.
- No deployments. No personal names, emails or machine paths in code or docs.
