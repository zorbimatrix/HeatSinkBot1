# HeatSink Bot

An hourly **paper trading** bot with $100 of simulated cash. It connects to no broker and uses no real money.

It watches 10 cryptocurrencies around the clock and 10 large US stocks during market hours (Mon-Fri, 6:30 AM to 1:00 PM Pacific).

## Rules

| Rule | Setting |
| --- | --- |
| Buy | Only when the price is in the top 20% of its 24-hour (crypto) or daily (stock) range |
| Size | 15% of the account per slice, up to 3 slices per market |
| Add | Only to a position already in profit after costs |
| Trim | Sell 20% once, when a position is up 3% |
| Stop | Sell everything at -8%, then wait 30 minutes before buying that market again |
| Daily limit | No new buys until midnight Pacific after a $20 loss in a day |
| Costs | 0.75% per side for crypto, 0.05% per side for stocks |

Positions are only checked when the bot runs, so a price can move past the stop between hourly checks.

## Run it

Needs Python 3.9 or newer and no other packages.

```
python3 bot.py --init     # start a new $100 account
python3 bot.py            # make one check
python3 bot.py --status   # show the account without trading
python3 test_bot.py       # run the tests
```

The bot makes one check each time it is run, so something else, such as cron, has to start it every hour.

## Files

- `bot.py`: the bot
- `test_bot.py`: its tests
- `dashboard/index.html`: source of the dashboard page. It needs the Claude dashboard it was built for, and does not work when opened by itself.

The bot writes its account and logs (`state.json`, `trades.csv`, `runs.csv`, `dashboard.json`) next to `bot.py`. They change with every check and are not kept in this repository.

Prices come from Kraken (backup Coinbase) and Yahoo Finance (backup CNBC).
