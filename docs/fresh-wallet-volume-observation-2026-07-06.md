# Fresh Wallet Volume Observation

2026-07-06

Screenshot model: tokens get ranked from clustered early buys by fresh or funded
wallets, not from one wallet PnL.

Visible fields: swap SOL, buy market cap, score, bundled percent, fresh ratio or
FER, funding, drained history, top holders, liquidity, token age, and recent
swap cluster.

Likely flow:

1. Token launches or starts moving.
2. Collect recent swaps for that token.
3. Classify buyer freshness: new funding, thin history, CEX/ChangeNOW-style
   funding, low-cap early buy, and tight timing cluster.
4. Aggregate fresh buyer count, SOL volume, buy-cap band, timing compression,
   and creator/funding risk.
5. Displayed multiplier likely means current or ATH market cap over early-entry
   cap band, not PnL for one named wallet.

Memhound gap: current system has launch discovery, GMGN market/track feeds,
DexScreener, Gecko, Pump enrichment, wallet grading, sensors, and copy tracking.
It does not yet mine first-N buyers on every fresh token, classify fresh wallets,
sum fresh-wallet volume, and emit that cluster signal directly.

Direction: build a watch-only Fresh Wallet Volume Miner. Input fresh launches and
recent buys. Output radar source `fresh-wallet-volume` with evidence: buyer
count, SOL volume, buy-cap band, wallet freshness, funding cluster, creator risk,
and later 30m/1h/6h/ATH multiple. Keep paper buys disabled until measured hit
rate proves the signal.

## Extra Observations From Follow-up Discussion

The downloaded examples are old retrospective screenshots, so they do not prove
that Memhound missed those exact historical entries. They are still useful
because the repeated pattern is clear: the cards are ranking token opportunity
by early buyer clusters, not by the lifetime PnL of one pasted wallet.

Memhound can be built to do this analysis live, but the full version is not
present today. The needed fast lane is: fresh token listener, first-buyer
collector, wallet freshness classifier, cluster scorer, and radar output. The
fast pass should run in RAM and only send the most interesting tokens/wallets to
deeper RPC/API grading.

High initial volume alone should not trigger a buy. It may be insiders, but it
may also be dev/team self-buying, bundled wallets, wash flow, sniper bots, or
fake organic demand. The correct rule is:

- high early volume only: watch and score;
- high early volume plus many fresh wallets, compressed timing, low bundler/top
  holder risk: strong radar candidate;
- same plus smart-money overlap or repeat winning fresh-cluster wallets: paper
  candidate;
- live buys only after measured hit rate proves the signal.

CEX in this context means funding source, not token listing. A wallet funded
from Binance, OKX, Bybit, ChangeNOW, or similar can look fresh because prior
history is hidden behind the exchange withdrawal. That can be real fresh money,
but it can also be a team splitting funds into many fresh wallets to simulate
organic demand. CEX-funded is therefore neither bullish nor bearish by itself;
it becomes useful only when combined with clustering, timing, low creator risk,
and later validation.

Dev-sold behavior should be conservative:

- dev sold immediately or dumped hard: reject/no buy;
- tiny dev sell with strong fresh cluster and smart overlap: watch or paper only;
- dev sold but real community takeover is proven over time: possible second-party
  candidate, not a first-entry trigger;
- dev still holding large supply is not automatically safe because future dump
  risk remains.

For first-to-party trading, dev sold is basically a stop sign. For second-to-
party trading, it can become interesting only after recovery evidence: real
volume, broad holders, smart buys, stable liquidity, and low creator control.

## Concrete Thread Notes Preserved

The pasted wallet `EN2nyo8SDCQ3b6WMBv4QcsXiEoCJpdvsiXyhcUsRyhvX` is not a
confirmed source wallet for this thesis. Local grading found no useful closed
trade sample, and the later all-period GMGN-style check showed it as a large
realized loser with poor win rate. Do not promote it to the copy roster from
this evidence.

The screenshots from Alpha Gardeners / Smash The Button are better interpreted
as signal cards, not wallet-PnL cards. They combine token state with creator
risk and recent buyer clusters: market cap, liquidity, token age, top-holder
risk, bundled percent, fresh ratio or FER, funding source, drained history,
first-alert market cap, current/ATH market cap multiple, and recent swaps.

The similar downloaded images show the same repeated structure across old
examples: early fresh or insider-looking buys at low market-cap bands, then
large later multiples. Examples included WNTV, PFP, zero, KHOLE, froge,
Propaganda, Macrohard, and Chinese Solana examples with large early SOL buys.
These are retrospective and old, so they do not prove Memhound missed them at
the time. They do prove the target pattern to build toward.

