"""Koordinátor: každých 5 s pošle měření, vyzvedne povel a (v režimu řízení) ho provede.

Bezpečnost:
  • ve zkušebním provozu klient střídač vůbec neovládá (dům může dál řídit starý systém),
  • po přechodu z řízení do zkušebního provozu jednou nastaví běžný provoz (self_use) a pustí střídač,
  • bez spojení se serverem déle než 10 min nebo po vypršení povelu → self_use,
  • nabíjení nad strop / prodej pod minimum klient sám zastaví.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import EmsApi, EmsApiError, EmsAuthError
from .const import (ACCOUNTING_INTERVAL_S, CONF_MODE8_GRID, CELLS_INTERVAL_S, BUFFER_MAX, CONF_BATTERY_INVERT, CONF_CONTROL, CONF_ENTITIES, CONF_GRID_INVERT,
                    CONF_PREFIX, CONF_URL, CONTROL_NONE, CONTROL_WATCH, server_tag, DEFAULT_PREFIX, DOMAIN, INFO_INTERVAL_S, OFFLINE_FALLBACK_S,
                    TELEMETRY_DEFAULTS, UPDATE_INTERVAL_S)
from . import heating, switching
from .heating import HeatingControl
from .solax import MODE1_AUTOREPEAT_S, SolaxAdapter, SolaxEntities, chosen_soc_max, safe_mode
from .telemetry import appl_series, build_sample, cell_snapshot, heat_history_points, history_points, sensor_values

_LOGGER = logging.getLogger(__name__)


class Ems2Coordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: EmsApi) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=UPDATE_INTERVAL_S),
                         config_entry=entry)
        self.entry = entry
        self.api = api
        opts = {**entry.data, **entry.options}
        prefix = opts.get(CONF_PREFIX) or DEFAULT_PREFIX
        self.advice_only = opts.get(CONF_CONTROL) == CONTROL_NONE     # jen data a doporučení, nic neřídit
        self.watch = opts.get(CONF_CONTROL) == CONTROL_WATCH          # druhá instance (beta server): jen sledovat
        self.tag = server_tag(opts.get(CONF_URL, "")) if self.watch else ""
        self.entities = {} if self.advice_only else {k: v.format(p=prefix) for k, v in TELEMETRY_DEFAULTS.items()}
        self.entities.update({k: v for k, v in (opts.get(CONF_ENTITIES) or {}).items() if v})
        self.grid_invert = bool(opts.get(CONF_GRID_INVERT, False))
        self.battery_invert = bool(opts.get(CONF_BATTERY_INVERT, False))
        self.adapter = SolaxAdapter(SolaxEntities(prefix), mode8_grid=bool(opts.get(CONF_MODE8_GRID, False)))
        self.buffer: deque[dict] = deque(maxlen=BUFFER_MAX)
        self.last_ok: float | None = None
        self.connected = False
        self.last_error: str | None = None
        self.command: dict | None = None
        self.info: dict = {}
        self.settings: dict = {}
        self.plan: dict = {}
        self.accounting: dict = {}
        self.billing: dict = {}
        self.pnd: dict = {}
        self.applied: dict = {"mode": None, "reason": "zatím nic", "controlling": False}
        self._controlling = False
        self._release_since: float | None = None   # konec řízení: od kdy pouštíme střídač do běžného provozu
        self.heating = HeatingControl()
        self._dev_last: dict = {}
        self.boiler_ctl = HeatingControl()
        self._heat: tuple = (None, None, None, None, None, None)
        self._last_info = -1e9
        self._last_acc = -1e9
        self._last_cells = -1e9
        self.t58 = None                              # monitor článků baterie (t58.T58Monitor), když je nastavený
        self._history_task: str | None = None       # requested_at úlohy, která už běží / proběhla
        self._heat_task: str | None = None          # totéž pro historii topení
        self._appl_task: str | None = None
        self.job_form: dict[str, dict] = {}          # spotřebiče s plánem: formulář „Naplánovat“ (jobctl)          # totéž pro historii příkonu spotřebičů

    # ── pomocné ──────────────────────────────────────────────────
    def _get_state(self, entity_id: str) -> tuple[str | None, dict]:
        st = self.hass.states.get(entity_id)
        return (st.state, dict(st.attributes)) if st else (None, {})

    def _heat_cfg(self) -> dict:
        """Nastavení vytápění: posílá ho server s povelem (hned po změně), jinak z nastavení."""
        hc = (self.command or {}).get("heating")
        if hc:
            return hc
        s = self.settings or {}
        return {"mode": s.get("heating_mode", "off"), "state_entity": s.get("heating_state_entity"),
                "power_entity": s.get("heating_power_entity"), "nominal_w": s.get("heating_power_w") or 0}

    def _ctl_text(self) -> str | None:
        """Co klient hlásí serveru o řízení: chyba, nebo proč neřídí (když řídí bez chyb, nic)."""
        ap = self.applied or {}
        if ap.get("error"):
            return ap["error"]
        if not ap.get("controlling"):
            return ap.get("reason")
        if self.command and ap.get("mode") != self.command.get("mode"):
            return ap.get("reason")          # pojistka klienta (povel vypršel, nabito na strop…)
        return None

    def missing_solax_entities(self) -> list[str]:
        return [e for e in self.adapter.ent.required() if self.hass.states.get(e) is None]

    async def _refresh_info(self) -> None:
        self.info = await self.api.whoami()
        s = await self.api.settings()
        self.settings = s.get("settings", {})
        self.plan = await self.api.plan(48)
        self._last_info = time.monotonic()

    async def refresh_info_now(self) -> None:
        try:
            await self._refresh_info()
        except EmsApiError as e:
            raise HomeAssistantError(e.message) from e
        self.async_update_listeners()

    # ── hlavní smyčka ────────────────────────────────────────────
    # ── okamžité změny ze serveru (server-sent events) ─────────────
    def start_events(self, entry) -> None:
        """Server dá vědět, když se u domu něco změní (naplánovaný spotřebič, nový plán…) → povel hned,
        ne až v dalším cyklu. Když spojení nejde, jede dál pravidelný cyklus po 5 s."""
        task = self.hass.async_create_background_task(self._events_loop(), "ems2_events")
        def _stop() -> None:
            task.cancel()
        entry.async_on_unload(_stop)

    events_ok: bool = False
    events_error: str | None = None
    _quick: asyncio.Task | None = None
    _quick_again: bool = False

    def _on_change(self) -> None:
        self.quick_refresh()

    def quick_refresh(self, delay: float = 0.3) -> None:
        """Stáhnout povel hned (po změně ze serveru nebo po akci v HA) – bez 10s pauzy debounceru HA.
        Víc požadavků naráz se spojí do jednoho."""
        if self._quick is not None and not self._quick.done():
            self._quick_again = True                       # změna během obnovy → ještě jednou po ní
            return

        async def run() -> None:
            await asyncio.sleep(delay)
            while True:
                self._quick_again = False
                t0 = time.monotonic()
                await self.async_refresh()
                _LOGGER.debug("EMS 2.0: rychlá obnova za %.1f s", time.monotonic() - t0)
                if not self._quick_again:
                    break
        self._quick = self.hass.async_create_background_task(run(), "ems2_quick_refresh")

    def _events_open(self) -> None:
        self.events_ok, self.events_error = True, None
        _LOGGER.debug("EMS 2.0: události ze serveru připojeny")
        self.quick_refresh()                               # po (znovu)připojení nic nezmeškat

    def _events_fail(self, why: str) -> None:
        was = self.events_ok
        self.events_ok, self.events_error = False, why
        _LOGGER.debug("EMS 2.0: události ze serveru: %s", why)
        if was and self.data is not None:              # atribut v HA ukáže důvod hned, ne až s další obnovou
            self.async_set_updated_data(self.snapshot())

    async def _events_loop(self) -> None:
        delay = 3
        while True:
            t0 = time.monotonic()
            try:
                await self.api.events(self._on_change, self._events_open)
            except asyncio.CancelledError:
                self.events_ok = False
                raise
            except EmsApiError as e:
                if e.status in (404, 405):                 # starší server – zkusit zase za 5 minut
                    self._events_fail("server okamžité změny neumí (starší verze)")
                    await asyncio.sleep(300)
                    continue
                self._events_fail(e.message if e.status else str(e))
            except asyncio.TimeoutError:
                self._events_fail("server neodpovídá (proxy drží odpověď? – viz README, Nginx Proxy Manager)")
            except Exception as e:                         # noqa: BLE001 – spadlé spojení, restart API, proxy…
                self._events_fail(str(e) or type(e).__name__)
            else:
                self._events_fail("spojení ukončeno")
            if time.monotonic() - t0 > 60:
                delay = 3                                  # spojení chvíli drželo → znovu hned
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)

    async def _async_update_data(self) -> dict:
        now = dt_util.utcnow()
        sample = build_sample(self._get_state, self.entities, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                              grid_invert=self.grid_invert, battery_invert=self.battery_invert,
                              mode=self.applied.get("mode"),
                              ctl=self._ctl_text())
        hc = self._heat_cfg()
        heat_on, heat_w = heating.read(self._get_state, hc.get("state_entity"), hc.get("power_entity"))
        if hc.get("mode", "off") != "off":
            if heat_on is not None:
                sample["heating_on"] = heat_on
            if heat_w is not None:
                sample["heating_w"] = heat_w
        extra = sensor_values(self._get_state, (self.command or {}).get("sensors"))
        bc = (self.command or {}).get("boiler") or {}
        b_on = b_w = None
        if bc:
            b_on, b_w = heating.read(self._get_state, bc.get("state_entity"), bc.get("power_entity"))
            for k, v in (("boiler", b_w), ("boiler_on", None if b_on is None else (1 if b_on else 0)),
                         ("boiler_t", heating.read_temp(self._get_state, bc.get("temp_entity"))),
                         ("boiler_tmin", heating.read_temp(self._get_state, bc.get("tmin"))),
                         ("boiler_tpv", heating.read_temp(self._get_state, bc.get("tpv")))):
                if v is not None:
                    extra[k] = v
        extra.update(switching.telemetry(self._get_state, (self.command or {}).get("devices")))
        self._heat = (heat_on, heat_w, sample.get("pv_w"), sample.get("load_w"), b_on, b_w)
        if extra:
            sample["extra"] = {**sample.get("extra", {}), **extra}
        if "soc" in sample:
            self.buffer.append(sample)
        auth_failed: EmsAuthError | None = None
        try:
            while self.buffer:
                chunk = [self.buffer[i] for i in range(min(500, len(self.buffer)))]
                try:
                    await self.api.telemetry(chunk)
                except EmsApiError as e:
                    if e.status != 422:
                        raise
                    _LOGGER.warning("server odmítl měření: %s %s", e.message, e.problems)
                for _ in chunk:
                    self.buffer.popleft()
            self.command = await self.api.command()
            self.last_ok = time.monotonic()
            self.connected = True
            self.last_error = None
            if time.monotonic() - self._last_info >= INFO_INTERVAL_S or self.command.get("plan_id") != self.plan.get("plan_id"):
                await self._refresh_info()
            task = (self.command.get("tasks") or {}).get("load_history")
            if task and task.get("requested_at") != self._history_task:
                self._history_task = task.get("requested_at")
                self.hass.async_create_background_task(self._send_load_history(int(task.get("days") or 21)),
                                                       "ems2_load_history")
            htask = (self.command.get("tasks") or {}).get("heat_history")
            if htask and htask.get("requested_at") != self._heat_task:
                self._heat_task = htask.get("requested_at")
                self.hass.async_create_background_task(self._send_heat_history(htask), "ems2_heat_history")
            atask = (self.command.get("tasks") or {}).get("appl_history")
            if atask and atask.get("requested_at") != self._appl_task:
                self._appl_task = atask.get("requested_at")
                self.hass.async_create_background_task(self._send_appl_history(atask), "ems2_appl_history")
            cells_iv = max(60, int(self.command.get("cells_interval_s") or CELLS_INTERVAL_S))   # nastavuje správce na serveru
            if self.command.get("cells") and time.monotonic() - self._last_cells >= cells_iv:
                self._last_cells = time.monotonic()
                self.hass.async_create_background_task(self._send_cells(), "ems2_cells")
            if time.monotonic() - self._last_acc >= ACCOUNTING_INTERVAL_S:
                self.accounting = (await self.api.accounting_today()).get("total", {})
                try:
                    self.billing = await self.api.billing()
                except EmsApiError as e:            # starší server bez vyúčtování
                    _LOGGER.debug("EMS 2.0 vyúčtování: %s", e)
                try:
                    self.pnd = await self.api.pnd()
                except EmsApiError as e:            # starší server bez PND
                    _LOGGER.debug("EMS 2.0 PND: %s", e)
                self._last_acc = time.monotonic()
        except EmsAuthError as e:
            self.connected = False
            self.last_error = e.message
            auth_failed = e
        except EmsApiError as e:
            self.connected = False
            self.last_error = e.message
            _LOGGER.debug("EMS 2.0: %s", e)

        await self._apply(now, sample.get("soc"))
        await self._switch_devices()
        if auth_failed is not None:
            raise ConfigEntryAuthFailed(f"EMS 2.0: {auth_failed.message}")
        return self.snapshot()

    async def _switch_devices(self) -> None:
        """Zařízení přes HA (Shelly…): zapnout / vypnout podle povelu serveru (i ve zkušebním provozu)."""
        offline = (time.monotonic() - self.last_ok) if self.last_ok else 1e9
        if self.watch:
            return
        # topení (plán EMS): termostat / blokování – i bez spojení (pak bezpečně zpět na běžnou teplotu)
        if not self.advice_only:
            for domain, service, data in switching.heat_calls(self._get_state, self.command, self._dev_last,
                                                              time.monotonic(), offline):
                try:
                    await self.hass.services.async_call(domain, service, data, blocking=True)
                    _LOGGER.info("EMS 2.0: topení %s %s", service, data)
                except Exception as e:      # noqa: BLE001
                    _LOGGER.warning("EMS 2.0: topení %s %s selhalo: %s", service, data.get("entity_id"), e)
        if not self.command or offline > OFFLINE_FALLBACK_S:
            return                      # jen sledování / bez serveru: zařízení nechat, jak jsou
        for domain, service, data in switching.calls(self._get_state, self.command.get("devices"),
                                                     self._dev_last, time.monotonic()) + \
                switching.value_calls(self._get_state, self.command.get("set_values"), self._dev_last, time.monotonic()):
            try:
                await self.hass.services.async_call(domain, service, data, blocking=True)
                _LOGGER.info("EMS 2.0: %s %s", service, data["entity_id"])
            except Exception as e:      # noqa: BLE001
                _LOGGER.warning("EMS 2.0: %s %s selhalo: %s", service, data["entity_id"], e)

    async def _apply(self, now, soc: float | None) -> None:
        if self.watch:
            self.applied = {"mode": None, "reason": "jen sledování (druhý server) – nic neovládá", "controlling": False}
            return
        if self.advice_only:
            self.applied = {"mode": None, "reason": "jen data a doporučení – integrace střídač neřídí",
                            "controlling": False}
            return
        offline = (time.monotonic() - self.last_ok) if self.last_ok else 1e9
        mode, grid_w, slot, reason = safe_mode(self.command, soc, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                               offline, OFFLINE_FALLBACK_S)
        server_control = bool(self.command) and not self.command.get("shadow") and offline <= OFFLINE_FALLBACK_S
        if not server_control and not self._controlling:
            self.applied = {"mode": None, "reason": reason, "controlling": False}
            return
        missing = self.missing_solax_entities()
        if missing:
            self.last_error = "chybí entity SolaX: " + ", ".join(missing[:5])
            self.applied = {"mode": None, "reason": self.last_error, "controlling": False, "error": self.last_error}
            return
        if not server_control:
            mode, grid_w = "self_use", None          # konec řízení → jednou pustit střídač do běžného provozu
        label = mode
        heat_on, heat_w, pv_w, load_w, b_on, b_w = self._heat
        hc = self._heat_cfg()
        bc = (self.command or {}).get("boiler") or {}
        devices = [
            heating.Device("topí se", self.heating, hc.get("mode") if server_control else None, heat_on, heat_w,
                           float(hc.get("nominal_w") or 0)),
            heating.Device("bojler hřeje", self.boiler_ctl, bc.get("mode") if server_control else None, b_on, b_w,
                           float(bc.get("nominal_w") or 0)),
        ]
        if heating.vt_battery_first(hc, self.command, slot):
            devices = []          # „Ve VT vždy z baterie“: ve VT baterie kryje i topení a bojler
        h = heating.decide_many(mode, devices, pv_w, load_w, time.monotonic())
        soc_max = chosen_soc_max(self.command, slot)
        fill = heating.fill_grid_target(self.command, slot, pv_w, load_w, soc) if server_control else None
        if fill:
            # levné okno: odběr až na strop, baterie dobere, co dům nechá volné (nikdy se nevybíjí)
            mode, label, (grid_w, fs) = "charge", "fill", fill
            soc_max = fs if fs is not None else soc_max
            reason = f"dokoupit levně na později – odběr {-grid_w} W" + (f" do {fs:.0f} %" if fs is not None else "")
        elif h:
            mode, label, grid_w, reason = h
        elif mode == "charge" and server_control:
            g = heating.charge_grid_target(self.command, slot, pv_w, load_w)
            if g is not None:
                grid_w = g                    # nabíjet plánovaným výkonem bez ohledu na to, kolik dům zrovna bere
        calls = self.adapter.calls_for(mode, grid_w, slot, self._get_state, soc_max=soc_max)
        error = None
        for domain, service, data in calls:
            try:
                await self.hass.services.async_call(domain, service, data, blocking=True)
            except Exception as e:      # jedna chyba nesmí zastavit zbytek sekvence
                _LOGGER.warning("EMS 2.0: %s.%s %s selhalo: %s", domain, service, data.get("entity_id"), e)
                error = f"{data.get('entity_id')} {data.get('option', data.get('value', ''))}: {e}"[:200]
                self.adapter.failed = True          # povel se ztratil → v dalším cyklu celý znovu
        if calls:
            _LOGGER.info("EMS 2.0: %s (%s) – %d volání", label, reason, len(calls))
        # konec řízení: pustit střídač, až když HA potvrdí běžný provoz (ztracený povel se opakuje); nejdéle 15 min –
        # pak doplňku stejně vyprší opakování a do střídače, který neřídíme, už nesahat
        if server_control:
            self._release_since = None
        elif self._release_since is None:
            self._release_since = time.monotonic()
        self._controlling = server_control or (not self.adapter.settled
                                               and time.monotonic() - self._release_since < MODE1_AUTOREPEAT_S)
        self.applied = {"mode": label, "reason": reason, "controlling": server_control, "grid_w": grid_w, "slot": slot,
                        "error": error or (self.applied.get("error") if not calls else None)}

    async def _send_load_history(self, days: int) -> None:
        """Pošle serveru hodinové průměry spotřeby domu z dlouhodobé statistiky HA."""
        entity = self.entities.get("load_w")
        body: dict[str, Any] = {"entity": entity}
        if not entity:
            body = {"entity": "", "error": "v integraci není vybraná entita spotřeby domu"}
            try:
                await self.api.load_history(body)
            except EmsApiError:
                pass
            return
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period

            end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            start = end - timedelta(days=max(1, min(days, 60)))
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, {entity}, "hour", None, {"mean"})
            st = self.hass.states.get(entity)
            unit = st.attributes.get("unit_of_measurement") if st else None
            body["points"] = history_points(stats.get(entity, []), unit)
            if not body["points"]:
                body = {"entity": entity, "error": f"senzor {entity} nemá v HA dlouhodobé statistiky "
                                                   "(chybí state_class: measurement nebo je recorder vypnutý)"}
        except Exception as e:      # recorder chybí, chyba databáze…
            _LOGGER.warning("EMS 2.0: historie spotřeby: %s", e)
            body = {"entity": entity, "error": f"čtení statistik HA selhalo: {e}"[:250]}
        try:
            res = await self.api.load_history(body)
            _LOGGER.info("EMS 2.0: historie spotřeby odeslána: %s", res.get("status"))
        except EmsApiError as e:
            _LOGGER.warning("EMS 2.0: historii spotřeby se nepodařilo odeslat: %s", e)
            self._history_task = None              # zkusit znovu s dalším povelem

    async def _send_heat_history(self, task: dict) -> None:
        """Historie topení z dlouhodobých statistik HA (hodinové průměry): příkon topení, teplota uvnitř a venku."""
        ents = {k: task.get(k) for k in ("heat", "t_in", "t_out") if task.get(k)}
        body: dict[str, Any]
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period

            end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            start = end - timedelta(days=max(1, min(int(task.get("days") or 400), 400)))
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(ents.values()), "hour", None, {"mean"})
            units = {}
            for e in ents.values():
                st = self.hass.states.get(e)
                units[e] = st.attributes.get("unit_of_measurement") if st else None
            body = {"points": heat_history_points(ents, stats, units),
                    "warnings": [f"{e}: bez dlouhodobých statistik" for e in ents.values() if not stats.get(e)]}
            if not body["points"]:
                body = {"error": "entity topení nemají v HA dlouhodobé statistiky (chybí state_class: measurement)"}
        except Exception as e:      # noqa: BLE001
            _LOGGER.warning("EMS 2.0: historie topení: %s", e)
            body = {"error": f"čtení statistik HA selhalo: {e}"[:250]}
        try:
            res = await self.api.heat_history(body)
            _LOGGER.info("EMS 2.0: historie topení odeslána: %s", res.get("status"))
        except EmsApiError as e:
            _LOGGER.warning("EMS 2.0: historii topení se nepodařilo odeslat: %s", e)
            self._heat_task = None

    async def _send_cells(self) -> None:
        """Zdraví baterie: napětí všech článků, teploty, balancování a změřené SoH z monitoru BMS (interval ze serveru)."""
        mons = list(((self.hass.data.get(DOMAIN) or {}).get("t58") or {}).values())
        if self.t58 is not None:
            mons = [self.t58]
        mods = []
        for mon in mons:                             # vlastní monitor integrace (i pro druhou instanci – beta)
            mods = [{k: m[k] for k in ("pack", "mod", "cells", "temps", "bal")}
                    | {k: m[k] for k in ("soh", "cap_ah") if m.get(k) is not None} for m in mon.modules()]
            if mods:
                break
        if not mods:                                 # jinak senzory doplňku „Solax T58 Battery Monitor“ v HA
            mods = cell_snapshot((s.entity_id, s.state) for s in self.hass.states.async_all("sensor")
                                 if s.entity_id.startswith("sensor.battery_"))
        if not mods:
            _LOGGER.debug("EMS 2.0: senzory článků (sensor.battery_<pack>_m<modul>_cell_NN) nenalezeny")
            return
        try:
            await self.api.cells({"modules": mods})
        except EmsApiError as e:
            _LOGGER.warning("EMS 2.0: snímek článků se nepodařilo odeslat: %s", e)

    async def _send_appl_history(self, task: dict) -> None:
        """Historie příkonu spotřebičů s plánem z krátkodobých statistik HA (5min průměry, ~10 dní)."""
        ents = {k: v for k, v in (task.get("entities") or {}).items() if v}
        body: dict[str, Any]
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period

            end = dt_util.utcnow()
            start = end - timedelta(days=max(1, min(int(task.get("days") or 10), 14)))
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(ents.values()), "5minute", None, {"mean"})
            units = {}
            for e in ents.values():
                st = self.hass.states.get(e)
                units[e] = st.attributes.get("unit_of_measurement") if st else None
            body = {"series": appl_series(ents, stats, units),
                    "warnings": [f"{e}: bez statistik" for e in ents.values() if not stats.get(e)]}
            if not any(body["series"].values()):
                body = {"error": "senzory příkonu nemají v HA statistiky (chybí state_class: measurement)"}
        except Exception as e:      # noqa: BLE001
            _LOGGER.warning("EMS 2.0: historie spotřebičů: %s", e)
            body = {"error": f"čtení statistik HA selhalo: {e}"[:250]}
        try:
            res = await self.api.appl_history(body)
            _LOGGER.info("EMS 2.0: historie spotřebičů odeslána: %s", res.get("status"))
        except EmsApiError as e:
            _LOGGER.warning("EMS 2.0: historii spotřebičů se nepodařilo odeslat: %s", e)
            self._appl_task = None

    def snapshot(self) -> dict[str, Any]:
        return {"command": self.command, "applied": self.applied, "info": self.info, "settings": self.settings,
                "plan": self.plan, "accounting": self.accounting, "connected": self.connected,
                "last_error": self.last_error, "buffered": len(self.buffer), "events_ok": self.events_ok,
                "events_error": self.events_error,
                "advice": (self.command or {}).get("advice"), "outage": (self.command or {}).get("outage"), "advice_only": self.advice_only,
                "billing": self.billing, "pnd": self.pnd}

    # ── zápisy z entit ───────────────────────────────────────────
    async def patch_setting(self, key: str, value: Any) -> None:
        try:
            res = await self.api.patch_settings({key: value})
        except EmsApiError as e:
            raise HomeAssistantError(f"EMS 2.0: {e.message} {' '.join(e.problems)}") from e
        self.settings = res.get("settings", self.settings)
        self.async_set_updated_data(self.snapshot())

    async def set_control(self, enabled: bool) -> None:
        try:
            await self.api.set_control(enabled)
        except EmsApiError as e:
            raise HomeAssistantError(f"EMS 2.0: {e.message}") from e
        await self.refresh_info_now()
        await self.async_request_refresh()
