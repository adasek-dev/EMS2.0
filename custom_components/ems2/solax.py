"""Adaptér SolaX (integrace SolaX Modbus): obecný povel EMS 2.0 → Mode 1 / Mode 8.

Čistá logika bez závislosti na Home Assistantu (dá se testovat samostatně). Vstupem je
funkce get_state(entity_id) → (stav, atributy) a povel; výstupem seznam volání služeb
(domain, service, data), která integrace provede v daném pořadí.

Převzato z Node-RED „6 · EXECUTOR“ v3.35 (jen část provedení, ekonomika je teď na serveru):
    self_use   Mode 1 Disabled, Mode 8 Disabled                (Normal Mode, nesymetrický výstup)
    hold       Mode 8 „Enabled No Discharge“
    charge     Mode 1 „Enabled Grid Control“, cílový odběr ze sítě = +W
    sell       Mode 1 „Enabled Grid Control“, cílový odběr = −W (dodávka)
    pv_export  Mode 8 „Enabled Feedin Priority“
    no_export  Mode 8 „Negative Injection Price“
Zkušebně (mode8_grid): charge a sell přes Mode 8/9 „Enabled Grid Control“, push power = cíl na elektroměru
(+ dodávka, − odběr) místo Mode 1.
Pojistky: autorepeat 900 s a watchdog (≤ 60 s zbývá → znovu Trigger), přechod Mode 8 → Mode 1
bez zrušení prodeje (v3.19), výpadek čtení („unknown“ select) přečká bez vypnutí řízení a pak povel
pošle celý znovu, reset zaseknutí v (R) módu po 2 min. Ztracený povel (volání služby selhalo, nebo select v HA
neodpovídá tomu, co jsme poslali) se pošle znovu hned v dalším cyklu, po minutě pokusů už jen jednou za minutu.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

Call = tuple[str, str, dict]
GetState = Callable[[str], tuple[str | None, dict]]

MODE1_AUTOREPEAT_S = 900
MODE8_AUTOREPEAT_S = 900
MODE8_DURATION_S = 20        # platnost jednoho zápisu dálkového řízení (number.solax_remotecontrol_duration) – vždy 20 s
WATCHDOG_S = 60
STUCK_AFTER_S = 120
STUCK_COOLDOWN_S = 300
TARGET_DELTA_W = 300
RETRY_FAST = 12              # ztracený povel: první minutu znovu v každém cyklu (5 s)…
RETRY_SLOW_S = 60            # …a pak jednou za minutu (trvalá chyba nesmí střídač zahltit)

MODE8_SUBMODE = {"hold": "Enabled No Discharge", "pv_export": "Enabled Feedin Priority",
                 "no_export": "Negative Injection Price"}


@dataclass
class SolaxEntities:
    prefix: str = "solax"

    def __post_init__(self):
        p = self.prefix
        self.select_main = f"select.{p}_remotecontrol_power_control"
        self.select_modbus = f"select.{p}_modbus_power_control_direct"
        self.apply = f"button.{p}_remotecontrol_apply"
        self.trigger = f"button.{p}_remotecontrol_trigger"
        self.autorepeat = f"number.{p}_remotecontrol_autorepeat_duration"
        self.autorepeat_remaining = f"sensor.{p}_remotecontrol_autorepeat_remaining"
        self.grid = f"number.{p}_remotecontrol_grid_power"
        self.active = f"number.{p}_remotecontrol_active_power"
        self.select_mode8 = f"select.{p}_remotecontrol_power_control_mode"
        self.duration_mode8 = f"number.{p}_remotecontrol_duration"
        self.trigger_mode8 = f"button.{p}_powercontrolmode8_trigger"
        self.run_mode = f"sensor.{p}_run_mode"
        # horní mez nabití v dálkovém řízení – některé střídače ji drží i v Mode 1 (např. 95 %)
        self.target_soc = f"number.{p}_remotecontrol_target_soc_8_9"
        self.push8 = f"number.{p}_remotecontrol_push_mode_power_8_9"     # Mode 8 Grid Control: + dodávka, − odběr

    def required(self) -> list[str]:
        return [self.select_main, self.select_modbus, self.trigger, self.autorepeat,
                self.active, self.select_mode8, self.trigger_mode8]

    def optional(self) -> list[str]:
        """Jen ve starších verzích SolaX Modbus – když chybí, volání se vynechá."""
        return [self.apply, self.grid, self.duration_mode8]


def _sel(e: str, o: str) -> Call:
    return ("select", "select_option", {"entity_id": e, "option": o})


def _num(e: str, v: float) -> Call:
    return ("number", "set_value", {"entity_id": e, "value": float(v)})


def _press(e: str) -> Call:
    return ("button", "press", {"entity_id": e})


@dataclass
class SolaxAdapter:
    ent: SolaxEntities = field(default_factory=SolaxEntities)
    max_import_w: int = 15000
    max_export_w: int = 15000
    mode8_grid: bool = False                  # zkušební: nabíjení / prodej přes Mode 8/9 Grid Control
    last_push: int | None = None
    # vnitřní stav (jako flow.set v Node-RED)
    last_main: str | None = None
    last_modbus: str | None = None
    last_slot: str | None = None
    last_target: int | None = None
    mode8_active: bool = False
    mode8_submode: str = "Disabled"
    want_normal_since: float | None = None
    last_stuck_reset: float = -1e9
    applied_mode: str | None = None
    target_soc_saved: float | None = None     # původní cílový SOC (vrátí se po nabíjení na vyšší strop)
    failed: bool = False                      # některé volání posledního povelu selhalo → poslat znovu
    tries: int = 0
    next_try: float = -1e9
    settled: bool = False                     # povel je potvrzený: nic neselhalo, stav v HA sedí, není co posílat

    def _num_state(self, get_state: GetState, e: str, default: float = 0.0) -> float:
        s, _ = get_state(e)
        try:
            return float(s)
        except (TypeError, ValueError):
            return default

    def reset(self) -> None:
        self.last_main = self.last_modbus = self.last_slot = None
        self.last_target = None
        self.last_push = None

    def _lost(self, main_state: str, now: float) -> bool:
        """Ztratil se poslední povel? True = teď ho poslat celý znovu (doplněk by jinak až 15 min opakoval starý)."""
        if not self.failed and (self.last_main is None or main_state == self.last_main):
            self.tries, self.next_try = 0, -1e9
            return False
        if now < self.next_try:
            return False
        self.tries += 1
        self.next_try = now + RETRY_SLOW_S if self.tries >= RETRY_FAST else -1e9
        self.failed = False
        self.reset()
        return True

    def _target_soc_calls(self, mode: str, soc_max: float | None, get_state: GetState) -> list[Call]:
        """Nabíjení na vyšší strop (balancing, ochrana, strop 100 %) než cílový SOC dálkového řízení:
        cílový SOC dočasně zvednout a po nabíjení vrátit původní hodnotu."""
        s, _ = get_state(self.ent.target_soc)
        try:
            cur = float(s)
        except (TypeError, ValueError):
            return []                       # entita chybí nebo je nedostupná
        if mode == "charge" and soc_max is not None and cur < float(soc_max) - 0.5:
            if self.target_soc_saved is None:
                self.target_soc_saved = cur
            return [_num(self.ent.target_soc, min(100.0, float(soc_max)))]
        if mode != "charge" and self.target_soc_saved is not None:
            if abs(cur - self.target_soc_saved) > 0.5:
                return [_num(self.ent.target_soc, self.target_soc_saved)]     # zapomenout až po potvrzení ze stavu
            self.target_soc_saved = None
        return []

    def calls_for(self, mode: str, grid_w: int | None, slot: str, get_state: GetState,
                  now: float | None = None, soc_max: float | None = None) -> list[Call]:
        """Volání služeb pro režim. slot = začátek čtvrthodiny (kvůli novému triggeru každý slot).
        soc_max = strop nabíjení z povelu (kvůli cílovému SOC dálkového řízení)."""
        now = now if now is not None else time.monotonic()
        e = self.ent
        self.settled = False
        out: list[Call] = self._target_soc_calls(mode, soc_max, get_state)
        if out:
            self.last_target = None         # nový cílový SOC platí až po triggeru → Mode 1 odeslat znovu

        main_state, _ = get_state(e.select_main)
        if main_state in ("unknown", "unavailable", None):
            # krátký výpadek čtení Modbusu (timeout): nic neposílat a nic nevypínat – střídač drží poslední
            # povel (remotecontrol_duration 20 s); po obnovení čtení se povel pošle celý znovu
            self.reset()
            return []
        lost = self._lost(main_state, now)

        grid8 = self.mode8_grid and mode in ("charge", "sell")
        use_mode8 = mode in MODE8_SUBMODE or grid8
        submode = "Enabled Grid Control" if grid8 else MODE8_SUBMODE.get(mode, "Disabled")
        push = None
        if grid8:
            push = int(grid_w or 0)                            # povel: grid_w + = dodávka = Mode 8 push +
            push = max(-self.max_import_w, min(self.max_export_w, push))
            push = int(round(push / 100.0) * 100)
            push = min(push, 0) if mode == "charge" else max(push, 0)
            main, target = "Disabled", None
        elif mode in ("charge", "sell"):
            main = "Enabled Grid Control"
            target = int(-(grid_w or 0))                       # povel: grid_w + = dodávka → SolaX: + = odběr
            target = max(-self.max_export_w, min(self.max_import_w, target))
            target = int(round(target / 100.0) * 100)
            if mode == "charge":
                target = max(target, 0)
            else:
                target = min(target, 0)
        else:
            main, target = "Disabled", None
        mode1_active = main != "Disabled"
        modbus = "Enable Power Control Mode" if mode1_active else "Disabled"
        remaining = self._num_state(get_state, e.autorepeat_remaining, 0.0)

        # zaseknutí v (R) módu: chceme Normal Mode aspoň 2 minuty, autorepeat doběhl
        wants_normal = main == "Disabled" and not use_mode8
        if wants_normal:
            if self.want_normal_since is None:
                self.want_normal_since = now
        else:
            self.want_normal_since = None
        run_mode, _ = get_state(e.run_mode)
        stuck = (wants_normal and "(R)" in str(run_mode or "") and now - self.want_normal_since >= STUCK_AFTER_S
                 and remaining <= 10 and now - self.last_stuck_reset >= STUCK_COOLDOWN_S)
        if stuck:
            self.last_stuck_reset = now

        # ── Mode 8 ─────────────────────────────────────────────
        mode8_off_to_normal = False
        ha_mode8, _ = get_state(e.select_mode8)
        if not self.mode8_active and ha_mode8 not in (None, "Disabled", "unknown", "unavailable"):
            self.mode8_active, self.mode8_submode = True, str(ha_mode8)     # po restartu HA běží Mode 8 dál
        if use_mode8:
            changed = lost or self.mode8_submode != submode or (ha_mode8 not in (None, submode))
            if grid8 and (self.last_push is None or abs(push - self.last_push) >= TARGET_DELTA_W or self.last_slot != slot):
                changed = True                    # nový cíl na elektroměru (nebo nová čtvrthodina) → poslat znovu
            watchdog = self.mode8_active and not changed and remaining <= WATCHDOG_S
            # z Mode 1 do Mode 8: Mode 1 vypnout – jen když opravdu běží (po výpadku čtení nebo restartu HA
            # rozhoduje skutečný stav selectu, ne prázdná paměť), a NEJDŘÍV, ať trigger Mode 8 zůstane poslední
            m1_now = self.last_main if self.last_main is not None else main_state
            if m1_now != "Disabled":
                out += [_sel(e.select_main, "Disabled"), _sel(e.select_modbus, "Disabled"),
                        _press(e.apply), _press(e.trigger)]
            self.last_main, self.last_modbus = "Disabled", "Disabled"
            # SolaX Modbus 2026.12.01+: v „Enabled No Discharge“ se Push Power přičítá k vypočtenému výkonu
            # jako bias (a doplněk do ní zapisuje i vypočtený výkon) → mimo Grid Control musí být 0, jinak
            # by baterie při „šetřit“ nabíjela / vybíjela podle staré hodnoty. Starším verzím nula nevadí.
            zero_push = not grid8 and abs(self._num_state(get_state, e.push8, 0.0)) >= 1
            if not self.mode8_active or changed or watchdog:
                out += [_sel(e.select_mode8, submode)]
                if grid8:
                    out += [_num(e.push8, push)]
                    self.last_push, self.last_slot = push, slot
                elif zero_push:
                    out += [_num(e.push8, 0)]
                out += [_num(e.duration_mode8, MODE8_DURATION_S), _num(e.autorepeat, MODE8_AUTOREPEAT_S),
                        _press(e.trigger_mode8)]
            elif zero_push:
                out += [_num(e.push8, 0)]
            if not grid8:
                self.last_push = None
            self.mode8_active, self.mode8_submode = True, submode
        elif self.mode8_active:
            if mode1_active:
                out += [_sel(e.select_mode8, "Disabled"), _press(e.trigger_mode8)]
                self.reset()                      # vynutit plné odeslání Mode 1 hned po vypnutí Mode 8
            else:
                out += [_sel(e.select_mode8, "Disabled"), _num(e.autorepeat, 0), _press(e.trigger_mode8)]
                mode8_off_to_normal = True
            self.mode8_active, self.mode8_submode = False, "Disabled"

        # ── Mode 1 ─────────────────────────────────────────────
        if not use_mode8:
            changed = self.last_main != main or self.last_modbus != modbus or mode8_off_to_normal
            slot_changed = mode1_active and self.last_slot != slot
            watchdog = mode1_active and remaining <= WATCHDOG_S
            target_changed = mode1_active and (self.last_target is None or target is None
                                               or abs(target - self.last_target) >= TARGET_DELTA_W)
            if changed or slot_changed or watchdog or stuck or target_changed:
                out += [_sel(e.select_main, main), _sel(e.select_modbus, modbus)]
                if mode1_active:
                    out += [_num(e.grid, target), _num(e.active, target), _num(e.duration_mode8, MODE8_DURATION_S),
                            _num(e.autorepeat, MODE1_AUTOREPEAT_S)]
                else:
                    out += [_num(e.autorepeat, 0)]
                out += [_press(e.apply), _press(e.trigger)]
                self.last_slot = slot
                self.last_target = target
            self.last_main, self.last_modbus = main, modbus

        # doba platnosti povelu vždy 20 s – i když ji někdo změní ručně
        dur, _ = get_state(e.duration_mode8)
        try:
            if dur is not None and abs(float(dur) - MODE8_DURATION_S) > 0.5 and not any(
                    c[2].get("entity_id") == e.duration_mode8 for c in out):
                out.insert(0, _num(e.duration_mode8, MODE8_DURATION_S))
        except (TypeError, ValueError):
            pass
        self.applied_mode = mode
        out = self._present(out, get_state)
        self.settled = not out and not self.failed and main_state == self.last_main
        return out

    def _present(self, calls: list[Call], get_state: GetState) -> list[Call]:
        opt = set(self.ent.optional())
        return [c for c in calls if c[2]["entity_id"] not in opt or get_state(c[2]["entity_id"])[0] is not None]


def safe_mode(cmd: dict | None, soc: float | None, now_iso: str, offline_s: float, offline_limit_s: float) -> tuple[str, int | None, str, str]:
    """Pojistky v klientovi. Vrací (režim, grid_w, slot, důvod)."""
    if cmd is None:
        return "self_use", None, now_iso[:16], "bez povelu ze serveru"
    if offline_s > offline_limit_s:
        return "self_use", None, now_iso[:16], f"server neodpovídá {int(offline_s // 60)} min"
    if cmd.get("shadow"):
        return "self_use", None, now_iso[:16], "zkušební provoz – EMS neřídí"
    chosen = None
    for c in (cmd, cmd.get("next") or {}):
        if c and c.get("slot") and c.get("valid_until") and c["slot"] <= now_iso < c["valid_until"]:
            chosen = c
            break
    if chosen is None:
        return "self_use", None, now_iso[:16], "povel vypršel"
    mode = chosen.get("mode", "self_use")
    if soc is not None:
        if mode == "charge" and chosen.get("soc_max") is not None and soc >= float(chosen["soc_max"]):
            return "self_use", None, chosen["slot"], "nabito na strop"
        if mode == "sell" and chosen.get("soc_min") is not None and soc <= float(chosen["soc_min"]) + 1:
            return "self_use", None, chosen["slot"], "baterie na minimu, prodej končí"
    return mode, chosen.get("grid_w"), chosen["slot"], chosen.get("reason", "")


def chosen_soc_max(cmd: dict | None, slot: str) -> float | None:
    """Strop nabíjení (soc_max) z povelu pro danou čtvrthodinu (teď nebo „next“)."""
    for c in (cmd or {}, (cmd or {}).get("next") or {}):
        if c and c.get("slot") == slot and c.get("soc_max") is not None:
            try:
                return float(c["soc_max"])
            except (TypeError, ValueError):
                return None
    return None
