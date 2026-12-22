# signal

Trader Sadnan live signal website (next 1-minute candle).

## Run on your own computer (Windows)
Double-click `start.bat`, then open http://localhost:8000

## Run on a VPS (Ubuntu / Debian), always on
SSH into the VPS and run:

```
curl -fsSL https://raw.githubusercontent.com/fahimsadnan99/signal/main/deploy/install.sh | sudo bash
```

Then open `http://YOUR-VPS-IP:8000`.

With a domain and HTTPS (needed for phone notifications), point the domain to the VPS first, then:

```
curl -fsSL https://raw.githubusercontent.com/fahimsadnan99/signal/main/deploy/install.sh | sudo bash -s -- your-domain.com
```

Run the same command again to update the VPS to the newest code.

## Quotex OTC signals (optional)
The same rule (3+ of 1D/4H/1H/15m/5m + 1m in one direction, pullback entry) also runs on Quotex OTC
pairs, next to the real market: up to 2 real + 2 OTC signals a minute. OTC prices come from the
**unofficial** [pyquotex](https://github.com/cleitonleonel/pyquotex) library, which logs in with a
Quotex account. It is off until a login is set.

- Use a demo / separate account. The library is against Quotex's terms, may break when Quotex
  changes its site, and Quotex can block the account.
- OTC prices are made by the broker. The rule was tested on real-market data only, so watch the
  OTC results before trusting them.
- Never put the password in the code or on GitHub.

**VPS:** the install script installs the library (needs Python 3.12+, e.g. Ubuntu 24.04). Fill in
`/etc/signal.env`, then `systemctl restart signal`:

```
QUOTEX_EMAIL=you@example.com
QUOTEX_PASSWORD=your-password
```

**Windows:** `pip install git+https://github.com/cleitonleonel/pyquotex.git`, then in PowerShell:

```
$env:QUOTEX_EMAIL="you@example.com"; $env:QUOTEX_PASSWORD="your-password"; python server.py
```

Optional: `OTC_PAIRS=EURUSD,GBPUSD,USDJPY` picks the OTC pairs (default: 10 majors).

Signals are given only on pairs whose **live** Quotex market is open (no OTC), at most 2 a minute. Without a Quotex login the list `QUOTEX_LIVE_PAIRS` decides (default: majors and crosses without NZD); with the login, Quotex itself is asked every 5 minutes.
