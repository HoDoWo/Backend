"""Marketplace product recommendations inside the AI chat.

When the user describes what they want to buy ("i need a small bosch
dishwasher", "recommend me a fridge under 500 €", "vorrei una lavastoviglie
piccola"), the chat answer is accompanied by a few products of the marketplace
that fit those requirements. The appliances registered in the user's Profile
(``users/{uid}/appliances``) are used too: to understand which appliance they
mean ("i need a new one"), to infer the brand when they ask for something like
theirs, and to rank their brand/model first when the request is open.

The recommendation is attached as an extra ``recommended_products`` field of
the answer, with the same shape as the items of ``/api/marketplace/search`` so
the app can reuse its card and Product Detail. Messages that are not shopping
requests (repairs, manuals, error codes, small talk) are left untouched.

Only Tier 1 partner products are recommended: new products of Tier 2 and
Tier 3 partners are left out, as they do not have access to AI placement.
Second-hand community listings have no partner tier and stay eligible.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import firebase_store
import logging_config
import notification_texts as texts
import part_suggestions
import partner_tiers

logger = logging_config.get_logger(__name__)

MAX_RECOMMENDATIONS = 3
SEARCH_LIMIT = 50
MAX_APPLIANCES = 20

Item = dict[str, Any]
Searcher = Callable[..., Mapping[str, Any]]


# ---------- text helpers ----------


def _word_pattern(word: str) -> str:
    return re.escape(word).replace(r"\ ", r"\s+")


# Category words of the notification texts, matched as whole words so
# "dishwasher" is not also seen as "washer".
_CATEGORY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (category, re.compile(r"\b(?:" + "|".join(_word_pattern(word) for word in words) + r")\b", re.IGNORECASE))
    for category, words in texts.CATEGORY_WORDS.items()
]


def category_in(text: str | None) -> str | None:
    """The appliance category named in the free text, if any."""
    text = str(text or "")
    if not text.strip():
        return None
    best: tuple[int, int, str] | None = None
    for category, pattern in _CATEGORY_PATTERNS:
        for match in pattern.finditer(text):
            candidate = (match.start(), -len(match.group(0)), category)
            if best is None or candidate < best:
                best = candidate
            break
    return best[2] if best else None


_CATEGORY_ALIASES = {
    "fridge": "refrigerator",
    "frigo": "refrigerator",
    "freezer": "refrigerator",
    "washer": "washing machine",
    "dish washer": "dishwasher",
    "dishwasher": "dishwasher",
    "cooktop": "hob",
    "stove": "hob",
    "cooker": "hob",
    "coffee maker": "coffee machine",
    "espresso machine": "coffee machine",
}

_CATEGORY_KEYS = {" ".join(key.lower().split()) for key in texts.CATEGORY_WORDS}


def category_key(value: Any) -> str:
    """Normalises a category from the catalogue or the message ("Dishwashers" -> "dishwasher")."""
    key = " ".join(str(value or "").lower().replace("-", " ").replace("_", " ").split())
    if key in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[key]
    if key.endswith("s") and key[:-1] in _CATEGORY_KEYS:
        return key[:-1]
    return key


# Shopping intent: the user asks for products to buy/recommend, in en/it/es/ca.
_SHOP_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(?:i\s+)?(?:really\s+)?(?:need|want|would\s+like|'d\s+like|would\s+love)\s+"
        r"(?:(?:to\s+)?(?:buy|get|find|purchase|order|replace)\s+)?(?:a|an|some|another|new|a\s+new)\b",
        r"\b(?:i\s+)?need\s+(?:to\s+)?(?:buy|get|find|purchase|order|replace)\b",
        r"\b(?:i'?m|i\s+am)\s+(?:looking|searching|shopping)\s+for\b",
        r"\blook(?:ing)?\s+for\s+(?:a|an|some|new|the\s+best|a\s+new)\b",
        r"\b(?:recommend|suggest)(?:ation|ions)?\b",
        r"\b(?:buy|purchase|order|shop\s+for)\b",
        r"\bwhere\s+(?:can|to|could)\s+(?:i\s+)?(?:buy|get|find)\b",
        r"\b(?:show|find|give|send)\s+me\s+(?:a|an|some|the\s+best|good|cheap|small|new|great)\b",
        r"\bbest\s+(?:[\w-]+\s+){0,3}(?:for|under|below|budget)\b",
        r"\b(?:which|what)\b[^?.!]{0,60}\b(?:should\s+i\s+(?:buy|get)|do\s+you\s+recommend|is\s+best)\b",
        r"\bhelp\s+(?:me\s+)?(?:choose|find|pick|select|buy)\b",
        # Italian
        r"\b(?:ho\s+)?bisogno\s+di\b",
        r"\bmi\s+serve\b",
        r"\bvorrei\b",
        r"\bcerco\b",
        r"\bsto\s+cercando\b",
        r"\bconsigli(?:ami|a|i|o)?\b",
        r"\braccomand(?:a|ami|i|o)\b",
        r"\bcomprare\b",
        r"\bacquistare\b",
        r"\bmostrami\b",
        r"\btrova(?:mi)?\b",
        r"\baiutami\s+a\s+(?:scegliere|trovare|comprare)\b",
        # Spanish
        r"\bnecesito\b",
        r"\bbusco\b",
        r"\bestoy\s+buscando\b",
        r"\brecomi[eé]ndame\b|\brecomienda\b|\brecomendar\b",
        r"\bquiero\s+(?:un|una|comprar)\b",
        r"\bme\s+gustar[ií]a\b",
        r"\bmu[eé]strame\b",
        r"\bencuentra\b",
        r"\bcomprar\b",
        r"\bay[uú]dame\s+a\s+(?:elegir|encontrar|comprar)\b",
        # Catalan
        r"\bnecessito\b",
        r"\bestic\s+buscant\b",
        r"\brecomana(?:'m|m)?\b|\brecomanar\b",
        r"\bvull\s+(?:un|una|comprar)\b",
        r"\bmostra'm\b",
        r"\btroba\b",
        r"\bajuda'm\s+a\s+(?:triar|trobar|comprar)\b",
    )
]

_HELP = re.compile(
    r"\b(?:need\s+help|help\s+me\s+with|aiuto|aiutami\s+con|ayuda|ay[uú]dame\s+con|ajuda|ajuda'm\s+amb)\b",
    re.IGNORECASE,
)
_REPAIR = re.compile(
    r"\b(?:how\s+(?:do|to|can)|come\s+(?:si|posso)|como\s+(?:se|puedo)|com\s+(?:es|puc)|"
    r"fix|repair|riparare|reparar|arreglar|troubleshoot|manual|instructions?|istruzioni|"
    r"instrucciones|error|errore|c[oó]digo|codi|fault|guasto|aver[ií]a)\b",
    re.IGNORECASE,
)
_STRONG_SHOP = re.compile(
    r"\b(?:recommend|suggest|buy|purchase|consigli|raccomand|comprare|acquistare|"
    r"recomienda|recomana|comprar)\b",
    re.IGNORECASE,
)


def has_shopping_intent(message: str) -> bool:
    """True when the message asks for a product to buy or be recommended."""
    text = str(message or "").strip()
    if not text:
        return False
    if _HELP.search(text):
        return False
    if _REPAIR.search(text) and not _STRONG_SHOP.search(text):
        return False
    # A named spare part or a symptom is a repair question, not a product request.
    if part_suggestions.diagnose(text) is not None:
        return False
    return any(pattern.search(text) for pattern in _SHOP_PATTERNS)


# ---------- requirements ----------


@dataclass(frozen=True)
class Requirements:
    category: str | None = None
    brand: str | None = None
    small: bool = False
    max_price: float | None = None
    min_price: float | None = None
    target_price: float | None = None
    condition: str | None = None
    keywords: tuple[str, ...] = ()
    # Brands of the user's own appliances to prefer when no brand was asked.
    preferred_brands: tuple[str, ...] = ()


_SMALL_WORDS = re.compile(
    r"\b(?:small|smaller|compact|slim|slimline|narrow|mini|under[- ]?counter|countertop|"
    r"tabletop|portable|space[- ]?saving|45\s?cm|45\s?centimet\w*|6\s*(?:place|places|settings|couverts)|"
    r"piccol[oaie]|compat[taoi]|sottopensile|strett[oa]|peque[nñ][oa]|compact[oa]|estrech[oa]|"
    r"petit[aes]?|compacte|estret[aes]?)\b",
    re.IGNORECASE,
)

_PRODUCT_SMALL_HINT = re.compile(
    r"\b(?:small|compact|slim|slimline|narrow|mini|under[- ]?counter|countertop|tabletop|"
    r"portable|space[- ]?saving|45\s?cm|45\s?centimet\w*|6\s*(?:place|places|settings|couverts)|"
    r"piccol[oaie]|compat[taoi]|peque[nñ][oa]|estret[aes]?|petit[aes]?|compacte)\b",
    re.IGNORECASE,
)

_NEW_CONDITION = re.compile(r"\b(?:brand[- ]?new|nuovo\s+di\s+zecca|a\s+estrenar|nou\s+de\s+trinca)\b", re.IGNORECASE)
_USED_CONDITION = re.compile(
    r"\b(?:used|second[- ]?hand|pre[- ]?owned|refurbished|usato|usata|usati|usate|"
    r"segunda\s+mano|de\s+segunda|ocasi[oó]n|segona\s+m[aà]|d'ocasi[oó]|de\s+segona)\b",
    re.IGNORECASE,
)

_NUMBER = r"(\d{2,5}(?:[.,]\d{1,2})?)"
_CURRENCY = r"(?:€|\$|eur(?:os?)?|euros?)"

_MAX_PRICE_PATTERNS = [
    re.compile(
        rf"\b(?:under|below|less\s+than|max(?:imum)?|up\s+to|not\s+more\s+than|budget(?:\s+of)?|<=?)\s*"
        rf"{_CURRENCY}?\s*{_NUMBER}\b",
        re.IGNORECASE,
    ),
    re.compile(rf"\b{_NUMBER}\s*{_CURRENCY}?\s*(?:or\s+less|max(?:imum)?|budget)\b", re.IGNORECASE),
    re.compile(
        rf"\b(?:meno\s+di|sotto\s+(?:i\s+)?|massimo|al\s+massimo|entro)\s*{_CURRENCY}?\s*{_NUMBER}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:menos\s+de|por\s+debajo\s+de|bajo|m[aá]ximo|hasta|como\s+m[aá]ximo)\s*{_CURRENCY}?\s*{_NUMBER}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:menys\s+de|per\s+sota\s+de|m[aà]xim|fins\s+a)\s*{_CURRENCY}?\s*{_NUMBER}\b",
        re.IGNORECASE,
    ),
]

_TARGET_PRICE_PATTERNS = [
    re.compile(
        rf"\b(?:around|about|approx(?:imately)?|circa|intorno\s+a|alrededor\s+de|sobre|al\s+voltant\s+de|"
        rf"prop\s+de)\s*{_CURRENCY}?\s*{_NUMBER}\b",
        re.IGNORECASE,
    ),
]

_MIN_PRICE_PATTERNS = [
    re.compile(
        rf"\b(?:over|more\s+than|at\s+least|above|from|pi[uù]\s+di|oltre|almeno|da|m[aá]s\s+de|"
        rf"desde|al\s+menos|m[eé]s\s+de|a\s+partir\s+de)\s*{_CURRENCY}?\s*{_NUMBER}\b",
        re.IGNORECASE,
    ),
]


def _number(raw: str) -> float:
    return float(raw.replace(",", "."))


def _price_in(text: str) -> tuple[float | None, float | None, float | None]:
    """(max_price, min_price, target_price) mentioned in the message."""
    target = None
    for pattern in _TARGET_PRICE_PATTERNS:
        match = pattern.search(text)
        if match:
            target = _number(match.group(1))
            break
    max_price = None
    for pattern in _MAX_PRICE_PATTERNS:
        match = pattern.search(text)
        if match:
            max_price = _number(match.group(1))
            break
    min_price = None
    if max_price is None:
        for pattern in _MIN_PRICE_PATTERNS:
            match = pattern.search(text)
            if match:
                min_price = _number(match.group(1))
                if target is None:
                    target = min_price
                break
    if target is not None:
        # "around 400" accepts a little above and below; ranking prefers the closest.
        cap = round(target * 1.2, 2)
        max_price = cap if max_price is None else max(max_price, cap)
    return max_price, min_price, target


_STOPWORDS = {
    # English
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "are", "you", "your", "our",
    "need", "needs", "want", "wants", "would", "like", "looking", "look", "searching", "search",
    "shopping", "shop", "buy", "buying", "purchase", "purchasing", "order", "recommend",
    "recommendation", "recommendations", "suggest", "suggestion", "best", "good", "great",
    "cheap", "cheapest", "affordable", "nice", "please", "something", "anything", "some", "any",
    "new", "old", "used", "small", "smaller", "compact", "slim", "mini", "narrow", "under", "below",
    "less", "than", "max", "maximum", "over", "more", "least", "around", "about", "approx",
    "budget", "price", "euro", "euros", "eur", "show", "find", "give", "help", "choose", "pick",
    "select", "which", "what", "where", "can", "could", "one", "ones", "mine", "same", "it", "its",
    "brand", "model", "machine", "appliance", "product", "products", "for", "not", "too", "very",
    # Italian
    "che", "per", "con", "una", "uno", "un", "dei", "delle", "degli", "del", "della", "sono",
    "vorrei", "cerco", "cercando", "bisogno", "serve", "comprare", "acquistare", "consiglio",
    "consigliami", "consiglia", "raccomanda", "raccomandami", "migliore", "buono", "buona",
    "piccolo", "piccola", "piccoli", "piccole", "nuovo", "nuova", "usato", "usata", "meno", "sotto",
    "massimo", "circa", "intorno", "mostra", "mostrami", "trova", "trovami", "aiutami", "scegliere",
    "trovare", "quale", "cosa", "dove", "posso", "mio", "mia", "miei", "mie", "simile", "come",
    # Spanish
    "que", "para", "con", "una", "uno", "un", "del", "de", "la", "el", "los", "las", "y", "en",
    "necesito", "busco", "buscando", "quiero", "comprar", "recomienda", "recomiendame", "recomendar",
    "mejor", "bueno", "buena", "pequeno", "pequena", "nuevo", "nueva", "usado", "usada", "menos",
    "debajo", "maximo", "hasta", "alrededor", "sobre", "muestrame", "encuentra", "ayudame", "elegir",
    "encontrar", "cual", "cuales", "como", "donde", "puedo", "mio", "mia", "mis", "igual", "segunda",
    "mano", "ocasion",
    # Catalan
    "amb", "per", "una", "un", "del", "de", "la", "el", "els", "les", "i", "en", "necessito",
    "busco", "buscant", "vull", "comprar", "recomana", "recomanar", "millor", "bo", "bona", "petit",
    "petita", "petits", "petites", "nou", "nova", "menys", "sota", "maxim", "fins", "voltant",
    "mostra", "troba", "ajuda", "triar", "trobar", "quin", "quina", "com", "on", "puc", "meu",
    "meva", "meus", "meves", "igual", "segona", "ma",
}

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def _keywords(text: str) -> tuple[str, ...]:
    words = [word.lower() for word in _TOKEN.findall(text or "")]
    result: list[str] = []
    for word in words:
        if len(word) < 3 or word in _STOPWORDS or word in result:
            continue
        if any(word in value.lower() or value.lower() in word for value in texts.CATEGORY_WORDS):
            continue
        result.append(word)
    return tuple(result)


_OWNED_REFERENCE = re.compile(
    r"\b(?:my|mine|same|like\s+mine|like\s+my|owned|replacement\s+for|another|"
    r"mio|mia|miei|mie|come\s+il\s+mio|come\s+la\s+mia|lo\s+mismo|igual\s+que\s+el\s+m[ií]o|"
    r"meu|meva|com\s+el\s+meu|el\s+mateix)\b",
    re.IGNORECASE,
)
_SAME_AS_MINE = re.compile(
    r"\b(?:same\s+brand|like\s+mine|like\s+my|come\s+il\s+mio|come\s+la\s+mia|"
    r"stesso\s+marchio|stessa\s+marca|igual\s+que\s+el\s+m[ií]o|misma\s+marca|"
    r"mateixa\s+marca|com\s+el\s+meu)\b",
    re.IGNORECASE,
)
_PRONOUN = re.compile(r"\b(?:one|it|another|replacement|uno|una|altro|altra|otro|otra|altre|un\s+altre)\b", re.IGNORECASE)


def _owned_appliances(appliances: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalised registered appliances, newest first."""
    result = []
    for appliance in appliances or []:
        if not isinstance(appliance, Mapping):
            continue
        category = category_in(
            " ".join(str(appliance.get(key) or "") for key in ("category", "name", "subtitle"))
        )
        brand = str(appliance.get("brand") or "").strip().lower() or None
        model = str(appliance.get("model") or "").strip() or None
        result.append(
            {
                "category": category,
                "brand": brand,
                "model": model,
                "created": int(appliance.get("createdAt") or 0),
            }
        )
    result.sort(key=lambda item: -item["created"])
    return result


