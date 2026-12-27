# Plan

## Goal

Turn the daily prompt into a short signal packet that the owner pastes into a private Duet stocks channel. The reply tells the owner what to do today, what changed on each holding, and where to put cash. The owner reads the reply in Duet and places any trade in E*TRADE.

## Why

The daily prompt is about 32 KB, and the replies are information dumps. The causes:

- The decision-history table repeats the same KEEP rows for weeks.
- The focus list is crowded with small taxable-loss reviews, some worth only a few hundred dollars.
- Technicals were off, so the stretched review never fired.
- The model writes a KEEP row for every focus name, every day.
- The JSON contract and rule-response rules take up about a third of the prompt.
- The hard-cap text tells the model to cut a name the owner has chosen to hold above the soft limit.
- Usage is irregular, so a heavy daily ritual doesn't fit.

The script does the arithmetic and decides what deserves attention. The Duet model researches and judges only that. The channel keeps the history, so the prompt no longer carries it.

## Owner decisions (2026-12-19)

- **Signals wanted:** act-today alerts, news on holdings, where to put cash, a risk and regime check, and new trade ideas: good companies that have fallen into value buy zones.
- **Data:** keep the E*TRADE API. The Synopsys stock-plan lots, which the API doesn't return, stay in the manual file.
- **Destination:** the owner's private Duet stocks channel, with web search on. Full dollar amounts are fine there.
- **Reply loop:** dropped. No JSON block, no import, and no validator.
- **Soft breaches:** a single name between the soft limit and the hard cap is an ongoing one-line note, not an alert. The owner sets any tolerance in the private `portfolio_context.json`, never in a tracked file.

## Items

### 0. Owner: turn on technicals (dropped)

Dropped on owner decision, 2026-12-19. Price context now comes from E*TRADE's quote API. The packet shows last price, day change, distance from the 52-week high, and P/E. It has no moving averages, RSI, or stretched alerts.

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
1. **Act today.** Alerts marked `NEW` or `ongoing since <date>`, with first-seen dates in `briefings/alert_state.json`. Alert kinds: a taxable loss lot above the harvest threshold that turns long-term soon (or, in December, any such loss before the 12-31 cutoff); a gain lot that turns long-term soon; a single name at or above the hard cap, or the direct AI/semi sleeve above its ceiling; a big move since the last packet; a new drawdown step; and a detected position change. Each alert that might lead to a sale lists the cheapest shares to sell, with tax per dollar.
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

`portfolio_context.json` gains `watchlist`, a list of tickers with an optional note, and the example file shows placeholder tickers. `portfolio_policy.json` gains a `buy_zone` threshold: the distance below the 52-week high. `market_data.fetch_quotes` fetches the watchlist symbols too. The packet lists only names in the zone.

Done when:
- Tests cover in-zone, out-of-zone, missing data, and an empty watchlist.
- A held name on the watchlist isn't listed twice.

### 4. Stock-plan refresh with Claude in Chrome (dropped)

Dropped on owner decision, 2026-12-19. Every stock-plan share is vested and no new purchases come in, so the lots change only when the owner sells. The owner reports a sale, and `docs/manual-stock-plan-holdings.md` is edited then. PR #16 added a `refresh-stock-plan` skill, and a later change removed it.

### 5. Docs (with each PR)

Each PR updates the README, `AGENTS.md`, and this file for what it changes.

Done when:
- For PR 1, no doc mentions the reply launcher, the import, or the JSON contract.
- Each later PR documents its new flags, files, and policy keys.

### 6. Band + BX pullback check (owner request, 2026-12-21)

Reverses the "no moving averages, RSI" part of item 0 for one section only. `band_bx.py` grades each holding and watchlist name from completed daily closes. `price_history.py` reads the history from Yahoo Finance without a key.

Done when:
- Tests cover the hysteresis flip, the "too new to read" case, each grade, and flips across runs.
- A history failure gives one line, and the build doesn't fail.
- Existing sections are unchanged.
- One live `.\daily.cmd` run shows the section for every holding.

### 7. Lot deadlines stay visible (scope audit, 2026-12-21)

A lot alert turned `ongoing` after one day, so the model could skip it just before its deadline.

Done when:
- A test shows that an old lot alert with 3 or fewer days left is `NEW`, and one with 4 days left is `ongoing`.

### 8. Band + BX on today's price, with breakdown statuses (owner request, 2026-12-21)

Replaces item 6's "completed daily closes" for grading. Completed closes still set the saved colors.

Done when:
- An intraday price is today's bar, and a color it changes is marked provisional and isn't saved.
- Only lots tagged in `setup_lots.json` get exit rows.
- A name that is too new to read gets one line.
- Each holding has one status, and a new breakdown or recovery is `NEW` in Act today for one day. After that, holdings share one ongoing line per status.
- One live `.\daily.cmd` run shows the section.

