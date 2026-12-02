"""Official seller onboarding, authentication, company directory, and inventory CRUD endpoints.

Business model:
    - Official sellers are commercial partners / OEM representatives, distinct from
      regular app users (who are end consumers in `users/{uid}`).
    - A seller person works for a company.
    - Multiple seller representatives can belong to the same company.
    - When a seller registers a company (e.g. Bosch), that company is saved in the
      company registry. Subsequent sellers can type to search and select it to
      automatically autofill company legal name, classification, VAT ID,
      and warehouse dispatch location.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Literal, Optional

import fastapi
from pydantic import BaseModel, Field

sellers_router = fastapi.APIRouter(prefix="/api/sellers", tags=["official sellers"])


def _db():
    """Return Firestore client when Firebase env vars are configured, else None."""
    try:
        if not os.getenv("FIREBASE_PROJECT_ID", "").strip() and not os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip():
            return None
        import firebase_store

        return firebase_store.get_firestore_client()
    except Exception:
        return None

# Seed companies registry to provide immediate autofill for verified partners like Bosch
INITIAL_COMPANIES: list[dict[str, Any]] = [
    {
        "id": "bosch-home-appliances",
        "legal_name": "Bosch Home Appliances Distribution GmbH",
        "short_name": "Bosch Official Partner",
        "display_hub": "Bosch Logistics EU",
        "classification": "oem",
        "classification_label": "OEM Manufacturer & Tier 1 Supplier",
        "vat_id": "DE283910482",
        "phone": "+49 89 4590 2810",
        "warehouse_location": "Munich Central Depot #1 (Postal Code 81739)",
        "partner_tier": 1,
        "verified": True,
    },
    {
        "id": "apex-appliance-spares",
        "legal_name": "Apex Appliance Spares LLC",
        "short_name": "Apex Spares Partner",
        "display_hub": "Apex Logistics US",
        "classification": "depot",
        "classification_label": "Independent Repair Depot (Large Scale)",
        "vat_id": "US-94819201",
        "phone": "+1 312 555 0199",
        "warehouse_location": "Chicago Logistics Hub #3 (IL 60607)",
        "partner_tier": 2,
        "verified": True,
    },
    {
        "id": "electrolux-nordic-refurb",
        "legal_name": "Electrolux Certified Refurbishment Europe",
        "short_name": "Electrolux Official",
        "display_hub": "Electrolux Nordic Hub",
        "classification": "refurb",
        "classification_label": "Authorized Refurbisher (Certified Grade-A)",
        "vat_id": "SE5560091802",
        "phone": "+46 8 738 6000",
        "warehouse_location": "Stockholm Nordic Hub #2 (SE-105 45)",
        "partner_tier": 1,
        "verified": True,
    },
]

_registered_companies: dict[str, dict[str, Any]] = {c["id"]: dict(c) for c in INITIAL_COMPANIES}

_registered_sellers: dict[str, dict[str, Any]] = {
    "marcus.vance@bsh-distribution.de": {
        "id": "4920",
        "company_id": "bosch-home-appliances",
        "full_name": "Marcus Vance",
        "email": "marcus.vance@bsh-distribution.de",
        "phone": "+49 89 4590 2810",
        "role": "Admin • Parts Specialist",
        "password": "Password123!",
    }
}

# Seed inventory products per company
_company_products: dict[str, list[dict[str, Any]]] = {
    "bosch-home-appliances": [
        {
            "id": "p1",
            "company_id": "bosch-home-appliances",
            "badge": "OEM Replacement",
            "badge_style": "secondary",
            "sku": "BSH-00145787",
            "title": "Bosch Genuine OEM Drain Pump Motor",
            "category": "Water Circulation & Drain Modules",
            "compatibility": "Serie 4, Serie 6, Serie 8",
            "compatibility_note": "Exact fit for 48 Bosch models",
            "condition": "Brand New OEM",
            "price": 38.50,
            "price_note": "MSRP: $44.00",
            "stock": 84,
            "warehouse_note": "Warehouse Central",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE",
        },
        {
            "id": "p2",
            "company_id": "bosch-home-appliances",
            "badge": "OEM Valve",
            "badge_style": "secondary",
            "sku": "BSH-00622324",
            "title": "Bosch Universal Solenoid Water Inlet Valve",
            "category": "Valves & Hydraulic Sensors",
            "compatibility": "Serie 4, Serie 6, Avantixx",
            "compatibility_note": "Standard European thread 3/4\"",
            "condition": "Brand New OEM",
            "price": 19.00,
            "price_note": "Tier-1 Direct Price",
            "stock": 142,
            "warehouse_note": "Ready to Dispatch",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuCIbWGWE_OWFK1nokOqB4SmnSuiaN3crM8kafNvUQOYxdI_BYafVNSzQjFg99xjHM8t4FtVvqP0-LvryS40DIhoruyXMNe3rVTb8ttFkAGYsngXPAKf1wmUQL6gmc5hh5l12IEV37vHbIzubT0FtpI3MVgDlm93JfhFdKCFR7u2ENcwzW3O8vm2QCXkiazaV6yhvIdiT9J335AW9WzcE2Rzao7e4RL4V6N3h1Ua0DU",
        },
        {
            "id": "p3",
            "company_id": "bosch-home-appliances",
            "badge": "Full Device",
            "badge_style": "primary",
            "sku": "WAN28281GB",
            "title": "Bosch Serie 6 Front-Load EcoSilence Washing Machine (9kg)",
            "category": "Major Household Appliances",
            "compatibility": "Serie 6 Standalone",
            "compatibility_note": "Free freight shipping",
            "condition": "Factory Boxed",
            "price": 749.00,
            "price_note": "Includes 2-Yr Warranty",
            "stock": 12,
            "warehouse_note": "Pallet Freight",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuCKJWUWDzyKYhj4FjJ849sjZ--cIgnX0Xq54FOMrwtoJiLyHkTtDGyoDMuQu3EMqyyh1LHIcY7ht7Fibft45IC-itd_pV7RLkqcJ-WYMG2KZvr_15dr-VbS8Jpd_tNcK6JfmJmloEB9DbfCOTGEnU4ILPrQ_vbqQgKz7a9FETHLiYey17zTMdwObmmV8efVnCQ49nE0oCFaSrVPoQKYxCiLsF8Grrqlep5xDY5cbdI",
        },
        {
            "id": "p4",
            "company_id": "bosch-home-appliances",
            "badge": "Care Kit",
            "badge_style": "tertiary",
            "sku": "BSH-00311918",
            "title": "Bosch Maintenance Service Descaler Tabs (4-Pack)",
            "category": "Cleaning & Decalcification Solutions",
            "compatibility": "Universal Bosch & Siemens",
            "compatibility_note": "Dishwashers & Washers",
            "condition": "Brand New OEM",
            "price": 14.50,
            "price_note": "Top Add-on",
            "stock": 210,
            "warehouse_note": "High Velocity SKU",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuAyqbLt4qHwvvdJRToT56B8o2ugfqJ-MgEs2BCpbTL0d4LgWIWAlb_jwzzU-JBQcZVlLqTHkod-vkSHi3_v1_6Yi0jNkLuO6u8uN_srp7KKYqHjt6qYL_WMP63-rP4x2KY-xC-XJYA6nPYt-k9DET6JZjJq55pJPxwirqBH7Dmf7oNgj9LmN-reGjM1GX2hoR9DHYVeAUdmEoHfaK0bP0Oivg11t7iadHn0ACW4nV4",
        },
        {
            "id": "p5",
            "company_id": "bosch-home-appliances",
            "badge": "Gasket Boot",
            "badge_style": "secondary",
            "sku": "BSH-00680769",
            "title": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "category": "Drum & Door Enclosures",
            "compatibility": "Serie 4, Maxx 7, Classixx",
            "compatibility_note": "With drainage hole port",
            "condition": "Brand New OEM",
            "price": 42.00,
            "price_note": "Standard OEM",
            "stock": 5,
            "warehouse_note": "Reorder suggested",
            "sales": 0,
            "status": "Low Stock",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuAuBJjKpaWFyE7amRK5uquOf6BHC9bUGTDzH4Ny8okg7JNz5HaDA9Cfe4e_u-VFwRxduDZj-cjZ6oUUd7XyexqFXlG_uMT9yWXN6nVeIg6uy9sK57X27dlo7I0ju7drxk3K0Xx8wJOywDf7IgpZfCnhMmxEHcENwHdEvZuLXrmRTjAghyVqsXTr4XYDcxoB83pkPptSwS51n_k6XQXqyP5C2NiVEQT3OzES5TgonLU",
        },
    ]
}

_company_orders: dict[str, list[dict[str, Any]]] = {
    "bosch-home-appliances": [
        {
            "id": "ORD-8491",
            "appliance": "Bosch Serie 6 Washing Machine (WAT28371GB)",
            "part_needed": "Bosch Genuine OEM Drain Pump Motor",
            "sku": "BSH-00145787",
            "customer": "Munich Field Tech #14",
            "total": 38.50,
            "status": "Pending Dispatch",
            "created_at": "Today, 14:22",
        },
        {
            "id": "ORD-8492",
            "appliance": "Bosch Serie 4 Washing Machine",
            "part_needed": "Bosch Universal Solenoid Water Inlet Valve",
            "sku": "BSH-00622324",
            "customer": "Augsburg Repair Hub",
            "total": 19.00,
            "status": "Pending Dispatch",
            "created_at": "Today, 11:05",
        },
        {
            "id": "ORD-8493",
            "appliance": "Bosch Serie 4 Front Load",
            "part_needed": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "sku": "BSH-00680769",
            "customer": "Nuremberg Service Partner",
            "total": 42.00,
            "status": "Dispatched",
            "created_at": "Yesterday",
        },
    ]
}

# Verified buyer reviews per company (backed by Firestore `reviews` collection when configured)
_company_reviews: dict[str, list[dict[str, Any]]] = {
    "bosch-home-appliances": [
        {
            "id": "rev-bsh-1",
            "company_id": "bosch-home-appliances",
            "product_id": "p1",
            "product_type": "part",
            "author_name": "Munich Field Tech #14",
            "rating": 5,
            "text": "Exact OEM drain pump fit for Serie 6, cleared E18 immediately.",
        },
        {
            "id": "rev-bsh-2",
            "company_id": "bosch-home-appliances",
            "product_id": "p2",
            "product_type": "part",
            "author_name": "Augsburg Repair Hub",
            "rating": 5,
            "text": "Fast dispatch and original Bosch solenoid valve packaging.",
        },
        {
            "id": "rev-bsh-3",
            "company_id": "bosch-home-appliances",
            "product_id": "p5",
            "product_type": "part",
            "author_name": "Nuremberg Service Partner",
            "rating": 4,
            "text": "Good OEM rubber seal gasket, fits Serie 4 drum cleanly.",
        },
    ]
}


class SellerReviewCreateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    product_id: str = Field(..., min_length=1, max_length=120)
    product_type: Literal["new", "part", "used"] = "part"
    author_name: str = Field(..., min_length=2, max_length=120)
    rating: int = Field(..., ge=1, le=5)
    text: str = Field(default="", max_length=1000)


class SellerRegisterRequest(BaseModel):
    company_id: Optional[str] = Field(None, description="ID of existing company if selected from autocomplete")
    company_name: str = Field(..., min_length=2, max_length=200)
    classification: str = Field(default="oem")
    vat_id: str = Field(..., min_length=3, max_length=50)
    warehouse_location: str = Field(..., min_length=3, max_length=200)
    phone: str = Field(default="")
    contact_name: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=6)


class SellerLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str


class ProductMediaItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=1)
    label: str = Field(default="Product Media", max_length=80)
    media_type: Literal["image", "schematic", "video"] = "image"
    is_primary: bool = False


class ErrorCodeItem(BaseModel):
    code: str = Field(..., min_length=1, max_length=40)
    description: str = Field(..., min_length=1, max_length=300)


class ManualPdfItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    size_label: str = Field(default="PDF", max_length=40)
    url: str = Field(..., min_length=1)


class BrandCreateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    name: str = Field(..., min_length=1, max_length=80)


class ProductDraftStep1Request(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    draft_id: Optional[str] = Field(default=None, max_length=80)
    title: str = Field(..., min_length=3, max_length=120)
    listing_kind: Literal["replacement", "appliance", "accessory"] = "replacement"
    description: str = Field(default="", max_length=5000)
    media: list[ProductMediaItem] = Field(default_factory=list, max_length=8)
    step_completed: int = Field(default=1, ge=1, le=3)
    selected_brands: Optional[list[str]] = None
    device_category: Optional[str] = Field(default=None, max_length=120)
    model_series: Optional[str] = Field(default=None, max_length=120)
    compatible_models: Optional[list[str]] = None
    error_codes: Optional[list[ErrorCodeItem]] = None
    manual_pdf: Optional[ManualPdfItem] = None
    clear_manual_pdf: bool = False
    # Step 3 fields (Pricing, Inventory & Logistics)
    price: Optional[float] = Field(default=None, ge=0)
    currency: Literal["USD", "EUR"] = "USD"
    sku: Optional[str] = Field(default=None, max_length=80)
    gtin: Optional[str] = Field(default=None, max_length=60)
    stock: Optional[int] = Field(default=None, ge=0)
    low_stock_threshold: int = Field(default=15, ge=0)
    warehouse_bin: Optional[str] = Field(default=None, max_length=120)
    fulfillment_channel: Literal["hodowo_direct", "self_ship"] = "hodowo_direct"
    weight_kg: Optional[float] = Field(default=None, ge=0)
    dimensions_cm: Optional[str] = Field(default=None, max_length=80)
    publish: bool = False


class ProductCreateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=2, max_length=200)
    sku: str = Field(..., min_length=2, max_length=80)
    category: str = Field(..., min_length=2, max_length=120)
    listing_kind: Literal["replacement", "appliance", "accessory"] = "replacement"
    description: str = Field(default="", max_length=5000)
    compatibility: str = Field(default="Universal")
    compatibility_note: str = Field(default="OEM Verified Fit")
    condition: str = Field(default="Brand New OEM")
    badge: str = Field(default="OEM Replacement")
    price: float = Field(..., gt=0)
    price_note: str = Field(default="Direct OEM Price")
    stock: int = Field(..., ge=0)
    warehouse_note: str = Field(default="Warehouse Central")
    image_url: Optional[str] = None
    media: list[ProductMediaItem] = Field(default_factory=list, max_length=8)


class ProductUpdateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    title: Optional[str] = None
    sku: Optional[str] = None
    category: Optional[str] = None
    listing_kind: Optional[Literal["replacement", "appliance", "accessory"]] = None
    description: Optional[str] = None
    compatibility: Optional[str] = None
    compatibility_note: Optional[str] = None
    condition: Optional[str] = None
    price: Optional[float] = Field(default=None, gt=0)
    stock: Optional[int] = Field(default=None, ge=0)
    status: Optional[Literal["Active", "Paused", "Low Stock", "Out of Stock", "Draft"]] = None
    media: Optional[list[ProductMediaItem]] = Field(default=None, max_length=8)


class BatchProductIdsRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    product_ids: list[str] = Field(..., min_length=1)
    status: Optional[Literal["Active", "Paused"]] = None


def _compute_status(stock: int, current_status: Optional[str] = None) -> str:
    if current_status == "Draft":
        return "Draft"
    if current_status == "Paused":
        return "Paused"
    if stock <= 0:
        return "Out of Stock"
    if stock <= 10:
        return "Low Stock"
    return "Active"


_CLASSIFICATION_DEFAULTS: dict[str, dict[str, str]] = {
    "replacement": {
        "badge": "OEM Replacement",
        "badge_style": "secondary",
        "condition": "Brand New OEM",
        "category": "Water Circulation & Drain Modules",
    },
    "appliance": {
        "badge": "Full Device",
        "badge_style": "primary",
        "condition": "Factory Boxed",
        "category": "Major Household Appliances",
    },
    "accessory": {
        "badge": "Care Kit",
        "badge_style": "tertiary",
        "condition": "Brand New OEM",
        "category": "Cleaning & Decalcification Solutions",
    },
}


def _ensure_company_seed(company_id: str) -> list[dict[str, Any]]:
    if company_id not in _company_products:
        _company_products[company_id] = []
    if company_id not in _company_orders:
        _company_orders[company_id] = []
    if company_id not in _company_brands:
        _company_brands[company_id] = []
    return _company_products[company_id]


# User-created compatibility brands per company (starts empty; created on 1st use)
_company_brands: dict[str, list[str]] = {}


def _normalize_firestore_product(doc_id: str, data: dict[str, Any], source_collection: str) -> dict[str, Any]:
    """Normalize an existing `partner_products` or `parts` Firestore document for the Seller Dashboard."""
    price = data.get("price")
    if price is None and data.get("price_cents") is not None:
        price = round(float(data["price_cents"]) / 100.0, 2)
    stock = int(data.get("stock") or 0)
    status = data.get("status") or _compute_status(stock)
    is_part = source_collection == "parts" or data.get("listing_kind") in ("part", "replacement")
    return {
        **data,
        "id": data.get("id") or doc_id,
        "company_id": data.get("company_id") or data.get("partner_id") or "",
        "partner_id": data.get("partner_id") or data.get("company_id") or "",
        "badge": data.get("badge") or ("OEM Replacement" if is_part else "Full Device"),
        "badge_style": data.get("badge_style") or ("secondary" if is_part else "primary"),
        "sku": data.get("sku") or doc_id,
        "title": data.get("title") or "Untitled Product",
        "category": data.get("category") or "Appliance Parts",
        "compatibility": data.get("compatibility") or (f"{data.get('brand', '')} {data.get('model', '')}".strip() or "Universal"),
        "compatibility_note": data.get("compatibility_note") or "OEM Verified Fit",
        "condition": data.get("condition") or "Brand New OEM",
        "price": float(price or 0.0),
        "price_note": data.get("price_note") or "Direct Partner Price",
        "stock": stock,
        "warehouse_note": data.get("warehouse_note") or ("Reorder suggested" if 0 < stock <= 10 else "Warehouse Central"),
        "sales": int(data.get("sales") or 0),
        "status": status,
        "image_url": data.get("image_url")
        or "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE",
    }


def _load_company_products(company_id: str) -> list[dict[str, Any]]:
    """Read products from existing `partner_products` and `parts` Firestore collections."""
    db = _db()
    if db is not None:
        try:
            items: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for col in ("partner_products", "parts"):
                for doc in db.collection(col).where("partner_id", "==", company_id).stream():
                    if doc.exists and doc.id not in seen_ids:
                        seen_ids.add(doc.id)
                        items.append(_normalize_firestore_product(doc.id, doc.to_dict() or {}, col))
            if items:
                _company_products[company_id] = items
                return items
        except Exception:
            pass
    return list(_ensure_company_seed(company_id))


def _save_product_doc(product: dict[str, Any]) -> None:
    """Persist product/draft to existing `partner_products` collection with canonical fields."""
    db = _db()
    if db is not None:
        try:
            company_id = product.get("company_id") or product.get("partner_id") or ""
            payload = {
                **product,
                "partner_id": company_id,
                "price_cents": int(round(float(product.get("price") or 0) * 100)),
                "available": product.get("status") in ("Active", "Low Stock"),
            }
            db.collection("partner_products").document(product["id"]).set(payload, merge=True)
        except Exception:
            pass


def _delete_product_doc(product_id: str) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("partner_products").document(product_id).delete()
        except Exception:
            pass


def _load_company_orders(company_id: str) -> list[dict[str, Any]]:
    """Read orders from existing `orders` Firestore collection where `seller_id == company_id`."""
    db = _db()
    if db is not None:
        try:
            docs = db.collection("orders").where("seller_id", "==", company_id).stream()
            items = []
            for doc in docs:
                if not doc.exists:
                    continue
                data = doc.to_dict() or {}
                total = data.get("total")
                if total is None and data.get("total_cents") is not None:
                    total = round(float(data["total_cents"]) / 100.0, 2)
                first_item = (data.get("items") or [{}])[0]
                items.append(
                    {
                        "id": data.get("order_id") or doc.id,
                        "appliance": data.get("appliance") or first_item.get("title") or "Marketplace Order",
                        "part_needed": data.get("part_needed") or first_item.get("title") or "OEM Part",
                        "sku": data.get("sku") or first_item.get("product_id") or "",
                        "customer": data.get("customer") or data.get("uid") or "Buyer",
                        "total": float(total or 0.0),
                        "status": data.get("status") or "Pending Dispatch",
                        "created_at": str(data.get("created_at") or ""),
                    }
                )
            if items:
                _company_orders[company_id] = items
                return items
        except Exception:
            pass
    _ensure_company_seed(company_id)
    return list(_company_orders.get(company_id, []))


def _save_order_doc(company_id: str, order: dict[str, Any]) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("orders").document(order["id"]).set(
                {**order, "seller_id": company_id}, merge=True
            )
        except Exception:
            pass


def _load_company_brands(company_id: str) -> list[str]:
    """Read `compatibility_brands` stored directly on `partners/{company_id}`."""
    db = _db()
    if db is not None:
        try:
            snap = db.collection("partners").document(company_id).get()
            if snap.exists:
                brands = (snap.to_dict() or {}).get("compatibility_brands") or []
                _company_brands[company_id] = list(brands)
                return list(brands)
        except Exception:
            pass
    _ensure_company_seed(company_id)
    return list(_company_brands.get(company_id, []))


def _save_company_brands(company_id: str, brands: list[str]) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("partners").document(company_id).set(
                {"compatibility_brands": brands}, merge=True
            )
        except Exception:
            pass


def _load_company_reviews(company_id: str, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Load real reviews for a company's products from Firestore `reviews`, or fallback store."""
    db = _db()
    if db is not None:
        try:
            product_ids = {p["id"] for p in products}
            seen: dict[str, dict[str, Any]] = {}
            for doc in db.collection("reviews").where("company_id", "==", company_id).stream():
                data = doc.to_dict() or {}
                seen[doc.id] = {**data, "id": doc.id}
            if product_ids:
                for doc in db.collection("reviews").stream():
                    data = doc.to_dict() or {}
                    if data.get("product_id") in product_ids and doc.id not in seen:
                        seen[doc.id] = {**data, "id": doc.id}
            if seen:
                items = list(seen.values())
                _company_reviews[company_id] = items
                return items
        except Exception:
            pass
    return list(_company_reviews.get(company_id, []))