def _brand_in(text: str, appliances: Iterable[dict[str, Any]] = ()) -> str | None:
    brand = part_suggestions.brand_in(text or "")
    if brand:
        return brand
    for appliance in appliances:
        owned_brand = appliance.get("brand")
        if owned_brand and re.search(rf"\b{re.escape(owned_brand)}\b", text or "", re.IGNORECASE):
            return owned_brand
    return None


def extract_requirements(
    message: str,
    *,
    context: str = "",
    appliances: Iterable[Mapping[str, Any]] | None = None,
) -> Requirements:
    """The category, brand, size, price and condition the user asked for."""
    text = str(message or "")
    owned = _owned_appliances(appliances)

    category = category_in(text)
    if category is None and context:
        category = category_in(context)

    brand = _brand_in(text, owned)
    if brand is None and context and _SAME_AS_MINE.search(text):
        brand = _brand_in(context, owned)

    small = bool(_SMALL_WORDS.search(text))
    max_price, min_price, target_price = _price_in(text)

    condition = None
    if _NEW_CONDITION.search(text):
        condition = "new"
    elif _USED_CONDITION.search(text):
        condition = "used"

    # The user's own appliances fill the gaps of an open request.
    if owned:
        by_category = [
            item for item in owned
            if category and item["category"] and category_key(item["category"]) == category_key(category)
        ]
        by_brand = [
            item for item in owned
            if brand and item["brand"] and part_suggestions._same(item["brand"], brand)
        ]
        same_as_mine = bool(_SAME_AS_MINE.search(text))
        if brand is None and same_as_mine:
            source = by_category or owned
            brand = next((item["brand"] for item in source if item["brand"]), None)
            by_brand = [item for item in owned if brand and item["brand"] == brand]
        if category is None:
            if brand and by_brand:
                category = next((item["category"] for item in by_brand if item["category"]), None)
            elif same_as_mine or _OWNED_REFERENCE.search(text) or _PRONOUN.search(text):
                source = by_brand or owned
                category = next((item["category"] for item in source if item["category"]), None)

    preferred = tuple(
        dict.fromkeys(
            item["brand"]
            for item in owned
            if item["brand"] and category and item["category"]
            and category_key(item["category"]) == category_key(category)
        )
    ) if brand is None else ()

    return Requirements(
        category=category,
        brand=brand.lower() if brand else None,
        small=small,
        max_price=max_price,
        min_price=min_price,
        target_price=target_price,
        condition=condition,
        keywords=() if category or brand else _keywords(text),
        preferred_brands=preferred,
    )


