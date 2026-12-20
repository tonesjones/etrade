# Portfolio review context

Before preparing a portfolio review or briefing, read `docs/manual-stock-plan-holdings.md`. It records the owner's separate Synopsys E*TRADE stock-plan holdings, which the script does not retrieve.

Include this manual supplement in combined exposure calculations when relevant. Keep share counts fixed until the owner reports a share-changing event, refresh prices and values, and avoid double counting if automated coverage changes. Do not treat estimated stock-plan basis as verified tax basis.

## Daily workflow and verification

Follow the README's Daily workflow. `.\daily.cmd` authorizes when needed, builds the refreshed prompt, and copies it to the clipboard. The owner pastes it into a model with web search, such as the Duet stocks channel. This command can authorize API access and fetch live data, so it is not a routine code-verification command.

The model's reply is a proposal. The owner places any trade manually in E*TRADE. Keep credentials and private portfolio output out of commits.

For code changes, use the existing environment to run `ruff check .` and `python -m unittest discover -s tests -v`. Do not run the live daily workflow merely to verify documentation.
