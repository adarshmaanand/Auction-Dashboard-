# Bangalore Auction Tracker

Dashboard (`index.html`) + scraper (`scraper/scrape.py`) + GitHub Action that refreshes `data.json` every 6 hours.

## Folder layout
```
index.html                      dashboard (reads data.json)
data.json                       created by the scraper
requirements.txt
scraper/scrape.py               scraper
scraper/sources.json            websites + CSS selectors  (YOU EDIT)
scraper/rates.json              Rs/sqft by locality       (YOU EDIT)
.github/workflows/update.yml    scheduled refresh
```

## Deploy to GitHub (web UI, no git needed)
1. Create a GitHub account, then **New repository** -> name `auction-tracker` -> Public (free Pages needs public) -> Create.
2. **Add file -> Upload files**: drag in everything from this folder (keep the folder structure; for the hidden `.github` folder, create the file via **Add file -> Create new file**, name it `.github/workflows/update.yml` and paste the contents). Commit.
3. **Settings -> Pages**: Source = *Deploy from a branch*, Branch = `main`, folder `/ (root)` -> Save.
4. **Settings -> Actions -> General -> Workflow permissions** -> choose *Read and write permissions* -> Save.
5. Your site appears at `https://<your-username>.github.io/auction-tracker/` (1-2 minutes).

## Configure the scraper (important)
1. Open AuctionDunia / Hecta in Chrome, filter Bangalore, copy the listing URL.
2. Run once on your computer (Python 3.10+):
   ```
   pip install -r requirements.txt
   playwright install chromium
   python scraper/scrape.py --inspect "<listing url>"
   ```
   Open `scraper/debug.html`, right-click a listing card in Chrome DevTools and note the CSS selectors.
3. Put the URL and selectors in `scraper/sources.json` and set `"enabled": true`.
4. Test: `python scraper/scrape.py` -> it writes `data.json`. Open `index.html` through a local server (`python -m http.server`) to view.
5. Update `scraper/rates.json` with current Rs/sqft rates from NoBroker/MagicBricks locality pages (the included numbers are placeholders).
6. Push the changes. In GitHub: **Actions -> Update listings -> Run workflow** to run it now.

## Refresh button
The dashboard's Refresh button reloads `data.json`. New data appears after the Action runs (every 6 hours, or manually). Change the cron line in `update.yml` for a different schedule.

## Notes
- Listings are shown only if the auction date is today or later; old ones drop out automatically.
- "Latest" = date the scraper first saw the listing.
- Market value = sqft x locality rate (editable estimate). Discount = (market - reserve) / market. Always verify with a valuation, legal title check and the bank notice before bidding.
- Site structure changes will break selectors; if the Action logs show 0 cards, redo step 2-3.
- Scrape politely and check each site's terms. Public repo means the data is public too.
