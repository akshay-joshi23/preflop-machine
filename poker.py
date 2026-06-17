#!/usr/bin/env python3
"""
Poker Auto-Fold + GTO Preflop Assistant for PokerNow.club
Attaches to an existing Chrome session via remote debugging port.
"""

import argparse
import atexit
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

from playwright.sync_api import sync_playwright, Error as PlaywrightError

# ── Constants ─────────────────────────────────────────────────────────────────
LOOP_INTERVAL = 5
CDP_URL = "http://localhost:9222"

RANK_VAL = {
    'A': 14, 'K': 13, 'Q': 12, 'J': 11, 'T': 10,
    '9': 9,  '8': 8,  '7': 7,  '6': 6,  '5': 5,
    '4': 4,  '3': 3,  '2': 2,
}

# ── Playable hand range (existing fold logic) ─────────────────────────────────
PLAYABLE_PAIRS = {'A', 'K', 'Q', 'J', 'T', '9', '8', '7'}
PLAYABLE_SUITED = {
    ('A', 'K'), ('A', 'Q'), ('A', 'J'), ('A', 'T'),
    ('K', 'Q'), ('K', 'J'), ('K', 'T'),
    ('Q', 'J'), ('J', 'T'), ('T', '9'), ('9', '8'),
    ('7', '2'),
}
PLAYABLE_OFFSUIT = {
    ('A', 'K'), ('A', 'Q'), ('A', 'J'), ('A', 'T'), ('K', 'Q'),
    ('7', '2'),
}

# ── GTO chart data (from preflop-viewer) ──────────────────────────────────────
CHART: dict[str, dict[str, str]] = json.loads(
    (pathlib.Path(__file__).parent / "preset_data.json").read_text()
)

# Position name mapping (internal position names → chart key fragments)
POS_KEY = {
    "UTG": "utg", "UTG1": "utgp1", "UTG2": "utgp2",
    "LJ": "lj", "HJ": "hj", "CO": "co",
    "BTN": "btn", "SB": "sb", "BB": "bb",
}

# Build scenario lookup tables from chart keys.
# Some chart keys consolidate multiple villain positions,
#   e.g. "facing_rfi_lj_vs_utg_utgp1" covers villain=UTG and villain=UTG+1.
# We expand these into per-(hero, villain) pair lookups.
_FACING_RFI: dict[tuple[str, str], str] = {}   # (hero_key, villain_key) → chart key
_VS_3BET: dict[tuple[str, str], str] = {}       # (hero_key, villain_key) → chart key

for _k in CHART:
    if _k.startswith("facing_rfi_"):
        _rest = _k[len("facing_rfi_"):]          # e.g. "lj_vs_utg_utgp1"
        _hero, _vs = _rest.split("_vs_")          # "lj", "utg_utgp1"
        for _v in _vs.split("_"):                  # ["utg", "utgp1"]
            _FACING_RFI[(_hero, _v)] = _k
    elif _k.startswith("vs_3bet_"):
        _rest = _k[len("vs_3bet_"):]
        _hero, _vs = _rest.split("_vs_")
        for _v in _vs.split("_"):
            _VS_3BET[(_hero, _v)] = _k

# Action type classification
RAISE_ACTIONS = frozenset({
    "raise", "raise_value", "raise_bluff",
    "threebet_value", "threebet_bluff",
    "fourbet_value", "fourbet_bluff",
})

# These hands are never auto-folded regardless of chart decision or missing chart.
NEVER_FOLD = frozenset({"AA", "KK", "QQ", "JJ", "AKs", "AKo", "72s", "72o"})

# ── Card parsing DOM maps ─────────────────────────────────────────────────────
RANK_MAP = {
    "card-s-A": "A", "card-s-K": "K", "card-s-Q": "Q", "card-s-J": "J",
    "card-s-T": "T", "card-s-9": "9", "card-s-8": "8", "card-s-7": "7",
    "card-s-6": "6", "card-s-5": "5", "card-s-4": "4", "card-s-3": "3", "card-s-2": "2",
}
SUIT_MAP = {"card-c": "c", "card-h": "h", "card-d": "d", "card-s": "s"}


# ── Hand helpers ──────────────────────────────────────────────────────────────

def hand_key(cards: list[str]) -> str:
    """Normalize two cards to GTO table key, e.g. 'AKs', 'AKo', 'AA'."""
    r1, s1 = cards[0][0], cards[0][1]
    r2, s2 = cards[1][0], cards[1][1]
    if r1 == r2:
        return r1 + r2
    hi, lo = (r1, r2) if RANK_VAL[r1] > RANK_VAL[r2] else (r2, r1)
    return hi + lo + ("s" if s1 == s2 else "o")