# ---------- searching and ranking ----------


def _search_marketplace(
    searcher: Searcher,
    *,
    query: str,
    category: str | None,
    brand: str | None,
    min_price: float | None,
    max_price: float | None,
    condition: str | None,
) -> list[Item]:
    """One catalogue query, narrowed by the filters the user gave."""
    result = searcher(
        query=query,
        item_type="appliance",
        category=category,
        brand=brand,
        min_price=min_price,
        max_price=max_price,
        cursor=None,
        limit=SEARCH_LIMIT,
        condition=condition,
    )
    return [dict(item) for item in (result or {}).get("items", []) if isinstance(item, Mapping)]


def _condition_matches(item: Mapping[str, Any], condition: str | None) -> bool:
    if not condition:
        return True
    value = str(item.get("condition") or "").lower()
    is_new = value in ("new", "unopened", "brand-new", "brand new")
    return not is_new if condition == "used" else is_new


def _candidate_category(item: Mapping[str, Any]) -> str:
    key = category_key(item.get("category"))
    if key in _CATEGORY_KEYS:
        return key
    return category_key(category_in(str(item.get("title") or item.get("description") or ""))) or key


def _brand_matches(item: Mapping[str, Any], brand: str | None) -> bool:
    if not brand:
        return True
    candidate = str(item.get("brand") or "").strip()
    if candidate and part_suggestions._same(candidate, brand):
        return True
    if not candidate:
        haystack = str(item.get("title") or "").lower()
        return bool(re.search(rf"\b{re.escape(brand.lower())}\b", haystack))
    return False


