import os
import json
import logging
import re
import difflib
import html as html_module
from datetime import datetime
from urllib.parse import urljoin

import requests
from dotenv import load_dotenv

from common import ai_pipeline, electricity, gas, grid_export, llm
from common.countries import load_country
from common.dates import UK_MONTHS_GENITIVE
from common.jsonio import GAS, GRID_EXPORT, build_root, empty_city_block, save_country_json
from common.fetching import html_to_text
from common.overrides import apply_manual_overrides
from common.paths import assets_output_path, docs_output_path, registry_path, sources_path
from common.registry import GAS_SECTION
from common.telegram_notifier import TelegramNotifier
from common.validation import Rejected

load_dotenv()

logger = logging.getLogger("TariffsFetcherUA")

COUNTRY_CODE = "UA"

CONFIG_PATH = sources_path(COUNTRY_CODE)
REGISTRY_PATH = registry_path(COUNTRY_CODE)
OUTPUT_PATH = assets_output_path(COUNTRY_CODE)
ROOT_OUTPUT_PATH = docs_output_path(COUNTRY_CODE)

# Sanity limits for a single water tariff component (UAH per m3, VAT included)
MAX_WATER_RATE = 500.0
# Allowed rounding error when checking water_supply + sewage == total_rate
RATE_SUM_TOLERANCE = 0.011
# Sanity limit for a hot water tariff (UAH per m3, VAT included)
MAX_HOT_WATER_RATE = 1000.0
# Sanity limits for heating: variable part (UAH per Gcal) and standing part (UAH per Gcal/hour)
MAX_HEAT_GCAL_RATE = 20000.0
MAX_HEAT_GCAL_HOUR_RATE = 1000000.0

# Registry sections. Water utilities and heat suppliers are different companies, so they get
# separate sections, while hot water and heating share one because it is the same companies.
WATER_REGISTRY_SECTION = "suppliers"
HEAT_REGISTRY_SECTION = "heat_suppliers"

class ConfigError(Exception):
    pass

def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        raise ConfigError(f"Configuration file missing at {CONFIG_PATH}")
    
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)

    ref = config.get("reference_sources", {})
    if not (config.get("electricity") or {}).get("source") or not ref.get("water"):
        raise ConfigError("config/ua/sources.json needs electricity.source and reference_sources.water")

    # hot_water and heating stay optional: an older config without them keeps working,
    # the corresponding blocks are simply carried over from the previous JSON.
    for optional in ("hot_water", "heating", "hot_water_kyiv", "gas"):
        if not ref.get(optional):
            logger.warning(f"reference_sources.{optional} is not configured, block will not be refreshed")

    return config

def parse_date(date_str: str):
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%Y.%m.%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(str(date_str).strip(), fmt)
        except ValueError:
            pass
    return None

def parse_rate(rate_val):
    if rate_val is None:
        return None
    try:
        if isinstance(rate_val, (int, float)):
            return float(rate_val)
        cleaned = re.sub(r"[^\d.,]", "", str(rate_val)).replace(",", ".")
        return float(cleaned) if cleaned else None
    except Exception:
        return None

def load_base_schema() -> dict:
    """
    Loads reference base schema prioritizing master file (tariffs_ua.json),
    falling back to existing output files or default fallback.
    """
    candidate_paths = [ROOT_OUTPUT_PATH, OUTPUT_PATH]
    for path in candidate_paths:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data and "electricity" in data and "water" in data:
                        cities = data.get("water", {}).get("cities", [])
                        if len(cities) > 0:
                            return data
            except Exception as e:
                logger.warning(f"Failed to parse base schema from {path}: {e}")

    return {
        "version": "1.0",
        "last_updated_at": datetime.now().isoformat(),
        "country": "UA",
        "currency": "UAH",
        "electricity": {},
        "water": empty_city_block("https://index.minfin.com.ua/ua/tariff/water/"),
        "hot_water": empty_city_block("https://index.minfin.com.ua/ua/tariff/hotwater/"),
        "heating": empty_city_block("https://index.minfin.com.ua/ua/tariff/heating/"),
        GAS: empty_city_block()
    }

def resolve_latest_gemini_model(config: dict) -> str:
    """Which model to extract with. The choice is shared, so it cannot drift per country."""
    return llm.resolve_model(config)

def parse_json_from_llm(raw_text: str) -> dict:
    if not raw_text or not isinstance(raw_text, str):
        return {}

    cleaned = raw_text.strip()
    json_block_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    if json_block_match:
        cleaned = json_block_match.group(1).strip()

    try:
        return json.loads(cleaned)
    except Exception as e:
        logger.warning(f"Could not parse JSON from response text ({e}): {cleaned[:200]}")
        return {}

def fetch_html(url: str, timeout: int = 15) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 200:
            return resp.text
        logger.warning(f"Failed to fetch {url}, status code: {resp.status_code}")
        return ""
    except Exception as e:
        logger.error(f"Error fetching {url}: {e}")
        return ""

def call_gemini_extract(text_content: str, prompt_instruction: str, model_name: str, notifier: TelegramNotifier) -> dict:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.warning("GEMINI_API_KEY is not set. Skipping LLM extraction.")
        return {}

    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        
        response = client.models.generate_content(
            model=model_name,
            contents=[text_content, prompt_instruction],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1
            ),
        )
        
        if not response or not hasattr(response, "text") or response.text is None:
            logger.warning("Gemini API returned empty text response.")
            return {}

        return parse_json_from_llm(response.text)

    except Exception as e:
        err_msg = f"❌ <b>Ошибка вызова Gemini API (Модель: <code>{model_name}</code>):</b>\n<code>{html_module.escape(str(e))}</code>"
        logger.error(err_msg)
        notifier.send_message(err_msg, parse_mode="HTML")
        return {}

def call_gemini_search(search_query: str, prompt_instruction: str, model_name: str, notifier: TelegramNotifier) -> dict:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.warning("GEMINI_API_KEY is not set. Skipping search grounding.")
        return {}

    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        
        response = client.models.generate_content(
            model=model_name,
            contents=[f"Запрос для поиска: {search_query}", prompt_instruction],
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1
            ),
        )
        
        if not response or not hasattr(response, "text") or response.text is None:
            logger.warning("Gemini Search Grounding returned empty or None text.")
            return {}

        return parse_json_from_llm(response.text)

    except Exception as e:
        err_msg = f"❌ <b>Ошибка Gemini Search Grounding (Модель: <code>{model_name}</code>):</b>\n<code>{html_module.escape(str(e))}</code>"
        logger.error(err_msg)
        notifier.send_message(err_msg, parse_mode="HTML")
        return {}

# Official Ukrainian-to-Latin transliteration (Cabinet of Ministers resolution No. 55 of 27.01.2010).
# Letters whose Latin form depends on position carry a (word_start, elsewhere) pair.
UK_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e",
    "є": ("ye", "ie"), "ж": "zh", "з": "z", "и": "y", "і": "i",
    "ї": ("yi", "i"), "й": ("y", "i"), "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ь": "", "ю": ("yu", "iu"), "я": ("ya", "ia"), "'": "", "’": "", "ʼ": "",
}

# Markers identifying a real water utility, used to pick the owner of a plain city code
# when several suppliers share the same city name.
WATERWORKS_MARKERS = ("водоканал", "вувкг", "водовід", "водопостач", "водоекотехпром", "вкг")

def translit_uk(text: str) -> str:
    """Transliterates Ukrainian text to Latin per resolution No. 55. Deterministic by design."""
    result = []
    for word in re.split(r"[^\w'’ʼ]+", text.lower(), flags=re.UNICODE):
        if not word:
            continue
        letters = []
        for pos, char in enumerate(word):
            # "зг" is the single documented digraph exception
            if char == "г" and pos > 0 and word[pos - 1] == "з":
                letters[-1] = "zg"
                letters.append("h")
                continue
            mapped = UK_TRANSLIT.get(char, char if char.isascii() and char.isalnum() else "")
            if isinstance(mapped, tuple):
                mapped = mapped[0] if pos == 0 else mapped[1]
            letters.append(mapped)
        joined = "".join(letters)
        if joined:
            result.append(joined)
    return "_".join(result)