def _save_review_doc(review: dict[str, Any]) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("reviews").document(review["id"]).set(review)
        except Exception:
            pass


def _compute_company_rating(company_id: str, products: list[dict[str, Any]]) -> tuple[float, int]:
    """Compute real average rating & review count from Firestore/store reviews for this company."""
    reviews = _load_company_reviews(company_id, products)
    ratings = [float(r["rating"]) for r in reviews if isinstance(r.get("rating"), (int, float))]
    if ratings:
        return round(sum(ratings) / len(ratings), 1), len(ratings)
    return 0.0, 0


@sellers_router.get("/companies")
async def list_companies(q: Optional[str] = None) -> dict[str, Any]:
    """Return registered companies for the seller registration autocomplete."""
    results = list(_registered_companies.values())
    if q and q.strip():
        needle = q.strip().lower()
        results = [
            c
            for c in results
            if needle in c["legal_name"].lower() or needle in c["vat_id"].lower()
        ]
    return {"companies": results}


@sellers_router.post("/register", status_code=201)
async def register_seller(req: SellerRegisterRequest) -> dict[str, Any]:
    """Register an official seller person and link/create their company."""
    email_clean = req.email.lower().strip()
    if email_clean in _registered_sellers:
        raise fastapi.HTTPException(
            status_code=409,
            detail="A seller with this corporate work email is already registered.",
        )

    company_id = req.company_id
    if company_id and company_id in _registered_companies:
        company = _registered_companies[company_id]
    else:
        matched = next(
            (
                c
                for c in _registered_companies.values()
                if c["legal_name"].lower() == req.company_name.lower().strip()
                or (req.vat_id and c["vat_id"].lower() == req.vat_id.lower().strip())
            ),
            None,
        )
        if matched:
            company = matched
            company_id = company["id"]
        else:
            company_id = f"comp-{uuid.uuid4().hex[:8]}"
            classification_labels = {
                "oem": "OEM Manufacturer & Tier 1 Supplier",
                "depot": "Independent Repair Depot (Large Scale)",
                "refurb": "Authorized Refurbisher (Certified Grade-A)",
                "aftermarket": "Aftermarket Precision Fabricator",
            }
            legal_clean = req.company_name.strip()
            company = {
                "id": company_id,
                "legal_name": legal_clean,
                "short_name": f"{legal_clean.split()[0]} Official Partner",
                "display_hub": f"{legal_clean.split()[0]} Logistics Hub",
                "classification": req.classification,
                "classification_label": classification_labels.get(req.classification, req.classification),
                "vat_id": req.vat_id.strip(),
                "phone": req.phone.strip(),
                "warehouse_location": req.warehouse_location.strip(),
                "partner_tier": 1 if req.classification == "oem" else 2,
                "verified": True,
            }
            _registered_companies[company_id] = company
            _ensure_company_seed(company_id)
            db = _db()
            if db is not None:
                try:
                    db.collection("partners").document(company_id).set(
                        {
                            **company,
                            "name": company["legal_name"],
                            "active": True,
                            "commission_pct": 0.08 if company["partner_tier"] == 1 else 0.12,
                        },
                        merge=True,
                    )
                except Exception:
                    pass

    seller_id = str(uuid.uuid4().int)[:4]
    seller_data = {
        "id": seller_id,
        "company_id": company_id,
        "full_name": req.contact_name.strip(),
        "email": email_clean,
        "phone": req.phone.strip(),
        "role": "Admin • Parts Specialist",
        "password": req.password,
    }
    _registered_sellers[email_clean] = seller_data
    db = _db()
    if db is not None:
        try:
            db.collection("official_sellers").document(email_clean).set(seller_data)
        except Exception:
            pass

    return {
        "success": True,
        "seller": {
            "id": seller_id,
            "company_id": company_id,
            "full_name": seller_data["full_name"],
            "email": seller_data["email"],
            "role": seller_data["role"],
            "phone": seller_data["phone"],
        },
        "company": company,
        "token": f"seller-token-{seller_id}",
    }