def _price_of(item: Mapping[str, Any]) -> float:
    value = item.get("price")
    if value is None:
        value = float(item.get("price_cents") or 0) / 100.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _tier_is_allowed(item: Mapping[str, Any]) -> bool:
    """Only Tier 1 partner products are shown in the chat; used listings have no tier."""
    if str(item.get("type") or "").lower() != "new":
        return True
    return partner_tiers.normalize_tier(item.get("partner_tier")) == 1


def _rank(
    candidates: list[Item],
    requirements: Requirements,
    owned: list[dict[str, Any]],
) -> list[Item]:
    """Keeps the products that meet the request and orders them by fit."""
    if not candidates:
        return []
    wanted_category = category_key(requirements.category) if requirements.category else None

    valid: list[tuple[int, Item]] = []
    for index, item in enumerate(candidates):
        if not _tier_is_allowed(item):
            continue
        item_category = _candidate_category(item)
        if wanted_category and item_category != wanted_category:
            continue
        if requirements.brand and not _brand_matches(item, requirements.brand):
            continue
        if not _condition_matches(item, requirements.condition):
            continue
        price = _price_of(item)
        if requirements.max_price is not None and price > requirements.max_price + 1e-6:
            continue
        if requirements.min_price is not None and price < requirements.min_price - 1e-6:
            continue
        valid.append((index, item))
    if not valid:
        return []

    # A size requirement ("small", "slim", "45 cm") keeps only compact models when the
    # catalogue names any; otherwise price is the fallback hint of a smaller model.
    if requirements.small:
        compact = [
            (index, item) for index, item in valid
            if _PRODUCT_SMALL_HINT.search(
                " ".join(str(item.get(key) or "") for key in ("title", "description", "model", "category"))
            )
        ]
        if compact:
            valid = compact

    def score(item: Item, index: int) -> float:
        value = 0.0
        blob = " ".join(
            str(item.get(key) or "") for key in ("title", "description", "brand", "model", "category")
        )
        if wanted_category:
            value += 4.0
        if requirements.brand:
            value += 4.0
        if requirements.small and _PRODUCT_SMALL_HINT.search(blob):
            value += 3.0
        if requirements.target_price:
            difference = abs(_price_of(item) - requirements.target_price) / max(requirements.target_price, 1.0)
            value += max(0.0, 1.5 - 2.0 * difference)
        item_category = _candidate_category(item)
        for appliance in owned:
            if appliance["category"] and item_category == category_key(appliance["category"]):
                value += 0.4
            if appliance["brand"] and _brand_matches(item, appliance["brand"]):
                value += 1.0 if requirements.brand else 1.5
            model = appliance["model"]
            if model and len(model) >= 3 and model.lower() in blob.lower():
                value += 1.0
        for preferred in requirements.preferred_brands:
            if _brand_matches(item, preferred):
                value += 2.0
        return value

    scored = sorted(
        ((score(item, index), index, item) for index, item in valid),
        key=lambda entry: (-entry[0], entry[1]),
    )
    seen: set[tuple[str, str]] = set()
    result: list[Item] = []
    for _, _, item in scored:
        key = (str(item.get("type") or ""), str(item.get("id") or ""))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
        if len(result) == MAX_RECOMMENDATIONS:
            break
    return result


