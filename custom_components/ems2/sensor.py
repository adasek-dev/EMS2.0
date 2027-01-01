"""Senzory: stav domu, režim teď, ceny, plán, náklady."""
from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import MODE_NAMES, OUTAGE_LEVELS, OUTAGE_STATES, PRICE_LEVELS, STATE_NAMES
from .entity import Ems2Entity, track_jobs


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    c = entry.runtime_data
    add([
        SiteState(c), ModeNow(c), Price(c, "cena_nakup", "Cena nákupu teď", "buy"),
        Price(c, "cena_prodej", "Cena prodeje teď", "sell"), PlanSensor(c), PlanCost(c, "today"),
        PlanCost(c, "tomorrow"), Accounting(c, "cost_kc", "naklady_dnes", "Náklady dnes"),
        Accounting(c, "savings_kc", "uspora_dnes", "Úspora dnes"), BatteryTarget(c),
        HdoTariff(c), HdoNextSwitch(c),
        OutageWarning(c), OutageState(c),
        Advice(c), PriceLevel(c), AdviceSocTarget(c), Billing(c),
        PndEnergy(c, "pnd_odber_vcera", "Elektroměr ČEZ: odběr za poslední den", ("last_day", "import_kwh"), "mdi:transmission-tower-import"),
        PndEnergy(c, "pnd_dodavka_vcera", "Elektroměr ČEZ: dodávka za poslední den", ("last_day", "export_kwh"), "mdi:transmission-tower-export"),
        PndEnergy(c, "pnd_odber_mesic", "Elektroměr ČEZ: odběr tento měsíc", ("month", "import_kwh"), "mdi:transmission-tower-import"),
        PndEnergy(c, "pnd_dodavka_mesic", "Elektroměr ČEZ: dodávka tento měsíc", ("month", "export_kwh"), "mdi:transmission-tower-export"),
        PndEnergy(c, "pnd_odber_obdobi", "Elektroměr ČEZ: odběr za zúčtovací období", ("billing_period", "import_kwh"), "mdi:transmission-tower-import"),
        PndEnergy(c, "pnd_dodavka_obdobi", "Elektroměr ČEZ: dodávka za zúčtovací období", ("billing_period", "export_kwh"), "mdi:transmission-tower-export"),
        PndDiff(c), PndStatus(c),
        AdviceTime(c, "okno_levne_1h", "Nejlevnější hodina", ("cheapest", 1), "mdi:clock-check"),
        AdviceTime(c, "okno_levne_2h", "Nejlevnější 2 h", ("cheapest", 2), "mdi:clock-check"),
        AdviceTime(c, "okno_levne_3h", "Nejlevnější 3 h", ("cheapest", 3), "mdi:clock-check"),
        AdviceTime(c, "dalsi_nabijeni", "Další nabíjení ze sítě", ("block", "next_grid_charge"), "mdi:battery-clock"),
        AdviceTime(c, "dalsi_prodej", "Další prodej z baterie", ("block", "next_sell"), "mdi:cash-clock"),
        AdviceEnergy(c, "fve_zbytek_dne", "FVE zbytek dne", ("today_rest", "pv_kwh"), "mdi:solar-power"),
        AdviceEnergy(c, "fve_zitra", "FVE zítra", ("tomorrow", "pv_kwh"), "mdi:solar-power"),
        AdviceEnergy(c, "spotreba_dnes", "Spotřeba dnes", ("today", "load_done_kwh"), "mdi:home-lightning-bolt",
                     SensorStateClass.TOTAL_INCREASING),
        AdviceEnergy(c, "spotreba_dnes_odhad", "Spotřeba dnes – odhad", ("today", "load_kwh"), "mdi:home-lightning-bolt"),
        AdviceEnergy(c, "spotreba_zbytek_dne", "Spotřeba zbytek dne", ("today_rest", "load_kwh"), "mdi:home-lightning-bolt"),
        AdviceEnergy(c, "spotreba_zitra", "Spotřeba zítra", ("tomorrow", "load_kwh"), "mdi:home-lightning-bolt"),
        BoilerOut(c, "bojler_cil", "Bojler: cílová teplota", "target_c", "°C", SensorDeviceClass.TEMPERATURE),
        BoilerOut(c, "bojler_vykon", "Bojler: plánovaný výkon", "power_w", "W", SensorDeviceClass.POWER),
        BoilerOut(c, "topeni_cil", "Topení: cílová teplota", "target_c", "°C", SensorDeviceClass.TEMPERATURE,
                  "heating", "mdi:home-thermometer"),
        BoilerOut(c, "topeni_vykon", "Topení: plánovaný výkon", "power_w", "W", SensorDeviceClass.POWER,
                  "heating", "mdi:radiator"),
    ])
    track_jobs(c, entry, add, lambda j, n: [JobPower(c, j, n), JobNext(c, j, n), JobToday(c, j, n), JobBest(c, j, n)])
    from .t58_entities import track_t58
    track_t58(c, entry, add)