def is_playable(cards: list[str]) -> bool:
    r1, r2 = cards[0][0], cards[1][0]
    s1, s2 = cards[0][1], cards[1][1]
    if r1 == r2:
        return r1 in PLAYABLE_PAIRS
    hi, lo = (r1, r2) if RANK_VAL[r1] > RANK_VAL[r2] else (r2, r1)
    return (hi, lo) in (PLAYABLE_SUITED if s1 == s2 else PLAYABLE_OFFSUIT)


# ── Position helpers ──────────────────────────────────────────────────────────

POS_MAPS: dict[int, dict[int, str]] = {
    2: {0:"BTN",1:"BB"},
    3: {0:"BTN",1:"SB",2:"BB"},
    4: {0:"BTN",1:"SB",2:"BB",3:"UTG"},
    5: {0:"BTN",1:"SB",2:"BB",3:"UTG",4:"CO"},
    6: {0:"BTN",1:"SB",2:"BB",3:"UTG",4:"HJ",5:"CO"},
    7: {0:"BTN",1:"SB",2:"BB",3:"UTG",4:"LJ",5:"HJ",6:"CO"},
    8: {0:"BTN",1:"SB",2:"BB",3:"UTG",4:"UTG1",5:"LJ",6:"HJ",7:"CO"},
    9: {0:"BTN",1:"SB",2:"BB",3:"UTG",4:"UTG1",5:"UTG2",6:"LJ",7:"HJ",8:"CO"},
    10:{0:"BTN",1:"SB",2:"BB",3:"UTG",4:"UTG1",5:"UTG2",6:"UTG3",7:"LJ",8:"HJ",9:"CO"},
}


def seat_to_position(seat: int, dealer_seat: int, seat_nums: list[int]) -> str | None:
    """Convert any seat number to a position string given table state."""
    total = len(seat_nums)
    try:
        dealer_idx = seat_nums.index(dealer_seat)
        target_idx = seat_nums.index(seat)
    except ValueError:
        return None
    offset = (target_idx - dealer_idx) % total
    pos_map = POS_MAPS.get(total, POS_MAPS[9])
    return pos_map.get(offset, f"POS{offset}")


# ── DOM scraping ──────────────────────────────────────────────────────────────

def parse_cards(page) -> list[str] | None:
    """Scrape hole cards from the DOM. Returns two-card list or None."""
    try:
        class_lists = page.evaluate("""
            () => {
                const container = document.querySelector('div.table-player-cards');
                if (!container) return null;
                return Array.from(container.querySelectorAll('div')).map(el =>
                    Array.from(el.classList)
                );
            }
        """)
    except PlaywrightError as exc:
        raise exc

    if not class_lists:
        return None

    cards: list[str] = []
    for cls_list in class_lists:
        cls_set = set(cls_list)
        if "card-container" not in cls_set:
            continue
        suit_char = next((c for k, c in SUIT_MAP.items() if k in cls_set), None)
        rank_char = next(
            (RANK_MAP[k] for k in sorted(RANK_MAP, key=len, reverse=True) if k in cls_set),
            None,
        )
        if suit_char and rank_char:
            cards.append(rank_char + suit_char)
        if len(cards) == 2:
            break

    return cards if len(cards) == 2 else None