Local history showed Memhound did see WNTV later through GMGN trending, but it
was already around multi-million market cap and the radar rejected it as
`too-old`. That is important: current feeds can notice some winners after they
are already visible, but they do not yet provide the first-buyer fresh-wallet
cluster lane needed to catch the same pattern near creation.

Target behavior for the new lane:

- watch every fresh launch and early moving token;
- collect first buys and recent swaps immediately;
- classify wallets as fresh, CEX-funded, repeat cluster winners, smart/KOL,
  sniper/bot, or suspicious bundled/team flow;
- score cluster strength by buyer count, SOL volume, timing compression, entry
  market-cap band, creator risk, top-holder risk, and dev-sell state;
- keep it watch-only until backtests/paper trading prove hit rate.

Trading rule preserved from discussion: high initial volume is not enough.
Memhound should not buy solely because volume is high. It should first decide
whether the volume is broad, fresh, compressed, and clean enough to be a real
signal rather than bundled wallets, wash flow, or dev/team self-buying.

## Top Solana Meme Coin Case Studies, 2023-2026

Research date: 2026-07-06. Current market-cap snapshots change fast, so this
section separates current live ranking from mature historical runner analysis.

Follow-up scope note: the useful case studies are historical winners and prior
monster runners, not only the tokens ranked highest today. Current ranking is
context; the lesson is the run structure. Memhound should map each case to an
ignition lane: fresh-wallet cluster, ecosystem distribution, dormant
reactivation, community-takeover recovery, category rotation, presale/liquidity
shock, attention-account narrative, outside-crypto viral import, official event,
or chaos ignition.

Global archetypes to remember:

- DOGE: simple meme plus persistent community can keep reactivating for years.
- SHIB: supply events, burn/donation story, exchange reach, and community scale
  can turn token mechanics into narrative.
- PEPE: pure meme with no roadmap can still run when the symbol is instantly
  understood and holder/social velocity confirms it.

Current CoinGecko Solana meme category leaders at research time were roughly:
BONK, PENGU, TRUMP, WIF, FARTCOIN, ANSEM, BTW, USELESS, WOULD, and MELANIA.
For pattern research, the more useful mature case set is below because these
had clearer full-cycle traction histories.

Creation/open timestamps are UTC. If GMGN had a mint/open timestamp, use that.
If not, use earliest tracked DEX or pool creation time and treat it as market
open, not necessarily SPL mint creation.

### BONK

- Launch: airdrop on 2022-12-25; trading began around 2022-12-30. Earliest
  tracked DEX pool seen locally: 2022-12-20 21:10:46 UTC.
- Why it ran: Solana was wounded after FTX and needed a community comeback
  symbol. BONK gave half the supply to Solana ecosystem users, NFT communities,
  developers, artists, and collectors. It became a Solana identity token, not
  just a dog meme.
- Traction mechanics: wide airdrop, community ownership feeling, Solana recovery
  narrative, later CEX listings, and ongoing ecosystem integrations.
- Memhound lesson: chain-level sentiment plus broad distribution can matter more
  than one wallet. Track ecosystem-wide airdrop/distribution events and SOL beta.

### WIF

- First tracked DEX pool: 2023-11-20 19:54:30 UTC.
- Why it ran: extremely simple meme identity: literally just a dog with a hat.
  No forced utility, no complex roadmap, fully circulating vibe, and strong
  Solana CT distribution.
- Traction mechanics: Ansem and other crypto Twitter amplification, community
  meme discipline, major exchange listings, and the March 2024 Sphere Wif Hat
  campaign that raised about $700k and created a public spectacle.
- Memhound lesson: simple repeatable meme plus influencer-social proof can turn
  a quiet old token into a later winner. Do not only watch creation time; watch
  dormant tokens that suddenly get coordinated social/capital ignition.

### PENGU

- GMGN creation: 2024-11-29 23:13:41 UTC. First tracked DEX market:
  2024-12-17 12:46:06 UTC.
- Why it ran: pre-existing brand, Pudgy Penguins NFT holder base, retail toys,
  broad social reach, and a large airdrop claim event.
- Traction mechanics: tokenized an already-known consumer/NFT brand, allocated a
  large share to community holders, pulled Ethereum NFT attention into Solana
  liquidity, and had major exchange visibility.
- Memhound lesson: not all runners are trenches-native. Brand/event tokens need
  a separate launch-calendar and claim-window monitor.

### TRUMP

- GMGN creation: 2025-01-17 14:00:59 UTC. First tracked DEX pool:
  2025-01-18 02:01:33 UTC.
- Why it ran: official Donald Trump branding, direct social announcement, global
  political attention, inauguration-week timing, and immediate retail access.
