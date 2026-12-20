# Plan

## Goal

Turn the daily prompt into a short signal packet that the owner pastes into a private Duet stocks channel. The reply tells the owner what to do today, what changed on each holding, and where to put cash. The owner reads the reply in Duet and places any trade in E*TRADE.

## Why

The daily prompt is about 32 KB, and the replies are information dumps. The causes:

- The decision-history table repeats the same KEEP rows for weeks.
- The focus list is crowded with small taxable-loss reviews, some worth only a few hundred dollars.
- Technicals are off because `TIINGO_API_KEY` isn't set, so the STRETCHED review never fires.
- The model writes a KEEP row for every focus name, every day.
- The JSON contract and rule-response rules take up about a third of the prompt.
- The hard-cap text tells the model to cut a name the owner has chosen to hold above the soft limit.
- Usage is irregular, so a heavy daily ritual doesn't fit.

The script does the arithmetic and decides what deserves attention. The Duet model researches and judges only that. The channel keeps the history, so the prompt no longer carries it.

## Owner decisions (2026-12-19)

- **Signals wanted:** act-today alerts, news on holdings, where to put cash, a risk and regime check, and new trade ideas: good companies that have fallen into value buy zones.
- **Data:** keep the E*TRADE API. Use Claude in Chrome only to refresh the Synopsys stock-plan lots, which the API doesn't return.
- **Destination:** the owner's private Duet stocks channel, with web search on. Full dollar amounts are fine there.
- **Reply loop:** dropped. No JSON block, no import, and no validator.
- **Soft breaches:** a single name between the soft limit and the hard cap is an ongoing one-line note, not an alert. The owner sets any tolerance in the private `portfolio_context.json`, never in a tracked file.

## Items

### 0. Owner: turn on technicals (blocks items 2 and 3)

Add a free Tiingo key as `TIINGO_API_KEY` in `.env`. Check Tiingo's free-tier request limits first. Holdings, the three market ETFs, and the watchlist together cost one request per symbol per day.

Done when:
- A live build shows technicals instead of "Technicals missing".

### 1. Drop the reply loop (PR 1)

Remove the importer, the reply launcher, the vault notes, and the execution tracking, with their tests. `daily_briefing.py` keeps authorization and the build, then prints a paste hint. The build drops the briefing ID, the sidecar files, the frozen portfolio copy, the candidate-refresh state, the decision-history text, and the reply contract. Rule triggers become plain items that the model answers in prose, and reviews fire whenever their condition holds.

Done when:
- `ruff check .` and the tests pass.
- `.\daily.cmd` builds and copies the prompt without waiting for a reply.
- No code or doc names a deleted module.

### 2. Standing instructions and the daily packet (PR 2)

Replace `templates/briefing_prompt.md` with two templates:
- `templates/channel_instructions.md`, printed by `.\daily.cmd --instructions`. The owner pastes it once into the channel. It holds the role, the owner profile, the policy limits, the tax and wash-sale rules, and the reply format.
- `templates/daily_packet.md`, copied by `.\daily.cmd`. It holds data only and stays under about 6 KB. `.\daily.cmd --full` prepends the instructions.

Packet sections, with empty ones omitted:
1. **Act today.** Alerts marked `NEW` or `ongoing since <date>`, with first-seen dates in `briefings/alert_state.json`. Alert kinds: a taxable loss lot above the harvest threshold that turns long-term soon (or, in December, any such loss before the 12-31 cutoff); a gain lot that turns long-term soon; a single name at or above the hard cap, or the direct AI/semi sleeve above its ceiling; a stretched winner; a big move since the last packet; a new drawdown step; and a detected position change. Each alert that might lead to a sale lists the cheapest shares to sell, with tax per dollar.
2. **Ongoing.** One line per unchanged condition, including soft breaches.
3. **Holdings.** One compact table: ticker, weight, value, P/L, where it's held, taxable gain by term, and technicals.
4. **Cash to deploy.** Cash equivalents in each account.
5. **Watchlist in a buy zone.** Names that cross the buy-zone thresholds.
6. **Market.** SPY, QQQ, and SMH technicals, plus the drawdown from the tracked peak.

New code: `alerts.py` and new `portfolio_policy.json` keys (`lt_soon_days`, `big_move_pct`, `drawdown_steps_pct`). Raise or retire `harvest_loss_dollars` so a small loss is never an alert.

