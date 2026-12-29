# Changelog

Changes that affect how you run the briefing, newest first. Pull request numbers link the details.

## 2026-12-29: Research one stock

- A new Claude skill, `stock-research`, answers a question such as "I'm interested in buying SpaceX" with a short Buy, Wait, or Pass report. See [Research one stock](README.md#research-one-stock).
- `python bx_check.py TICKER` runs the Band + BX check for any ticker without an E\*TRADE login. The daily packet is unchanged.

## 2026-12-27: Key metrics in the research notes

- The channel instructions show the `key_metrics` of each `research` record in `portfolio_context.json`. Before, the build ignored that field. If you use it, run `.\daily.cmd --instructions` and paste the result into your channel.

## 2026-12-27: Unused code removed

- `get_portfolio.py` no longer adds a block of JSON to the end of its dump.
- The policy key `st_gain_flag_dollars` and the sleeves `crypto` and `payments` are gone, because nothing read them. A policy file that still has them loads.
- The build no longer reads old `daily_briefing_prompt_*.md` files. It compares only with `briefings/weights_*.json`.
- The build no longer writes `weights_latest.json` and `observations_latest.json`. You can delete the old copies.

## 2026-12-27: Fixes from the code audit

- A packet built with `--allow-partial` starts with an INCOMPLETE DATA warning that names the accounts that failed. It no longer saves a snapshot or alert dates, so the next packet doesn't report the missing account's holdings as new.
- When the clipboard copy fails, `.\daily.cmd` says so and names the file to copy from. Before, it said the packet was on your clipboard.
- The cheapest-shares line names each ticker when an alert covers several, such as the sleeve ceiling.
- A second position change on a later day is `NEW`. Before, a repeat of the same kind of change was marked `ongoing`. A change in one of two rows for the same symbol is no longer missed.
- A `portfolio_context.json` that isn't valid JSON stops the build with a message. Before, the build went on without your watchlist and accepted names. A file saved with a byte order mark now loads.
- The December harvest total counts a small loss lot bought on the same day as a lot that has its own alert.
- When E\*TRADE leaves out a lot's gain, the build works it out from the value and the cost, or shows `gain unknown`. Before, it showed `≈ $0`.

## 2026-12-27: Earnings dates, insider buying, and SEC results

- A new section, Earnings in the next 14 days, lists the holdings and watchlist names that report soon. The dates come from the E\*TRADE quote request the build already makes.
- Watchlist names in a buy zone can show the revenue and margins from their latest annual report, usually three years, plus the latest quarter. They show once per stay in the zone. This is off until you set `SEC_CONTACT_EMAIL` in `.env`. See [Add revenue and margin history](README.md#add-revenue-and-margin-history).
- The channel instructions ask for recent open-market insider purchases on buy-zone names, as context only. The model gives a buy-zone name the full check once, then mentions it only when news changes its view. They also explain the two additions above. Run `.\daily.cmd --instructions` and paste the result into your channel.

## 2026-12-24: AI-cycle ideas carry a warning

- The channel instructions no longer drop an AI-cycle idea when the direct AI/semi sleeve is at its no-add level. The model gives a good idea anyway, with the AI weights from the packet and any limit it would go past. The limits themselves are the same. Run `.\daily.cmd --instructions` and paste the result into your channel.

## 2026-12-24: ANT and BE count as AI-cycle names

- The `broad_ai_cycle` sleeve in `portfolio_policy.json` now includes ANT and BE. The packet's broad AI-cycle weight and `AI-cycle` tag, and the channel instructions, cover both. The direct AI/semi sleeve and its limits are the same as before. Run `.\daily.cmd --instructions` and paste the result into your channel.

## 2026-12-24: Accept a name above the soft limit

- A new `accept_above_soft_limit` list in `portfolio_context.json` names the tickers you choose to hold above the soft limit. The packet drops their daily soft-limit line. The hard cap still raises an alert.
- The channel instructions explain the Band + BX check, and say that `SETUP` isn't a buy signal. They also say that a rule for one name in your preferences wins over the limits for that name only. Run `.\daily.cmd --instructions` and paste the result into your channel.
- A new `RECOVERY` no longer ends early on a same-day rebuild when another name's close is posted first.

## 2026-12-24: Band + BX statuses hide less

- A holding with a red daily band shows `WATCH` or a breakdown, never `OK`.
- `RECOVERY` lasts one close, then the normal status returns. Before, it stayed until the weekly band was no longer red and hid `WATCH` and `HEALTHY DIP`.
- While the weekly band is red, the `Trend` column and the next trigger of a `SETUP` or `WAIT` grade say `weekly band red`. The grades are the same as before.
- A confirmed breakdown says "Falling knife" only when the daily band is red too.
- After 16:00 ET, an E\*TRADE price no longer counts as the completed close when Yahoo hasn't posted it. The name stays `intraday`, and the section warns that the close is missing.
- A name with no band color yet no longer shows `BREAKDOWN CONFIRMED`.

## 2026-12-24: Act today holds only what needs an answer

- Breakdown and recovery lines moved from Act today to a new section, Breakdowns and recoveries (info only).
- A big-move alert adds today's change from the prior close, because the main figure compares with the last packet. It's left out when the quote isn't from today.
- The December harvest countdown counts trading days left after today, not calendar days. The last-3-days `NEW` mark uses the same count.
- The Band + BX section warns when the last completed close is missing, and names each holding or watchlist name affected. Before, today's intraday bar hid the gap. Statuses are set as before.
- The channel instructions explain the first three. Run `.\daily.cmd --instructions` and paste the result into your channel.

## 2026-12-23: Cash held as a margin credit is counted

- When E\*TRADE reports part of an account's cash as a positive `marginBalance`, the build counts it as cash. Before, it ignored that amount and stopped with "positions do not reconcile with account total".

## 2026-12-22: A blank verification code no longer ends the run

- If you press Enter before pasting the E\*TRADE verification code, `.\daily.cmd` asks for the code again. Before, it stopped and you had to authorize with a new link. Press Ctrl+C to cancel.

## 2026-12-21: Band + BX uses today's price and flags breakdowns

- During the session, the check grades each name on the E\*TRADE last price instead of the prior close. Color changes from that price are marked provisional and aren't saved.
- Exit rows appear only for lots you tag in `setup_lots.json`. Other holdings with a red band show "Trend red (info only, not a sell signal)".
- Each holding gets a status, from HEALTHY DIP to BREAKDOWN CONFIRMED, with its breakdown line. A breakdown or a recovery adds an information-only line to Act today. After the first day, holdings with the same status share one line.
- A name that is too new to read gets one line and no grade.

## 2026-12-21: Lot deadlines stay visible

- A lot alert is marked `NEW` in every packet during its last 3 days, with the days left. Before, it changed to `ongoing` after its first day, and the instructions tell the model to skip an ongoing alert that hasn't changed. This covers lots that turn long-term soon and the December harvest window.
- The channel instructions now explain the days-left mark. Run `.\daily.cmd --instructions` and paste the result into your channel.

## 2026-12-21: Band + BX pullback check

- The packet ends with a new section that grades every holding and `watchlist` name as SETUP, WAIT, SKIP or NO SETUP, with the next trigger, exit levels for holdings, and the flips since the last run. The band and BX are estimates of the THT indicators, so confirm on the THT chart.
- Daily history comes from Yahoo Finance's public endpoints, because E\*TRADE's API has none. It needs no account or key. The build sends Yahoo your ticker symbols, and nothing else about your portfolio.

## 2026-12-19: Stock-plan refresh skill removed

- The `refresh-stock-plan` skill is gone. The stock-plan lots change only when you sell, so tell Claude about a sale and it updates `docs/manual-stock-plan-holdings.md`.

## 2026-12-19: Prices from E*TRADE instead of Tiingo

The packet's price context now comes from E*TRADE's read-only quote API, which the build already used for the SNPS quote. You no longer need a `TIINGO_API_KEY`.

### Changed

- The holdings table shows the day's change and the distance from the 52-week high. It no longer shows the 200-day average or RSI.
- The Market section shows the last price, the day's change, and the distance from the 52-week high for SPY, QQQ, and SMH. A failed quote request gives one `Quotes unavailable` line, and the build continues.
- A watchlist name is in the buy zone when it is at least `buy_zone.min_drop_from_high_pct` below its 52-week high. The line adds the 52-week low and the P/E.

### Removed

- Tiingo, `TIINGO_API_KEY`, and the `briefings/prices/` cache. You can delete that folder.
- The `stretched` alert and the `trim_rules.stretch` policy key.
- The policy keys `buy_zone.require_below_sma200` and `buy_zone.rsi_oversold`. A policy file that still has them loads, and the build ignores them.

## 2026-12-19: Daily packet for the Duet stocks channel

The daily routine is now: run `.\daily.cmd`, paste the packet into your Duet stocks channel, and read the reply there. The script decides what needs attention, and the model researches only that.

### Added

- `.\daily.cmd --instructions` copies the standing channel instructions: the role, your limits, the tax and wash-sale rules, the reply format, and your owner profile. It needs no E\*TRADE login. (#14)
- `.\daily.cmd --full` copies the instructions and the daily packet together, for a new channel or when the model drifts. (#14)
- Alerts in the packet's Act today section: hard cap, sleeve ceiling, stretched winner, big move, drawdown step, position change, a loss or gain lot that turns long-term soon, and the December harvest window. Each alert is marked `NEW` or `ongoing since <date>`. (#14)
- `owner_profile.preferences` in `portfolio_context.json` for standing rules the instructions carry to the model. (#14)
- A watchlist in `portfolio_context.json`. The packet lists watchlist names that fall into the buy zone set by `buy_zone` in `portfolio_policy.json`. (#15)
- Policy keys `lt_soon_days`, `big_move_pct`, `drawdown_steps_pct`, and `buy_zone`. (#14, #15)
- The `refresh-stock-plan` skill for Claude Code, which reads the Synopsys stock-plan lots from your logged-in E\*TRADE page. (#16)

### Changed

- `daily.cmd` builds the packet, copies it, and exits. It no longer waits for a reply. (#13)
- The packet is data only, about a fifth of the old prompt's size. (#14)
- `harvest_loss_dollars` is now -1000, so a small loss never raises an alert. (#14)
- A single name between the soft limit and the hard cap is an ongoing line, not a required review. (#14)

### Removed

- The reply import: `reply.cmd`, `import_response.py`, the vault notes, proposal tracking, the Actions JSON block, and the briefing ID. (#13)
- The focus and monitor lists, the decision history in the prompt, the $10k example table, and the constraint math. (#14)
- Policy keys `max_focus_names`, `marginal_examples`, `material_loss_dollars`, `material_loss_pct`, `analyze_weight_floor_pct`, and the `trim_rules` keys `repeat_days`, `sleeve_breach_enforce_days`, and `rebalance_target_pct`. (#14)

The tag `before-duet-pivot` marks the code before these changes.

## 2026-12-19: Share classes count together

- The single-name limits add the share classes of one company, such as GOOG and GOOGL. (#12)

## 2026-11-12: Executed proposals

- Each build marked earlier proposals as executed from E\*TRADE transactions or position changes. Removed on 2026-12-19. (#11)

## 2026-11-05: Concentration rules and technicals

- Tiingo end-of-day technicals, stretched-winner reviews, binding sleeve and hard-cap limits, and a market regime from the model. (#9)
- The importer rejected malformed replies, and the briefing ID covered the rules a reply was checked against. (#10)

## 2026-11-02: One-window daily.cmd

- `daily.cmd` authorized, built the prompt, and imported the copied reply in one window. The offline build was removed. (#6, #7, #8)

## 2026-10-27: Reply import and the vault

- `reply.cmd` imported replies and saved each one to the Obsidian vault. The focus list got a size cap. (#5)

## 2026-10-21: Audit fixes and the stock-plan supplement

- Fixes from the daily-briefing audit, and the manual Synopsys stock-plan supplement. (#4)

## 2026-10-02: Reply contract

- The prompt asked for an Actions JSON block, and a validator checked each reply against the account data. (#1, #2, #3)

## 2026-09-27: Research-first prompt

- The prompt was rewritten around web research and one focus list.