class SiteState(Ems2Entity, SensorEntity):
    def __init__(self, c):
        super().__init__(c, "stav", "Stav domu", "mdi:home-lightning-bolt")

    @property
    def native_value(self):
        st = self.d.get("info", {}).get("state")
        return STATE_NAMES.get(st, st) if st else ("bez spojení" if not self.d.get("connected") else None)

    @property
    def extra_state_attributes(self):
        i = self.d.get("info", {})
        return {"site_id": i.get("site_id"), "state": i.get("state"), "control_allowed": i.get("control_allowed"),
                "control_reason": i.get("control_reason"), "has_tariff": i.get("has_tariff"),
                "last_error": self.d.get("last_error"), "buffered_samples": self.d.get("buffered")}


class ModeNow(Ems2Entity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(MODE_NAMES.values()) + ["neřídí"]

    def __init__(self, c):
        super().__init__(c, "rezim", "Režim", "mdi:battery-sync")

    @property
    def native_value(self):
        cmd = self.d.get("command") or {}
        return MODE_NAMES.get(cmd.get("mode"), "neřídí") if cmd else "neřídí"

    @property
    def extra_state_attributes(self):
        cmd = self.d.get("command") or {}
        ap = self.d.get("applied") or {}
        return {"mode": cmd.get("mode"), "reason": cmd.get("reason"), "shadow": cmd.get("shadow"),
                "slot": cmd.get("slot"), "valid_until": cmd.get("valid_until"), "battery_w": cmd.get("battery_w"),
                "grid_w": cmd.get("grid_w"), "soc_plan": cmd.get("soc_plan"), "plan_id": cmd.get("plan_id"),
                "applied_mode": ap.get("mode"), "applied_reason": ap.get("reason"), "applied_error": ap.get("error"),
                "controlling": ap.get("controlling")}


class Price(Ems2Entity, SensorEntity):
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, c, key, name, field):
        super().__init__(c, key, name, "mdi:cash")
        self._field = field

    @property
    def native_unit_of_measurement(self):
        return f"{self.cur}/kWh"

    @property
    def native_value(self):
        return (self.d.get("command") or {}).get(self._field)


class PlanSensor(Ems2Entity, SensorEntity):
    """Stav = SOC na konci plánu, atribut slots = plán po čtvrthodinách (pro grafy, např. apexcharts)."""
    _attr_native_unit_of_measurement = "%"
    _unrecorded_attributes = frozenset({"slots"})

    def __init__(self, c):
        super().__init__(c, "plan", "Plán – SOC na konci", "mdi:chart-timeline-variant")

    @property
    def native_value(self):
        sm = (self.d.get("plan") or {}).get("summary") or {}
        return sm.get("soc_end")

    @property
    def extra_state_attributes(self):
        p = self.d.get("plan") or {}
        slots = [{"t": s["t"], "mode": s["mode"], "soc": s["soc"], "pv": s["pv"], "load": s["load"],
                  "import": s["import"], "export": s["export"], "buy": s["buy"], "sell": s["sell"], "vt": s["vt"]}
                 for s in p.get("slots", [])]
        return {"plan_id": p.get("plan_id"), "generated_at": p.get("generated_at"),
                "last_error": p.get("last_error"), "slots": slots}