def parse_table_state(page) -> dict | None:
    """
    Single DOM call to get: dealer seat, hero seat, all seats, and per-seat bets.
    Returns dict with dealerSeat, mySeat, seatNums, seatBets or None.
    """
    return page.evaluate("""
        () => {
            const dealerCtn = document.querySelector('.dealer-button-ctn');
            if (!dealerCtn) return null;
            const dealerMatch = Array.from(dealerCtn.classList)
                .map(c => c.match(/^dealer-position-(\\d+)$/))
                .find(Boolean);
            if (!dealerMatch) return null;
            const dealerSeat = parseInt(dealerMatch[1]);

            const myEl = document.querySelector('.you-player');
            if (!myEl) return null;
            const myMatch = Array.from(myEl.classList)
                .map(c => c.match(/^table-player-(\\d+)$/))
                .find(Boolean);
            if (!myMatch) return null;
            const mySeat = parseInt(myMatch[1]);

            const seatNums = Array.from(document.querySelectorAll('.table-player'))
                .map(el => {
                    const m = Array.from(el.classList)
                        .map(c => c.match(/^table-player-(\\d+)$/))
                        .find(Boolean);
                    return m ? parseInt(m[1]) : null;
                })
                .filter(n => n !== null)
                .sort((a, b) => a - b);

            // Collect per-seat bet amounts.
            // PokerNow bet values are in <p class="table-player-bet-value">
            // inside containers; we walk up from each to find seat association.
            const seatBets = {};
            const betEls = document.querySelectorAll('p.table-player-bet-value');
            for (const el of betEls) {
                const m = el.textContent.match(/^([\\d.]+)/);
                if (!m) continue;
                const amount = parseFloat(m[1]);
                if (amount <= 0) continue;

                // Walk up DOM looking for a class with a seat number
                let node = el.parentElement;
                let seat = null;
                for (let depth = 0; node && depth < 5; depth++) {
                    if (node.classList) {
                        for (const cls of node.classList) {
                            const sm = cls.match(/(?:table-player-bet-ctn-|table-player-)(\\d+)$/);
                            if (sm) { seat = parseInt(sm[1]); break; }
                        }
                    }
                    if (seat !== null) break;
                    node = node.parentElement;
                }
                if (seat !== null) seatBets[seat] = amount;
            }

            return { dealerSeat, mySeat, seatNums, seatBets };
        }
    """)


def parse_position_from_state(state: dict) -> tuple[str, int]:
    """Extract hero position and total players from table state."""
    total = len(state["seatNums"])
    if total < 2:
        return "??", 0
    position = seat_to_position(state["mySeat"], state["dealerSeat"], state["seatNums"])
    return (position or "??"), total


def parse_action(page) -> dict:
    """
    Read preflop betting action from confirmed PokerNow DOM structure.
    Each player with a bet shows: <p class="table-player-bet-value">NbbM</p>
    No action-type classes — action inferred from amounts:
      ≤ 0.6BB  → SB blind, ignored
      ~1BB     → BB blind OR limp
      > 1.1BB  → a raise (distinct levels = raise count)
    """
    amounts: list[float] = page.evaluate("""
        () => {
            return Array.from(document.querySelectorAll('p.table-player-bet-value'))
                .map(el => {
                    const m = el.textContent.match(/^([\\d.]+)/);
                    return m ? parseFloat(m[1]) : null;
                })
                .filter(v => v !== null && v > 0);
        }
    """) or []

    if not amounts:
        return {"facing": "unopened", "num_callers": 0, "raise_bb": 0.0, "limpers": 0}

    at_bb   = [a for a in amounts if 0.9 <= a <= 1.1]
    limpers = max(0, len(at_bb) - 1)

    raise_levels = sorted(set(round(a, 1) for a in amounts if a > 1.1))
    num_raises   = len(raise_levels)
    top_raise_bb = raise_levels[-1] if raise_levels else 0.0

    num_callers = max(0, sum(1 for a in amounts if abs(a - top_raise_bb) < 0.2) - 1) if num_raises else 0

    if num_raises == 0:
        if limpers:
            return {"facing": "limp", "num_callers": 0, "raise_bb": 0.0, "limpers": limpers}
        return {"facing": "unopened", "num_callers": 0, "raise_bb": 0.0, "limpers": 0}
    if num_raises == 1:
        return {"facing": "single_raise", "num_callers": num_callers, "raise_bb": top_raise_bb, "limpers": 0}
    if num_raises == 2:
        return {"facing": "3bet", "num_callers": num_callers, "raise_bb": top_raise_bb, "limpers": 0}
    return {"facing": "4bet", "num_callers": num_callers, "raise_bb": top_raise_bb, "limpers": 0}


def find_villain_position(state: dict) -> str | None:
    """
    Identify the villain's position from seat-level bet data.
    Villain = player with the highest bet who is NOT hero.
    Returns position string or None if can't determine.
    """
    seat_bets = state.get("seatBets", {})
    my_seat   = state["mySeat"]

    # Find the non-hero seat with the highest bet above a blind (> 1.1 BB)
    best_seat = None
    best_amount = 0.0
    for seat_str, amount in seat_bets.items():
        seat = int(seat_str)
        if seat == my_seat:
            continue
        if amount > 1.1 and amount > best_amount:
            best_amount = amount
            best_seat = seat

    if best_seat is None:
        return None

    return seat_to_position(best_seat, state["dealerSeat"], state["seatNums"])