@sellers_router.post("/login")
async def login_seller(req: SellerLoginRequest) -> dict[str, Any]:
    """Authenticate an official seller person and return their profile with company details."""
    email_clean = req.email.lower().strip()
    seller = _registered_sellers.get(email_clean)
    if not seller:
        db = _db()
        if db is not None:
            try:
                snap = db.collection("official_sellers").document(email_clean).get()
                if snap.exists:
                    seller = snap.to_dict()
                    if seller:
                        _registered_sellers[email_clean] = seller
            except Exception:
                pass

    if not seller or seller["password"] != req.password:
        raise fastapi.HTTPException(status_code=401, detail="Invalid business email or password.")

    company = _registered_companies.get(seller["company_id"])
    if not company:
        db = _db()
        if db is not None:
            try:
                csnap = db.collection("partners").document(seller["company_id"]).get()
                if csnap.exists:
                    company = csnap.to_dict()
                    if company:
                        _registered_companies[seller["company_id"]] = company
            except Exception:
                pass
    if not company:
        company = INITIAL_COMPANIES[0]

    return {
        "success": True,
        "seller": {
            "id": seller["id"],
            "company_id": seller["company_id"],
            "full_name": seller["full_name"],
            "email": seller["email"],
            "role": seller["role"],
            "phone": seller.get("phone", ""),
        },
        "company": company,
        "token": f"seller-token-{seller['id']}",
    }


