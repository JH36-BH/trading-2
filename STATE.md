# Paper ledger

This branch is one rolling commit, updated with --force-with-lease by the paper-engine job.
`desk.sqlite` is the full ledger (agents, positions, trades, equity, events). Git history is not kept, because a 4-week stream of sqlite blobs would outgrow the repository.
`lease.json` is held by the runner that is allowed to replace the ledger. A released or expired lease can be taken by the next session.
Do not edit this branch by hand while a session is running.