class PlanCost(Ems2Entity, SensorEntity):

    @property
    def native_unit_of_measurement(self):
        return self.cur
    _attr_suggested_display_precision = 2

    def __init__(self, c, day):
        # plán začíná aktuální čtvrthodinou, za dnešek tedy jen zbytek dne (klíč zůstal kvůli ID entity)
        name = "Plán – náklady zbytek dne" if day == "today" else "Plán – náklady zítra"
        super().__init__(c, f"plan_naklady_{'dnes' if day == 'today' else 'zitra'}", name, "mdi:cash-clock")
        self._day = day

    @property
    def native_value(self):
        sm = (self.d.get("plan") or {}).get("summary") or {}
        return (sm.get("cost_by_day") or {}).get(self._day)


class Accounting(Ems2Entity, SensorEntity):

    @property
    def native_unit_of_measurement(self):
        return self.cur
    _attr_suggested_display_precision = 2

    def __init__(self, c, field, key, name):
        super().__init__(c, key, name, "mdi:cash-multiple")
        self._field = field

    @property
    def native_value(self):
        return (self.d.get("accounting") or {}).get(self._field)


class BatteryTarget(Ems2Entity, SensorEntity):
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(self, c):
        super().__init__(c, "baterie_plan_w", "Plánovaný výkon baterie", "mdi:battery-charging")

    @property
    def native_value(self):
        return (self.d.get("command") or {}).get("battery_w")


class _Hdo(Ems2Entity, SensorEntity):
    """Časy HDO od distributora (ČEZ Distribuce) – posílá server v povelu (`hdo`)."""

    @property
    def hdo(self) -> dict:
        return (self.d.get("command") or {}).get("hdo") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.hdo)


class HdoTariff(_Hdo):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["VT", "NT"]

    def __init__(self, c):
        super().__init__(c, "hdo_tarif", "HDO tarif", "mdi:transmission-tower")

    @property
    def native_value(self):
        return self.hdo.get("tariff")

    @property
    def extra_state_attributes(self):
        h = self.hdo
        fmt = lambda w: ", ".join(f"{a}–{b}" for a, b in (w or []))    # noqa: E731
        return {"low_tariff": h.get("low"), "next_switch": h.get("next_switch"), "next_tariff": h.get("next_tariff"),
                "remaining_min": h.get("remaining_min"), "nt_today": fmt(h.get("today")), "nt_tomorrow": fmt(h.get("tomorrow")),
                "nt_today_windows": h.get("today"), "nt_tomorrow_windows": h.get("tomorrow"),
                "signal": h.get("signal"), "fetched_at": h.get("fetched_at")}


class HdoNextSwitch(_Hdo):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, c):
        super().__init__(c, "hdo_prepnuti", "HDO další přepnutí", "mdi:clock-start")

    @property
    def native_value(self):
        v = self.hdo.get("next_switch")
        return dt_util.parse_datetime(v) if v else None

    @property
    def extra_state_attributes(self):
        return {"next_tariff": self.hdo.get("next_tariff"), "remaining_min": self.hdo.get("remaining_min")}


# ── doporučení (posílá server v povelu jako `advice`) ───────────────
class _Advice(Ems2Entity, SensorEntity):
    @property
    def adv(self) -> dict:
        return self.d.get("advice") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.adv)


class Advice(_Advice):
    """Doporučený režim teď – pro vlastní řízení (stav = klíč režimu, atributy = podrobnosti)."""
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(MODE_NAMES)

    def __init__(self, c):
        super().__init__(c, "doporuceni", "Doporučení", "mdi:lightbulb-auto")

    @property
    def native_value(self):
        return (self.adv.get("now") or {}).get("mode")

    @property
    def extra_state_attributes(self):
        n, nx = self.adv.get("now") or {}, self.adv.get("next") or {}
        return {"mode_name": n.get("mode_name"), "reason": n.get("reason"), "battery_w": n.get("battery_w"),
                "grid_w": n.get("grid_w"), "soc_target": n.get("soc_target"), "soc_min": n.get("soc_min"),
                "soc_max": n.get("soc_max"), "until": n.get("until"), "buy": n.get("buy"), "sell": n.get("sell"),
                "effective_price": n.get("effective_price"), "pv_surplus_w": n.get("pv_surplus_w"),
                "next_mode": nx.get("mode"), "next_mode_name": nx.get("mode_name"), "next_start": nx.get("start"),
                "flags": self.adv.get("flags"), "advice_only": self.d.get("advice_only")}