def recommend(
    message: str,
    *,
    appliances: Iterable[Mapping[str, Any]] | None = None,
    context: str = "",
    searcher: Searcher | None = None,
) -> list[Item]:
    """Marketplace products that fit the shopping request of the message (maybe none)."""
    if not has_shopping_intent(message):
        return []
    requirements = extract_requirements(message, context=context, appliances=appliances)
    if not requirements.category and not requirements.brand and not requirements.keywords:
        return []

    search = searcher or firebase_store.search_marketplace
    owned = _owned_appliances(appliances)

    def run(category: str | None, brand: str | None, query: str = "") -> list[Item]:
        return _search_marketplace(
            search,
            query=query,
            category=category,
            brand=brand,
            min_price=requirements.min_price,
            max_price=requirements.max_price,
            condition=requirements.condition,
        )

    candidates = run(
        category_key(requirements.category) if requirements.category else None,
        requirements.brand,
    )
    ranked = _rank(candidates, requirements, owned)

    # The catalogue category or brand may be spelled differently: look again
    # without those filters and match them locally before giving up.
    if not ranked and (requirements.category or requirements.brand):
        ranked = _rank(run(None, None), requirements, owned)

    # Without a known category or brand, try the user's own words as the query.
    if not ranked and requirements.keywords:
        for keyword in requirements.keywords[:3]:
            ranked = _rank(run(None, None, query=keyword), requirements, owned)
            if ranked:
                break
    return ranked


def attach_to_response(
    response: dict[str, Any],
    message: str,
    *,
    user_uid: str | None = None,
    appliances: Iterable[Mapping[str, Any]] | None = None,
    context: str = "",
    searcher: Searcher | None = None,
) -> dict[str, Any]:
    """Adds ``recommended_products`` to a shopping answer; the rest of the JSON is unchanged.

    The owned appliances are read from Firestore when ``user_uid`` is given and
    no ``appliances`` list was passed. Any failure leaves the answer as it is.
    """
    try:
        if not has_shopping_intent(message):
            return response
        owned = appliances
        if owned is None:
            owned = []
            if user_uid:
                try:
                    owned = firebase_store.list_user_appliances(user_uid, limit=MAX_APPLIANCES)
                except Exception as exc:  # noqa: BLE001 - recommendations work without the profile
                    logger.warning("Could not read owned appliances for recommendations: %s", exc)
        products = recommend(message, appliances=owned, context=context, searcher=searcher)
    except Exception as exc:  # noqa: BLE001 - the answer must never fail because of the marketplace
        logger.warning("No product recommendations: %s", exc)
        return response
    if not products:
        return response
    return {**response, "recommended_products": products}