def is_my_turn(page) -> bool:
    """Return True when it's our turn — PokerNow adds 'decision-current' to .you-player."""
    return bool(page.evaluate("""
        () => {
            const myEl = document.querySelector('.you-player');
            return !!(myEl && myEl.classList.contains('decision-current'));
        }
    """))


def is_preflop(page) -> bool:
    """
    Return True if no community cards have been dealt yet.
    PokerNow renders community cards inside .table-cards as .card-container elements.
    If any are visible, we're postflop — bot should do nothing.
    """
    return bool(page.evaluate("""
        () => {
            const tableCards = document.querySelector('.table-cards');
            if (!tableCards) return true;
            return tableCards.querySelectorAll('.card-container').length === 0;
        }
    """))


# ── GTO logic ─────────────────────────────────────────────────────────────────

def get_gto_scenario(hero_pos: str, villain_pos: str | None,
                     action: dict) -> str | None:
    """
    Map (hero position, villain position, action) to a CHART scenario key.
    Returns None if no matching chart exists.
    """
    facing   = action.get("facing", "unknown")
    hero_key = POS_KEY.get(hero_pos)
    if not hero_key:
        return None

    if facing == "unopened":
        if hero_key == "bb":
            # BB is last to act in an unraised pot — just check, no chart needed.
            return "__bb_check__"
        key = f"rfi_{hero_key}"
        return key if key in CHART else None

    if facing == "limp":
        # No general "vs limp" charts — fall back to RFI for iso-raise hands.
        # BB vs limp: no chart in this dataset, alert manually.
        if hero_key == "bb":
            return None
        key = f"rfi_{hero_key}"
        return key if key in CHART else None

    villain_key = POS_KEY.get(villain_pos) if villain_pos else None

    if facing == "single_raise":
        # SB facing a BB raise means SB limped and BB iso-raised.
        if hero_key == "sb" and villain_key == "bb":
            return "sb_limp_vs_bb_raise" if "sb_limp_vs_bb_raise" in CHART else None

        if villain_key:
            key = _FACING_RFI.get((hero_key, villain_key))
            if key:
                return key
        # Fallback: if we can't determine villain, use the tightest chart
        # (villain = earliest position available for this hero)
        for early_pos in ["utg", "utgp1", "utgp2", "lj", "hj", "co", "btn", "sb"]:
            fallback = _FACING_RFI.get((hero_key, early_pos))
            if fallback:
                return fallback
        return None

    if facing == "3bet":
        if villain_key:
            key = _VS_3BET.get((hero_key, villain_key))
            if key:
                return key
        # Fallback: tightest 3bet response chart for this hero
        for late_pos in ["utg", "utgp1", "utgp2", "lj", "hj", "co", "btn", "sb", "bb"]:
            fallback = _VS_3BET.get((hero_key, late_pos))
            if fallback:
                return fallback
        return None

    if facing == "4bet":
        # No separate 4bet-response charts in this dataset.
        # The vs_3bet charts already contain fourbet actions for when we 3bet.
        # If we're facing a 4bet (we opened, they 3bet, we 4bet... no, that means
        # WE 4bet). If we opened and they 4bet us (3 raise levels), no chart.
        return None

    return None


# Action label mapping for display
_ACTION_LABELS = {
    "raise":           ("RAISE",       "🚀"),
    "raise_value":     ("RAISE",       "🚀"),
    "raise_bluff":     ("RAISE BLUFF", "🃏"),
    "threebet_value":  ("3BET VALUE",  "🚀"),
    "threebet_bluff":  ("3BET BLUFF",  "🃏"),
    "fourbet_value":   ("4BET VALUE",  "🚀"),
    "fourbet_bluff":   ("4BET BLUFF",  "🃏"),
    "call":            ("CALL",        "📞"),
    "limp":            ("LIMP",        "📞"),
}


