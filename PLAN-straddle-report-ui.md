# Integrate Straddle Report into "My Trades"

Based on your latest feedback, we will entirely skip the Backtest Lab. Instead, we will add a brand new section directly to the **My Trades** page (`trading-ui/app/trades/page.tsx`).

## Proposed UI Integration (My Trades)

1. **New Section**: We will build a new `<MarketOpenStraddle />` React component and place it at the top or bottom of your existing `My Trades` page.
2. **Tabbed Navigation**:
   Inside this section, there will be two toggle tabs:
   - **`Index`**: A dropdown to quickly select `NIFTY`, `BANKNIFTY`, or `SENSEX`.
   - **`F&O Stocks`**: A text input to type in custom F&O symbols (e.g., `BAJAJFINSV`, `RELIANCE`).
3. **Data Display**:
   - The same beautiful, color-coded data table will render right below the controls, fetching data from your new SQLite database table or calculating it on-the-fly via the API.

## Backend & Database
1. **Persistence**: We will create a `daily_straddle_reports` table in your SQLite `strategy_data.db`.
2. **Auto-Scheduler**: We will hook into `auto_schedule.py` so it silently fetches the 4 core contracts at exactly **09:20 AM IST** every morning and saves them to the database.
3. **API Endpoint**: `GET /api/v1/backtest/straddle-report` will serve the data to the React UI when you interact with the tabs.