Done when:
- Tests cover each alert firing and not firing, NEW versus ongoing, a soft breach shown as ongoing, and the December harvest window.
- A fixture-based build produces a packet under 8,000 characters with no JSON contract or decision history.
- Missing technicals produce one line, and the build doesn't fail.

### 3. Watchlist buy zones (PR 3)

`portfolio_context.json` gains `watchlist`, a list of tickers with an optional note, and the example file shows placeholder tickers. `portfolio_policy.json` gains `buy_zone` thresholds: distance from the 52-week high, distance below the 200-day average, and an RSI floor. `market_data.load_technicals` fetches the watchlist symbols too. The packet lists only names in the zone.

Done when:
- Tests cover in-zone, out-of-zone, missing data, and an empty watchlist.
- A held name on the watchlist isn't listed twice.

### 4. Stock-plan refresh with Claude in Chrome (PR 4)

Add a project skill, `.claude/skills/refresh-stock-plan/SKILL.md`, run on demand after a vest or an ESPP purchase. The owner logs in to E*TRADE in Chrome. Claude reads only the lots (date, type, shares, and basis) from the stock-plan page, shows the diff against `docs/manual-stock-plan-holdings.md`, and writes the file after the owner confirms. Claude never clicks Sell, Transfer, or Exercise and never enters credentials.

Done when:
- One real refresh matches the E*TRADE page.
- The next build shows the updated lots.

### 5. Docs (with each PR)

Each PR updates the README, `AGENTS.md`, and this file for what it changes.

Done when:
- For PR 1, no doc mentions the reply launcher, the import, or the JSON contract.
- Each later PR documents its new flags, files, and policy keys.

### Nice later

- Wash-sale windows from recent loss sales, read from the transactions API, so ideas never suggest buying back inside 30 days. The old parser is in git history.
- Pull earnings dates from a data source instead of model research.
- Remove the dead helpers: `tax_bucket_label()`, `format_taxable_cost_table()`, and `portfolio_policy.POLICY`.
- Declare `requests` as a dependency, and keep the dependency list in `pyproject.toml` only.
- Delete the stale local branches and `Etrade-feat-trim-rules.bundle`.

## Status

- 2026-12-19: PR 1 built on `feat/duet-packet-1-drop-import`. The reply loop is removed.
- 2026-12-19: Item 2 built on `feat/duet-packet-2-alerts`. `alerts.py`, the two templates, `--instructions` and `--full`, and the new policy keys (`lt_soon_days`, `big_move_pct`, `drawdown_steps_pct`; `harvest_loss_dollars` is now -1000) are in. The focus and monitor lists, the `$10k` table, and `templates/briefing_prompt.md` are gone. Items 0 and 4 are open.
- 2026-12-19: Item 3 built on `feat/duet-packet-3-watchlist`. `watchlist.py`, the `watchlist` list in `portfolio_context.json`, the `buy_zone` policy key, and the packet section are in, with first-seen dates under `buy_zone:<TICKER>` in `alert_state.json`.
- 2026-12-19: Item 4's skill is in PR #16, which is independent of the stack. Its live refresh is still to do.
- Open PRs: #13 (item 1), stacked #14 (item 2) and stacked #15 (item 3). Squash-merge them in that order, each without `--delete-branch`. Then retarget the next PR to `master` and run `git rebase --onto origin/master <old-base> <branch>`.
- The repo is public. Keep portfolio values, weights, and dollar amounts out of this file, commits, and PR text.

## Next

- Owner: add `TIINGO_API_KEY` to `.env` (item 0). Without it, the stretched-winner alerts, the market lines and the buy zones stay empty.
- Owner: add a `watchlist` to `portfolio_context.json`.
- Owner: run the first live check below, then merge the stack.
- With the owner logged in to E*TRADE in Chrome: run `refresh-stock-plan` once and record the menu path in its Gotchas.

## Open decisions

- Whether Duet keeps the standing instructions between messages. If it doesn't, make `--full` the default. Settle this on the first live check.
- The first live check (the owner runs it, not Claude): `.\daily.cmd --instructions`, paste into the channel, then `.\daily.cmd` and paste the packet. It passes when the reply starts with a bottom line, skips quiet names, stays under about 300 words on a routine day, and answers every NEW alert.
- The tax rates in the policy file are fixed estimates, not verified tax figures.
