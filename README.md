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

4. To turn on the technicals, add a free Tiingo key. The stretched-winner alerts, the Market lines, and the watchlist buy zones need them. Sign up at [tiingo.com](https://www.tiingo.com), copy the API token from your account page, and add it to `.env`:

   ```env
   TIINGO_API_KEY=...
   ```

   Each live build fetches about 400 days of daily closes per held ticker, plus SPY, QQQ and SMH. It caches them for the day in `briefings/prices/`. From those closes it computes the 50- and 200-day averages, RSI, and the distance from the 52-week high. The key goes in a request header, never in the URL. Without a key, the build still runs. The packet then shows a "Technicals missing" line, and no stretched alert or buy zone appears.

5. Optional: copy `portfolio_context.example.json` to `portfolio_context.json` and fill in your owner profile, preferences, and watchlist. See [Keep your profile and research between days](#keep-your-profile-and-research-between-days).

6. Create your Duet stocks channel, run `.\daily.cmd --full`, and paste the result as the channel's first message. See [Start a new Duet channel](#start-a-new-duet-channel).

The scripts pull every active account by default. To pull one account only, set `ETRADE_ACCOUNT_ID_KEY` in `.env`.

## What the packet contains

The packet is data only. A section with nothing in it is left out, except Act today, Holdings, Cash to deploy, and Market. Watchlist in a buy zone appears only when a watchlist name is in the zone or has no price data.

| Section | Content |
|---------|---------|
| Header | Date, a note on which earlier packet it compares with, and one totals line: E\*TRADE total, cash, direct AI/semi weight and status, broad AI-cycle weight, top-5 weight. |
| Act today | Alerts the script computed. Each is marked `NEW` or `ongoing since <date>`. A new alert that might lead to a sale adds one line with the first three lots or accounts to sell, with tax as a share of proceeds. |
| Ongoing | Conditions you already know about: a single name above the soft limit, or the direct sleeve above its no-add level. |
| Holdings | One table: weight, value, P/L, where it's held, taxable gain by term, distance from the 200-day average, RSI, distance from the 52-week high. |
| Lots behind today's alerts | The taxable lot table, only for names with a sale-candidate or lot alert. |
| Cash to deploy | `CASH` and cash equivalents in each funded account. |
| Watchlist in a buy zone | Watchlist names in the buy zone, with their technicals. See [Watch for buy zones](#watch-for-buy-zones). |
| Market | SPY, QQQ, and SMH technicals, and the portfolio drawdown from its tracked peak. |
| Stock plan | A short Synopsys supplement. The lot table appears only when SNPS has an alert. |

Alert kinds:

| Kind | Fires when |
|------|-----------|
| `loss_lt_soon` | A taxable loss lot at or below `harvest_loss_dollars` turns long-term within `lt_soon_days`. |
| `year_end_harvest` | In December, an account's loss lots in one name sum to `harvest_loss_dollars` or less. Lots already in a `loss_lt_soon` alert are left out. |
| `gain_lt_soon` | A taxable gain lot of at least `lt_gain_flag_dollars` turns long-term within `lt_soon_days`. The alert says when to sell and the estimated tax saving. |
| `hard_cap` | A company, with its share classes added together, is at or above `trim_rules.single_name_hard_cap_pct`. Cash and the `broad_index` sleeve are exempt. |
| `sleeve_ceiling` | The direct AI/semi sleeve is at or above `cluster_soft_cap_pct`. |
| `stretched` | A holding has an unrealized gain, fresh technicals, and a stretch hit from `trim_rules.stretch`. |
| `big_move` | A holding moved `big_move_pct` or more since the prior snapshot. |
| `drawdown` | The portfolio is down from its tracked peak past a step in `drawdown_steps_pct`. Only the deepest crossed step shows. |
| `position_change` | A quantity or lot changed since the prior snapshot. The data can't tell a trade from a transfer or a split. |

Positions and names under `analyze_market_value_floor` don't raise `stretched`, `big_move`, or `position_change` alerts.

`briefings/alert_state.json` records when each alert was first seen. A build reads the file. Only a live build writes it, so tests and offline renders don't. An alert whose first-seen date is today stays `NEW` on a same-day rebuild. A key that no longer applies is dropped.

## Authorize again after token expiry

Authorization saves the access token pair and `ETRADE_AUTH_DATE` to `.env` without printing the token values. Later runs on the same US Eastern day skip the login.

E\*TRADE access tokens expire at midnight US Eastern. If E\*TRADE rejects tokens dated today, authorize again and rerun the launcher:

```powershell
.\.venv\Scripts\python.exe etrade_auth.py
.\daily.cmd
```

If authorization or the build fails, the launcher stops. A failed run leaves the clipboard unchanged, so don't send its existing contents as a new packet.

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
| `daily.cmd --full` | Same as `daily.cmd`, but copies the instructions, a `---` line, and the packet. |
| `build_briefing_prompt.py` | Writes `prompts/daily_packet_<date>.md` and `daily_packet_latest.md`, `briefings/weights_*.json` (prices and weights), `briefings/observations_*.json` (quantities and lots), and `briefings/alert_state.json` (alert and buy-zone first-seen dates). |
| `get_portfolio.py` | Full per-account dump with cost, P/L, and ST or LT status, to the clipboard and `briefings/portfolio_YYYY-MM-DD.txt`. For diagnostics. Don't paste it into the model. |

The packet compares against the most recent earlier calendar day, not an earlier run on the same day. It needs a previous `briefings/weights_*.json`, or a dated `daily_briefing_prompt_*.md` from an older version. Without either, the header says "First packet".

## Change the decision policy

The alert math and the limits in the instructions read `portfolio_policy.json`. When a cap, sleeve, or threshold changes, edit that file, not the Python. `--policy path.json` makes `build_briefing_prompt.py` or `get_portfolio.py` load a different policy file. `schema_version` must stay `1`. The loader stops if a required sleeve is missing.

`share_classes` maps a second share class to the company's main ticker, for example `"GOOG": "GOOGL"`. The single-name limits add the classes together, and the instructions tell the model to treat the classes as possibly substantially identical for wash sales. List each class in the sleeves separately.

| Key | Effect |
|-----|--------|
| `single_name_cap_pct` | Soft maximum weight for one company. A breach is an ongoing line, not an alert. |
| `trim_rules.single_name_hard_cap_pct` | A company at or above this weight raises a `hard_cap` alert. |
| `cluster_do_not_increase_pct` | Direct AI and semiconductor sleeve: no buys at or above this weight. Shown as an ongoing line. |
| `cluster_soft_cap_pct` | Direct AI and semiconductor sleeve ceiling. At or above it raises a `sleeve_ceiling` alert. |
| `analyze_market_value_floor` | Minimum market value for `stretched`, `big_move`, and `position_change` alerts. |
| `harvest_loss_dollars` | Unrealized loss that counts for `loss_lt_soon` and `year_end_harvest`. Use a negative number. |
| `lt_soon_days` | Days before a lot turns long-term that the lot alerts start. Default 14. |
| `big_move_pct` | Price move since the prior snapshot that raises `big_move`. Default 7. |
| `drawdown_steps_pct` | Drawdown steps from the tracked peak. Default `[10, 20, 30]`. |
| `buy_zone` | The buy-zone rule for the watchlist: `min_drop_from_high_pct`, `require_below_sma200`, and `rsi_oversold`. See [Watch for buy zones](#watch-for-buy-zones). |
| `risk_off_glide_pct` | Direct-sleeve weight the instructions tell the model to work toward in Risk-Off. |
| `st_gain_flag_dollars`, `lt_gain_flag_dollars` | Taxable short-term and long-term gain flags. `lt_gain_flag_dollars` also sets the `gain_lt_soon` size. |
| `trim_rules.stretch`, `trim_rules.tax_rates` | Stretch thresholds (RSI, distance above the 50- and 200-day averages) and the estimated tax rates. The rates are estimates, not verified tax figures. |
| `cash_symbols` | Cash equivalents for classification and weights. Names containing `GOVERNMENT` also count. |
| `sleeves` | Sleeve membership. The direct AI and semiconductor sleeve is a subset of the broad AI-cycle sleeve. |
| `aliases` | Optional display names, for example `CRWV` shown as CoreWeave. |

To change the wording, edit `templates/channel_instructions.md` (the standing instructions) or `templates/daily_packet.md` (the packet layout). `build_briefing_prompt.py` fills each `{placeholder}` with a computed value. Then run `.\daily.cmd --instructions` again and paste the result into the channel.

After either change, run the tests:

```powershell
python -m unittest discover -s tests -v
```

## Keep your profile and research between days

To give the model context that E\*TRADE can't supply, copy `portfolio_context.example.json` to `portfolio_context.json` and fill it in. Git ignores the file. All sections are optional. `owner_profile` and `research` go into the standing instructions. `watchlist` goes into the daily packet:

- `owner_profile` holds your horizon, cash reserve, withdrawals, tax facts, and hard limits. Its `preferences` list renders as a Preferences bullet with one sub-bullet per item. Use it for standing rules, such as how much a single name may exceed the soft limit.
- `research` holds one dated record per held name or recurring candidate.
- `watchlist` holds the names the packet checks for a buy zone. See [Watch for buy zones](#watch-for-buy-zones). Unlike the other sections, it feeds the packet.

A blank owner profile reads as "not supplied". Run `.\daily.cmd --instructions` after you edit the file.

## Watch for buy zones

To have the packet flag good companies that have fallen into a value zone, add a `watchlist` list to `portfolio_context.json`. Each entry is a ticker, or an object with a `ticker` and a short `note`:

```json
"watchlist": [
  "AAAA",
  {"ticker": "BBBB", "note": "why you follow it"}
]
```

The build uppercases the tickers, drops duplicates (the first entry and its note win), and ignores entries that aren't valid tickers. A name you hold can be on the list too. The packet shows it once, marked `held` with its weight. A name in the `broad_ai_cycle` sleeve is marked `AI-cycle`, so the model can apply the no-add rule.

A name is in the zone when both conditions hold:

- It is at least `min_drop_from_high_pct` below its 52-week high. The default is 25.
- It is below its 200-day average, when `require_below_sma200` is `true`. The default is `true`.

An RSI at or below `rsi_oversold` (default 35) adds `(oversold)` to the line. It doesn't change whether the name is in the zone. Change these three keys under `buy_zone` in `portfolio_policy.json`.

Each line is marked `NEW` the first day the name is in the zone, then `In the zone since <date>`. The build records the date in `briefings/alert_state.json` under the key `buy_zone:<TICKER>`, and a name that leaves the zone loses its key. A name with no price data, or with a last close more than four days old, never counts as in the zone. The packet lists it under `No price data`.

Each watchlist ticker costs one Tiingo request per day, and a held name that is also on the list costs one request in total. Check Tiingo's free-tier request limits before you add a long list.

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

For diagnostics only, `--allow-partial` makes `get_portfolio.py` or `build_briefing_prompt.py` produce a clearly marked incomplete result. Don't size trades from partial output.

Holding periods come from each lot's acquired date. E\*TRADE doesn't document the lot `termCode` field, so the scripts use it only when the date is missing, and the lot table flags any disagreement. Option positions stay separate from their underlying stock and show at market value. The scripts don't compute option delta exposure.

Lot detail costs a few extra read-only API calls per run, which adds a few seconds.

## Security

The local output is your real portfolio: dollar values, cost basis, lots, and the last four digits of each account number. Treat it that way.

- Git ignores `.env`, `.env.*` (except `.env.example`), `briefings/`, `prompts/`, and `portfolio_context.json`. Before your first push, run `git check-ignore -v .env`. It must print a match.
- Never run `git add -f` on an ignored file. Commit only `.env.example`, with placeholders.
- Never hard-code API keys.
- Keep the GitHub repository private.
- Share the packet and instructions only with a model service you trust to receive your portfolio data. Keep generated files out of public gists and other unintended destinations.
- `etrade_auth.py` saves tokens to `.env` without printing them. Pass `--no-write-env` with `--print-tokens` only when you need to handle tokens by hand.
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
| `trim_rules.py` | Snapshot-history signals, stretch checks, and the lowest-tax sell order. |
| `market_data.py` | End-of-day prices from Tiingo and the technicals. |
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
