from __future__ import annotations

import functools
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import firebase_admin
import user_names
from firebase_admin import credentials, firestore, storage
from google.cloud.firestore_v1 import base_query

logger = logging.getLogger(__name__)

# Names used when the appliance was not recognised: guides saved under them
# belong to different appliances, so they are never grouped together.
GENERIC_APPLIANCE_NAMES = frozenset({"", "appliance", "household-appliance"})


class FirebaseConfigurationError(RuntimeError):
    """Raised when Firebase cannot be configured for persistence."""


@functools.lru_cache(maxsize=1)
def get_firestore_client():
    """Return a lazily initialized Firestore client."""

    if not firebase_admin._apps:
        service_account_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
        account: dict[str, Any] | None = None
        if service_account_json:
            try:
                account = json.loads(service_account_json)
            except (json.JSONDecodeError, ValueError) as exc:
                raise FirebaseConfigurationError(
                    "FIREBASE_SERVICE_ACCOUNT_JSON must contain valid service-account JSON"
                ) from exc

        project_id = (
            os.getenv("FIREBASE_PROJECT_ID", "").strip()
            or str((account or {}).get("project_id") or "").strip()
            or None
        )
        # Cloud Storage bucket for listing and manual photos. Modern Firebase
        # projects use "<project>.firebasestorage.app"; the environment
        # variable still wins when a project uses another bucket.
        storage_bucket = os.getenv("FIREBASE_STORAGE_BUCKET", "").strip() or (
            f"{project_id}.firebasestorage.app" if project_id else None
        )
        options = {
            key: value
            for key, value in (("projectId", project_id), ("storageBucket", storage_bucket))
            if value
        } or None
        if account is not None:
            firebase_admin.initialize_app(credentials.Certificate(account), options)
        else:
            firebase_admin.initialize_app(options=options)
    return firestore.client()


def appliance_key(appliance_name: str | None) -> str:
    """Normalised key that groups the manuals of the same appliance (#40).

    "Bosch Washing machine (WAN28)" -> "bosch-washing-machine-wan28".
    Returns "" for missing or generic names such as "Household Appliance".
    """
    key = re.sub(r"[^a-z0-9]+", "-", str(appliance_name or "").lower()).strip("-")
    return "" if key in GENERIC_APPLIANCE_NAMES else key


def _manual_ref(manual_id: str):
    return get_firestore_client().collection("manuals").document(manual_id)



def save_manual(user_uid: str, manual: dict[str, Any], image_bytes: bytes | None = None) -> str:
    """Persist a generated manual and return its Firestore document id.

    With ``image_bytes`` the user's photo is also uploaded to Cloud Storage.
    The upload is best effort: when Storage is not configured or fails, the
    manual is still saved (without ``image_path``), so it keeps appearing in
    the user's Home and history.
    """
    if not user_uid:
        raise ValueError("authenticated user uid is required")

    ref = get_firestore_client().collection("manuals").document()
    image_storage_path = _upload_manual_image(user_uid, ref.id, image_bytes) if image_bytes else None

    appliance_name = manual.get("appliance_name") or "Household Appliance"
    ref.set(
        {
            "user_uid": user_uid,
            "appliance_name": appliance_name,
            "appliance_key": appliance_key(appliance_name),
            "issue_title": manual.get("issue_title") or "Appliance Guide",
            "overview": manual.get("overview") or manual.get("reply") or "",
            "steps": manual.get("steps") or [],
            "warnings": manual.get("warnings") or [],
            # Picture shown on the Home cards (the generated guide image).
            "image_url": manual.get("image_url") or manual.get("image"),
            # The user's own photo in Cloud Storage, when it could be uploaded.
            "image_path": image_storage_path,
            "is_bookmarked": bool(manual.get("is_bookmarked", False)),
            "created_at": firestore_server_timestamp(),
        }
    )
    return ref.id


def manual_image_blob(user_uid: str, manual_id: str):
    """Cloud Storage object that holds the user's photo of a manual."""
    return storage.bucket().blob(f"manuals/{user_uid}/{manual_id}.jpg")


