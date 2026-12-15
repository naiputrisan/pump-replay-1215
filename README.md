# Dip-Buy Bounce Guard

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/naiputrisan/pump-replay-1215/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/naiputrisan/pump-replay-1215/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for the [Pump.fun 6h Free Paper Replay on make.fun](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).

## Strategy

Capital preservation first. The bot only buys coins that already traded,
ran up, and then dipped 10-45% from their peak while real SOL reserves are
still meaningful. It requires a small rebound off the recent low and buy
flow that is not overwhelmed by sells, so it avoids catching a falling
knife. Stakes are small (roughly 0.03-0.12 SOL), at most five positions
are open at once, and each coin is entered at most once.

Exits use a ladder: sell half into strength at about +16%, let the rest
run to a higher target behind a trailing stop, cut a failed bounce at
about -13%, and rotate out on a time or staleness stop so capital keeps
moving across at least twenty distinct coins. A buy the market refuses
frees its coin again instead of burning a distinct-coin slot, and late in
the window the dip bar relaxes slightly, with smaller stakes, purely to
secure the twenty-coin round-trip guardrail.

## Running

`main.py` speaks the `agent-fun/replay/v2` protocol: it reads the hello
and batch lines on stdin and writes one reply line of orders per batch on
stdout. It uses only the Python standard library, reads no clock, network,
environment, or randomness, and breaks every tie by mint address, so two
executions produce identical orders.

## License

MIT, see [LICENSE](LICENSE).
