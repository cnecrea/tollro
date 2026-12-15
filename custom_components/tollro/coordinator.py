"""DataUpdateCoordinator pentru CNAIR eToll (TollRo)."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import TollRoApiClient, TollRoAuthError, TollRoError, TollRoRateLimitError
from homeassistant.util import dt as dt_util

from .const import (
    ARCHIVE_YEARS,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HISTORY_TOLL_STATUSES,
    LICENSE_DATA_KEY,
    TOLL_STATUS_ACTIVE,
    TOLL_VIGNETTE,
    VIGNETTE_CHECK_INTERVAL,
    VIGNETTE_CHECK_RETRY,
)
from .helpers import (
    parse_dt,
    payments_by_year,
    pick_verified_vignette,
    spending_by_vehicle,
    vignette_applicable,
    vignette_expiry,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class _VignetteCheck:
    """Ultima verificare oficială a rovinietei unui vehicul."""

    plate: str | None
    items: list[dict[str, Any]] = field(default_factory=list)
    next_at: float = 0.0  # time.monotonic()


class TollRoCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Adună periodic datele contului eToll (doar citire)."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: TollRoApiClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self.entry = entry
        self.client = client
        self._country_names: dict[str, str] | None = None
        # id vehicul → ultima verificare oficială a rovinietei
        self.vignette_checks: dict[str, _VignetteCheck] = {}
        self._checks_paused_until = 0.0

    async def _async_country_names(self) -> dict[str, str]:
        """Cod ISO → numele țării în limba Home Assistant (încărcat o singură dată)."""
        if self._country_names is not None:
            return self._country_names
        language = "ro" if (self.hass.config.language or "").startswith("ro") else "en"
        try:
            countries = await self.client.async_get_countries()
        except TollRoError as err:
            _LOGGER.debug("Nomenclatorul de țări nu a putut fi încărcat: %s", err)
            return {}
        self._country_names = {
            c["countryCode"]: c.get(language) or c.get("en") or c["countryCode"]
            for c in countries
            if c.get("countryCode")
        }
        # API-ul trimite "Romania" fără diacritice în câmpul `ro` (lista din aplicație are „România”)
        if language == "ro" and "RO" in self._country_names:
            self._country_names["RO"] = "România"
        _LOGGER.debug("Nomenclator de țări încărcat: %d țări (%s)", len(self._country_names), language)
        return self._country_names

    async def _async_history_tolls(self, tolls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Completează lista cu serviciile expirate și consumate (unite după `id`).

        Nu e verificat dacă lista nefiltrată le include; filtrul pe status e verificat.
        O eroare aici nu oprește actualizarea: totalurile se calculează din ce avem.
        """
        merged = {t.get("id"): t for t in tolls if t.get("id")}
        for status in HISTORY_TOLL_STATUSES:
            try:
                extra = await self.client.async_get_tolls(status=status)
            except TollRoAuthError:
                raise
            except TollRoError as err:
                _LOGGER.debug("Serviciile cu status %s nu au putut fi citite: %s", status, err)
                continue
            new = [t for t in extra if t.get("id") and t["id"] not in merged]
            merged.update({t["id"]: t for t in new})
            _LOGGER.debug("Servicii cu status %s: %d (dintre care %d noi)", status, len(extra), len(new))
        return list(merged.values())

    async def _async_verify_vignettes(
        self, vehicles: list[dict[str, Any]], vignettes: dict[str, dict[str, Any] | None]
    ) -> None:
        """Completează `vignettes` cu rovinietele pe care contul eToll nu le cunoaște.

        O rovinietă cumpărată în afara contului (sau mutată pe un număr nou) nu apare nici pe
        vehicul, nici la servicii; o arată doar verificarea oficială. Se verifică doar vehiculele
        fără o rovinietă valabilă cunoscută. O eroare aici nu oprește actualizarea.
        """
        checks = {}
        for vehicle in vehicles:
            vehicle_id = vehicle.get("id")
            if not vehicle_id or not vignette_applicable(vehicle):
                continue
            known = vignette_expiry(vehicle, vignettes.get(vehicle_id))
            if known and known > dt_util.utcnow():
                continue
            check = self.vignette_checks.get(vehicle_id)
            if check is None or check.plate != vehicle.get("plateNumber"):
                check = _VignetteCheck(vehicle.get("plateNumber"))
            checks[vehicle_id] = check
            if time.monotonic() >= max(check.next_at, self._checks_paused_until):
                await self._async_run_check(vehicle_id, check)
            found = pick_verified_vignette(check.items)
            if found and (known is None or parse_dt(found["validUntil"]) > known):
                vignettes[vehicle_id] = found
        self.vignette_checks = checks

    async def _async_run_check(self, vehicle_id: str, check: _VignetteCheck) -> None:
        """O verificare oficială. La eșec rămâne rezultatul anterior, iar verificarea se reia mai târziu."""
        check.next_at = time.monotonic() + VIGNETTE_CHECK_RETRY.total_seconds()
        # Numărul de înmatriculare nu ajunge în jurnal (doar ultimele caractere ale id-ului)
        label = f"***{vehicle_id[-4:]}"
        try:
            items = await self.client.async_verify_vignette(vehicle_id)
        except TollRoRateLimitError as err:
            self._checks_paused_until = time.monotonic() + max(
                err.retry_after, VIGNETTE_CHECK_RETRY.total_seconds()
            )
            _LOGGER.debug("Verificarea rovinietei e limitată de server; o reiau mai târziu: %s", err)
            return
        except TollRoError as err:
            _LOGGER.debug("Rovinieta vehiculului %s nu a putut fi verificată: %s", label, err)
            return
        if items is None:
            _LOGGER.debug("Verificarea rovinietei nu e disponibilă acum pentru vehiculul %s", label)
            return
        check.items = items
        check.next_at = time.monotonic() + VIGNETTE_CHECK_INTERVAL.total_seconds()
        _LOGGER.debug("Verificare rovinietă, vehiculul %s: %d roviniete găsite", label, len(items))

    async def _async_update_data(self) -> dict[str, Any]:
        # Fără licență/trial valid nu se fac apeluri către eToll
        license_mgr = self.hass.data.get(DOMAIN, {}).get(LICENSE_DATA_KEY)
        if license_mgr and not license_mgr.is_valid:
            _LOGGER.debug("Licență invalidă — se omit apelurile către eToll")
            return self.data or {}

        started = time.monotonic()
        current_year = dt_util.now().year
        # Interval verificat pe server (format yyyy-MM-dd); capătul `to` e anul următor,
        # ca să nu depindem de faptul (neverificat) că `to` ar fi inclusiv.
        invoices_from = f"{current_year - ARCHIVE_YEARS + 1}-01-01"
        invoices_to = f"{current_year + 1}-01-01"
        try:
            profiles = await self.client.async_get_profiles()
            vehicles = await self.client.async_get_vehicles()
            tolls = await self._async_history_tolls(await self.client.async_get_tolls())
            invoices = await self.client.async_get_invoices(invoices_from, invoices_to)
            notifications = await self.client.async_get_notifications_count()
            session = await self.client.async_get_current_session()
        except TollRoAuthError as err:
            raise ConfigEntryAuthFailed(f"Autentificarea la eToll a eșuat: {err}") from err
        except TollRoError as err:
            raise UpdateFailed(f"Datele eToll nu au putut fi actualizate: {err}") from err

        # Pagina publică de status e auxiliară: o eroare aici nu oprește restul actualizării.
        try:
            service_status = await self.client.async_get_service_status()
        except TollRoError as err:
            _LOGGER.debug("Starea serviciului nu a putut fi citită: %s", err)
            service_status = {}

        tolls_by_vehicle: dict[str, list[dict[str, Any]]] = {}
        for toll in tolls:
            vid = (toll.get("vehicle") or {}).get("id")
            if vid:
                tolls_by_vehicle.setdefault(vid, []).append(toll)

        vignettes = {vid: _pick_vignette(items) for vid, items in tolls_by_vehicle.items()}
        await self._async_verify_vignettes(vehicles, vignettes)

        country_names = await self._async_country_names()
        self._persist_tokens()

        current_profile = next((p for p in profiles if p.get("isCurrent")), None)
        data = {
            "profile": current_profile or (profiles[0] if profiles else {}),
            "vehicles": vehicles,
            "tolls_by_vehicle": tolls_by_vehicle,
            "vignette_by_vehicle": vignettes,
            "invoices": invoices,
            "notifications_count": notifications,
            "service_status": service_status,
            "session": session,
            "country_names": country_names,
            "current_year": current_year,
            "spending_by_vehicle": spending_by_vehicle(tolls, current_year),
            "payments": payments_by_year(invoices, current_year),
        }
        _LOGGER.debug(
            "Actualizare eToll în %.1f s: %d vehicule, %d servicii, %d facturi, "
            "%d notificări necitite, sesiune per km activă: %s; plătit în %d: %.2f lei",
            time.monotonic() - started,
            len(vehicles),
            len(tolls),
            len(invoices),
            notifications,
            "da" if session else "nu",
            current_year,
            data["payments"]["current_year"]["total"],
        )
        return data

    def _persist_tokens(self) -> None:
        """Salvează în config entry tokenurile reîmprospătate, ca să supraviețuiască unui restart."""
        new = {
            CONF_ACCESS_TOKEN: self.client.access_token,
            CONF_REFRESH_TOKEN: self.client.refresh_token,
        }
        if all(self.entry.data.get(k) == v for k, v in new.items()):
            return
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, **new})
        _LOGGER.debug("Tokenurile reîmprospătate au fost salvate în configurație")


def _pick_vignette(tolls: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Rovinieta relevantă a unui vehicul: cea activă cu valabilitatea cea mai lungă,
    altfel cea mai recentă (după data de sfârșit)."""
    vignettes = [t for t in tolls if t.get("type") == TOLL_VIGNETTE]
    if not vignettes:
        return None
    active = [t for t in vignettes if t.get("status") == TOLL_STATUS_ACTIVE]
    pool = active or vignettes

    def _end(toll: dict[str, Any]) -> float:
        moment = parse_dt(toll.get("validUntil"))
        return moment.timestamp() if moment else 0.0

    return max(pool, key=_end)
