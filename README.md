# memehound 🐕

**A Solana memecoin radar and paper trader for your terminal.**

It finds new coins, checks whether they look like a trap, follows wallets with a good record, and practises trading on paper. It writes down every trade and the reason for it.

![The radar: each coin gets a score and a green, yellow or red light](docs/images/radar.png)

<sub>Real memehound tables and real scoring, with made-up coins.</sub>

> [!NOTE]
> memehound trades with **pretend money**. It is for learning and for studying coins. It makes no promise of profit, and this is not financial advice.

## What it is good for

- **Checking a coin.** Can you sell it again? Can the creator freeze or print it? Do a few wallets hold most of it? Are the buyers real people or bots?
- **Checking a wallet.** Rebuilds a wallet's recent trades from the chain and works out its real profit.
- **Testing an idea.** Paper trading with fees and slippage, so a bad idea costs you nothing.

## Install

You need **Python 3.10+** and **git**. No account or key is needed to start.

```sh
git clone https://github.com/santoshkalluri/memehound.git ~/memehound
cd ~/memehound
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Then try it:

```sh
.venv/bin/python run.py scan             # look at the market once
.venv/bin/python run.py check <COIN>     # check one coin (its mint address)
.venv/bin/python run.py wallet <ADDRESS> # grade one wallet
.venv/bin/python run.py watch            # run the whole thing, on paper
.venv/bin/python run.py report           # how did it do?
```

The free public Solana server is slow. A free [Helius](https://helius.dev) key makes wallet checks much faster: `export MEMEHOUND_HELIUS_KEY=...`

## How it works

![Public data goes to the radar and the scout, then to the safety check and the tracker, then to the paper trader](docs/images/architecture.png)

| Part | What it does |
| --- | --- |
| **Radar** | collects new and trending coins from DexScreener, GeckoTerminal and Pump.fun |
| **Safety check** | gives each coin a safety score; a coin you cannot sell is always red |
| **Scout** | finds wallets that made real profit and grades them |
| **Tracker** | watches those wallets and sees when they buy |
| **Paper trader** | buys and sells with pretend money and explains every exit |

[How it works](docs/HOW-IT-WORKS.md) goes deeper into each part.

![The paper trades with their reasons](docs/images/trades.png)

## Before you use it

- **Paper is the default.** Real trading needs three separate switches and was never used. I advise against it.
- **Most memecoins go to zero**, and copying a wallet means buying after it did.
- **Some parts are missing.** A few private data feeds are not included. Their settings stay off.
- **It is not being developed further.** I stopped running it in October 2026.

## License

[MIT](LICENSE)