class _Outage(Ems2Entity, SensorEntity):
    """Výstrahy ČHMÚ a ochrana před výpadkem (počítá server, chodí v povelu)."""
    _attr_device_class = SensorDeviceClass.ENUM

    @property
    def out(self) -> dict:
        return self.d.get("outage") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.out)


class OutageWarning(_Outage):
    """Nejvyšší výstraha ČHMÚ, která teď platí nebo je vyhlášená pro oblast domu."""
    _attr_options = ["žádná", *OUTAGE_LEVELS]

    def __init__(self, c):
        super().__init__(c, "vystraha_chmu", "Výstraha ČHMÚ", "mdi:weather-lightning")

    @property
    def available(self) -> bool:
        # bez oblasti nebo čerstvých dat se neví, jestli výstraha platí – „žádná“ by byla nepravda
        return super().available and bool(self.out.get("area")) and (bool(self.out.get("data_ok")) or self.out.get("level") != "žádná")

    @property
    def native_value(self):
        v = self.out.get("level")
        return v if v in self._attr_options else None

    @property
    def extra_state_attributes(self):
        ws = self.out.get("warnings") or []
        w = next((x for x in ws if x.get("level") == self.out.get("level")), {})
        return {"event": w.get("event"), "onset": w.get("onset"), "expires": w.get("expires"), "area": self.out.get("area"),
                "fetched_at": self.out.get("fetched_at"), "warnings": ws}


class OutageState(_Outage):
    """Co ochrana před výpadkem právě dělá."""
    _attr_options = list(OUTAGE_STATES.values())

    def __init__(self, c):
        super().__init__(c, "ochrana_stav", "Ochrana před výpadkem – stav", "mdi:shield-check")

    @property
    def native_value(self):
        return OUTAGE_STATES.get(self.out.get("state"))

    @property
    def extra_state_attributes(self):
        o = self.out
        return {"area": o.get("area"), "fetched_at": o.get("fetched_at"), "protect_from": o.get("protect_from"),
                "protect_until": o.get("protect_until"), "target_soc": o.get("target_soc"), "hold_soc": o.get("hold_soc")}


class PriceLevel(_Advice):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PRICE_LEVELS

    def __init__(self, c):
        super().__init__(c, "cenova_hladina", "Cenová hladina", "mdi:scale-unbalanced")

    @property
    def native_value(self):
        return (self.adv.get("now") or {}).get("price_level")

    @property
    def extra_state_attributes(self):
        n = self.adv.get("now") or {}
        return {"price_rank": n.get("price_rank"), "buy": n.get("buy"), "sell": n.get("sell"), "spot": n.get("spot")}


class AdviceSocTarget(_Advice):
    _attr_native_unit_of_measurement = "%"
    _attr_device_class = SensorDeviceClass.BATTERY

    def __init__(self, c):
        super().__init__(c, "cil_soc", "Doporučený cíl SOC", "mdi:battery-arrow-up-outline")

    @property
    def native_value(self):
        return (self.adv.get("now") or {}).get("soc_target")


class AdviceTime(_Advice):
    """Začátek okna (nejlevnější souvislé hodiny, další nabíjení / prodej)."""
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, c, key, name, spec, icon):
        super().__init__(c, key, name, icon)
        self._spec = spec

    def _item(self) -> dict | None:
        w = self.adv.get("windows") or {}
        kind, arg = self._spec
        if kind == "cheapest":
            return next((x for x in w.get("cheapest") or [] if x.get("hours") == arg), None)
        return w.get(arg)

    @property
    def native_value(self):
        it = self._item()
        return dt_util.parse_datetime(it["start"]) if it else None

    @property
    def extra_state_attributes(self):
        it = self._item() or {}
        return {k: it.get(k) for k in ("end", "from", "to", "day", "avg_price", "minutes_to_start", "grid_charge_kwh",
                                       "sell_kwh", "soc_end") if k in it}


