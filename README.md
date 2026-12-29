# E*TRADE daily portfolio briefing

This project pulls your live E\*TRADE positions from every active account and builds a short daily packet for a language model. The script does the arithmetic and decides what needs attention. You paste the packet into your private Duet stocks channel, where a model with web search researches only that and replies. You paste standing instructions into the channel once.

The project is read-only. It never places, previews, or cancels orders. You place any trade yourself in E\*TRADE.

The packet carries E\*TRADE's cost and P/L data, and marks taxable lots ST (held one year or less) or LT (held more than one year). IRA and Roth accounts show P/L, but the packet doesn't treat their sales as capital-gains events. It also computes two concentration weights: the direct AI and semiconductor sleeve, and the broader AI-cycle sleeve.

## Daily workflow

Before the first run, finish [Set up once](#set-up-once).

1. Open the project folder in File Explorer, for example `C:\TestCode\Etrade`.
2. Open PowerShell in the folder: type `powershell` in the File Explorer address bar and press Enter.
3. Build today's packet:

   ```powershell
   .\daily.cmd
   ```

4. If the window shows an E\*TRADE authorization link, open the link, log in, and authorize the app. Then paste the verification code into the window and press Enter. You do this once a day, because the tokens expire at midnight US Eastern.
5. Wait for the line `The packet is on your clipboard.`
6. Paste the packet into your Duet stocks channel and send it.
7. Read the reply in Duet. Place any trade yourself in E\*TRADE. The reply is a proposal, not an approved trade.

You can also double-click `daily.cmd` in File Explorer. The window closes when the run ends, so run it from PowerShell when you need to read an error.

### Start a new Duet channel

The daily packet holds only data. The standing instructions tell the model what to do with it, and you paste them into a channel once.

- For the first message in a new channel, run `.\daily.cmd --full` instead of `.\daily.cmd`. It copies the instructions, a `---` line, and the packet.
- To copy only the instructions, run `.\daily.cmd --instructions`. It needs no E\*TRADE login. Use it to pin the instructions to the channel, if Duet lets you.
- Copy the instructions again after you change `portfolio_policy.json` or `portfolio_context.json`, or after you pull an update. If the replies stop following the reply format, paste with `--full` again.

## Set up once

1. Create a virtual environment and install the dependencies. `daily.cmd` expects the environment at `.venv`.

   ```powershell
   cd path\to\etrade-briefings
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. Copy the secrets template:

   ```powershell
   copy .env.example .env
   ```

3. Add your E\*TRADE app keys to `.env`. Set `ETRADE_DEV=true` for the sandbox or `ETRADE_DEV=false` for production, and use the matching keys.

   ```env
   ETRADE_CONSUMER_KEY=...
   ETRADE_CONSUMER_SECRET=...
   ETRADE_DEV=false
   ```

4. Optional: copy `portfolio_context.example.json` to `portfolio_context.json` and fill in your owner profile, preferences, and watchlist. See [Keep your profile and research between days](#keep-your-profile-and-research-between-days).

5. Create your Duet stocks channel, run `.\daily.cmd --full`, and paste the result as the channel's first message. See [Start a new Duet channel](#start-a-new-duet-channel).

The scripts pull every active account by default. To pull one account only, set `ETRADE_ACCOUNT_ID_KEY` in `.env`.

## What the packet contains

The packet is data only. A section with nothing in it is left out, except Act today, Holdings, Cash to deploy, and Market. Watchlist in a buy zone appears only when a watchlist name is in the zone or has no price data.

| Section | Content |
|---------|---------|
| Header | Date, a note on which earlier packet it compares with, and one totals line: E\*TRADE total, cash, direct AI/semi weight and status, broad AI-cycle weight, top-5 weight. |
| Act today | Alerts the script computed. Each is marked `NEW` or `ongoing since <date>`. A lot alert with 3 or fewer days left is marked `NEW` again, with the days left. A new alert that might lead to a sale adds one line with the first three lots or accounts to sell, with tax as a share of proceeds. The line names each ticker when the alert covers more than one. |
| Ongoing | Conditions you already know about: a single name above the soft limit, or the direct sleeve above its no-add level. |
| Breakdowns and recoveries (info only) | Holdings whose Band + BX status is a breakdown or a recovery. A change is `NEW` for one day, then holdings with the same status share one `ongoing` line. |
| Holdings | One table: weight, value, P/L, where it's held, taxable gain by term, the day's price change, and distance from the 52-week high. A dash means the quote is missing or more than four days old. `gain unknown` means E\*TRADE gave neither the gain nor the cost. |
| Lots behind today's alerts | The taxable lot table, only for names with a sale-candidate or lot alert. |
| Cash to deploy | `CASH` and cash equivalents in each funded account. |
| Watchlist in a buy zone | Watchlist names in the buy zone, with their 52-week high and low and the P/E. See [Watch for buy zones](#watch-for-buy-zones). |
| Earnings in the next 14 days | Holdings and watchlist names that report soon, from E\*TRADE. The dates can be estimates. One line says so when E\*TRADE returns no dates at all. |
| Market | SPY, QQQ, and SMH: last price, the day's change, and distance from the 52-week high. Then the portfolio drawdown from its tracked peak. If a quote request fails, one `Quotes unavailable` line gives the reason. |
| Stock plan | A short Synopsys supplement. The lot table appears only when SNPS has an alert. |
| Band + BX pullback check | A pullback grade for each holding and watchlist name, and a dip or breakdown status for each holding. See [Read the Band + BX check](#read-the-band--bx-check). |

Prices come from E\*TRADE's read-only market quote API, in one request batch per 25 symbols on each live build. The packet uses these quote fields: `lastTrade`, `changeClosePercentage`, `high52`, `low52`, `week52HiDate`, `pe`, and `nextEarningDate`. A `pe` of 0, which ETFs report, counts as missing. The build fetches your holdings, SPY, QQQ, SMH, and the watchlist. It writes no price cache. The Band + BX check adds daily history from Yahoo Finance.

Alert kinds:

| Kind | Fires when |
|------|-----------|
| `loss_lt_soon` | A taxable loss lot at or below `harvest_loss_dollars` turns long-term within `lt_soon_days`. |
| `year_end_harvest` | In December, an account's loss lots in one name sum to `harvest_loss_dollars` or less. Lots already in a `loss_lt_soon` alert are left out. The countdown is in trading days after today. |
| `gain_lt_soon` | A taxable gain lot of at least `lt_gain_flag_dollars` turns long-term within `lt_soon_days`. The alert says when to sell and the estimated tax saving. |
| `hard_cap` | A company, with its share classes added together, is at or above `trim_rules.single_name_hard_cap_pct`. Cash and the `broad_index` sleeve are exempt. |
| `sleeve_ceiling` | The direct AI/semi sleeve is at or above `cluster_soft_cap_pct`. |
| `big_move` | A holding moved `big_move_pct` or more since the prior snapshot. The alert also gives today's change from the prior close. |
| `drawdown` | The portfolio is down from its tracked peak past a step in `drawdown_steps_pct`. Only the deepest crossed step shows. |
| `position_change` | A quantity or lot changed since the prior snapshot. The data can't tell a trade from a transfer or a split. |

Positions and names under `analyze_market_value_floor` don't raise `big_move` or `position_change` alerts.

`briefings/alert_state.json` records when each alert was first seen. A build reads the file. Only a live build writes it, so tests don't. An alert whose first-seen date is today stays `NEW` on a same-day rebuild. In the last 3 days before their deadline, `loss_lt_soon`, `gain_lt_soon`, and `year_end_harvest` alerts are `NEW` in every packet. A key that no longer applies is dropped.

## Authorize again after token expiry

Authorization saves the access token pair and `ETRADE_AUTH_DATE` to `.env` without printing the token values. Later runs on the same US Eastern day skip the login.

E\*TRADE access tokens expire at midnight US Eastern. If E\*TRADE rejects tokens dated today, authorize again and rerun the launcher:

```powershell
.\.venv\Scripts\python.exe etrade_auth.py
.\daily.cmd
```

If authorization or the build fails, the launcher stops. A failed run leaves the clipboard unchanged, so don't send its existing contents as a new packet. If only the copy fails, the message names the file to copy from.

## Troubleshooting

- **You need to inspect the raw positions.** With valid tokens, `python get_portfolio.py` saves a per-account dump to `briefings/portfolio_YYYY-MM-DD.txt` and copies it to the clipboard. Don't paste it into the model.

The `python` commands in this README assume you activated `.venv`. The `.cmd` launcher selects that environment itself.

## Get updates

The default branch is `master`.

```powershell
git pull origin master
```

After you pull, read [CHANGELOG.md](CHANGELOG.md) for what changed. Then run `.\daily.cmd --instructions` and paste the result into the channel, so it carries the current wording.

## What each command writes

| Command | Output |
|---------|--------|
| `daily.cmd --instructions` | Runs `build_briefing_prompt.py --instructions`. Writes `prompts/channel_instructions.md` and copies it. |
| `daily.cmd` | Saves refreshed tokens to `.env` when needed, then runs `build_briefing_prompt.py` and copies the packet. |
| `daily.cmd --full` | Same as `daily.cmd`, but copies the instructions, a `---` line, and the packet. Also writes `prompts/channel_instructions.md`. |
| `build_briefing_prompt.py` | Writes `prompts/daily_packet_<date>.md` and `daily_packet_latest.md`, `briefings/weights_*.json` (prices and weights), `briefings/observations_*.json` (quantities and lots), `briefings/portfolio_<date>.txt` and `portfolio_latest.txt` (the per-account dump), `briefings/alert_state.json` (alert and buy-zone first-seen dates), and `prompts/band_bx_state.json` (Band + BX colors, statuses, and sector names). |
| `get_portfolio.py` | Full per-account dump with cost, P/L, and ST or LT status, to the clipboard and `briefings/portfolio_YYYY-MM-DD.txt`. For diagnostics. Don't paste it into the model. |

The packet compares against the most recent earlier calendar day, not an earlier run on the same day. It needs a previous `briefings/weights_*.json`. Without one, the header says "First packet".

## Change the decision policy

The alert math and the limits in the instructions read `portfolio_policy.json`. When a cap, sleeve, or threshold changes, edit that file, not the Python. `--policy path.json` makes `build_briefing_prompt.py` or `get_portfolio.py` load a different policy file. `schema_version` must stay `1`. The loader stops if a required sleeve is missing.

`share_classes` maps a second share class to the company's main ticker, for example `"GOOG": "GOOGL"`. The single-name limits add the classes together, and the instructions tell the model to treat the classes as possibly substantially identical for wash sales. List each class in the sleeves separately.

| Key | Effect |
|-----|--------|
| `single_name_cap_pct` | Soft maximum weight for one company. A breach is an ongoing line, not an alert. A name in `accept_above_soft_limit` in `portfolio_context.json` has no line. |
| `trim_rules.single_name_hard_cap_pct` | A company at or above this weight raises a `hard_cap` alert. |
| `cluster_do_not_increase_pct` | Direct AI and semiconductor sleeve: no buys at or above this weight. Shown as an ongoing line. |
| `cluster_soft_cap_pct` | Direct AI and semiconductor sleeve ceiling. At or above it raises a `sleeve_ceiling` alert. |
| `analyze_market_value_floor` | Minimum market value for `big_move` and `position_change` alerts. |
| `harvest_loss_dollars` | Unrealized loss that counts for `loss_lt_soon` and `year_end_harvest`. Use a negative number. |
| `lt_soon_days` | Days before a lot turns long-term that the lot alerts start. Default 14. |
| `big_move_pct` | Price move since the prior snapshot that raises `big_move`. Default 7. |
| `drawdown_steps_pct` | Drawdown steps from the tracked peak. Default `[10, 20, 30]`. |
| `buy_zone` | The buy-zone rule for the watchlist. Its one key, `min_drop_from_high_pct`, defaults to 25. See [Watch for buy zones](#watch-for-buy-zones). |
| `risk_off_glide_pct` | Direct-sleeve weight the instructions tell the model to work toward in Risk-Off. |
| `lt_gain_flag_dollars` | Smallest taxable gain that raises `gain_lt_soon`. |
| `trim_rules.tax_rates` | The estimated short-term and long-term tax rates. The rates are estimates, not verified tax figures. |
| `cash_symbols` | Cash equivalents for classification and weights. Names containing `GOVERNMENT` also count. |
| `sleeves` | Sleeve membership. The direct AI and semiconductor sleeve is a subset of the broad AI-cycle sleeve. |
| `aliases` | Optional display names, for example `CRWV` shown as CoreWeave. |

To change the wording, edit `templates/channel_instructions.md` (the standing instructions) or `templates/daily_packet.md` (the packet layout). `build_briefing_prompt.py` fills each `{placeholder}` with a computed value. Then run `.\daily.cmd --instructions` again and paste the result into the channel.

After either change, run the tests:

```powershell
python -m unittest discover -s tests -v
```

## Keep your profile and research between days

To give the model context that E\*TRADE can't supply, copy `portfolio_context.example.json` to `portfolio_context.json` and fill it in. Git ignores the file. All sections are optional. `owner_profile` and `research` go into the standing instructions. `watchlist` goes into the daily packet, and `accept_above_soft_limit` affects both:

- `owner_profile` holds your horizon, cash reserve, withdrawals, tax facts, and hard limits. Its `preferences` list renders as a Preferences bullet with one sub-bullet per item. Use it for standing rules, such as how much a single name may exceed the soft limit.
- `accept_above_soft_limit` lists tickers you choose to hold above the soft limit, such as `["AAAA"]`. The packet drops their soft-limit line, and the instructions tell the model not to bring up that weight. The hard cap still raises an alert.
- `research` holds one dated record per held name or recurring candidate.
- `watchlist` holds the names the packet checks for a buy zone. See [Watch for buy zones](#watch-for-buy-zones). It feeds only the packet.

A blank owner profile reads as "not supplied". Run `.\daily.cmd --instructions` after you edit the file. If the file isn't valid JSON, the build stops before it fetches the portfolio and says so.

## Watch for buy zones

To have the packet flag good companies that have fallen into a value zone, add a `watchlist` list to `portfolio_context.json`. Each entry is a ticker, or an object with a `ticker` and a short `note`:

```json
"watchlist": [
  "AAAA",
  {"ticker": "BBBB", "note": "why you follow it"}
]
```

The build uppercases the tickers, drops duplicates (the first entry and its note win), and ignores entries that aren't valid tickers. A name you hold can be on the list too. The packet shows it once, marked `held` with its weight. A name in the `broad_ai_cycle` sleeve is marked `AI-cycle`, so the model can warn about concentration.

A name is in the zone when its quote is at least `min_drop_from_high_pct` below its 52-week high. The default is 25. Change the key under `buy_zone` in `portfolio_policy.json`. An older policy file that still has `require_below_sma200` or `rsi_oversold` loads, and the build ignores those keys.

Each line shows the drop and the 52-week high with its date, then the 52-week low, the P/E when E\*TRADE reports one, and the last price with its date.

Each line is marked `NEW` the first day the name is in the zone, then `In the zone since <date>`. The build records the date in `briefings/alert_state.json` under the key `buy_zone:<TICKER>`, and a name that leaves the zone loses its key. A name with no quote, or with a quote more than four days old, never counts as in the zone. The packet lists it under `No price data`, and it keeps its recorded date.

Each batch of 25 symbols is one quote request, so a long watchlist adds little.

### Add revenue and margin history

To show each buy-zone name's results from its SEC filings, set `SEC_CONTACT_EMAIL` in `.env` to an address you're willing to give the SEC:

```env
SEC_CONTACT_EMAIL=you@example.com
```

The data is free and needs no account, but the SEC asks automated clients for a contact address. The build sends the address to sec.gov with each request. Without it, the build makes no SEC request, and the run summary says `SEC history: off`.

Each name gets up to two more lines, once per stay in the zone. They normally appear the day the name enters. A name that was already in the zone gets them on the next build, and a failed request is tried again on the next build. The build records the date in `briefings/alert_state.json` under the key `sec_history:<TICKER>`.

- **Fiscal years:** revenue and gross, operating, and net margin for the years in the latest annual report, usually three, oldest first. A dash means the filing doesn't report the figure.
- **Quarter:** the latest quarter's revenue change on the year-ago quarter, and the operating margin for both. The line appears only when the quarter is newer than the last fiscal year. Most foreign companies don't file quarterly figures in this data, so they have no such line.

The SEC's data can trail a company's latest report by a quarter or more, and some foreign companies, such as TSM, may have no recent annual revenue in it. Amounts are in the currency the company reports in. All the years come from one filing, and the quarter and its year-ago figure from another, so a spin-off or a restatement doesn't look like a change in the business. If a request fails, or a company has no recent annual revenue in the data, or its filing shows that the available figure is only part of its revenue, a `No SEC history` line says so and the build continues.

## Read the Band + BX check

The last packet section pairs a daily trend band with weekly momentum. Both are stand-in estimates for the THT Smart Money Band and BXTrender, so confirm on the THT chart before you act.

- **Band:** the middle is the 21-day EMA. The width is 1.25 times the 20-day average of the absolute daily change. A close above the top turns the band green, and a close below the bottom turns it red. Otherwise it keeps its color. "Testing" means the close is within 1% of the middle.
- **BX:** green when RSI(14) is above its own 14-period average. A week in progress is marked `partial`.

| Grade | Meaning |
|-------|---------|
| `SETUP` | Band green, weekly BX green, and the price is within 1% of the middle. |
| `WAIT` | Band green and weekly BX green, but the price is more than 1% from the middle. |
| `SKIP` | Band green, weekly BX red. |
| `NO SETUP` | Band red. |
| `NO GRADE` | No close outside the band yet. |

While the market is open, the check grades each name on the E\*TRADE last price. That price becomes today's daily bar and counts in the current week. The `Last bar` column says `intraday, as of HH:MM ET`, or `close` after 16:00 ET. After the close, the check uses the official close from the price history. Until that close is posted, the E\*TRADE price stays `intraday` and sets no status. A color that changes on an intraday price is marked `provisional`, and the build never saves it. On a day when the market closes early, readings stay `intraday` until 16:00 ET. If a name's last bar is older than the last trading day, the section starts with a warning. It also warns when the last completed close is missing, and names each holding or watchlist name affected. The statuses still use the closes it has.

A name with fewer than 28 daily or weekly bars gets one `too new to read` line, with no grade, status, or exit row.

### Dip or breakdown status

Each holding gets one status per packet, with the band bottom (the breakdown line) and the distance from it. The statuses are information for your decision, not sell signals.

| Status | Meaning |
|--------|---------|
| `HEALTHY DIP` | Daily band green, weekly BX green, and the price between the band bottom and the middle. |
| `WATCH` | Daily band green with weekly BX red, or a price within 2% of the band bottom. `WATCH` takes priority over `HEALTHY DIP`. A red daily band that isn't in a breakdown is also `WATCH`. |
| `BREAKDOWN WARNING` | A daily close below the band bottom with weekly BX red. It lasts until the daily band turns green or the weekly band turns red. |
| `BREAKDOWN CONFIRMED` | A completed weekly close with the weekly band red. The weekly band uses the daily formula on weekly closes. |
| `RECOVERY` | The daily band turned green after a breakdown. It lasts for one close, then the normal status returns. |
| `breakdown at risk` | Today's price is below the band bottom, but no completed close is. |
| `OK` | None of the above. A red daily band is never `OK`. |

While the weekly band is red, the `Trend` column says `weekly band red`, and so does the next trigger of a `SETUP` or `WAIT` grade. The grade itself doesn't change.

Only completed closes set `BREAKDOWN WARNING`, `BREAKDOWN CONFIRMED`, or `RECOVERY`. On the day a holding enters one of the three, it gets its own `NEW` line in Breakdowns and recoveries (info only). After that, the holdings that share a status share one `ongoing` line, with the date each one started. A breakdown that began before the first run is `ongoing` from the start.

### Tag the lots you bought on a setup

Exit rows appear only for lots in `setup_lots.json`, a JSON list in the project folder. Git ignores the file. To tag a lot, copy the entry from `setup_lots.example.json` and fill in the ticker, account, buy date, shares, entry price, and target. The target is the prior high. The note is optional.

| Exit status | Meaning |
|-------------|---------|
| `Target met` | The price touched the target after the buy date, or the latest price is at or above it. |
| `Stop met` | The band is red on a completed daily close, on or after the buy date. |
| `Stop at risk` | The band is red on today's intraday price only. |

A red BX after entry is never an exit. A holding with no tagged lot shows `Trend red (info only, not a sell signal)` when its band is red.

The names are your holdings, SNPS when you keep a stock-plan file, and the `watchlist` in `portfolio_context.json`. The build compares colors and statuses with the last run on an earlier close and saves them in `prompts/band_bx_state.json`.

Daily history and sector names come from Yahoo Finance's public endpoints, because E\*TRADE's API has no history. The endpoints are unofficial and can change. If a request fails, or a price is more than 10% from the E\*TRADE quote, the name moves to a `No price history` line and the build continues.

## Research one stock

In a Claude thread that has this repository, ask about a company or ticker, for example "I'm interested in buying SpaceX, tell me about the stock". The `stock-research` skill in `.claude/skills/` collects the filings, earnings, and news, argues against buying, and replies with a Buy, Wait, or Pass view. It doesn't read your holdings and places no order.

The report includes the Band + BX check. To run that check alone for any ticker, with no E\*TRADE login:

```powershell
python bx_check.py AAPL
```

It sends only the ticker to Yahoo Finance and saves nothing. A Claude cloud environment must allow the host `query1.finance.yahoo.com`.

## Include stock-plan shares that the API doesn't return

The E\*TRADE API doesn't return the Synopsys stock-plan account. Record those lots in `docs/manual-stock-plan-holdings.md`. Git ignores the file. The build reads its `SNPS` rows and adds a short supplement to the packet:

- On a live build, the script fetches a read-only `SNPS` quote and shows the combined total and combined `SNPS` weight next to the API-only totals.
- If the quote fails, the packet says "quote failed: combined exposure incomplete".
- If an API account reports the same `SNPS` lots, the build doesn't add them again.
- The supplement shows the share count, value, combined total, and combined weight. The lot table appears only when SNPS has an alert. The manual shares never count as cash for trade funding, and their basis is an estimate, not tax basis.

## Data completeness

The scripts fetch every page of positions and the account balance. The weight denominator is total account value, including residual cash. Each account must reconcile before the scripts build a packet:

- Positions plus cash match the reported account value, within five basis points to allow for mark timing.
- Each holding's tax lots add up to its share quantity.

A malformed response, a missing or mismatched lot, an account that doesn't reconcile, or a failed account pull stops the build. The scripts never shrink the portfolio silently.

The scripts retry only network errors, throttling (HTTP 429), and server errors (5xx). An expired token (HTTP 401) stops the run with a message to re-authorize.

For diagnostics only, `--allow-partial` makes `get_portfolio.py` or `build_briefing_prompt.py` produce a clearly marked incomplete result. Don't size trades from partial output. An incomplete packet names the accounts that failed and skips the position-change check. The build saves it only as `prompts/daily_packet_partial_<date>.md`, so the next packet doesn't compare with it.

Holding periods come from each lot's acquired date. E\*TRADE doesn't document the lot `termCode` field, so the scripts use it only when the date is missing, and the lot table flags any disagreement. Option positions stay separate from their underlying stock and show at market value. The scripts don't compute option delta exposure.

Lot detail costs a few extra read-only API calls per run, which adds a few seconds.

## Security

The local output is your real portfolio: dollar values, cost basis, lots, and the last four digits of each account number. Treat it that way.

- Git ignores `.env`, `.env.*` (except `.env.example`), `briefings/`, `prompts/`, `portfolio_context.json`, and `setup_lots.json`. Before your first push, run `git check-ignore -v .env`. It must print a match.
- Never run `git add -f` on an ignored file. Commit only `.env.example`, with placeholders.
- Never hard-code API keys.
- The GitHub repository is public. Never put real values, weights, or dollar amounts in a tracked file, a commit message, or a pull request.
- Share the packet and instructions only with a model service you trust to receive your portfolio data. Keep generated files out of public gists and other unintended destinations.
- `etrade_auth.py` saves tokens to `.env` without printing them. Pass `--no-write-env` with `--print-tokens` only when you need to handle tokens by hand.
- Each live build sends the ticker symbols you hold and watch to Yahoo Finance, for price history. It sends no quantities, values, or account data.
- If you set `SEC_CONTACT_EMAIL`, a live build with a watchlist name in a buy zone sends that address and the company's SEC number to sec.gov. It sends nothing else about you.
- The OAuth tokens could authorize E\*TRADE's trading APIs. This code never calls an order endpoint. It uses OAuth login and read-only account, position, tax-lot, balance, and quote requests.

## Files

| File | Purpose |
|------|---------|
| `daily.cmd` | Launcher. Authorizes when needed, builds the packet, and copies it. `--instructions` and `--full` pick other outputs. |
| `CHANGELOG.md` | Changes that affect how you run the briefing, newest first. |
| `daily_briefing.py` | Runs authorization and the live build for `daily.cmd`. |
| `build_briefing_prompt.py` | Builds the packet from live E\*TRADE data, or renders the standing instructions. |
| `alerts.py` | Computes alerts and ongoing conditions, and tracks first-seen dates. |
| `watchlist.py` | Reads the watchlist and finds the names in the buy zone. |
| `trim_rules.py` | Snapshot-history signals and the lowest-tax sell order. |
| `market_data.py` | Quotes from E\*TRADE's market API: last price, day change, 52-week range, and P/E. |
| `sec_financials.py` | Revenue and margin history from SEC filings, for watchlist names in a buy zone. |
| `price_history.py` | Daily bars and sector names from Yahoo Finance, for the Band + BX check. |
| `band_bx.py` | Band + BX calculation, grades, statuses, flips, and section text. |
| `bx_check.py` | Band + BX check for any one ticker, with no E\*TRADE login. |
| `.claude/skills/stock-research/` | Claude skill that researches one stock. |
| `market_calendar.py` | NYSE holidays and session times. |
| `setup_lots.py` | Reads the tagged lots in `setup_lots.json`. |
| `setup_lots.example.json` | Format of a tagged lot, with placeholders. |
| `get_portfolio.py` | Portfolio dump with cost, P/L, and ST or LT status. |
| `etrade_auth.py` | OAuth login and atomic `.env` token update. |
| `templates/channel_instructions.md` | Standing instructions wording, with `{placeholders}`. |
| `templates/daily_packet.md` | Packet layout, with `{placeholders}`. |
| `briefing_snapshots.py` | Daily weight and observation snapshots, and the position-change comparison. |
| `briefing_formatting.py` | Shared money and weight formatting. |
| `portfolio_policy.json` | Limits, sleeves, and alert thresholds. |
| `portfolio_policy.py` | Loads and validates `portfolio_policy.json`. |
| `portfolio_context.example.json` | Template for owner constraints and dated research. |
| `.env.example` | Secrets template. |
| `briefings/`, `prompts/` | Local output. Git ignores these folders. |

## Develop

CI runs lint and the test suite on every push. To run both locally:

```powershell
pip install ruff
ruff check .
python -m unittest discover -s tests -v
```