def slugify(text: str, max_words: int = 3) -> str:
    """Builds a safe identifier from Ukrainian text, limited to the first few words."""
    slug = translit_uk(text)
    parts = [p for p in slug.split("_") if p][:max_words]
    return re.sub(r"[^a-z0-9_]", "", "_".join(parts))

def quoted_part(supplier: str) -> str:
    """
    Returns the quoted part of a supplier name, or the whole name when it has no quotes.
    Names with nested quotes, such as ТОВ "Фірма "Технова" (Чернігів), yield several
    fragments; the longest one is the distinctive part.
    """
    quoted = re.findall(r"[\"“”«»']([^\"“”«»']+)[\"“”«»']", supplier)
    return max(quoted, key=len) if quoted else supplier

def supplier_suffix(supplier: str) -> str:
    """Derives a disambiguating suffix from the quoted part of a supplier name."""
    return slugify(quoted_part(supplier))

def is_waterworks(supplier: str, city_name: str = "") -> bool:
    lowered = supplier.lower()
    return any(marker in lowered for marker in WATERWORKS_MARKERS)

def is_named_after_city(supplier: str, city_name: str) -> bool:
    """
    True when a heat supplier carries the city name in its own name, e.g.
    КП "КИЇВТЕПЛОЕНЕРГО" in Київ. Heat companies have no common naming marker the way
    water utilities do, so the city root is what identifies the main supplier of a city.
    The city name in brackets after the company name does not count, only the quoted part.
    """
    root = normalize_name(city_name)
    if len(root) < 4:
        return False
    return root[:6] in normalize_name(quoted_part(supplier))

def assign_city_code(city_name: str, supplier: str, taken: set, rivals: list,
                     is_plain_owner=is_waterworks) -> str:
    """
    Deterministic city_code: transliterated city name, disambiguated by supplier when
    several suppliers share one city. A plain code goes to the single main supplier of
    that city; otherwise every rival carries a suffix.
    """
    base = slugify(city_name) or slugify(supplier) or "city"

    owners = [s for s in rivals if is_plain_owner(s, city_name)]
    plain_owner = owners[0] if len(rivals) > 1 and len(owners) == 1 else (
        rivals[0] if len(rivals) == 1 else None
    )

    code = base if supplier == plain_owner else f"{base}_{supplier_suffix(supplier)}"
    code = code[:48].rstrip("_")

    # Guard against collisions with codes already handed out
    candidate, n = code, 2
    while candidate in taken:
        candidate = f"{code}_{n}"
        n += 1
    return candidate

def normalize_name(text: str) -> str:
    """Normalizes a supplier name so lookups survive quote and spacing differences."""
    return re.sub(r"[^a-zа-яёіїєґ0-9]", "", str(text).lower())

REGISTRY_COMMENT = (
    "Постоянный реестр city_code. Ключ — название поставщика с сайта-источника. "
    "Однажды назначенный city_code менять нельзя: Android-приложение хранит его "
    "как выбор пользователя. Новые поставщики дописываются автоматически. "
    "Секция suppliers — водоканалы, heat_suppliers — поставщики тепла (горячая вода и отопление), "
    "gas_suppliers — операторы газораспределительных сетей."
)

def load_registry_file() -> dict:
    if not os.path.exists(REGISTRY_PATH):
        return {}
    try:
        with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to read city registry: {e}")
        return {}

def load_registry(section: str = WATER_REGISTRY_SECTION) -> dict:
    """Loads one section of the persistent supplier -> city_code registry.
    Codes stored here are never rewritten."""
    return load_registry_file().get(section, {})

