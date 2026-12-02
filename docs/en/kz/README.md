# Kazakhstan Utility Tariffs Pipeline (`KZ`)

> **Language:** English — canonical version. AI agents read this file, not the Russian one.
> Russian mirror: [../../ru/kz/README.md](../../ru/kz/README.md). Both files must stay identical in meaning.

This pipeline fetches and publishes utility tariffs for Kazakhstan (`country: "KZ"`, `currency: "KZT"`).

---

## Output Files

- `docs/tariffs_kz.json` — published JSON file for mobile application consumption.
- `assets/tariffs_kz_default.json` — offline fallback asset bundled inside the Android app.

---

## Sources & Regulations

Kazakhstan is collected by `src/common/ai_pipeline.py`; the sources are `config/kz/sources.json`.
Every tariff is approved by the regional department of the Committee for the Regulation of Natural
Monopolies and published by the supplier on its own site, so each city reads its own companies.
Households pay VAT (16% in 2026): where a page prints a "with VAT" column it is taken, and where it
prints only the net figure (Almaty Heat Networks) `vat_percent` adds the tax.

- **Water:** Astana Su Arnasy, Almaty Su, Vodnye Resursy-Marketing (Shymkent), Qaragandy Su and Aqtobe
  su-energy group. Aktobe lists every decision since 2022 as a PDF, oldest first, so its source uses
  `read_documents` with `from_end`.
- **Heating:** Almaty Heat Networks, Kuatzhyluortalyk-3 (Shymkent) and Teplotranzit Karaganda — the
  general household tariff per Gcal, not the metered or unmetered sub-tariffs.
- **Hot water:** Almaty Heat Networks, the metered price per m³ for the open system in the heating
  season.
- **Electricity:** Astana-REC for the country block — three consumption bands for a flat without and
  with an electric stove; `base_rate` is the first band without one. Almaty (AZhK Energosbyt: three
  levels per resident, bounds not printed) and Aktobe (Energosistema: three bands per resident with
  limits) are published in `electricity_cities`. Shymkent and Karaganda have no readable source yet.

Retired (`retired_cities`): **Astana heating and hot water**. There is no source — the tariff section of
Astana-Teplotranzit's site leads to a 404, and Astanaenergosbyt last updated its tariffs in January
2025 — and the published figures were invented, so the two entries were removed rather than left
standing. They come back under the same `city_code` if a source appears.

Known gaps, each reported on every run:
- **Shymkent heating**: the supplier's own tariff page still shows only the January–March 2026
  period. The published figure is that official one; the pipeline refreshes it when the page is
  updated.
- **Almaty water** was updated in December 2026: the page prints 297.52 from 1 October, 2.4 times the
  published January figure. Water carries its own `max_change_ratio` of 1.5 for that reason; lower it
  once the new tariff is published.

---

## Configuration & Scripts

- Pipeline module: `src/countries/kz/fetcher.py`
- Configuration file: `config/kz/sources.json`
- City registry: `config/kz/city_registry.json`
