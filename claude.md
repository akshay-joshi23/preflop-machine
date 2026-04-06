# Poker Fold Assistant

## What this is
Playwright-based auto-fold bot for PokerNow.club on Mac.

## Key constants
- FOLD_BUTTON_X, FOLD_BUTTON_Y — calibrated screen coords for fold button
- Equity threshold: 55% (top ~10% of hands)
- Loop interval: 2 seconds

## Rules
- Never remove the --dry-run flag logic
- Always debounce — never act twice on the same hand
- Keep all DOM parsing logic in a single parse_cards() function