@sellers_router.get("/products")
async def list_seller_products(
    company_id: str = "bosch-home-appliances",
    q: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
) -> dict[str, Any]:
    """Return products belonging to the seller's company with live KPIs."""
    products = _load_company_products(company_id)
    orders = _load_company_orders(company_id)

    # Compute real per-SKU sales counts from actual orders
    sku_sales_counts: dict[str, int] = {}
    for ord_item in orders:
        sku = ord_item.get("sku")
        if sku:
            sku_sales_counts[sku] = sku_sales_counts.get(sku, 0) + 1
    for p in products:
        p["sales"] = sku_sales_counts.get(p.get("sku", ""), 0)

    total_count = len(products)
    active_count = sum(1 for p in products if p["status"] == "Active")
    draft_count = sum(1 for p in products if p["status"] == "Draft")
    low_stock_count = sum(
        1 for p in products if p["status"] != "Draft" and (p["status"] == "Low Stock" or (0 < p["stock"] <= 10))
    )
    out_of_stock_count = sum(
        1 for p in products if p["status"] != "Draft" and (p["stock"] <= 0 or p["status"] == "Out of Stock")
    )
    total_stock_units = sum(p["stock"] for p in products if p["status"] != "Draft")
    total_units_sold = len(orders)
    monthly_sales = sum(float(o.get("total", 0)) for o in orders)
    pending_orders_count = sum(1 for o in orders if o.get("status") != "Dispatched")
    store_rating, review_count = _compute_company_rating(company_id, products)

    filtered = products
    if q and q.strip():
        needle = q.strip().lower()
        filtered = [
            p
            for p in filtered
            if needle in p["title"].lower()
            or needle in p["sku"].lower()
            or needle in p["compatibility"].lower()
            or needle in p["category"].lower()
        ]
    if category and category != "All Categories":
        filtered = [p for p in filtered if p["category"] == category]
    if status and status != "All Items":
        if status == "Low Stock":
            filtered = [p for p in filtered if p["status"] == "Low Stock" or (0 < p["stock"] <= 10)]
        elif status == "Out of Stock":
            filtered = [p for p in filtered if p["stock"] <= 0 or p["status"] == "Out of Stock"]
        else:
            filtered = [p for p in filtered if p["status"] == status]

    return {
        "products": filtered,
        "kpis": {
            "total_listings": total_count,
            "active_count": active_count,
            "draft_count": draft_count,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count,
            "total_stock_units": total_stock_units,
            "total_units_sold": total_units_sold,
            "monthly_sales": round(monthly_sales, 2),
            "pending_orders_count": pending_orders_count,
            "order_count": len(orders),
            "store_rating": store_rating,
            "review_count": review_count,
        },
        "categories": sorted(list({p["category"] for p in products if p.get("category")})),
        "conditions": sorted(list({p["condition"] for p in products if p.get("condition")})),
    }