- Traction mechanics: celebrity/politics attention, huge volume, major platform
  support, and market-wide Solana attention. Major risk: 80% supply controlled
  by Trump-affiliated entities with scheduled unlocks.
- Memhound lesson: celebrity confirmation beats normal wallet signals, but token
  concentration and unlocks make it dangerous. Treat as event-driven high-risk
  flow, not clean organic accumulation.

### FARTCOIN

- GMGN creation: 2024-10-18 06:05:06 UTC. Open: 2024-10-18 06:09:47 UTC.
- Why it ran: AI-agent meme meta plus a universally shareable absurd joke.
- Truth Terminal narrative: Truth Terminal was an AI/X persona experiment made
  by Andy Ayrey. It grew a cult following by posting strange, funny, autonomous
  AI-generated content and became tied to crypto through donated wallets and
  AI-inspired meme coins. Fartcoin's story was that the concept came out of this
  AI-agent culture loop, not from a normal roadmap/team. Traders bought the idea
  that this was one of the first big AI-born meme narratives.
- Traction mechanics: Pump.fun launch, AI-agent narrative, Truth Terminal/GOAT
  halo, broad humor, social virality, and later whale/treasury attention.
- Memhound lesson: detect narrative category shifts early. AI-agent provenance,
  AI wallet mentions, and cross-token attention from an existing narrative hub
  can matter as much as raw holders.

### POPCAT

- First tracked DEX pool: 2023-12-12 21:04:04 UTC.
- Why it ran: existing internet meme recognition plus the 2024 cat-coin rotation
  after dog coins. It became the first cat-themed crypto token to cross a major
  billion-dollar market-cap threshold.
- Traction mechanics: community takeover after early dev drama, token/social
  rights bought from the original developer, burned LP, zero taxes, fully
  circulating supply, major exchange/perp liquidity, and cat-coin narrative.
- Memhound lesson: CTO can be bullish after the first chaos if control risk is
  removed and community ownership becomes credible. Need track update authority,
  social-rights changes, and post-CTO volume quality.

### PNUT

- GMGN creation: 2024-10-31 14:21:41 UTC. Open: 2024-10-31 15:06:46 UTC.
- Why it ran: real-world viral outrage around Peanut the Squirrel, political and
  Elon-adjacent attention, then Binance listing.
- Traction mechanics: explosive external news narrative, early low-cap buys,
  rapid social sharing, CEX listing, and trader lottery stories.
- Important risk detail: reporting showed the creator sold almost immediately.
  The token still ran because the external narrative overwhelmed the dev-sold
  risk.
- Memhound lesson: dev sold is normally a first-entry stop sign, but it can turn
  into a second-party opportunity if outside narrative, volume, holders, and CEX
  attention become overwhelming.

### MELANIA

- GMGN creation: 2025-01-19 19:51:50 UTC. First tracked DEX pool:
  2025-01-19 21:08:29 UTC.
- Why it ran: direct follow-on from TRUMP, official Melania branding, same
  inauguration-week attention window, and rapid CEX/DEX access.
- Traction mechanics: celebrity/politics liquidity rotation, attention spillover
  from TRUMP, massive early volume, and novelty of a second official family
  token. It also pulled liquidity away from TRUMP.
- Risk: supply concentration, team allocation, unlock schedule, and fast decay
  once the event window cooled.
- Memhound lesson: related-token launches can drain or redirect liquidity from
  the first leader. Need monitor sibling launches and narrative cannibalization.

### BOME

- First tracked pool: 2024-03-14 07:26:47 UTC.
- Why it ran: created by Darkfarms, a known meme/Pepe artist, and launched into
  peak Solana meme appetite.
- Traction mechanics: presale raised 10,131 SOL versus much smaller initial
  expectations, which created instant liquidity and social proof. Large buy
  orders, immediate market cap expansion, and fast CEX listings turned it into a
  short-cycle mania.
- Memhound lesson: oversized presale participation plus known creator plus quick
  CEX listing is a separate launch pattern. Track presale inflow shock and known
  creator identity, but beware one-cycle exhaustion.

### SLERF

- Launch window: 2024-03.
- Why it ran: the presale disaster became the meme after funds were accidentally
  burned and the token still printed massive live volume.
- Traction mechanics: chaos, public attention, high liquidity, and the market's
  appetite for Solana presale mania.
- Memhound lesson: chaos can pump, but it is not a clean organic signal. Track it
  separately as `chaos-ignition` with smaller sizing and stricter exit rules.

### MEW

- First tracked pool: 2024-03-26 05:22:14 UTC.
- Why it ran: clean counter-position to dog memes: cat in a dogs world.
- Traction mechanics: 90% LP burn, 10% Solana-community airdrop, strong early
  transaction value, cat-coin narrative, and later brand/animation partnerships.
