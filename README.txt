Anvil Quant app
===============

1. Start the app:
     Windows:  double-click start-windows.bat  (if Windows asks, choose Run)
     Mac:      double-click start-mac.command  (if your Mac blocks it: System Settings >
               Privacy & Security > Open Anyway)
     Linux:    run ./start-mac-linux.sh
   The first start sets itself up (a few minutes). On Windows it installs Python if it's
   missing; on a Mac it opens the Python download page if Python is missing.
2. Step-by-step guide, with every click for every exchange: https://anvilquant.com/connect.html
3. Your browser opens http://127.0.0.1:8765 . There:
     - paste your licence key from the Anvil Quant dashboard,
     - connect your exchange with a TRADE-ONLY API key (withdrawals OFF),
       or switch on practice mode to try it with pretend money,
     - nothing else to set: the app trades with up to 25% of the balance, at up
       to 16x, and the strategy decides each trade inside that. To risk less,
       keep less money in the exchange account the app trades. Not for prop-firm
       accounts (its loss guard stops at 15% a day and 25% overall).
4. Leave the app running. If it stops, start it again: it catches up with the strategy.

Cloud server (Docker):
     docker build -t anvil-app .
     docker run -d --restart=always -p 127.0.0.1:8765:8765 -v anvil:/data anvil-app
   then open http://127.0.0.1:8765 through an SSH tunnel:  ssh -L 8765:127.0.0.1:8765 you@your-server

Your exchange keys are encrypted and stored only on this computer (in the .anvil-quant folder in
your home folder). Anvil Quant never receives them.
Anvil Quant does not work with HyroTrader: don't use it on a HyroTrader account.
Trading leveraged futures carries a high risk of loss.