@sellers_router.get("/brands")
async def list_compatibility_brands(company_id: str = "bosch-home-appliances") -> dict[str, Any]:
    """Return user-created compatibility brands for this company."""
    return {"brands": _load_company_brands(company_id)}


@sellers_router.post("/brands", status_code=201)
async def create_compatibility_brand(req: BrandCreateRequest) -> dict[str, Any]:
    """Save a new compatibility brand for this company so it is selectable next time."""
    brands = _load_company_brands(req.company_id)
    clean_name = req.name.strip()
    if not clean_name:
        raise fastapi.HTTPException(status_code=422, detail="Brand name cannot be empty.")
    existing = next((b for b in brands if b.lower() == clean_name.lower()), None)
    if existing:
        return {"success": True, "brand": existing, "brands": list(brands)}
    brands.append(clean_name)
    _company_brands[req.company_id] = brands
    _save_company_brands(req.company_id, brands)
    return {"success": True, "brand": clean_name, "brands": list(brands)}


@sellers_router.post("/products/draft", status_code=201)
async def save_product_draft_step1(req: ProductDraftStep1Request) -> dict[str, Any]:
    """Create or update a Step 1 & Step 2 product draft."""
    products = _ensure_company_seed(req.company_id)
    defaults = _CLASSIFICATION_DEFAULTS[req.listing_kind]
    media_dicts = [m.model_dump() for m in req.media]
    primary = next((m for m in media_dicts if m.get("is_primary")), media_dicts[0] if media_dicts else None)
    primary_url = (
        primary["url"]
        if primary
        else "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE"
    )

    def _apply_step2_fields(target: dict[str, Any]) -> None:
        if req.selected_brands is not None:
            target["selected_brands"] = req.selected_brands
            for b in req.selected_brands:
                b_clean = b.strip()
                if b_clean and not any(x.lower() == b_clean.lower() for x in _company_brands[req.company_id]):
                    _company_brands[req.company_id].append(b_clean)
        if req.device_category is not None:
            target["device_category"] = req.device_category
        if req.model_series is not None:
            target["model_series"] = req.model_series
        if req.compatible_models is not None:
            target["compatible_models"] = req.compatible_models
        if req.error_codes is not None:
            target["error_codes"] = [e.model_dump() for e in req.error_codes]
        if req.clear_manual_pdf:
            target["manual_pdf"] = None
        elif req.manual_pdf is not None:
            target["manual_pdf"] = req.manual_pdf.model_dump()

        # Update human-readable summary fields for inventory table
        if req.listing_kind == "replacement":
            brands_str = ", ".join(target.get("selected_brands") or []) or "Pending Brand"
            cat_str = target.get("device_category") or ""
            target["compatibility"] = f"{brands_str}{f' • {cat_str}' if cat_str else ''}"
            models_cnt = len(target.get("compatible_models") or [])
            codes_cnt = len(target.get("error_codes") or [])
            target["compatibility_note"] = f"{models_cnt} model(s) • {codes_cnt} error code(s)"
        elif req.listing_kind == "appliance":
            codes_cnt = len(target.get("error_codes") or [])
            target["compatibility"] = "Standalone Appliance"
            target["compatibility_note"] = f"{codes_cnt} diagnostic code(s) linked"
        else:
            target["compatibility"] = "Universal Accessory / Tool"
            target["compatibility_note"] = "Step 2 manual attached" if target.get("manual_pdf") else "Accessory"

        step_done = max(target.get("step_completed", 1), req.step_completed)
        target["step_completed"] = step_done

        # Step 3 fields
        if req.price is not None:
            target["price"] = round(float(req.price), 2)
        target["currency"] = req.currency
        if req.sku is not None and req.sku.strip():
            target["sku"] = req.sku.strip().upper()
        if req.gtin is not None:
            target["gtin"] = req.gtin.strip()
        if req.stock is not None:
            target["stock"] = int(req.stock)
        target["low_stock_threshold"] = int(req.low_stock_threshold)
        if req.warehouse_bin is not None:
            target["warehouse_bin"] = req.warehouse_bin.strip()
        target["fulfillment_channel"] = req.fulfillment_channel
        if req.weight_kg is not None:
            target["weight_kg"] = round(float(req.weight_kg), 2)
        if req.dimensions_cm is not None:
            target["dimensions_cm"] = req.dimensions_cm.strip()

        if req.publish:
            sku_val = (target.get("sku") or "").strip()
            price_val = float(target.get("price") or 0)
            stock_val = int(target.get("stock") or 0)
            if not sku_val or sku_val.startswith("DRAFT-") or len(sku_val) < 2:
                raise fastapi.HTTPException(status_code=422, detail="Please provide a valid Merchant SKU before publishing.")
            if price_val <= 0:
                raise fastapi.HTTPException(status_code=422, detail="List Price / MSRP must be greater than 0.")
            threshold = int(target.get("low_stock_threshold") or 10)
            if stock_val <= 0:
                target["status"] = "Out of Stock"
                target["warehouse_note"] = "Out of stock"
            elif stock_val <= threshold:
                target["status"] = "Low Stock"
                target["warehouse_note"] = "Reorder suggested"
            else:
                target["status"] = "Active"
                target["warehouse_note"] = target.get("warehouse_bin") or "Warehouse Central"
            target["price_note"] = (
                "Howdowo Direct 24h" if req.fulfillment_channel == "hodowo_direct" else "Self-Ship 48-72h"
            )
            target["step_completed"] = 3
        else:
            target["warehouse_note"] = f"Draft — Step {step_done} saved"

    if req.draft_id:
        existing = next((p for p in products if p["id"] == req.draft_id), None)
        if existing:
            existing["title"] = req.title.strip()
            existing["listing_kind"] = req.listing_kind
            existing["description"] = req.description.strip()
            existing["media"] = media_dicts
            existing["image_url"] = primary_url
            existing["badge"] = defaults["badge"]
            existing["badge_style"] = defaults["badge_style"]
            existing["condition"] = defaults["condition"]
            existing["category"] = defaults["category"]
            _apply_step2_fields(existing)
            _save_product_doc(existing)
            return {"success": True, "draft": existing}

    draft_id = f"draft-{uuid.uuid4().hex[:6]}"
    draft: dict[str, Any] = {
        "id": draft_id,
        "company_id": req.company_id,
        "badge": defaults["badge"],
        "badge_style": defaults["badge_style"],
        "sku": f"DRAFT-{draft_id.split('-')[1].upper()}",
        "title": req.title.strip(),
        "category": defaults["category"],
        "listing_kind": req.listing_kind,
        "description": req.description.strip(),
        "compatibility": "Pending Step 2",
        "compatibility_note": "Complete Step 2 to link E-Nr models",
        "condition": defaults["condition"],
        "price": 0.0,
        "price_note": "Pending Step 3",
        "stock": 0,
        "warehouse_note": "Draft — Step 1 saved",
        "sales": 0,
        "status": "Draft",
        "step_completed": 1,
        "image_url": primary_url,
        "media": media_dicts,
        "selected_brands": [],
        "device_category": "Front-Load Washing Machine",
        "model_series": "Serie 4, Serie 6, Maxx, Logixx",
        "compatible_models": [],
        "error_codes": [],
        "manual_pdf": None,
        "currency": req.currency,
        "gtin": "",
        "low_stock_threshold": req.low_stock_threshold,
        "warehouse_bin": "",
        "fulfillment_channel": req.fulfillment_channel,
        "weight_kg": 0.45,
        "dimensions_cm": "18 × 14 × 12 cm",
    }
    _apply_step2_fields(draft)
    products.insert(0, draft)
    _save_product_doc(draft)
    return {"success": True, "draft": draft, "product": draft}