def _upload_manual_image(user_uid: str, manual_id: str, image_bytes: bytes) -> str | None:
    """Uploads the photo of a manual; returns its Storage path, or None when it fails."""
    try:
        blob = manual_image_blob(user_uid, manual_id)
        blob.upload_from_string(image_bytes, content_type="image/jpeg")
        return blob.name
    except Exception as exc:  # noqa: BLE001 - Storage problems must never lose the manual.
        logger.warning("Manual photo could not be uploaded to Cloud Storage: %s", exc)
        return None


def firestore_server_timestamp():

    return firestore.SERVER_TIMESTAMP


def _epoch_ms(value: Any) -> int:
    """Epoch milliseconds from an int or a Firestore timestamp; 0 when missing."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(moment.timestamp() * 1000)
    return 0


def _in_stock(collection_name: str, item: dict[str, Any]) -> bool:
    """Same availability rule as the cart: catalogue stock, listing quantity."""
    if collection_name == "listings":
        quantity = item.get("quantity")
        return item.get("status", "active") == "active" and (quantity is None or int(quantity) > 0)
    if "stock" in item:
        return int(item.get("stock") or 0) > 0
    # Older catalogue documents without stock still use the available flag.
    return bool(item.get("available", True))


def _marketplace_item(snapshot) -> dict[str, Any]:
    data = snapshot.to_dict() or {}
    price_val = data.get("price")
    if price_val is None and "price_cents" in data:
        price_val = float(data.get("price_cents", 0)) / 100.0
    images = data.get("image_urls")
    if not images and data.get("image_url"):
        images = [data["image_url"]]
    original_price = data.get("original_price")
    if original_price is None and "original_price_cents" in data:
        original_price = float(data.get("original_price_cents", 0)) / 100.0
    return {
        **data,
        "id": snapshot.id,
        "title": data.get("title") or data.get("name") or "Marketplace product",
        "description": data.get("description") or "",
        "condition": data.get("condition") or ("new" if data.get("type") == "new" else "used"),
        "price": float(price_val or 0),
        "original_price": float(original_price) if original_price is not None else None,
        "discount_percent": data.get("discount_percent"),
        "category": data.get("category") or "",
        "brand": data.get("brand"),
        "model": data.get("model"),
        "part_number": data.get("part_number") or data.get("sku"),
        "listing_kind": data.get("listing_kind") or data.get("item_type") or "part",
        "image_urls": list(images or []),
        # A user listing's placeholder is replaced by the owner's name in search_marketplace,
        # which knows the collection (the stored "type" is not reliable for that).
        "seller_name": data.get("seller_name") or data.get("partner_name") or user_names.COMMUNITY_SELLER,
        "partner_name": data.get("partner_name"),
        "type": data.get("type") or "used",
        "status": data.get("status") or "active",
        "sponsored": bool(data.get("sponsored", False)),
        # Only real reviews: without them the app shows no stars.
        "rating": float(data["rating"]) if data.get("rating") is not None else None,
        "review_count": int(data["review_count"]) if data.get("review_count") is not None else None,
        "created_at": _epoch_ms(data.get("created_at")),
        "distance_km": data.get("distance_km"),
        "warranty_info": data.get("warranty_info"),
    }


def create_marketplace_listing(
    user_uid: str, payload: dict[str, Any], seller_name: str
) -> dict[str, Any]:
    if not user_uid:
        raise ValueError("authenticated user uid is required")
    ref = get_firestore_client().collection("listings").document()
    # Every user listing is second-hand ("used"), so the cart and the checkout
    # find it in `listings`; listing_kind still says if it is a part or an appliance.
    item_type = "used"
    title = payload["title"].strip()
    created_at = int(datetime.now(timezone.utc).timestamp() * 1000)
    # ``location`` is the DB diagram's field; older clients only send ``pickup_zip``.
    location = payload.get("location") or payload.get("pickup_zip")
    data = {
        **payload,
        "title": title,
        "item_type": item_type,
        "price_cents": round(float(payload["price"]) * 100),
        "title_normalised": _title_key(title),
        "owner_uid": user_uid,
        "seller_name": seller_name,
        "location": location,
        "type": item_type,
        "status": "active",
        "sponsored": False,
        "created_at": created_at,
        "updated_at": created_at,
    }
    data.pop("price", None)
    ref.set(data)
    return {**data, "id": ref.id, "price": float(payload["price"])}


LISTING_IMAGES_COLLECTION = "listing_images"

# Firestore rejects documents larger than 1 MiB. The app already compresses
# every photo, so anything above this budget is a client bug.
MAX_LISTING_IMAGE_BYTES = 900_000


def upload_listing_image(
    user_uid: str, image_bytes: bytes, content_type: str = "image/jpeg"
) -> str:
    """Store a listing photo and return its document id.

    Firebase Storage requires the paid Blaze plan, so projects on the free
    Spark plan cannot create a bucket. Photos are kept instead in a dedicated
    ``listing_images`` Firestore collection (one document per photo, under the
    1 MiB document limit) and served by
    ``GET /api/marketplace/listings/images/{id}``.
    """
    if not user_uid:
        raise ValueError("authenticated user uid is required")
    if not image_bytes:
        raise ValueError("the listing image is empty")
    if len(image_bytes) > MAX_LISTING_IMAGE_BYTES:
        raise ValueError("the listing image is larger than 900 KB")

    ref = get_firestore_client().collection(LISTING_IMAGES_COLLECTION).document()
    ref.set(
        {
            "owner_uid": user_uid,
            # Ignore parameters such as "; charset=..." of the upload part.
            "content_type": (content_type or "image/jpeg").split(";")[0].strip(),
            "data": image_bytes,
            "created_at": firestore_server_timestamp(),
        }
    )
    return ref.id


def get_listing_image(image_id: str) -> tuple[bytes, str] | None:
    """Read back a stored listing photo, or None when the id does not exist."""
    if not image_id or "/" in image_id:
        return None
    snapshot = (
        get_firestore_client()
        .collection(LISTING_IMAGES_COLLECTION)
        .document(image_id)
        .get()
    )
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    raw = data.get("data")
    if not isinstance(raw, bytes):
        return None
    return raw, str(data.get("content_type") or "image/jpeg")


_LISTING_IMAGE_URL = re.compile(r"/api/marketplace/listings/images/([A-Za-z0-9_-]+)$")


def listing_image_id(url: str) -> str | None:
    """Id of a photo served by this backend, or None for any other URL."""
    match = _LISTING_IMAGE_URL.search(str(url or "").split("?")[0])
    return match.group(1) if match else None


def delete_listing_image(user_uid: str, image_id: str) -> bool:
    """Delete a stored photo, only when ``user_uid`` uploaded it."""
    ref = get_firestore_client().collection(LISTING_IMAGES_COLLECTION).document(image_id)
    snapshot = ref.get()
    if not snapshot.exists or (snapshot.to_dict() or {}).get("owner_uid") != user_uid:
        return False
    ref.delete()
    return True


def delete_marketplace_listing(user_uid: str, listing_id: str) -> bool:
    ref = get_firestore_client().collection("listings").document(listing_id)
    snapshot = ref.get()
    if not snapshot.exists:
        return False
    listing = snapshot.to_dict() or {}
    if listing.get("owner_uid") != user_uid:
        raise LookupError("listing is not owned by the current user")
    ref.delete()
    # The photos go with the listing. Best effort: a failure must not bring the
    # listing back, and a leftover photo is only a few hundred KB.
    for url in listing.get("image_urls") or []:
        image_id = listing_image_id(url)
        if image_id:
            try:
                delete_listing_image(user_uid, image_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Photo %s of listing %s could not be deleted: %s", image_id, listing_id, exc)
    return True


# Second-hand conditions a listing can have; the search can ask for one of them (#139).
USED_CONDITIONS = ("like-new", "used-good", "parts-only", "refurbished")
SEARCH_FILTERS_CACHE_SECONDS = 300
_search_filters_cache: dict[str, Any] = {}


def _facet_key(value: Any) -> str:
    return " ".join(str(value or "").lower().replace("-", " ").replace("_", " ").split())


def search_filters() -> dict[str, list[str]]:
    """Categories and brands of what is on sale now, for the search filter sheet (#139).

    Only values that would return something are offered. Cached for a few minutes:
    reading the three collections on every sheet opening would be wasteful.
    """
    cached = _search_filters_cache.get("value")
    if cached and time.monotonic() - _search_filters_cache["at"] < SEARCH_FILTERS_CACHE_SECONDS:
        return cached
    client = get_firestore_client()
    categories: dict[str, str] = {}
    brands: dict[str, str] = {}
    for collection_name in ("listings", "partner_products", "parts"):
        for snapshot in client.collection(collection_name).stream():
            item = _marketplace_item(snapshot)
            if not _in_stock(collection_name, item):
                continue
            category, brand = _facet_key(item.get("category")), " ".join(str(item.get("brand") or "").split())
            if category and category != "other":
                categories.setdefault(category, category)
            if brand:
                brands.setdefault(brand.lower(), brand)
    value = {
        "categories": sorted(categories.values()),
        "brands": sorted(brands.values(), key=str.lower),
    }
    _search_filters_cache.update(value=value, at=time.monotonic())
    return value


def _listing_kind(collection_name: str, snapshot, item: dict[str, Any]) -> str:
    """"part" or "appliance": a catalogue part is a part, a partner product an appliance
    unless its document says otherwise, a user listing what its owner chose."""
    if collection_name == "parts":
        return "part"
    data = snapshot.to_dict() or {}
    stored = data.get("listing_kind") or data.get("item_type")
    if collection_name == "partner_products":
        return stored or "appliance"
    return item.get("listing_kind") or "part"


def search_marketplace(
    query: str,
    item_type: str,
    category: str | None,
    brand: str | None,
    min_price: float | None,
    max_price: float | None,
    cursor: str | None,
    limit: int,
    condition: str | None = None,
    include_counts: bool = False,
) -> dict[str, Any]:
    """Merge public catalogue collections and active user listings.

    The Admin SDK reads the catalogue, but only backend-controlled partner
    fields (`partner_tier`, `sponsored`) influence ranking.
    """
    client = get_firestore_client()
    sources = []
    if item_type in ("all", "used", "part", "appliance"):
        # User listings are always "used" for the cart, whatever item_type an
        # older document stored.
        sources.append(("listings", "used"))
    if item_type in ("all", "new", "appliance", "part"):
        sources.append(("partner_products", "new"))
    if item_type in ("all", "part", "new"):
        sources.append(("parts", "part"))
    needle = _title_key(query)
    items: list[dict[str, Any]] = []
    for collection_name, source_type in sources:
        for snapshot in client.collection(collection_name).stream():
            item = _marketplace_item(snapshot)
            if not _in_stock(collection_name, item):
                continue
            item["type"] = source_type
            item["listing_kind"] = _listing_kind(collection_name, snapshot, item)
            if item_type == "part":
                if item.get("listing_kind") != "part" and item["type"] != "part":
                    continue
            elif item_type == "appliance":
                if item.get("listing_kind") == "part" or item["type"] == "part":
                    continue
            elif item_type != "all" and item["type"] != item_type:
                continue
            if condition:
                c_low = condition.lower().strip()
                item_cond = str(item.get("condition", "")).lower()
                if c_low in USED_CONDITIONS:
                    # One exact second-hand condition (#139): "like-new", "used-good"...
                    if item_cond.replace(" ", "-") != c_low:
                        continue
                elif c_low in ("new", "brand-new", "brand new", "unopened"):
                    if item_cond not in ("new", "unopened", "brand-new", "brand new"):
                        continue
                elif c_low in ("used", "second-hand", "second hand", "refurbished", "pre-owned"):
                    if item_cond in ("new", "unopened", "brand-new", "brand new"):
                        continue
            haystack = _title_key(
                " ".join(
                    str(item.get(key, ""))
                    for key in ("title", "name", "brand", "model", "category", "part_number", "description")
                )
            )
            if needle and needle not in haystack:
                continue
            # "washing-machine" (sell form) and "washing machine" (catalogue) are one category.
            if category and _facet_key(item.get("category")) != _facet_key(category):
                continue
            if brand and _facet_key(item.get("brand")) != _facet_key(brand):
                continue
            price = float(item.get("price", 0))
            if min_price is not None and price < min_price:
                continue
            if max_price is not None and price > max_price:
                continue
            item["_relevance"] = 1 if needle and needle in _title_key(str(item.get("title") or item.get("name"))) else 0
            item["_partner_weight"] = int(item.get("partner_tier", 0)) if source_type == "new" else 0
            items.append(item)
    new_ids = [item["id"] for item in items if item["type"] == "new"]
    if new_ids:
        import campaigns

        sponsors = campaigns.sponsorship_for(new_ids)
        for item in items:
            if item["type"] != "new":
                continue
            product_id = item["id"]
            if product_id in sponsors:
                campaign_id = sponsors[product_id]
                item["sponsored"] = campaign_id is not None
                item["campaign"] = campaign_id
            else:
                item["sponsored"] = bool(item.get("sponsored", False))
                item["campaign"] = None
    total_count = len(items)
    brand_count = len(
        {
            _facet_key(item.get("brand"))
            for item in items
            if _facet_key(item.get("brand"))
        }
    )
    items.sort(
        key=lambda item: (
            -item["_relevance"],
            -int(bool(item.get("sponsored"))),
            -item["_partner_weight"],
            -item["created_at"],  # newest first
            item["type"],
            item["id"],
        )
    )
    # The same id can exist in two collections, so the cursor is "type:id".
    keys = [f'{item["type"]}:{item["id"]}' for item in items]
    start = keys.index(cursor) + 1 if cursor in keys else 0
    page = items[start : start + limit]
    next_cursor = keys[start + limit - 1] if len(page) == limit and start + limit < len(items) else None
    # Names of the community sellers on this page: one batch, not one call per listing.
    listings_on_page = [item for item in page if item["type"] == "used"]
    user_names.prefetch(
        item.get("owner_uid") for item in listings_on_page if user_names.is_placeholder(item.get("seller_name"))
    )
    for item in listings_on_page:
        item["seller_name"] = user_names.resolve(
            item.get("seller_name"), item.get("owner_uid"), user_names.COMMUNITY_SELLER
        )
    for item in page:
        item.pop("_relevance", None)
        item.pop("_partner_weight", None)
        # Who sells a listing is shown by seller_name; the uid stays on the server.
        item.pop("owner_uid", None)
        item.setdefault("partner_name", item.get("partner_name") if item["type"] == "new" else None)
    result = {"items": page, "next_cursor": next_cursor}
    if include_counts:
        result.update(total_count=total_count, brand_count=brand_count)
    return result


def update_bookmark(user_uid: str, manual_id: str, is_bookmarked: bool) -> bool:
    ref = _manual_ref(manual_id)
    snapshot = ref.get()
    if not snapshot.exists or snapshot.to_dict().get("user_uid") != user_uid:
        raise LookupError("manual not found")
    ref.update({"is_bookmarked": is_bookmarked})
    return is_bookmarked


def set_rating(user_uid: str, manual_id: str, rating: int) -> int:
    if rating not in (-1, 1):
        raise ValueError("rating must be 1 or -1")
    ref = _manual_ref(manual_id)
    snapshot = ref.get()
    if not snapshot.exists or snapshot.to_dict().get("user_uid") != user_uid:
        raise LookupError("manual not found")

    rating_ref = ref.collection("ratings").document(user_uid)
    current = rating_ref.get()
    if current.exists and current.to_dict().get("rating") == rating:
        rating_ref.delete()
        return 0
    rating_ref.set({"user_uid": user_uid, "rating": rating})
    return rating


# How many of a user's manuals are read to pick the newest ones. Sorting is
# done here, so the query needs no composite index.
USER_MANUALS_TO_READ = 100


def _created(manual: dict[str, Any]) -> datetime:
    value = manual.get("created_at")
    return value if isinstance(value, datetime) else datetime.min.replace(tzinfo=timezone.utc)


def list_user_appliances(user_uid: str, limit: int = 20) -> list[dict[str, Any]]:
    """The appliances a user registered in the Profile (users/{uid}/appliances), for targeted notifications."""
    if not user_uid:
        raise ValueError("authenticated user uid is required")
    collection = get_firestore_client().collection("users").document(user_uid).collection("appliances")
    return [{**(snapshot.to_dict() or {}), "id": snapshot.id} for snapshot in collection.limit(limit).stream()]


def list_user_manuals(
    user_uid: str, limit: int, bookmarked_only: bool = False
) -> list[dict[str, Any]]:
    """Newest manuals of one user (with their Firestore id), for the Home screen."""
    if not user_uid:
        raise ValueError("authenticated user uid is required")


    query = get_firestore_client().collection("manuals").where(
        filter=base_query.FieldFilter("user_uid", "==", user_uid)
    )
    manuals = [
        {**(snapshot.to_dict() or {}), "id": snapshot.id}
        for snapshot in query.limit(USER_MANUALS_TO_READ).stream()
    ]
    if bookmarked_only:
        manuals = [manual for manual in manuals if manual.get("is_bookmarked")]
    return sorted(manuals, key=_created, reverse=True)[:limit]


def _rating_score(manual_ref) -> int:
    """Sum of the like (+1) and dislike (-1) votes stored under a manual."""
    total = 0
    for vote in manual_ref.collection("ratings").stream():
        value = (vote.to_dict() or {}).get("rating")
        if value in (-1, 1):
            total += value
    return total


def find_rated_manuals(appliance_name: str | None, limit: int = 20) -> list[dict[str, Any]]:
    """Manuals of the same appliance that users rated, newest first (#40).

    Reads the manuals of every user (the backend uses the admin SDK), matching
    on ``appliance_key``. Manuals saved before that field existed are found by
    their exact ``appliance_name``. Unrated manuals (score 0) are left out.
    """
    key = appliance_key(appliance_name)
    if not key:
        return []


    manuals = get_firestore_client().collection("manuals")
    snapshots = list(
        manuals.where(filter=base_query.FieldFilter("appliance_key", "==", key)).limit(limit).stream()
    )
    if not snapshots:
        snapshots = list(
            manuals.where(filter=base_query.FieldFilter("appliance_name", "==", appliance_name))
            .limit(limit)
            .stream()
        )

    rated = []
    for snapshot in snapshots:
        score = _rating_score(snapshot.reference)
        if score:
            rated.append({**(snapshot.to_dict() or {}), "id": snapshot.id, "score": score})

    return sorted(rated, key=_created, reverse=True)


# How many of the newest manuals (of all users) are read to rank the popular ones.
POPULAR_MANUALS_TO_READ = 300

# Titles too short to mean anything ("?", "ok") are not ranked.
MIN_POPULAR_TITLE_LENGTH = 4


def _title_key(title: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()


def _is_web_image(url: Any) -> bool:
    """Only real web images are shared: data URIs are large copies of user photos."""
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def popular_manuals(limit: int) -> list[dict[str, Any]]:
    """Most searched and most saved guides among all the users of the app.

    Manuals of the same recognised appliance with the same issue title count as the
    same guide. ``search_count`` is how many times it was generated, ``save_count``
    how many users bookmarked it; a save weighs twice a search. The newest manual of
    each group (preferably one with a web image) represents it. Nothing that
    identifies a user is returned.
    """
    from google.cloud.firestore_v1 import Query

    snapshots = (
        get_firestore_client()
        .collection("manuals")
        .order_by("created_at", direction=Query.DESCENDING)
        .limit(POPULAR_MANUALS_TO_READ)
        .stream()
    )

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for snapshot in snapshots:
        manual = {**(snapshot.to_dict() or {}), "id": snapshot.id}
        key = manual.get("appliance_key") or appliance_key(manual.get("appliance_name"))
        title = _title_key(manual.get("issue_title"))
        if not key or len(title) < MIN_POPULAR_TITLE_LENGTH or not manual.get("steps"):
            continue
        groups.setdefault((key, title), []).append(manual)

    ranked = []
    for manuals in groups.values():
        manuals.sort(key=_created, reverse=True)
        best = next((m for m in manuals if _is_web_image(m.get("image_url"))), manuals[0])
        searches = len(manuals)
        saves = sum(1 for m in manuals if m.get("is_bookmarked"))
        ranked.append(
            {
                "id": best["id"],
                "appliance_name": best.get("appliance_name"),
                "issue_title": best.get("issue_title"),
                "overview": best.get("overview"),
                "steps": best.get("steps"),
                "warnings": best.get("warnings"),
                "image_url": best.get("image_url") if _is_web_image(best.get("image_url")) else None,
                "created_at": manuals[0].get("created_at"),
                "search_count": searches,
                "save_count": saves,
                "score": searches + 2 * saves,
            }
        )

    ranked.sort(key=lambda m: (m["score"], _created(m)), reverse=True)
    return ranked[:limit]
