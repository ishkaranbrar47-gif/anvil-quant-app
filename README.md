# Anvil Quant app

The app that places Anvil Quant's trades on **your own** exchange account.
It holds your exchange key; Anvil Quant never receives it. You need an Anvil Quant account and a
licence key (free 14-day practice trial available).

This code only carries out trade decisions. It contains no trading strategy.
It does not work with HyroTrader accounts. Trading leveraged futures carries a high risk of loss.

## Run it in the cloud (no install)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/ishkaranbrar47-gif/anvil-quant-app)

1. In your Anvil Quant dashboard, create a licence key and copy it.
2. Click the button, sign in to Render (your own account; you pay Render directly for a small
   always-on server), paste the licence key when asked, and click **Apply**.
3. When it's live, open the service's **Environment** tab and copy the value of `ANVIL_UI_PASSWORD`.
4. Open the service's web address, log in with that password, then connect your exchange with a
   **trade-only** API key (withdrawals OFF), or switch on practice mode. There is nothing else to set: the app
   trades with up to 25% of your balance at up to 16x, and the strategy decides each trade inside that. A loss guard closes the app's trades if a day's loss nears 15%, or the overall loss nears 25%. To risk
   less, keep less money in the exchange account the app trades. Not for prop-firm accounts.

Good to know:
- The server is created in Europe (Frankfurt) because several exchanges refuse connections from
  servers in the United States.
- Your settings and encrypted keys live on the service's disk. Deleting the service or its disk
  deletes them. Open trades stay on your exchange.
- Anyone with the password can pause the app, close its trades or change the exchange key. Keep it
  private, and protect your Render login with two-step sign-in.
- Updates don't install themselves. To update, choose **Manual Deploy → Deploy latest commit**,
  ideally when the app has no open trade.
- Render sends traffic from address ranges shared with other Render users, and exchanges' IP lists only
  take single addresses, so leave the key's IP list empty. Bybit and MEXC keys with no IP list last 90 days;
  Binance doesn't allow trading on such keys, so use your own computer or server for Binance.
- Render bills you for a Starter instance (about US$7 a month) and a 1 GB disk: the free instance can't keep a
  disk and goes to sleep.

### Other hosts (Railway, Fly.io, any Docker host)
Deploy this repository's `Dockerfile` with one instance, a persistent volume mounted at `/data`,
a region outside the United States, and these variables:
`ANVIL_HOSTED=1`, `ANVIL_HOME=/data`, `ANVIL_UI_PASSWORD=<random, 16+ characters>`,
`ANVIL_LICENCE_KEY=<your key>`. The app listens on `$PORT`; the health check path is `/healthz`.

## Run it on your own computer
See `README.txt`.

---
© Anvil Quant. This software is provided to Anvil Quant customers under the Anvil Quant Terms of
service. It is published so customers can inspect and deploy it; it is not open source.