@sellers_router.post("/products/publish", status_code=201)
async def publish_product_from_wizard(req: ProductDraftStep1Request) -> dict[str, Any]:
    """Validate and publish a product from the 3-step Add Product wizard."""
    req.publish = True
    req.step_completed = 3
    return await save_product_draft_step1(req)


@sellers_router.get("/products/{product_id}")
async def get_seller_product(product_id: str, company_id: str = "bosch-home-appliances") -> dict[str, Any]:
    """Fetch a single product or draft by ID."""
    products = _load_company_products(company_id)
    target = next((p for p in products if p["id"] == product_id), None)
    if not target:
        raise fastapi.HTTPException(status_code=404, detail="Product not found.")
    return {"product": target}


@sellers_router.post("/products", status_code=201)
async def create_seller_product(req: ProductCreateRequest) -> dict[str, Any]:
    """Create a new product in the seller company's catalog."""
    products = _ensure_company_seed(req.company_id)
    new_id = f"p-{uuid.uuid4().hex[:6]}"
    status = _compute_status(req.stock)
    product = {
        "id": new_id,
        "company_id": req.company_id,
        "badge": req.badge,
        "badge_style": "primary" if req.badge == "Full Device" else "secondary",
        "sku": req.sku.strip(),
        "title": req.title.strip(),
        "category": req.category.strip(),
        "listing_kind": req.listing_kind,
        "description": req.description.strip(),
        "compatibility": req.compatibility.strip(),
        "compatibility_note": req.compatibility_note.strip(),
        "condition": req.condition.strip(),
        "price": round(req.price, 2),
        "price_note": req.price_note.strip(),
        "stock": req.stock,
        "warehouse_note": "Reorder suggested" if req.stock <= 10 else req.warehouse_note.strip(),
        "sales": 0,
        "status": status,
        "image_url": req.image_url
        or "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE",
        "media": [m.model_dump() for m in req.media],
    }
    products.insert(0, product)
    _save_product_doc(product)
    return {"success": True, "product": product}