class AdviceEnergy(_Advice):
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_suggested_display_precision = 1

    def __init__(self, c, key, name, spec, icon, state_class=None):
        super().__init__(c, key, name, icon)
        self._spec = spec
        self._attr_state_class = state_class            # jen u naměřené spotřeby – předpověď do statistik energie nepatří

    @property
    def native_value(self):
        part = (self.adv.get("forecast") or {}).get(self._spec[0]) or {}
        return part.get(self._spec[1])


class Billing(Ems2Entity, SensorEntity):
    """Odhad vyúčtování na konci zúčtovacího období: + přeplatek, − nedoplatek (Kč)."""

    @property
    def native_unit_of_measurement(self):
        return self.cur
    _attr_suggested_display_precision = 0

    def __init__(self, c):
        super().__init__(c, "vyuctovani", "Vyúčtování – odhad přeplatku", "mdi:receipt-text-check")

    @property
    def available(self) -> bool:
        return super().available and bool(self.d.get("billing"))

    @property
    def native_value(self):
        return (self.d.get("billing") or {}).get("balance_end")

    @property
    def extra_state_attributes(self):
        b = self.d.get("billing") or {}
        return {k: b.get(k) for k in ("start", "end", "cost_now", "paid_now", "balance_now", "projected", "advances_total",
                                      "fixed_month", "energy_kwh", "recommended", "recommended_rest", "forecast_basis")}


class _Pnd(Ems2Entity, SensorEntity):
    """Elektroměr distributora (PND ČEZ Distribuce) – data stahuje server EMS, sem chodí souhrn z /pnd."""

    @property
    def pnd(self) -> dict:
        return self.d.get("pnd") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.pnd.get("enabled") or (self.pnd.get("coverage") or {}).get("slots"))


class PndEnergy(_Pnd):
    """Odběr / dodávka podle elektroměru ČEZ (kWh) za poslední celý den, tento měsíc nebo zúčtovací období."""
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_suggested_display_precision = 2

    def __init__(self, c, key, name, spec, icon):
        super().__init__(c, key, name, icon)
        self._spec = spec

    @property
    def native_value(self):
        return (self.pnd.get(self._spec[0]) or {}).get(self._spec[1])

    @property
    def extra_state_attributes(self):
        part = self.pnd.get(self._spec[0]) or {}
        attrs = {k: part.get(k) for k in ("day", "from", "to", "complete") if k in part}
        ems = part.get("ems_" + self._spec[1])
        if ems is not None:
            attrs["ems_kwh"] = ems
        if self._spec[0] == "last_day" and self._spec[1] == "import_kwh":
            attrs["days"] = self.pnd.get("days") or []
        return attrs


class PndDiff(_Pnd):
    """O kolik EMS naměřilo jiný odběr než elektroměr ČEZ za poslední den (EMS − PND, %)."""
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, c):
        super().__init__(c, "pnd_rozdil_odberu", "Elektroměr ČEZ: rozdíl odběru EMS", "mdi:scale-unbalanced")

    @property
    def native_value(self):
        return (self.pnd.get("last_day") or {}).get("diff_import_pct")

    @property
    def extra_state_attributes(self):
        ld = self.pnd.get("last_day") or {}
        return {k: ld.get(k) for k in ("day", "diff_import_kwh", "diff_export_kwh", "complete")}


class PndStatus(_Pnd):
    """Stav stahování z PND: ok / chyba / pozastaveno, s časem posledního stažení."""
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ok", "chyba", "pozastaveno", "čeká"]

    def __init__(self, c):
        super().__init__(c, "pnd_stav", "Elektroměr ČEZ: stahování", "mdi:cloud-download")

    @property
    def native_value(self):
        p = self.pnd
        if p.get("blocked"):
            return "pozastaveno"
        if p.get("error"):
            return "chyba"
        return "ok" if p.get("last_ok") else "čeká"

    @property
    def extra_state_attributes(self):
        p = self.pnd
        return {"meter": p.get("meter"), "last_ok": p.get("last_ok"), "error": p.get("error"),
                "data_from": (p.get("coverage") or {}).get("from"), "data_to": (p.get("coverage") or {}).get("to")}


