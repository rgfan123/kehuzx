# Issue tracker: external GitHub repository

Issues and specs for this repository live in [`rgfan123/zimu`](https://github.com/rgfan123/zimu/issues). Use the `gh` CLI with `--repo rgfan123/zimu` for all issue operations. Do not create duplicate issues in `jry21223/kehuzx`.

## Conventions

- **Create an issue**: `gh issue create --repo rgfan123/zimu --title "..." --body-file <path>`.
- **Read an issue**: `gh issue view <number> --repo rgfan123/zimu --comments`.
- **List issues**: `gh issue list --repo rgfan123/zimu --state open --json number,title,body,labels,assignees`.
- **Comment on an issue**: `gh issue comment <number> --repo rgfan123/zimu --body-file <path>`.
- **Apply or remove labels**: `gh issue edit <number> --repo rgfan123/zimu --add-label "..."` or `--remove-label "..."`.
- **Claim**: `gh issue edit <number> --repo rgfan123/zimu --add-assignee @me`.
- **Close**: `gh issue close <number> --repo rgfan123/zimu --comment "..."`.

The parent specification is `rgfan123/zimu#127`. The current cross-repository delivery chain is `#130` through `#134`; any additional tracer-bullet tickets must link back to `#127` and declare their blocking edges.

## Pull requests as a triage surface

**PRs as a request surface: no.** Pull requests in this fork are delivery artifacts, not incoming feature requests.

## Repository roles

- `origin` (`jry21223/kehuzx`) is the writable delivery fork.
- `upstream` (`rgfan123/kehuzx`) is the source repository and is read-only for this workflow.
- Opening a pull request to `upstream` requires separate user authorization.