@sellers_router.patch("/products/{product_id}")
async def update_seller_product(product_id: str, req: ProductUpdateRequest) -> dict[str, Any]:
    """Update a product's details, stock, price, or active/paused status."""
    products = _load_company_products(req.company_id)
    target = next((p for p in products if p["id"] == product_id), None)
    if not target:
        raise fastapi.HTTPException(status_code=404, detail="Product not found.")

    updates = req.model_dump(exclude_unset=True, exclude={"company_id"})
    for key, val in updates.items():
        if val is not None:
            target[key] = val

    if "stock" in updates or "status" not in updates:
        target["status"] = _compute_status(target["stock"], updates.get("status") or target.get("status"))
        if target["stock"] <= 10 and target["stock"] > 0:
            target["warehouse_note"] = "Reorder suggested"
        elif target["stock"] == 0:
            target["warehouse_note"] = "Out of stock"
        elif target["warehouse_note"] in ("Reorder suggested", "Out of stock"):
            target["warehouse_note"] = "Warehouse Central"

    _save_product_doc(target)
    return {"success": True, "product": target}


@sellers_router.delete("/products/{product_id}")
async def delete_seller_product(product_id: str, company_id: str = "bosch-home-appliances") -> dict[str, Any]:
    """Remove a product from the company's catalog."""
    products = _ensure_company_seed(company_id)
    idx = next((i for i, p in enumerate(products) if p["id"] == product_id), None)
    if idx is None:
        raise fastapi.HTTPException(status_code=404, detail="Product not found.")
    removed = products.pop(idx)
    _delete_product_doc(removed["id"])
    return {"success": True, "deleted_id": removed["id"]}


