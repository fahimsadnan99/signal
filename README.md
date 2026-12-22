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