def gto_alert(cards: list[str], position: str, villain_pos: str | None,
              action: dict, dry_run: bool, page) -> str:
    """
    Look up GTO action, alert on raise/call, fold on fold.
    In GTO mode this is the single source of truth for all decisions.
    Returns short status string.
    """
    scenario  = get_gto_scenario(position, villain_pos, action)
    hk        = hand_key(cards)
    facing    = action.get("facing", "?").replace("_", " ")
    cards_str = "".join(cards)
    vs_str    = f"vs {facing}" + (f" ({villain_pos})" if villain_pos else "")

    if scenario is None:
        # No chart for this spot — never auto-fold, alert and hand off to human.
        prefix = "🚨 PREMIUM — " if hk in NEVER_FOLD else "⚠️  "
        msg = f"{prefix}NO CHART — act manually: {cards_str} {position} {vs_str}"
        print(f"\n  {msg}\n")
        if not dry_run:
            _blare("No chart, act manually!")
        return "no chart — manual"

    if scenario == "__bb_check__":
        # BB is last to act in an unraised pot — check, no sound/notification needed.
        print(f"  check — {cards_str} BB (unraised pot)")
        return "check"

    decision  = CHART.get(scenario, {}).get(hk, "fold")

    if decision in RAISE_ACTIONS:
        label, emoji = _ACTION_LABELS.get(decision, ("RAISE", "🚀"))
        msg = f"{emoji} {label} — {cards_str} {position} {vs_str}"
        print(f"\n  {msg}\n")
        if not dry_run:
            _blare(f"{label}! {label}!")
        return f"{label} {emoji}"

    if decision in ("call", "limp"):
        label, emoji = _ACTION_LABELS.get(decision, ("CALL", "📞"))
        msg = f"{emoji} {label} — {cards_str} {position} {vs_str}"
        print(f"\n  {msg}\n")
        if not dry_run:
            _blare(f"{label}! {label}!")
        return f"{label} {emoji}"

    # Safety net: never auto-fold premium hands regardless of chart decision.
    if hk in NEVER_FOLD:
        msg = f"🚨 PREMIUM — act manually (chart says fold): {cards_str} {position} {vs_str}"
        print(f"\n  {msg}\n")
        if not dry_run:
            _blare("Premium hand! Act manually!")
        return "premium — manual"

    # fold — GTO says fold for this hand/position/action
    do_fold(page, dry_run)
    return "fold"


# ── Actions ───────────────────────────────────────────────────────────────────

def do_fold(page, dry_run: bool) -> None:
    _stop_blare()
    if dry_run:
        print("  [DRY-RUN] would click fold button via DOM")
        return
    page.evaluate("""
        () => {
            const btn = Array.from(document.querySelectorAll('button'))
                .find(b => b.textContent.trim().toLowerCase() === 'fold');
            if (btn) btn.click();
        }
    """)


_blare_proc: subprocess.Popen | None = None