@sellers_router.post("/products/batch-delete")
async def batch_delete_products(req: BatchProductIdsRequest) -> dict[str, Any]:
    """Delete multiple selected products."""
    products = _ensure_company_seed(req.company_id)
    ids_set = set(req.product_ids)
    before = len(products)
    _company_products[req.company_id] = [p for p in products if p["id"] not in ids_set]
    for pid in ids_set:
        _delete_product_doc(pid)
    return {"success": True, "deleted_count": before - len(_company_products[req.company_id])}


@sellers_router.post("/products/batch-status")
async def batch_update_status(req: BatchProductIdsRequest) -> dict[str, Any]:
    """Update status (e.g. Pause All / Activate All) for selected products."""
    products = _load_company_products(req.company_id)
    ids_set = set(req.product_ids)
    new_status = req.status or "Paused"
    updated = 0
    for p in products:
        if p["id"] in ids_set:
            p["status"] = new_status if new_status == "Paused" else _compute_status(p["stock"], "Active")
            _save_product_doc(p)
            updated += 1
    return {"success": True, "updated_count": updated}


@sellers_router.get("/orders")
async def list_seller_orders(company_id: str = "bosch-home-appliances") -> dict[str, Any]:
    """Return repair orders matched to the seller's company."""
    return {"orders": _load_company_orders(company_id)}


@sellers_router.patch("/orders/{order_id}")
async def dispatch_seller_order(order_id: str, company_id: str = "bosch-home-appliances") -> dict[str, Any]:
    """Mark an order as Dispatched."""
    orders = _load_company_orders(company_id)
    order = next((o for o in orders if o["id"] == order_id), None)
    if not order:
        raise fastapi.HTTPException(status_code=404, detail="Order not found.")
    order["status"] = "Dispatched"
    _company_orders[company_id] = orders
    _save_order_doc(company_id, order)
    return {"success": True, "order": order}


@sellers_router.get("/reviews")
async def list_seller_reviews(company_id: str = "bosch-home-appliances") -> dict[str, Any]:
    """Return verified buyer reviews and computed store rating for a company."""
    products = _load_company_products(company_id)
    reviews = _load_company_reviews(company_id, products)
    avg_rating, count = _compute_company_rating(company_id, products)
    return {"reviews": reviews, "store_rating": avg_rating, "review_count": count}


@sellers_router.post("/reviews", status_code=201)
async def create_seller_review(req: SellerReviewCreateRequest) -> dict[str, Any]:
    """Record a verified buyer review for a seller product and persist to Firestore."""
    products = _load_company_products(req.company_id)
    review_id = f"rev-{uuid.uuid4().hex[:8]}"
    review = {
        "id": review_id,
        "company_id": req.company_id,
        "product_id": req.product_id,
        "product_type": req.product_type,
        "product_key": f"{req.product_type}__{req.product_id}",
        "author_name": req.author_name.strip(),
        "rating": req.rating,
        "text": req.text.strip(),
    }
    _company_reviews.setdefault(req.company_id, []).insert(0, review)
    _save_review_doc(review)
    avg_rating, count = _compute_company_rating(req.company_id, products)
    return {"success": True, "review": review, "store_rating": avg_rating, "review_count": count}