class BoilerOut(_Advice):
    """Plán ohřevu bojleru pro vlastní řízení (EMS plánuje ohřev): cílová teplota a výkon teď."""

    def __init__(self, c, key, name, field, unit, dclass, section="boiler", icon="mdi:water-boiler"):
        super().__init__(c, key, name, icon)
        self._field = field
        self._sec = section
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dclass

    @property
    def available(self) -> bool:
        return super().available and bool((self.adv.get("now") or {}).get(self._sec))

    @property
    def native_value(self):
        return ((self.adv.get("now") or {}).get(self._sec) or {}).get(self._field)

    @property
    def extra_state_attributes(self):
        return (self.adv.get("now") or {}).get(self._sec) or {}


class JobPower(_Advice):
    """Spotřebič s plánem (po vzoru EMHASS): plánovaný výkon teď ve W, rozpis po čtvrthodinách v atributu `schedule`."""
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = "W"

    def __init__(self, c, job_id, name):
        super().__init__(c, f"spotrebic_{job_id}_vykon", "Plánovaný výkon", "mdi:flash", group=(job_id, name))
        self._job = job_id

    @property
    def job(self) -> dict:
        return next((j for j in ((self.adv.get("now") or {}).get("jobs") or []) if j.get("id") == self._job), {})

    @property
    def available(self) -> bool:
        return super().available and bool(self.job)

    @property
    def native_value(self):
        return self.job.get("power_w")

    @property
    def extra_state_attributes(self):
        return {k: v for k, v in self.job.items() if k not in ("power_w",)}


class JobNext(JobPower):
    """Spotřebič s plánem: začátek dalšího naplánovaného běhu."""
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_native_unit_of_measurement = None

    def __init__(self, c, job_id, name):
        _Advice.__init__(self, c, f"spotrebic_{job_id}_dalsi", "Další běh", "mdi:clock-start", group=(job_id, name))
        self._job = job_id

    @property
    def native_value(self):
        v = self.job.get("next_start")
        return dt_util.parse_datetime(v) if v else None

    @property
    def extra_state_attributes(self):
        return {k: self.job.get(k) for k in ("next_end", "deadline", "waiting")}


class JobToday(JobPower):
    """Spotřebič s plánem: dnes hotovo / naplánováno („1 / 2“)."""
    _attr_device_class = None
    _attr_native_unit_of_measurement = None

    def __init__(self, c, job_id, name):
        _Advice.__init__(self, c, f"spotrebic_{job_id}_dnes", "Dnes hotovo", "mdi:check-circle-outline", group=(job_id, name))
        self._job = job_id

    @property
    def native_value(self):
        j = self.job
        return f"{j.get('today_done', 0)} / {j.get('today', 0)}" if j else None

    @property
    def extra_state_attributes(self):
        return {"done": self.job.get("today_done"), "planned": self.job.get("today")}


class JobBest(JobPower):
    """Spotřebič s plánem: rádce – kdy je nejlevnější pustit (začátek), atributy: konec, cena, další termíny."""
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_native_unit_of_measurement = None

    def __init__(self, c, job_id, name):
        _Advice.__init__(self, c, f"spotrebic_{job_id}_nejlevneji", "Nejlevněji", "mdi:lightbulb-on-outline", group=(job_id, name))
        self._job = job_id

    @property
    def native_value(self):
        b = self.job.get("best") or {}
        return dt_util.parse_datetime(b["start"]) if b.get("start") else None

    @property
    def extra_state_attributes(self):
        b = self.job.get("best") or {}
        return {"end": b.get("end"), "cost_kc": b.get("kc"), "now_kc": b.get("now_kc"), "kwh": b.get("kwh"),
                "alternatives": b.get("alts")}
