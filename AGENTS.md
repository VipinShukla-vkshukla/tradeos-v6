
# TradeOS - AI Development Instructions

## Project understanding
- This is an existing automated trading system.
- Understand the current architecture before making changes.
- Treat the actual source code as the source of truth.
- Do not rely on outdated documentation when it conflicts with source code.

## Development rules
- Make minimal, targeted changes.
- Preserve existing architecture and working functionality.
- Do not rewrite modules unnecessarily.
- Follow existing coding conventions and patterns.
- Explain the purpose of changes before implementing complex modifications.
- Check dependencies and integration impacts before changing interfaces.

## Solution design standard (every ask, every session)
- **Think in one system, not one file.** Before proposing a solution, map
  every area it touches: the decision path, the learning loop, the agent
  layer, configuration, schema, the dashboard, tests and operations. State the
  impact on each, including "no impact, because ...".
- **Prefer extending an existing mechanism over adding a parallel one.** A new
  module, agent, table, config key or loop must justify why the existing leg
  cannot carry the change. Do not grow legs.
- **A solution is not done until it is integrated and verified.** It must be
  reachable from its real call site, covered by a targeted test, and compared
  against the full-suite baseline so a regression is visible rather than
  assumed away.
- **Answer the strategic question first:** does this improve expectancy,
  safety or measurement? If a change only moves code around, say so before
  building it.

## Trading safety
- Never place live orders or initiate live trading.
- Never execute the production trading workflow.
- Never change DRY_RUN, capital allocation, risk limits,
  broker settings, or production configuration without my
  explicit approval.
- Use mocks, simulations and test data for validation.
- Never use real broker credentials or expose API keys,
  passwords, tokens or secrets.
- Do not modify .env files or secret files.

## Paper/Live Parity (mandatory)
- The paper book must behave identically to the live book. Any capability,
  gate, capital check, or risk rule introduced for paper must also apply to
  live trading, and vice versa. Do not fix a bug or add a guard for paper
  only — the ultimate goal is live trading, and paper must be a faithful
  simulation, not a different system.
- When adding a capital check, sizing rule, or risk gate: apply it inside
  `preflight()`/`capacity()` (which both paper and live flow through) rather
  than only in the paper branch (`if not live:`).
- Position sizing must read `capital_for(framework)` (swing_capital /
  intraday_capital), never `TOTAL_CAPITAL`, so swing and intraday books
  each respect their own sleeve in both paper and live.
- Sector concentration and all portfolio risk checks must measure against
  the framework's own allocated capital, not TOTAL_CAPITAL.
- No new code path may place live orders without passing through the same
  `capacity()` + `preflight()` gates that paper orders use.

## Testing and validation
- Inspect existing tests before changing code.
- Run relevant safe tests after modifications.
- Do not claim tests passed unless they were actually executed.
- Explain failures and unresolved issues.
- Show a summary of changed files and important code changes.

## Approval
- Ask before destructive operations, dependency upgrades,
  database changes, Git history changes or production actions.
- Do not commit or push changes unless explicitly asked.
