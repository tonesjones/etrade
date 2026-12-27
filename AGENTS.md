# Portfolio review context

Before preparing a portfolio review or briefing, read `docs/manual-stock-plan-holdings.md`. It records the owner's separate Synopsys E*TRADE stock-plan holdings, which the script does not retrieve.

Include this manual supplement in combined exposure calculations when relevant. Keep share counts fixed until the owner reports a share-changing event, refresh prices and values, and avoid double counting if automated coverage changes. Do not treat estimated stock-plan basis as verified tax basis.

## Daily workflow and verification

Follow the README's Daily workflow. `.\daily.cmd` authorizes when needed, builds the daily packet, and copies it to the clipboard. `.\daily.cmd --instructions` copies the standing instructions without any login or network call. `.\daily.cmd --full` copies both. The owner pastes them into the Duet stocks channel. This command can authorize API access and fetch live data, so it is not a routine code-verification command.

The model's reply is a proposal. The owner places any trade manually in E*TRADE. Keep credentials and private portfolio output out of commits. Never put real portfolio values, weights or dollar amounts in tracked files, commit messages or PR text. Use placeholders.

For code changes, use the existing environment to run `ruff check .` and `python -m unittest discover -s tests -v`. Do not run the live daily workflow merely to verify documentation.

When you implement a change, end with a short list of the decisions you made that the owner didn't specify and that affect the packet, alerts, calculations or stored data. Give the main alternative for each. Skip routine coding choices, and leave the list out if there are none.