### 9. Act today holds only what needs an answer (packet feedback, 2026-12-24)

Moves item 8's breakdown and recovery lines out of Act today.

Done when:
- Breakdown and recovery lines appear only in their own info-only section, which is left out when empty.
- A big-move alert also gives the change from the prior close, when the quote is from today.
- The year-end countdown skips weekends and holidays, and the alert stops after the last trading day.

### 10. Band + BX statuses hide less (outside review, 2026-12-24)

Done when:
- A red daily band is never `OK`, and `RECOVERY` lasts one close.
- A red weekly band is named in the `Trend` column and beside a `SETUP` or `WAIT` grade, without changing the grade.
- Only an official close sets a status, and a name with no band color is never in a breakdown.

### 11. Accept a name above the soft limit (owner request, 2026-12-24)

Done when:
- A name in the private `accept_above_soft_limit` list has no soft-limit line in the packet, and still raises the hard-cap alert.
- The instructions explain the Band + BX check and settle a clash between a limit and a preference.
- One name's newer close doesn't end another name's `RECOVERY`.

### 12. Earnings dates, insider buying, and SEC results (owner request, 2026-12-27)

Done when:
- The packet lists holdings and watchlist names that report within 14 days, from E*TRADE quotes.
- The instructions ask for open-market insider purchases on buy-zone names, as context only.
- A buy-zone name shows its revenue and margin history once per stay in the zone when `SEC_CONTACT_EMAIL` is set. Without it, the build makes no SEC request.
- One live `.\daily.cmd` run shows the earnings dates and one SEC history.

### Nice later

- Backtest the Band + BX rules before changing a width, a threshold, or the BX formula, or letting a red weekly band block `SETUP`.
- Wash-sale windows from recent loss sales, read from the transactions API, so ideas never suggest buying back inside 30 days. The old parser is in git history.
- Remove the dead helpers: `tax_bucket_label()`, `format_taxable_cost_table()`, and `portfolio_policy.POLICY`.
- Declare `requests` as a dependency, and keep the dependency list in `pyproject.toml` only.
- Delete the stale local branches and `Etrade-feat-trim-rules.bundle`.

## Status

- 2026-12-19: PR 1 built on `feat/duet-packet-1-drop-import`. The reply loop is removed.
- 2026-12-19: Item 2 built on `feat/duet-packet-2-alerts`. `alerts.py`, the two templates, `--instructions` and `--full`, and the new policy keys (`lt_soon_days`, `big_move_pct`, `drawdown_steps_pct`; `harvest_loss_dollars` is now -1000) are in. The focus and monitor lists, the `$10k` table, and `templates/briefing_prompt.md` are gone. Item 4 is open.
- 2026-12-19: Item 3 built on `feat/duet-packet-3-watchlist`. `watchlist.py`, the `watchlist` list in `portfolio_context.json`, the `buy_zone` policy key, and the packet section are in, with first-seen dates under `buy_zone:<TICKER>` in `alert_state.json`.
- 2026-12-19: Item 4's skill is in PR #16, which is independent of the stack. Its live refresh is still to do.
- 2026-12-19: Merged #13, #14 and #15 into `master`. The first live check passed: the reply opened with a bottom line, answered all 11 NEW alerts, and put quiet holdings on one line. It ran about 400 words, which is fine for a first run where every alert is NEW. Duet kept the channel's earlier conversation in context.
- 2026-12-19: Item 0 dropped. Prices and 52-week data now come from E*TRADE quotes (`market_data.py`). The stretched alert, `trim_rules.stretch`, and the `buy_zone` SMA and RSI keys are removed.
- 2026-12-19: README leads with the daily steps, and `CHANGELOG.md` records the pivot.
- 2026-12-19: Item 4 dropped and the `refresh-stock-plan` skill removed.
- 2026-12-21: Item 8 built on `feat/band-bx-status`. The section ran on real history after the close. The live `.\daily.cmd` run is open, because the E*TRADE token had expired.
- The repo is public. Keep portfolio values, weights, and dollar amounts out of this file, commits, and PR text.

## Next

- Owner: run `.\daily.cmd` during market hours and check the `intraday` labels in the Band + BX section.
- Owner: paste the updated instructions (`.\daily.cmd --instructions`) into the Duet channel.
- Owner: run `.\daily.cmd` once and compare a few Band + BX rows with the THT chart.
- Owner: add a `watchlist` to `portfolio_context.json`.
- Owner: on the next day, paste a plain `.\daily.cmd` packet and check that Duet still follows the instructions.

## Open decisions

- Whether Duet keeps the standing instructions across days. If a plain packet loses the reply format, make `--full` the default.
- The tax rates in the policy file are fixed estimates, not verified tax figures.