def save_registry(suppliers: dict, section: str = WATER_REGISTRY_SECTION):
    """Rewrites one section, carrying every other section over untouched."""
    os.makedirs(os.path.dirname(REGISTRY_PATH), exist_ok=True)
    stored = load_registry_file()
    payload = {
        "_comment": REGISTRY_COMMENT,
        WATER_REGISTRY_SECTION: stored.get(WATER_REGISTRY_SECTION, {}),
        HEAT_REGISTRY_SECTION: stored.get(HEAT_REGISTRY_SECTION, {})
    }
    payload.update({key: value for key, value in stored.items() if key not in payload})
    payload[section] = dict(sorted(suppliers.items()))
    with open(REGISTRY_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

def resolve_city_identity(cities: list, notifier: TelegramNotifier,
                          section: str = WATER_REGISTRY_SECTION,
                          is_plain_owner=is_waterworks, label: str = "воды",
                          kept_when_missing: bool = False, expected_gone: set = frozenset()) -> list:
    """
    Replaces model-provided identifiers with registry-backed ones so city_code and
    city_name stay byte-identical across runs. Returns the cities with final identity.
    `kept_when_missing` says a supplier gone from the source keeps its published record, which
    changes what the maintainer is told about it. A supplier whose code is in `expected_gone` —
    a retired city, or one read from a page of its own — is not reported missing.
    """
    registry = load_registry(section)
    lookup = {normalize_name(name): entry for name, entry in registry.items()}
    taken = {entry["city_code"] for entry in registry.values()}

    # Suppliers sharing a city name compete for the plain code
    rivals_by_city = {}
    for city in cities:
        rivals_by_city.setdefault(slugify(city["city_name"]), []).append(city["supplier"])

    added = []
    for city in cities:
        known = lookup.get(normalize_name(city["supplier"]))
        if known:
            city["city_code"] = known["city_code"]
            city["city_name"] = known["city_name"]
            continue

        code = assign_city_code(
            city["city_name"], city["supplier"], taken,
            rivals_by_city.get(slugify(city["city_name"]), [city["supplier"]]),
            is_plain_owner
        )
        taken.add(code)
        city["city_code"] = code
        registry[city["supplier"]] = {"city_code": code, "city_name": city["city_name"]}
        lookup[normalize_name(city["supplier"])] = registry[city["supplier"]]
        added.append(f"{city['supplier']} → {code}")

    present = {normalize_name(c["supplier"]) for c in cities}
    disappeared = [
        f"{name} ({entry['city_code']})"
        for name, entry in registry.items()
        if normalize_name(name) not in present and entry["city_code"] not in expected_gone
    ]

    if added:
        save_registry(registry, section)
        logger.info(f"Registered {len(added)} new suppliers in '{section}'")
        notifier.send_message(
            f"🆕 <b>В тарифах {label} появились новые поставщики</b>\n"
            "Им назначены новые <code>city_code</code>, приложение о них ещё не знает:\n"
            + "\n".join(f"• <code>{a}</code>" for a in added),
            parse_mode="HTML"
        )

    if disappeared:
        logger.warning(f"{len(disappeared)} known suppliers are missing from the '{section}' source")
        consequence = (
            "Их города остаются в JSON с последним опубликованным тарифом — проверьте, не нужен ли им "
            "собственный источник в <code>cities</code>:" if kept_when_missing else
            "Их города исчезнут из JSON, у пользователей с этими <code>city_code</code> "
            "выбор перестанет работать:"
        )
        notifier.send_message(
            f"⚠️ <b>Поставщики {label} пропали с сайта-источника</b>\n{consequence}\n"
            + "\n".join(f"• <code>{d}</code>" for d in disappeared),
            parse_mode="HTML"
        )

    return cities

WATER_PROMPT = """
Ты извлекаешь данные из таблицы тарифов на воду с сайта index.minfin.com.ua (HTML-таблица или текст страницы).

Извлеки КАЖДУЮ строку таблицы, относящуюся к предприятию-поставщику. Строки-подзаголовки
с названием области (например "Вінницька обл.") — это не поставщики, они лишь задают
область для следующих за ними строк.

Правила извлечения:
1. Переписывай числа ТОЧНО так, как они указаны в таблице. Десятичный разделитель "," замени на ".".
   Ничего не округляй, не пересчитывай и не подгоняй под сумму.
2. Прочерк "-" вместо тарифа означает, что услуга не предоставляется — используй 0.0.
3. "supplier" — название предприятия так, как оно написано в таблице.
4. "city_name" — название населённого пункта на украинском. Определяй его по названию
   предприятия или по столбцу области. Если предприятие обслуживает не город, а область
   или ведомственную сеть, укажи область (например "Дніпропетровська обл.").
5. НЕ добавляй строки, которых нет в таблице. НЕ пропускай ни одной строки поставщика.

Верни СТРОГО JSON без текста до и после:
{
  "cities": [
    {
      "city_name": "Київ",
      "supplier": "ПАТ АК \\"Київводоканал\\"",
      "water_supply": 16.164,
      "sewage": 14.220,
      "total_rate": 30.384
    }
  ]
}
"""

def extract_water_table_html(html: str) -> str:
    """Returns the first <table> block of the page, which holds the tariff rows."""
    match = re.search(r"<table.*?</table>", html, flags=re.S | re.I)
    return match.group(0) if match else ""

def page_rows(page_html: str) -> list:
    """The page as rows of cells, read from its flattened text rather than from its tags.

    Every table row is a line and its cells are split by '|', empty cells kept where they stand.
    This is how every minfin block is read: minfin changes its markup — a spacer cell before the
    water total in 2026, nested tables in the gas prices — and a parser that walks tags and counts
    cells by position broke each time. Words and numbers on a line survive a change of markup.
    """
    # A line break inside a cell is not the end of a row: minfin breaks the total cell with one.
    text = html_to_text(re.sub(r"<br\s*/?>", " ", page_html, flags=re.I)).replace("\xad", "")
    rows = []
    for line in text.split("\n"):
        cells = [cell.strip() for cell in line.split("|")]
        while cells and not cells[-1]:
            cells.pop()
        if cells:
            rows.append(cells)
    return rows

def row_text(cells: list) -> str:
    return " ".join(cells)

# A tariff cell as minfin prints it — "45,528", or a dash for a service not provided.
TARIFF_NUMBER = re.compile(r"\d[\d\s\xa0]*,\d+|-")
PERIOD_DATE = re.compile(r"\d{2}\.\d{2}\.\d{4}")

def number_cells(cells: list) -> list:
    """The tariff numbers of a row after its first cell, in order, empty cells skipped."""
    return [cell for cell in cells[1:] if TARIFF_NUMBER.fullmatch(cell) and cell != "-"]

def is_label(cell: str) -> bool:
    return bool(cell) and not TARIFF_NUMBER.fullmatch(cell)

def water_source_row(cells: list) -> dict:
    """One supplier row of the water table: the first cell is the supplier, the first three number
    cells are supply, sewage and total, whatever empty cells stand between them, and the period is
    the cell that carries a date. Returns None for a row that is not a supplier row."""
    if not is_label(cells[0]):
        return None
    values = [cell for cell in cells[1:] if TARIFF_NUMBER.fullmatch(cell)]
    period = next((cell for cell in cells[1:] if PERIOD_DATE.search(cell)), "")
    if len(values) < 3 or not period:
        return None
    triple = tuple(parse_rate(c) if c != "-" else 0.0 for c in values[:3])
    if any(v is None for v in triple):
        return None
    return {"supplier": cells[0], "triple": triple, "period": period}

def water_page_rows(page_html: str) -> list:
    """Every supplier row of the water page. The model's reading is checked against these: the
    numbers have to stand on one row of the source in the right order, and that is all."""
    return [row for row in (water_source_row(cells) for cells in page_rows(page_html)) if row]

def source_rows(page_html: str) -> dict:
    """
    Maps each (water_supply, sewage, total_rate) triple of the source to the supplier and period
    printed on that row. The triple is the join key: it rejects hallucinated digits and swapped
    columns, while supplier and period are taken from the source itself, so the model rewording
    a name cannot reach the output.
    """
    rows = {}
    for row in water_page_rows(page_html):
        rows.setdefault(row["triple"], []).append({"supplier": row["supplier"], "period": row["period"]})
    return rows

def pick_source_row(candidates: list, model_supplier: str) -> dict:
    """Picks the source row matching the model's supplier when one triple has several rows."""
    if len(candidates) == 1:
        return candidates[0]
    target = normalize_name(model_supplier)
    return max(
        candidates,
        key=lambda row: difflib.SequenceMatcher(None, target, normalize_name(row["supplier"])).ratio()
    )

def parse_period(period: str) -> tuple:
    """Parses a period string like 'з 01.01.2022' into (effective_date, decree_info)."""
    dates = re.findall(r"\d{2}\.\d{2}\.\d{4}", period or "")
    if not dates:
        return None, None

    start = parse_date(dates[0])
    if not start:
        return None, None

    effective_date = start.strftime("%Y-%m-%d")
    decree_info = f"Тариф НКРЕКП, чинний з {dates[0]}"
    if len(dates) > 1:
        decree_info += f" по {dates[1]}"
    return effective_date, decree_info

def validate_water_cities(raw_cities, expected_rows: int, table_rows: dict) -> tuple:
    """Validates LLM output against the source table rows. Returns (cities, errors)."""
    errors = []

    if not isinstance(raw_cities, list) or not raw_cities:
        return [], ["Модель не вернула список городов"]

    if expected_rows and len(raw_cities) != expected_rows:
        errors.append(f"Извлечено {len(raw_cities)} строк вместо {expected_rows} в таблице источника")

    cities = []
    matched_triples = set()

    for idx, item in enumerate(raw_cities):
        if not isinstance(item, dict):
            errors.append(f"Запись #{idx + 1}: не является объектом")
            continue

        name = str(item.get("city_name", "")).strip()
        model_supplier = str(item.get("supplier", "")).strip()
        label = model_supplier or name or f"#{idx + 1}"

        if not name:
            errors.append(f"{label}: пустой city_name")
            continue

        water_supply = parse_rate(item.get("water_supply"))
        sewage = parse_rate(item.get("sewage"))
        total_rate = parse_rate(item.get("total_rate"))

        if water_supply is None or sewage is None or total_rate is None:
            errors.append(f"{label}: нечисловые значения тарифов")
            continue
        if not all(0.0 <= v <= MAX_WATER_RATE for v in (water_supply, sewage, total_rate)):
            errors.append(f"{label}: тариф вне допустимого диапазона 0..{MAX_WATER_RATE}")
            continue
        if abs(water_supply + sewage - total_rate) > RATE_SUM_TOLERANCE:
            errors.append(f"{label}: {water_supply} + {sewage} != {total_rate}")
            continue

        triple = (water_supply, sewage, total_rate)
        if triple not in table_rows:
            errors.append(
                f"{label}: строка {water_supply} / {sewage} / {total_rate} "
                "отсутствует в исходной таблице в таком порядке"
            )
            continue
        if triple in matched_triples:
            errors.append(f"{label}: строка {water_supply} / {sewage} / {total_rate} извлечена дважды")
            continue

        # Supplier and period always come from the source, never from the model,
        # so a reworded name cannot change city_code or reach the output.
        source_row = pick_source_row(table_rows[triple], model_supplier)
        effective_date, decree_info = parse_period(source_row["period"])
        if not effective_date:
            errors.append(f"{label}: не удалось разобрать период '{source_row['period']}'")
            continue

        if normalize_name(model_supplier) != normalize_name(source_row["supplier"]):
            logger.info(
                f"Supplier name corrected from source: '{model_supplier}' -> '{source_row['supplier']}'"
            )

        matched_triples.add(triple)
        cities.append({
            # city_code is assigned later from the persistent registry, never by the model
            "city_code": "",
            "city_name": name,
            "supplier": source_row["supplier"],
            "water_supply": water_supply,
            "sewage": sewage,
            "total_rate": total_rate,
            "unit": "m3",
            "effective_date": effective_date,
            "decree_info": decree_info
        })

    return cities, errors

def extract_water_tariffs(water_html: str, model_name: str, notifier: TelegramNotifier,
                          expected_gone: set = frozenset()) -> list:
    """
    Extracts the water tariff table via LLM and validates the result against the source.
    Returns None when extraction cannot be trusted, so the caller keeps the previous data.
    """
    expected_rows = len(water_page_rows(water_html))
    if not expected_rows:
        logger.error("No water supplier rows found in the fetched page")
        notifier.send_message(
            "⚠️ <b>Тарифы на воду не обновлены:</b>\nна странице источника не найдено ни одной строки с тарифом.",
            parse_mode="HTML"
        )
        return None
    # The model reads the table when there is one, the whole page text when minfin has dropped it.
    content = extract_water_table_html(water_html) or html_to_text(water_html)
    logger.info(f"Water source: {len(content)} chars, {expected_rows} supplier rows expected")

    extracted = call_gemini_extract(content, WATER_PROMPT, model_name, notifier)
    cities, errors = validate_water_cities(extracted.get("cities"), expected_rows, source_rows(water_html))

    if errors:
        for err in errors:
            logger.warning(f"Water validation: {err}")
        details = "\n".join(f"• {e}" for e in errors[:15])
        if len(errors) > 15:
            details += f"\n… и ещё {len(errors) - 15}"
        notifier.send_message(
            f"⚠️ <b>Тарифы на воду не обновлены — не пройдена валидация ({len(errors)}):</b>\n<code>{html_module.escape(details)}</code>",
            parse_mode="HTML"
        )
        return None

    cities = resolve_city_identity(cities, notifier, kept_when_missing=True,
                                   expected_gone=expected_gone)
    logger.info(f"Water tariffs extracted and validated for {len(cities)} suppliers")
    return cities

# Heat tariff kinds as printed in the source, mapped to the values published in the JSON.
HEAT_TARIFF_TYPES = {"одноставковий": "one_rate", "двоставковий": "two_rate"}

def parse_caption_date(page_html: str) -> tuple:
    """
    Reads the '(на 1 лютого 2021 року)' stamp from a minfin table caption. Unlike the water
    table, the hot water and heating tables carry no per-row period, so this caption is the
    only date the source publishes. Returns (effective_date, decree_info) or (None, None).
    """
    text = html_module.unescape(re.sub(r"<[^>]+>", " ", page_html))
    match = re.search(r"\(на\s+(\d{1,2})\s+([а-яіїєґ']+)\s+(\d{4})\s+року\)", text, flags=re.I)
    if not match:
        return None, None

    month = UK_MONTHS_GENITIVE.get(match.group(2).lower())
    if not month:
        return None, None

    day, year = int(match.group(1)), int(match.group(3))
    return f"{year}-{month:02d}-{day:02d}", f"Тариф НКРЕКП, чинний станом на {day:02d}.{month:02d}.{year}"

def hot_water_rows(page_html: str) -> list:
    """
    The minfin hot water table: a row with a supplier and a single price per m3. Region captions
    carry no number and are skipped.
    """
    rows = []
    for cells in page_rows(page_html):
        values = number_cells(cells)
        if is_label(cells[0]) and len(values) == 1 and parse_rate(values[0]) is not None:
            rows.append({"supplier": cells[0], "rate": parse_rate(values[0])})
    return rows

def heating_rows(page_html: str) -> list:
    """
    The minfin heating table. A one-rate supplier is one row: supplier, tariff kind, the price per
    Gcal. A two-rate one spans three: the supplier row with its kind, then the 'умовно-змінна' and
    'умовно-постійна' rows that carry the two halves. The kind is found by its word, wherever the
    cell stands.
    """
    rows = []
    current = None
    for cells in page_rows(page_html):
        kind = next((HEAT_TARIFF_TYPES[c.lower()] for c in cells[1:] if c.lower() in HEAT_TARIFF_TYPES), None)
        values = [parse_rate(v) for v in number_cells(cells)]
        first = cells[0].lower()
        if kind and is_label(cells[0]):
            current = {"supplier": cells[0], "tariff_type": kind,
                       "rate_gcal": values[0] if kind == "one_rate" and values else 0.0,
                       "rate_gcal_hour": values[1] if kind == "one_rate" and len(values) > 1 else 0.0}
            rows.append(current)
        elif current and values and first.startswith("умовно-змінна"):
            current["rate_gcal"] = values[0]
        elif current and values and first.startswith("умовно-постійна"):
            current["rate_gcal_hour"] = values[0]
        elif not values:
            # A region caption ends the block of the supplier parsed so far
            current = None
    return rows

def validate_hot_water_rows(rows: list, effective_date: str, decree_info: str) -> tuple:
    """Validates parsed hot water rows. Returns (cities, errors)."""
    if not rows:
        return [], ["Таблица горячей воды не содержит ни одной строки с тарифом"]

    cities, errors = [], []
    for row in rows:
        label = row["supplier"] or "запись без названия"
        if not 0.0 < row["rate"] <= MAX_HOT_WATER_RATE:
            errors.append(f"{label}: тариф {row['rate']} вне допустимого диапазона 0..{MAX_HOT_WATER_RATE}")
            continue

        cities.append({
            # city_code and city_name are filled later from the persistent registry
            "city_code": "",
            "city_name": "",
            "supplier": row["supplier"],
            "rate": row["rate"],
            "unit": "m3",
            "effective_date": effective_date,
            "decree_info": decree_info
        })
    return cities, errors

def validate_heating_rows(rows: list, effective_date: str, decree_info: str) -> tuple:
    """Validates parsed heating rows. Returns (cities, errors)."""
    if not rows:
        return [], ["Таблица отопления не содержит ни одной строки с тарифом"]

    cities, errors = [], []
    for row in rows:
        label = row["supplier"] or "запись без названия"
        gcal, gcal_hour = row["rate_gcal"], row["rate_gcal_hour"]

        if not 0.0 < gcal <= MAX_HEAT_GCAL_RATE:
            errors.append(f"{label}: тариф {gcal} грн/Гкал вне диапазона 0..{MAX_HEAT_GCAL_RATE}")
            continue
        if not 0.0 <= gcal_hour <= MAX_HEAT_GCAL_HOUR_RATE:
            errors.append(f"{label}: абонплата {gcal_hour} грн/Гкал·год вне диапазона 0..{MAX_HEAT_GCAL_HOUR_RATE}")
            continue
        if row["tariff_type"] == "two_rate" and gcal_hour <= 0.0:
            errors.append(f"{label}: двухставковый тариф без умовно-постійної частини")
            continue
        if row["tariff_type"] == "one_rate" and gcal_hour > 0.0:
            errors.append(f"{label}: одноставковый тариф с непустой умовно-постійною частиною {gcal_hour}")
            continue

        cities.append({
            "city_code": "",
            "city_name": "",
            "supplier": row["supplier"],
            "tariff_type": row["tariff_type"],
            "rate_gcal": gcal,
            "rate_gcal_hour": gcal_hour,
            "unit": "Gcal",
            "effective_date": effective_date,
            "decree_info": decree_info
        })
    return cities, errors

def reject_block(kind: str, errors: list, notifier: TelegramNotifier):
    """Reports why a whole block was discarded, so the previous values stay published."""
    for err in errors:
        logger.warning(f"{kind} validation: {err}")
    details = "\n".join(f"• {e}" for e in errors[:15])
    if len(errors) > 15:
        details += f"\n… и ещё {len(errors) - 15}"
    notifier.send_message(
        f"⚠️ <b>Тарифы «{kind}» не обновлены — не пройдена валидация ({len(errors)}):</b>\n<code>{html_module.escape(details)}</code>",
        parse_mode="HTML"
    )

def extract_table_cities(page_html: str, kind: str, parse_rows, validate_rows,
                         notifier: TelegramNotifier) -> list:
    """
    Shared pipeline for the hot water and heating tables: read the page rows deterministically
    and validate. Returns None when the result cannot be trusted, so the caller keeps the
    previously published data.
    """
    if not page_html:
        logger.error(f"{kind}: the source page did not open")
        notifier.send_message(f"⚠️ <b>Тарифы «{kind}» не обновлены:</b>\nстраница источника не открылась.",
                              parse_mode="HTML")
        return None

    effective_date, decree_info = parse_caption_date(page_html)
    if not effective_date:
        logger.error(f"{kind}: could not read the date stamp from the table caption")
        notifier.send_message(
            f"⚠️ <b>Тарифы «{kind}» не обновлены:</b>\nне удалось прочитать дату в заголовке таблицы.",
            parse_mode="HTML"
        )
        return None

    cities, errors = validate_rows(parse_rows(page_html), effective_date, decree_info)
    if errors:
        reject_block(kind, errors, notifier)
        return None

    logger.info(f"{kind}: {len(cities)} suppliers parsed, source dated {effective_date}")
    return cities

def extract_kyiv_hot_water(source: dict, timeout: int, notifier: TelegramNotifier) -> dict:
    """
    Reads the Kyiv hot water tariff of КП "КИЇВТЕПЛОЕНЕРГО". Its tariff is set by the city
    administration rather than by НКРЕКП, so the company is absent from the national table
    and needs this dedicated page. The page lists several service variants, and the rate the
    population actually pays is the wartime one, identical across all of them.
    """
    if not isinstance(source, dict) or not source.get("url"):
        return None

    page_html = fetch_html(source["url"], timeout=timeout)
    if not page_html:
        return None

    values = []
    for cells in page_rows(page_html):
        # The label is bulleted with a dash and a non-breaking space
        label = re.sub(r"^[\s –—-]+", "", cells[0]).lower()
        numbers = number_cells(cells)
        if label.startswith("тариф протягом дії") and numbers and parse_rate(numbers[0]) is not None:
            values.append(parse_rate(numbers[0]))

    if not values:
        logger.warning("Kyiv hot water page carries no wartime tariff rows")
        notifier.send_message(
            "⚠️ <b>Горячая вода по Киеву не обновлена:</b>\n"
            "на странице КТЕ не найдено строк с тарифом на период военного положения.",
            parse_mode="HTML"
        )
        return None

    if len(set(values)) > 1:
        logger.warning(f"Kyiv hot water page lists differing wartime tariffs: {sorted(set(values))}")
        notifier.send_message(
            "⚠️ <b>Горячая вода по Киеву:</b> на странице несколько разных тарифов "
            f"на период военного положения — <code>{sorted(set(values))}</code>. Взят первый.",
            parse_mode="HTML"
        )

    return {
        "city_code": "",
        "city_name": source.get("city_name", ""),
        "supplier": source.get("supplier", ""),
        "rate": values[0],
        "unit": "m3",
        "effective_date": source.get("effective_date", ""),
        "decree_info": source.get("decree_info", "")
    }

CITY_NAME_PROMPT = """
Ты определяешь населённый пункт по названию украинского теплоснабжающего предприятия.

Для каждого поставщика из полученного списка укажи название населённого пункта на украинском
языке. Если предприятие обслуживает не город, а область или ведомственную сеть, укажи область
(например "Дніпропетровська обл."). Переписывай название поставщика в ответе дословно.
Не добавляй и не пропускай поставщиков — верни ровно столько записей, сколько получил.

Верни СТРОГО JSON без текста до и после:
{
  "cities": [
    {"supplier": "ЛМКП \\"Львівтеплоенерго\\"", "city_name": "Львів"}
  ]
}
"""

def resolve_city_names(cities: list, section: str, model_name: str,
                       notifier: TelegramNotifier) -> list:
    """
    Fills city_name from the persistent registry and asks the model only about suppliers it
    has never seen, so a steady run costs no LLM call at all. Suppliers that stay unnamed are
    dropped instead of voiding the whole block.
    """
    known = {
        normalize_name(name): entry["city_name"]
        for name, entry in load_registry(section).items()
    }
    for city in cities:
        if not city.get("city_name"):
            city["city_name"] = known.get(normalize_name(city["supplier"]), "")

    unknown = [c for c in cities if not c["city_name"]]
    if unknown:
        logger.info(f"Asking the model for the city names of {len(unknown)} new suppliers")
        answer = call_gemini_extract(
            "\n".join(c["supplier"] for c in unknown), CITY_NAME_PROMPT, model_name, notifier
        )
        named = {
            normalize_name(item.get("supplier")): str(item.get("city_name", "")).strip()
            for item in answer.get("cities", []) if isinstance(item, dict)
        }
        for city in unknown:
            city["city_name"] = named.get(normalize_name(city["supplier"]), "")

    dropped = [c["supplier"] for c in cities if not c["city_name"]]
    if dropped:
        logger.warning(f"{len(dropped)} suppliers dropped: their city could not be determined")
        notifier.send_message(
            "⚠️ <b>Не удалось определить город для поставщиков тепла</b>\n"
            "Они не попадут в JSON:\n" + "\n".join(f"• {d}" for d in dropped),
            parse_mode="HTML"
        )

    return [c for c in cities if c["city_name"]]

def resolve_heat_identity(hot_cities: list, heating_cities: list, model_name: str,
                          notifier: TelegramNotifier) -> tuple:
    """
    Assigns city_code to the hot water and heating lists in one pass over their union. The
    same company appears in both tables, so resolving them separately would report every
    heating-only supplier as gone from the hot water source and vice versa.
    """
    combined = (hot_cities or []) + (heating_cities or [])
    if not combined:
        return hot_cities, heating_cities

    # One entry per company: a duplicated supplier would compete with itself for the plain
    # city code and end up needlessly suffixed.
    unique = {}
    for city in combined:
        unique.setdefault(normalize_name(city["supplier"]), dict(city))

    resolved = resolve_city_identity(
        resolve_city_names(list(unique.values()), HEAT_REGISTRY_SECTION, model_name, notifier),
        notifier, section=HEAT_REGISTRY_SECTION,
        is_plain_owner=is_named_after_city, label="тепла"
    )
    identity = {normalize_name(c["supplier"]): c for c in resolved}

    def apply(cities):
        if cities is None:
            return None
        applied = []
        for city in cities:
            found = identity.get(normalize_name(city["supplier"]))
            if not found:
                continue
            city["city_code"] = found["city_code"]
            city["city_name"] = found["city_name"]
            applied.append(city)
        return applied

    return apply(hot_cities), apply(heating_cities)

def extract_heat_blocks(base_data: dict, config: dict, timeout: int,
                        model_name: str, notifier: TelegramNotifier) -> dict:
    """Builds the hot_water and heating blocks, keeping previous values on any failure.

    A heating city with a source of its own is taken from that source, never from minfin, and
    keeps its previous record when the source fails.
    """
    ref_sources = config["reference_sources"]
    hot_url = ref_sources.get("hot_water")
    heating_url = ref_sources.get("heating")

    hot_data = base_data.get("hot_water") or empty_city_block(hot_url)
    heat_data = base_data.get("heating") or empty_city_block(heating_url)
    published_heating = {"cities": list(heat_data.get("cities", []))}
    hot_cities = heating_cities = None

    if hot_url:
        hot_data["source_url"] = hot_url
        logger.info(f"Fetching hot water reference from {hot_url}...")
        hot_cities = extract_table_cities(
            fetch_html(hot_url, timeout=timeout), "Горячая вода",
            hot_water_rows, validate_hot_water_rows, notifier
        )
        kyiv = extract_kyiv_hot_water(ref_sources.get("hot_water_kyiv"), timeout, notifier)
        if hot_cities is not None and kyiv:
            hot_cities.append(kyiv)

    if heating_url:
        heat_data["source_url"] = heating_url
        logger.info(f"Fetching heating reference from {heating_url}...")
        heating_cities = extract_table_cities(
            fetch_html(heating_url, timeout=timeout), "Отопление",
            heating_rows, validate_heating_rows, notifier
        )

    hot_cities, heating_cities = resolve_heat_identity(hot_cities, heating_cities, model_name, notifier)

    today = datetime.now().strftime("%Y-%m-%d")
    for url, cities, block, kind in (
        (hot_url, hot_cities, hot_data, "hot water"),
        (heating_url, heating_cities, heat_data, "heating")
    ):
        if cities:
            block["cities"] = cities
            block["update_date"] = today
        elif url:
            logger.warning(f"Keeping previous {kind} cities: extraction failed or was rejected")

    own_codes = own_source_codes(config, "heating")
    if own_codes:
        own_cities, refreshed = collect_city_sources(config, "heating", published_heating, notifier)
        heat_data["cities"] = [city for city in heat_data.get("cities", [])
                               if city.get("city_code") not in own_codes] + own_cities
        if refreshed:
            heat_data["update_date"] = today

    return {"hot_water": hot_data, "heating": heat_data}

# The consumption norms of a household without a gas meter, as minfin captions them, mapped to
# the published usage codes. Matched against the row text lowercased, soft hyphens removed.
GAS_NORM_USAGES = (
    ("за наявності централізованого гарячого", "stove_with_hot_water"),
    ("у разі відсутності централізованого гарячого", "stove_without_hot_water"),
    ("плита газова та водонагрівач", "stove_and_water_heater"),
    ("опалення", "heating"),
)
GAS_CONTRACT_NAMES = {"monthly": "месячный тариф", "annual": "годовой тариф"}

# The words minfin captions each part of a gas page with. A page whose captions no longer carry
# them is reported and keeps its previous records; nothing else about the page is relied on.
GAS_PRICES_CAPTION = "Роздрібні ціни на природний газ"
GAS_DELIVERY_CAPTION = "Вартість доставки газу операторами"
# The delivery table, where a city page carries one, ends the price table: its operators are not
# suppliers, and a delivery tariff read as a price sells gas for kopecks.
GAS_PRICES_END = (GAS_DELIVERY_CAPTION, "Див. Попередні", "Калькулятор")
GAS_NORMS_CAPTION = "у разі відсутності газових лічильників"
GAS_CITIES_CAPTION = "Ціни на газ по містах"

def gas_city_links(index_html: str, index_url: str) -> list:
    """(city name, page URL) for every city in the 'Ціни на газ по містах України' list."""
    start = index_html.find(GAS_CITIES_CAPTION)
    if start < 0:
        return []
    end = index_html.find("Див. також", start)
    section = index_html[start:end if end > start else None]
    links = []
    for href, caption in re.findall(r"""<a\s[^>]*href\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", section, flags=re.S | re.I):
        name = html_module.unescape(re.sub(r"<[^>]+>", "", caption)).strip()
        url = urljoin(index_url, href)
        if name and re.search(r"/tariff/gas/[^/]+/?$", url) and url not in (u for _, u in links):
            links.append((name, url))
    return links

def gas_section(rows: list, start: str, stops: tuple) -> list:
    """The rows from the one whose text carries `start` up to the first that carries a stop word."""
    for index, cells in enumerate(rows):
        if start in row_text(cells):
            section = [cells]
            for following in rows[index + 1:]:
                if any(stop in row_text(following) for stop in stops):
                    break
                section.append(following)
            return section
    return []

def gas_supplier_rows(page_html: str) -> list:
    """{supplier, monthly, annual} per row of the retail price table. A supplier offers either
    contract or both. Which column is which is read from the header, and a supplier row keeps its
    empty cell where the contract is not offered."""
    section = gas_section(page_rows(page_html), GAS_PRICES_CAPTION, GAS_PRICES_END)
    header = next((row_text(c) for c in section if "Місячн" in row_text(c) and "Річн" in row_text(c)), "")
    if not header:
        return []
    order = sorted(("monthly", "annual"), key=lambda k: header.index("Місячн" if k == "monthly" else "Річн"))
    rows = []
    for cells in section:
        prices = cells[1:]
        if not is_label(cells[0]) or not number_cells(cells) or len(prices) > len(order) \
                or any(p and not TARIFF_NUMBER.fullmatch(p) for p in prices):
            continue
        prices += [""] * (len(order) - len(prices))
        rows.append({"supplier": cells[0], **{k: parse_rate(v) for k, v in zip(order, prices)}})
    return rows

def gas_operator_rates(page_html: str) -> dict:
    """Delivery tariff per network operator, by normalized operator name, from minfin's page of
    operators. A city page used to carry its own delivery table; since December 2026 it only says
    the tariff is unchanged, and the operators are listed together, by region."""
    section = gas_section(page_rows(page_html), GAS_DELIVERY_CAPTION, ("Див. також", "Калькулятор"))
    return {normalize_name(cells[0]): parse_rate(number_cells(cells)[0])
            for cells in section[1:] if is_label(cells[0]) and len(number_cells(cells)) == 1}

def gas_operators_of_city(name: str, operator_rates: dict) -> list:
    """{distributor, rate} per network operator the registry assigns to the city. The registry
    is the only link between an operator and its city now that the city page names none."""
    return [{"distributor": operator, "rate": operator_rates[normalize_name(operator)]}
            for operator, entry in load_registry(GAS_SECTION).items()
            if entry["city_name"] == name and normalize_name(operator) in operator_rates]

def gas_norms(page_html: str) -> tuple:
    """(norms, decree) from the first table of charges without a meter. The norms are set
    nationally, so every supplier's table on the page repeats them."""
    section = gas_section(page_rows(page_html), GAS_NORMS_CAPTION, ("Постанова", "Калькулятор"))
    if not section:
        return None, ""
    norms = []
    for cells in section:
        if not cells[0].isdigit() or len(cells) < 4:
            continue
        text = cells[1].lower()
        value = next((parse_rate(c) for c in cells[2:] if TARIFF_NUMBER.fullmatch(c)), None)
        unit = row_text(cells[2:])
        basis = "per_m2" if "м²" in unit or "м2" in unit else ("per_person" if "особ" in unit else None)
        usage = next((code for marker, code in GAS_NORM_USAGES if marker in text), None)
        norms.append({"usage": usage, "basis": basis, "value": value,
                      "heating_season_only": "опалювальний період" in text})
    rows = page_rows(page_html)
    start = next(i for i, c in enumerate(rows) if GAS_NORMS_CAPTION in row_text(c))
    decree = next((row_text(c) for c in rows[start:] if row_text(c).startswith("Постанова")), "")
    return norms, re.sub(r"\s+", " ", decree).strip()

def gas_page_date(page_html: str):
    """The 'з 1.09.2026' stamp of the retail price caption."""
    caption = next((row_text(c) for c in page_rows(page_html) if GAS_PRICES_CAPTION in row_text(c)), "")
    found = re.search(r"з\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", caption)
    return datetime(int(found.group(3)), int(found.group(2)), int(found.group(1))) if found else None

def gas_plans(rows: list, limits: dict, label: str, reasons: list) -> list:
    """One plan per supplier and contract the table prices."""
    plans = []
    for row in rows:
        for contract in ("annual", "monthly"):
            if row[contract] is None:
                continue
            plan = gas.check_plan({
                "plan_code": f"{supplier_suffix(row['supplier'])}_{contract}",
                "name": f"{quoted_part(row['supplier'])}, {GAS_CONTRACT_NAMES[contract]}",
                "supplier": row["supplier"], "contract": contract,
                "rates": [{"rate": row[contract]}]}, 1.0, 1.0, limits, label, reasons)
            if plan is None:
                return None
            plans.append(plan)
    return plans

def gas_cities_of_page(name: str, page_html: str, source: dict, limits: dict,
                       operator_rates: dict) -> tuple:
    """Every city record one city page yields — one per network operator — or the reasons it
    yields none. City identity is filled in later from the registry."""
    effective = gas_page_date(page_html)
    rows, distributors = gas_supplier_rows(page_html), gas_operators_of_city(name, operator_rates)
    if not effective or not rows or not distributors:
        return [], [f"{name}: на странице нет {'даты' if not effective else 'цен поставщиков' if not rows else 'оператора ГРМ'}"]

    reasons = []
    plans = gas_plans(rows, limits, name, reasons)
    norms, decree = gas_norms(page_html)
    norms = gas.check_norms(norms, name, reasons) if norms is not None else []
    if plans is None or norms is None:
        return [], reasons

    default_supplier = source.get("default_supplier", "")
    default = next((plan["plan_code"] for contract in ("annual", "monthly") for plan in plans
                    if normalize_name(plan["supplier"]) == normalize_name(default_supplier)
                    and plan["contract"] == contract), "")
    stamp = effective.strftime("%d.%m.%Y")
    cities = []
    for row in distributors:
        cities.append({"city_name": name, "distributor": row["distributor"],
                       "distribution_rate": row["rate"], "plans": [dict(p) for p in plans],
                       "default": default, "norms": norms, "norms_decree": decree,
                       "effective_date": effective.strftime("%Y-%m-%d"),
                       "decree_info": f"Ціни постачальників і тарифи операторів ГРМ станом на {stamp}"})
    return cities, []

def extract_gas_block(base_data: dict, config: dict, timeout: int, notifier: TelegramNotifier) -> dict:
    """Builds the gas block from minfin's city pages and its page of network operators; no model
    is involved.

    A city whose page cannot be read keeps its previous record. A city with no network operator
    in the registry, or none on the operators' page, is not published: delivery is part of what a household pays, and a price
    without it would understate the bill.
    """
    source = config["reference_sources"].get("gas") or {}
    block = base_data.get(GAS) or empty_city_block()
    if not source.get("url"):
        return block

    index_html = fetch_html(source["url"], timeout=timeout)
    links = gas_city_links(index_html, source["url"]) if index_html else []
    if not links:
        reject_block("Газ", [f"на странице {source['url']} не найден список городов"], notifier)
        return block
    operators_html = fetch_html(source["operators_url"], timeout=timeout)
    operator_rates = gas_operator_rates(operators_html) if operators_html else {}
    if not operator_rates:
        reject_block("Газ", [f"на странице {source['operators_url']} не найдены тарифы операторов ГРМ"], notifier)
        return block

    limits = config.get("validation", {}) or {}
    previous = {normalize_name(gas.registry_key(c)): c for c in block.get("cities", [])}
    skipped = set(source.get("retired_pages") or [])
    fresh, kept, failures = [], [], []
    for name, url in links:
        if name in skipped:
            continue
        page_html = fetch_html(url, timeout=timeout)
        if not page_html:
            failures.append(f"{name}: страница не открылась ({url})")
            kept.extend(c for c in previous.values() if c.get("city_name") == name)
            continue
        cities, reasons = gas_cities_of_page(name, page_html, source, limits, operator_rates)
        failures.extend(reasons)
        fresh.extend(cities)

    identities = resolve_city_identity(
        [{"supplier": c["distributor"], "city_name": c["city_name"]} for c in fresh],
        notifier, section=GAS_SECTION, is_plain_owner=is_named_after_city, label="газа",
        expected_gone=retired_codes(config, GAS))

    today = datetime.now().date()
    published = list(kept)
    for city, identity in zip(fresh, identities):
        label = f"{city['city_name']} ({city['distributor']})"
        try:
            published.append(gas.build_city(
                identity, city["plans"], city["default"], city["distributor"],
                city["distribution_rate"], city["norms"], city["norms_decree"],
                city["effective_date"], city["decree_info"],
                previous.get(normalize_name(city["distributor"]), {}), limits, label, today))
        except Rejected as rejection:
            failures.extend(rejection.reasons)
            old = previous.get(normalize_name(city["distributor"]))
            if old:
                published.append(old)

    if failures:
        for reason in failures:
            logger.warning(f"gas: {reason}")
        notifier.send_message("⚠️ <b>UA: газ — не обновлено</b>\n"
                              + "\n".join(f"• <code>{html_module.escape(r)}</code>" for r in failures[:20]),
                              parse_mode="HTML")
    if not published:
        return block
    logger.info(f"gas: {len(published)} cities from {len(links)} city pages")
    return {"source_url": source["url"], "update_date": today.strftime("%Y-%m-%d"),
            "cities": published}

def extract_electricity(config: dict, previous: dict, notifier: TelegramNotifier) -> dict:
    """The electricity block, read by the shared electricity module like every other country's.
    On any failure the previous block stays and the reason is reported."""
    section = config["electricity"]
    unit = section.get("unit", "kWh")
    extractor = llm.from_config(config, notifier)
    published, reasons, _ = electricity.read(
        section["source"], section.get("region") or COUNTRY_CODE,
        load_country(COUNTRY_CODE).currency, unit, previous, config,
        extractor, "электроэнергия")
    if not published:
        for reason in reasons:
            logger.warning(f"Keeping previous electricity: {reason}")
        if reasons and notifier:
            notifier.send_message("⚠️ <b>UA: электроэнергия не обновлена</b>\n"
                                  + "\n".join(f"• <code>{html_module.escape(r)}</code>" for r in reasons),
                                  parse_mode="HTML")
        return previous
    return electricity.merge(previous, published, unit)

def extract_grid_export(config: dict, previous: dict, notifier: TelegramNotifier) -> dict:
    """The «green» tariff of household stations, read by the shared grid_export module like every
    other country's. On any failure the previous block stays and the reason is reported."""
    block, _, reasons = grid_export.collect(config, previous, f"{COUNTRY_CODE} {GRID_EXPORT}")
    for reason in reasons:
        logger.warning(f"Keeping previous grid_export: {reason}")
    if reasons and notifier:
        notifier.send_message("⚠️ <b>UA: «зелёный» тариф не обновлён</b>\n"
                              + "\n".join(f"• <code>{html_module.escape(r)}</code>" for r in reasons),
                              parse_mode="HTML")
    return block

# How a city-source failure report names the service.
OWN_SOURCE_LABELS = {"water": "вода", "heating": "отопление"}

def own_source_codes(config: dict, block: str) -> set:
    """The cities config gives a source of their own for one service (`cities.<code>.sources.<block>`)."""
    return {code for code, city in (config.get("cities") or {}).items()
            if block in (city.get("sources") or {})}

def collect_city_sources(config: dict, block: str, previous_block: dict,
                         notifier: TelegramNotifier) -> tuple:
    """One service of the cities config gives a source of their own.

    minfin lags behind local tariffs: since 2026 water is set by local authorities and only part of
    the utilities have reappeared there, and its heating table has not moved since 2021. A city's
    own page (Kyivvodokanal, the Kryvyi Rih billing operator) is read by the model through the
    shared per-city pipeline, exactly as another country's would be.

    Returns (records, refreshed): a record for every such city — refreshed from its source, or
    the one published before when the source failed — and how many were refreshed.
    """
    codes = own_source_codes(config, block)
    if not codes:
        return [], 0
    country = load_country(COUNTRY_CODE)
    result = ai_pipeline.collect_block(country, config, block, previous_block,
                                       llm.from_config(config, notifier))
    if result.failures:
        notifier.send_message(f"⚠️ <b>UA: {OWN_SOURCE_LABELS.get(block, block)} городов с отдельным "
                              f"источником — не обновлено</b>\n"
                              + "\n".join(f"• <code>{html_module.escape(r)}</code>" for r in result.failures[:20]),
                              parse_mode="HTML")
    return [city for city in result.cities if city.get("city_code") in codes], len(result.refreshed)

def merge_water_cities(previous: list, aggregate: list, own_sources: list) -> list:
    """The water block to publish: previous cities, overwritten by what minfin lists, overwritten
    by what a city's own source says.

    A utility that minfin stops listing keeps its last published tariff rather than dropping out
    of the file: the maintainer's decision, because minfin has lagged behind the switch to local
    tariffs and a city usually reappears there once its new tariff is set. Matching is by supplier,
    the registry key, so the city keeps its city_code.
    """
    merged = {}
    for city in list(previous) + list(aggregate) + list(own_sources):
        merged[normalize_name(city.get("supplier", ""))] = city
    return list(merged.values())

def retired_codes(config: dict, service: str) -> set:
    """The city codes `retired_cities` takes out of one service, whole or for that service alone."""
    entries = [str(entry) for entry in (config.get("retired_cities") or [])]
    return {entry.split(".", 1)[0] for entry in entries
            if "." not in entry or entry.endswith(f".{service}")}

def extract_reference_tariffs(config: dict, model_name: str, notifier: TelegramNotifier) -> dict:
    base_data = load_base_schema()
    ref_sources = config["reference_sources"]
    water_url = ref_sources["water"]
    timeout = config.get("settings", {}).get("timeout_seconds", 15)

    logger.info(f"Fetching water reference from {water_url}...")
    water_html = fetch_html(water_url, timeout=timeout)

    elec_data = extract_electricity(config, base_data.get("electricity", {}), notifier)

    water_data = base_data.get("water", {})
    water_data["source_url"] = water_url

    # A city read from its own page is refreshed there whether minfin lists it or not.
    water_cities = (extract_water_tariffs(water_html, model_name, notifier,
                                          retired_codes(config, "water") | own_source_codes(config, "water"))
                    if water_html else None)
    if not water_cities:
        logger.warning("Keeping previous water cities: extraction failed or was rejected by validation")
    city_sources, refreshed = collect_city_sources(config, "water", water_data, notifier)
    water_data["cities"] = merge_water_cities(water_data.get("cities", []), water_cities or [],
                                              city_sources)
    if water_cities or refreshed:
        water_data["update_date"] = datetime.now().strftime("%Y-%m-%d")

    heat_blocks = extract_heat_blocks(base_data, config, timeout, model_name, notifier)
    gas_block = extract_gas_block(base_data, config, timeout, notifier)
    grid_export_block = extract_grid_export(config, base_data.get(GRID_EXPORT), notifier)

    return {"electricity": elec_data, "water": water_data, **heat_blocks, GAS: gas_block,
            GRID_EXPORT: grid_export_block}

def search_alternative_tariffs(model_name: str, notifier: TelegramNotifier) -> dict:
    logger.info("Performing Search Grounding for alternative tariff updates...")
    # The answer form carries no figures: a model that finds nothing returns an example it was
    # shown, and an example that matches the published value hides a change of it.
    today = datetime.now()
    prompt = f"""
    Сегодня {today:%Y-%m-%d}. Найди действующие сегодня официальные тарифы для населения Украины:
    электроэнергия, холодная вода/водоотведение, горячая вода и централизованное отопление.
    КРИТИЧЕСКИ ВАЖНО:
    1. Указывай тарифы С УЧЕТОМ НДС (ПДВ = 20%). Не бери тарифы без НДС!
    2. Указывай только числовые значения для тарифов, без валюты.
    3. По воде Киева нужна сумма водоснабжения и водоотведения за 1 м³ (ПАТ АК "Київводоканал").
    4. По горячей воде и отоплению нужен тариф, который РЕАЛЬНО ПЛАТИТ НАСЕЛЕНИЕ на период
       военного положения, а не економічно обґрунтований тариф.
    5. По Киеву бери тарифы КП "КИЇВТЕПЛОЕНЕРГО" — это основной поставщик тепла города.
    6. Если уверенного ответа по категории нет — верни null в её полях. Не угадывай.

    Верни результаты СТРОГО в формате JSON (без текстов до или после JSON).
    Это форма ответа, а не подсказка: каждое значение ты находишь сам.
    {{
      "electricity": {{
        "found_url": "адрес страницы, где напечатан тариф",
        "base_rate": число или null,
        "effective_date": "YYYY-MM-DD или null",
        "decree_info": "реквизиты документа, как напечатано, или null"
      }},
      "water": {{
        "found_url": "адрес страницы, где напечатан тариф",
        "kyiv_total_rate": число или null,
        "effective_date": "YYYY-MM-DD или null",
        "decree_info": "реквизиты документа, как напечатано, или null"
      }},
      "hot_water": {{
        "found_url": "адрес страницы, где напечатан тариф",
        "kyiv_rate": число или null,
        "effective_date": "YYYY-MM-DD или null",
        "decree_info": "реквизиты документа, как напечатано, или null"
      }},
      "heating": {{
        "found_url": "адрес страницы, где напечатан тариф",
        "kyiv_rate_gcal": число или null,
        "effective_date": "YYYY-MM-DD или null",
        "decree_info": "реквизиты документа, как напечатано, или null"
      }}
    }}
    """
    search_data = call_gemini_search(
        f"актуальні тарифи для населення Україна {today.year}: електроенергія, вода, гаряча вода, опалення",
        prompt, model_name, notifier
    )
    return search_data

def rate_discrepancy(category: str, ref_rate, ref_date_str, ref_url,
                     found: dict, rate_key: str) -> dict:
    """
    Compares one reference value against what the search found. Returns a discrepancy
    record, or None when the two agree closely enough to say nothing.
    """
    found_rate = parse_rate(found.get(rate_key))
    found_date_str = found.get("effective_date")
    ref_dt, found_dt = parse_date(ref_date_str), parse_date(found_date_str)

    # A tariff that took effect before the published one is the one it replaced, not news.
    if ref_dt and found_dt and found_dt < ref_dt:
        return None

    rate_changed = bool(found_rate is not None and ref_rate is not None and abs(found_rate - ref_rate) > 0.05)
    date_significantly_newer = bool(ref_dt and found_dt and (found_dt - ref_dt).days > 3)

    if not (rate_changed or date_significantly_newer):
        return None

    logger.info(
        f"{category} discrepancy detected: ref_rate={ref_rate}, found_rate={found_rate}, "
        f"ref_date={ref_date_str}, found_date={found_date_str}"
    )
    return {
        "category": category,
        "ref_rate": ref_rate,
        "ref_effective_date": ref_date_str,
        "ref_url": ref_url,
        "found_rate": found_rate,
        "found_effective_date": found_date_str,
        "found_url": found.get("found_url"),
        "found_decree": found.get("decree_info")
    }

# Per-city blocks cross-checked against the search, keyed by the city the search is asked about.
CITY_BLOCK_CHECKS = (
    ("water", "Водоснабжение (Киев)", "total_rate", "kyiv_total_rate"),
    ("hot_water", "Горячая вода (Киев)", "rate", "kyiv_rate"),
    ("heating", "Отопление (Киев)", "rate_gcal", "kyiv_rate_gcal"),
)

def compare_and_validate(ref_data: dict, search_data: dict) -> list:
    discrepancies = []
    search_data = search_data or {}

    ref_elec = ref_data.get("electricity", {})
    search_elec = dict(search_data.get("electricity") or {})
    if search_elec:
        # Decree No.632 is dated 31.05.2024 but takes effect on 01.06.2024, and sources quote
        # either date, so the found date is normalised before it is compared.
        found_dt = parse_date(search_elec.get("effective_date"))
        if found_dt and found_dt.month == 5 and found_dt.day in (30, 31):
            search_elec["effective_date"] = "2024-06-01"

        found = rate_discrepancy(
            "Электроэнергия", parse_rate(ref_elec.get("base_rate")),
            ref_elec.get("effective_date"), ref_elec.get("source_url"),
            search_elec, "base_rate"
        )
        if found:
            discrepancies.append(found)

    for block, category, ref_key, search_key in CITY_BLOCK_CHECKS:
        search_block = search_data.get(block) or {}
        if not search_block:
            continue

        ref_block = ref_data.get(block, {})
        ref_kyiv = next((c for c in ref_block.get("cities", []) if c.get("city_code") == "kyiv"), {})
        found = rate_discrepancy(
            category, parse_rate(ref_kyiv.get(ref_key)),
            ref_kyiv.get("effective_date"), ref_block.get("source_url"),
            search_block, search_key
        )
        if found:
            discrepancies.append(found)

    return discrepancies

def main(notifier: TelegramNotifier = None) -> dict:
    """Runs the whole Ukrainian pipeline and writes both output files."""
    country = load_country(COUNTRY_CODE)
    notifier = notifier or TelegramNotifier()
    config = load_config()

    model_name = resolve_latest_gemini_model(config)
    logger.info(f"Resolved Gemini model for execution: '{model_name}'")

    ref_data = extract_reference_tariffs(config, model_name, notifier)
    ref_data = apply_manual_overrides(ref_data, config, notifier)
    removed = ai_pipeline.drop_retired_cities(ref_data, config)
    if removed:
        logger.info(f"{COUNTRY_CODE}: retired cities dropped — {', '.join(removed)}")

    search_data = search_alternative_tariffs(model_name, notifier)
    discrepancies = compare_and_validate(ref_data, search_data)

    # Reference data is always persisted; discrepancies only trigger a notification,
    # so an alternative source disagreeing never blocks the update.
    final_json = build_root(country, ref_data)
    save_country_json(country, final_json)

    if discrepancies:
        logger.warning(f"Found {len(discrepancies)} tariff discrepancies across sources!")
        summary = {
            "check_date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "categories": [d["category"] for d in discrepancies]
        }
        notifier.send_discrepancy_report(discrepancies, summary)
    else:
        logger.info("No discrepancies found. Reference data matches or is up to date.")

    return final_json
