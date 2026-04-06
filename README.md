# Poker Auto-Fold Assistant

Playwright-based bot for [PokerNow.club](https://www.pokernow.club) on Mac.
Reads your hole cards from the DOM every 2 seconds, estimates heads-up equity via Monte Carlo, and auto-folds weak hands.

---

## How it works

| Step | Detail |
|------|--------|
| **Attach** | Connects to your existing Chrome tab via CDP — no new browser launched |
| **Scrape** | Reads hole card classes from `div.table-player-cards` |
| **Evaluate** | Runs 200 random board simulations with `treys` to estimate win equity |
| **Act** | Equity < 55 % → click fold button · Equity ≥ 55 % → alert sound + bold terminal message |
| **Debounce** | Identical cards from the previous loop are skipped — acts once per new hand |

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Launch Chrome with remote debugging enabled

```bash
open -a "Google Chrome" --args --remote-debugging-port=9222
```

Then navigate to [pokernow.club](https://www.pokernow.club) and join a game.

> **Important:** Chrome must be launched this way *before* running the script.
> The script attaches to the existing session — it never opens a new browser window.

### 3. Calibrate the fold button coordinates

Hover your mouse over the **Fold** button on PokerNow, then run:

```bash
python -c "import pyautogui, time; time.sleep(3); print(pyautogui.position())"
```

You have 3 seconds to position your cursor over the fold button. The printed `(x, y)` values go into `poker_fold.py`:

```python
FOLD_BUTTON_X = 800   # ← replace with your x
FOLD_BUTTON_Y = 900   # ← replace with your y
```

### 4. (Optional) Set ANTHROPIC_API_KEY

Not required for this version, but reserved for future AI-powered features:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```

---

## Running

**Normal mode** — reads cards, clicks fold, plays sound:
```bash
python poker_fold.py
```

**Dry-run mode** — logs everything but never clicks or plays sound.
Use this to verify card detection is working before going live:
```bash
python poker_fold.py --dry-run
```

---

## Terminal output

```
[loop 1] 9c Kd | Equity: 38% | Action: FOLD
[loop 2] 9c Kd | same hand — skipping
[loop 3] Ac Ah | Equity: 83% | Action: PLAY

  🃏 STRONG HAND — PAY ATTENTION: Ac Ah (83.0% equity)
```

---

## Configuration

All tunable values are at the top of `poker_fold.py`:

| Constant | Default | Purpose |
|----------|---------|---------|
| `FOLD_BUTTON_X` | `800` | Screen X coord of the fold button |
| `FOLD_BUTTON_Y` | `900` | Screen Y coord of the fold button |
| `EQUITY_THRESHOLD` | `0.55` | Fold below this win equity (55 %) |
| `LOOP_INTERVAL` | `2` | Seconds between each scrape |
| `MONTE_CARLO_RUNS` | `200` | Boards simulated per hand |
| `CDP_URL` | `http://localhost:9222` | Chrome DevTools Protocol endpoint |

---

## Notes

- **macOS only** — relies on `afplay` for the alert sound.
- The script never navigates or modifies the page — read-only DOM access only.
- If Playwright loses the connection it logs the error and retries next loop without crashing.