- Memhound lesson: tokenomics optics plus category rotation matters. Track LP
  burn, airdrop breadth, holder growth, and whether a token defines a new lane
  rather than copying an exhausted one.

### MOODENG

- Launch window: 2024-09.
- Why it ran: outside-crypto viral attention around a baby hippo imported a real
  internet trend into Solana meme markets.
- Traction mechanics: recognizable non-crypto meme, rapid social spread, fair
  launch optics, and Solana's appetite for animal memes.
- Memhound lesson: some winners start outside crypto. Add an `outside-crypto-
  viral` lane that watches news/X/TikTok-style trend imports, then validates on
  chain with holders, liquidity, and fresh-wallet flow.

### Cross-Case Pattern For Memhound

The repeat pattern is not simply that a top wallet buys a token. Most big Solana
memecoin winners had at least one of these ignition types:

- cultural ignition: a real meme, celebrity, political event, or internet story;
- distribution shock: airdrop, NFT community, presale, influencer wallet, or
  launchpad visibility;
- liquidity shock: pool depth, CEX/perp listing, or unusually high early SOL
  volume;
- narrative clarity: one sentence anyone can repeat;
- trust optics: LP burned, fully circulating, no tax, dev out, CTO, or at least
  risk that traders can understand quickly;
- social proof: smart wallets, influencers, CEX-funded fresh wallets, or
  community takeover;
- rotation meta: dog to cat, AI to absurd AI, political to celebrity, Solana
  comeback to Solana beta.

For Memhound, high early volume alone is not enough. The target signal is:
fresh-wallet cluster plus narrative heat plus clean enough risk plus
accelerating holders/volume plus smart/KOL overlap. Dev sold usually means no
first-entry buy, but PNUT proves a second-party trade can still exist if the
outside narrative becomes large enough.

## Profit-Taking Strategy Discussion Preserved

Initial defensive ladder proposed:

- recover principal early, usually around +80% to +120%;
- sell another slice around 3x;
- sell more around 5x to 7x;
- keep only a small moonbag after 10x;
- use this for normal risky memes where most tokens die quickly.

User correction: that ladder is too defensive for pure social-momentum winners.
Some Solana memes become attention black holes: volume expands, more eyes arrive,
holders grow, people dump older coins to chase the new leader, and the correct
move is to hold through early multiples instead of selling at 2x.

Revised regime-based strategy:

- weak or normal meme: scalp and de-risk early;
- clean but unproven meme: recover some principal, keep meaningful exposure;
- pure social-momentum monster: small entry size, high conviction hold, no major
  sell before the momentum has matured;
- category leader: trail by momentum break, not fixed price targets.

Monster-mode conditions to monitor:

- volume expands across 5m, 30m, 1h, and 6h instead of only spiking once;
- holder growth accelerates and new buyers keep arriving;
- fresh wallets keep buying after launch, not only snipers;
- smart/KOL wallets are not net dumping;
- liquidity deepens or stays healthy;
- market cap breaks clean psychological levels without instant rejection;
- social mentions accelerate on X, Telegram, Discord, and token dashboards;
- the token becomes the current meta and starts absorbing liquidity from older
  memes;
- related/sibling coins do not steal the narrative.

Exit logic for monster mode:

- do not sell simply because the position is up 2x;
- hold while social momentum, volume, holders, liquidity, and smart/KOL flow are
  still compounding;
- start exiting when volume expansion breaks, holder growth stalls, smart/KOL
  wallets dump, liquidity thins, dev/team wallets sell into strength, or a new
  sibling/meta token starts stealing attention.

Core rule: scalp weak memes, hold monsters. The hard problem for Memhound is not
the sell ladder; it is correctly identifying when a token has entered monster
mode.

Useful source anchors from this research:

- CoinGecko Solana Meme category for current live ranking.
- DexScreener/GMGN timestamps for creation/open or first market times.
- ChangeHero/Blockchain Council style BONK launch notes for airdrop and Solana
  comeback framing.
- CoinMarketCal/Bitstamp/Binance notes for WIF launch, community, and Sphere
  campaign.
- Decrypt/Binance notes for PENGU launch, claim, and Pudgy distribution.
- TRM Labs/Crypto.com notes for TRUMP launch, supply, and concentration.
- Binance Academy/Wired/TechCrunch notes for Truth Terminal and Fartcoin.
- Phemex/Robinhood-style notes for POPCAT launch, CTO, and cat-coin narrative.
- DLNews/Binance notes for PNUT dev sale, viral story, and listing effects.
- BeInCrypto/TradingView/CryptoRank notes for BOME presale and listing mania.
- Bitfinex/Uphold/Gemini notes for MEW launch, LP burn, and airdrop model.
