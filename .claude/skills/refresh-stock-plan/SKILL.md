---
name: refresh-stock-plan
description: Refresh the manual Synopsys stock-plan lots in docs/manual-stock-plan-holdings.md by reading the owner's logged-in E*TRADE Stock Plan holdings page with Claude in Chrome. Use after a vest, an ESPP purchase, a sale or a transfer in the stock-plan account, or when the owner says "refresh my stock plan". Read-only. Never use it to trade.
---

# Refresh the stock-plan lots

The E\*TRADE API doesn't return the Synopsys stock-plan account, so the build reads its lots from `docs/manual-stock-plan-holdings.md`. Git ignores that file. This skill reads the lots from the owner's logged-in E\*TRADE page and updates the file after the owner confirms the change.

## Rules

- This is read-only. Never click Sell, Transfer, Exercise, Place order, Withdraw, Preview, or any confirmation button. Opening a menu or a "details" row to show more lot information is fine.
- Never type a password, a one-time code, or an account number. If a sign-in page or a security prompt appears, stop and ask the owner to complete it in Chrome.
- Keep everything from the page out of tracked files, commits and PR text. The repo is public.
- Change the file only after the owner confirms the diff in chat.

## Steps

1. Read the `anthropic-skills:chrome-browser` skill, then load the Claude in Chrome tools in one ToolSearch call.
2. Ask the owner to log in to E\*TRADE in Chrome. Wait until they say it's done.
3. Open a new tab at `https://us.etrade.com`. Use the site's menu to open **Stock Plan**, then the holdings view that lists sellable lots by benefit type. Read the page with `get_page_text` or `read_page`, not screenshots.
4. For each sellable lot, record the acquired date, the benefit type (ESPP or Restricted stock), the share count, the displayed estimated cost basis per share, and the displayed capital-gains status. Keep two lots with the same date and basis as separate rows. Report any unvested shares in chat only, because the build counts sellable shares alone.
5. Read `docs/manual-stock-plan-holdings.md`. Build the new table in the same six columns: `Symbol | Acquired | Benefit type | Shares | Displayed estimated cost basis per share | Displayed capital-gains status`. The symbol is `SNPS`, the date is `YYYY-MM-DD`, and shares and basis are plain numbers (the basis may start with `$`). The build's parser rejects any other shape.
6. Show the owner the diff in chat: lots added, lots removed, changed share counts or basis, and the old and new totals. Ask whether to write it.
7. After a yes, update the table, the "Owner-confirmed on" date, and the "Total" line. Leave the Maintenance section unchanged. Replace the dated reference quote only if the owner asks.
8. Check that the build still parses the file:

   ```powershell
   .venv\Scripts\python.exe -c "from build_briefing_prompt import load_manual_holdings; m = load_manual_holdings(); print(len(m['lots']), 'lots,', m['total_shares'], 'shares')"
   ```

9. Close the tab. Tell the owner the new lot count and total shares, and that the next `.\daily.cmd` run uses them.

## Gotchas

- After the first successful run, record here the menu path that reached the holdings page, so later runs go straight to it.