def _blare(spoken: str) -> None:
    """LOUD attention-grabbing alarm — max volume klaxon + spoken alert,
    looping in the background until _stop_blare() is called."""
    global _blare_proc
    _stop_blare()
    safe = spoken.replace("'", "")
    script = (
        "osascript -e 'set volume output volume 100';"
        " while true; do"
        "   afplay /System/Library/Sounds/Submarine.aiff;"
        f"  say -v Daniel '{safe}';"
        " done"
    )
    _blare_proc = subprocess.Popen(
        ["bash", "-c", script],
        preexec_fn=os.setsid,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_blare() -> None:
    """Kill any running blare alarm. Safe to call when nothing is playing."""
    global _blare_proc
    if _blare_proc is None:
        return
    try:
        os.killpg(os.getpgid(_blare_proc.pid), signal.SIGTERM)
    except (ProcessLookupError, OSError):
        pass
    _blare_proc = None


atexit.register(_stop_blare)


def do_strong_hand_alert(cards: list[str], dry_run: bool) -> None:
    card_str = " ".join(cards)
    print(f"\n  🃏 STRONG HAND — PAY ATTENTION: {card_str}\n")
    if dry_run:
        print("  [DRY-RUN] would blare alarm")
        return
    _blare("Strong hand! Play this hand!")


# ── Main loop ─────────────────────────────────────────────────────────────────

def run(dry_run: bool, gto: bool) -> None:
    tags = []
    if dry_run: tags.append("DRY-RUN")
    if gto:     tags.append("GTO")
    tag_str = f" [{', '.join(tags)}]" if tags else ""
    print(f"Starting Poker Fold Assistant{tag_str} …")
    print(f"Connecting to Chrome at {CDP_URL}")

    prev_cards:    list[str] | None = None
    prev_gto_hand: str | None       = None
    loop_count           = 0
    no_cards_streak      = 0
    player_acted_preflop = False  # True once hero voluntarily bets/calls this hand

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=8000)
        except Exception as exc:
            print(f"[ERROR] Cannot connect to Chrome: {exc}")
            print("Fix: quit Chrome fully, then run `pokernow`, wait 2s, then retry.")
            sys.exit(1)

        context = browser.contexts[0] if browser.contexts else None
        if context is None:
            print("[ERROR] No browser context found. Open PokerNow in Chrome first.")
            sys.exit(1)

        page = next(
            (p for p in context.pages if "pokernow" in p.url.lower()),
            context.pages[0] if context.pages else None,
        )
        if page is None:
            print("[ERROR] No open tabs found.")
            sys.exit(1)

        print(f"Attached to tab: {page.url}\n")

        while True:
            loop_count += 1
            try:
                cards = parse_cards(page)
            except PlaywrightError as exc:
                print(f"[loop {loop_count}] Playwright error: {exc} — retrying …")
                time.sleep(LOOP_INTERVAL)
                continue
            except Exception as exc:
                print(f"[loop {loop_count}] Unexpected error: {exc} — retrying …")
                time.sleep(LOOP_INTERVAL)
                continue

            if cards is None:
                if no_cards_streak == 0:
                    # Cards just disappeared — hand ended, kill any leftover alarm.
                    _stop_blare()
                no_cards_streak += 1
                print(f"[loop {loop_count}] No cards visible — waiting …")
                if no_cards_streak == 4:
                    _blare("Check your cards! Act manually!")
                prev_gto_hand = None
                time.sleep(LOOP_INTERVAL)
                continue

            no_cards_streak = 0

            # New hand dealt (or cards reappeared) — stop any leftover alarm.
            if prev_cards is not None and cards != prev_cards:
                _stop_blare()

            # ── GTO branch ───────────────────────────────────────────────────
            if gto:
                if not is_preflop(page):
                    # Postflop — preflop alert no longer applies.
                    _stop_blare()
                    print(f"[loop {loop_count}] Cards: {''.join(cards)} | postflop — standing by")
                    time.sleep(LOOP_INTERVAL)
                    continue
                try:
                    state = parse_table_state(page)
                    if state:
                        position, total_players = parse_position_from_state(state)
                        villain_pos = find_villain_position(state)
                        # Detect if hero has voluntarily put chips in (bet/call, not just a blind)
                        hero_bet = state.get("seatBets", {}).get(str(state["mySeat"]), 0)
                        if hero_bet > 1.1:
                            if not player_acted_preflop:
                                _stop_blare()
                            player_acted_preflop = True
                    else:
                        position, total_players = "??", 0
                        villain_pos = None

                    action     = parse_action(page)
                    my_turn    = is_my_turn(page)
                    facing_str = action.get("facing", "?").replace("_", " ")

                    gto_status = "waiting"
                    if my_turn:
                        hand_id = hand_key(cards) + position + action.get("facing", "")
                        if hand_id != prev_gto_hand:
                            if player_acted_preflop:
                                print(f"  ⚠️  You already acted — skipping auto-fold, take over manually")
                                gto_status = "you acted — manual"
                            else:
                                gto_status    = gto_alert(cards, position, villain_pos,
                                                          action, dry_run, page)
                            prev_gto_hand = hand_id
                        else:
                            gto_status = "alerted"

                    villain_tag = f" vs {villain_pos}" if villain_pos else ""
                    print(
                        f"[loop {loop_count}] Cards: {''.join(cards)} | "
                        f"Position: {position} ({total_players}p) | "
                        f"Action: {facing_str}{villain_tag} | "
                        f"GTO: {gto_status}"
                    )
                except Exception as exc:
                    print(f"[loop {loop_count}] GTO error: {exc}")

            # ── Non-GTO mode: position-blind fold/alert using is_playable ────
            if not gto:
                if cards != prev_cards:
                    player_acted_preflop = False
                    prev_cards = cards
                    if is_playable(cards):
                        print(f"[loop {loop_count}] {' '.join(cards)} | Action: PLAY")
                        do_strong_hand_alert(cards, dry_run)
                    else:
                        print(f"[loop {loop_count}] {' '.join(cards)} | Action: FOLD")
                        do_fold(page, dry_run)
                else:
                    print(f"[loop {loop_count}] {' '.join(cards)} | same hand — skipping")
            elif cards != prev_cards:
                prev_cards = cards  # still track hand changes for debounce reset
                player_acted_preflop = False

            time.sleep(LOOP_INTERVAL)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PokerNow auto-fold + GTO assistant")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Log actions without clicking or playing sounds",
    )
    parser.add_argument(
        "--gto", action="store_true",
        help="Enable GTO preflop position+action alerting",
    )
    args = parser.parse_args()
    run(dry_run=args.dry_run, gto=args.gto)
