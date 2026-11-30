"""Official seller onboarding, authentication, and company directory endpoints.

Business model:
    - Official sellers are commercial partners / OEM representatives, distinct from
      regular app users (who are end consumers in `users/{uid}`).
    - A seller person works for a company.
    - Multiple seller representatives can belong to the same company.
    - When a seller registers a company (e.g. Bosch), that company is saved in the
      company registry. Subsequent sellers can select it from the dropdown to
      automatically autofill company legal name, classification, VAT ID,
      and warehouse dispatch location.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

import fastapi
from pydantic import BaseModel, Field

sellers_router = fastapi.APIRouter(prefix="/api/sellers", tags=["official sellers"])

# Seed companies registry to provide immediate autofill for verified partners like Bosch
INITIAL_COMPANIES: list[dict[str, Any]] = [
    {
        "id": "bosch-home-appliances",
        "legal_name": "Bosch Home Appliances Distribution GmbH",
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
        "classification": "depot",
        "classification_label": "Independent Repair Depot (Large Scale)",
        "vat_id": "US-94819201",
        "phone": "+1 312 555 0199",
        "warehouse_location": "Chicago Logistics Hub #3 (IL 60607)",
        "partner_tier": 2,
        "verified": True,
    },
]

# In-memory storage cache for registered companies and official sellers
# (In production, backed by Firestore `companies` and `official_sellers` collections)
_registered_companies: dict[str, dict[str, Any]] = {c["id"]: dict(c) for c in INITIAL_COMPANIES}

_registered_sellers: dict[str, dict[str, Any]] = {
    "marcus.vance@bsh-distribution.de": {
        "id": "seller-bosch-001",
        "company_id": "bosch-home-appliances",
        "full_name": "Marcus Vance",
        "email": "marcus.vance@bsh-distribution.de",
        "phone": "+49 89 4590 2810",
        "role": "Authorized Administrator",
        "password": "Password123!",
    }
}


class SellerRegisterRequest(BaseModel):
    company_id: Optional[str] = Field(None, description="ID of existing company if selected from dropdown")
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


@sellers_router.get("/companies")
async def list_companies() -> dict[str, Any]:
    """Return all registered companies for the seller registration dropdown."""
    return {"companies": list(_registered_companies.values())}


@sellers_router.post("/register", status_code=201)
async def register_seller(req: SellerRegisterRequest) -> dict[str, Any]:
    """Register an official seller person and their company."""
    email_clean = req.email.lower().strip()
    if email_clean in _registered_sellers:
        raise fastapi.HTTPException(
            status_code=409,
            detail="A seller with this corporate work email is already registered.",
        )

    # 1. Resolve or create company
    company_id = req.company_id
    if company_id and company_id in _registered_companies:
        company = _registered_companies[company_id]
    else:
        # Check if company with exact legal name or VAT already exists
        matched = next(
            (
                c
                for c in _registered_companies.values()
                if c["legal_name"].lower() == req.company_name.lower()
                or (req.vat_id and c["vat_id"].lower() == req.vat_id.lower())
            ),
            None,
        )
        if matched:
            company = matched
            company_id = company["id"]
        else:
            company_id = str(uuid.uuid4())[:8]
            classification_labels = {
                "oem": "OEM Manufacturer & Tier 1 Supplier",
                "depot": "Independent Repair Depot (Large Scale)",
                "refurb": "Authorized Refurbisher (Certified Grade-A)",
                "aftermarket": "Aftermarket Precision Fabricator",
            }
            company = {
                "id": company_id,
                "legal_name": req.company_name.strip(),
                "classification": req.classification,
                "classification_label": classification_labels.get(req.classification, req.classification),
                "vat_id": req.vat_id.strip(),
                "phone": req.phone.strip(),
                "warehouse_location": req.warehouse_location.strip(),
                "partner_tier": 1 if req.classification == "oem" else 2,
                "verified": True,
            }
            _registered_companies[company_id] = company

    # 2. Register seller person
    seller_id = f"seller-{uuid.uuid4().hex[:8]}"
    seller_data = {
        "id": seller_id,
        "company_id": company_id,
        "full_name": req.contact_name.strip(),
        "email": email_clean,
        "phone": req.phone.strip(),
        "role": "Authorized Administrator",
        "password": req.password,
    }
    _registered_sellers[email_clean] = seller_data

    # 3. Return authenticated session payload
    return {
        "success": True,
        "seller": {
            "id": seller_id,
            "full_name": seller_data["full_name"],
            "email": seller_data["email"],
            "role": seller_data["role"],
            "phone": seller_data["phone"],
        },
        "company": company,
        "token": f"mock-seller-token-{seller_id}",
    }


@sellers_router.post("/login")
async def login_seller(req: SellerLoginRequest) -> dict[str, Any]:
    """Authenticate an official seller person and return their profile with company details."""
    email_clean = req.email.lower().strip()
    seller = _registered_sellers.get(email_clean)

    if not seller or seller["password"] != req.password:
        raise fastapi.HTTPException(status_code=401, detail="Invalid business email or password.")

    company = _registered_companies.get(seller["company_id"]) or {
        "id": seller["company_id"],
        "legal_name": "Official Partner",
        "classification": "oem",
        "vat_id": "N/A",
        "warehouse_location": "Central Depot",
    }

    return {
        "success": True,
        "seller": {
            "id": seller["id"],
            "full_name": seller["full_name"],
            "email": seller["email"],
            "role": seller["role"],
            "phone": seller.get("phone", ""),
        },
        "company": company,
        "token": f"mock-seller-token-{seller['id']}",
    }


@sellers_router.get("/dashboard")
async def seller_dashboard(email: Optional[str] = None) -> dict[str, Any]:
    """Return dashboard telemetry and repair order feeds for the seller portal."""
    email_clean = email.lower().strip() if email else "marcus.vance@bsh-distribution.de"
    seller = _registered_sellers.get(email_clean)
    company = _registered_companies.get(seller["company_id"]) if seller else INITIAL_COMPANIES[0]

    return {
        "company": company,
        "seller": seller or _registered_sellers["marcus.vance@bsh-distribution.de"],
        "telemetry": {
            "catalog_parts_count": 148,
            "matched_repair_orders": 23,
            "telemetry_match_rate_pct": 99.4,
            "monthly_dispatch_volume_eur": 42850,
            "depot_status": "Operational (Munich Depot #1)",
        },
        "active_orders": [
            {
                "id": "ORD-8491",
                "appliance": "Bosch Serie 6 Washing Machine",
                "part_needed": "EcoSilence Drive Drain Pump (SKU BSH-00145787)",
                "status": "Matching Dispatch",
                "urgency": "High",
                "distance": "12 km from Munich Depot",
            },
            {
                "id": "ORD-8492",
                "appliance": "Bosch Serie 8 Dishwasher",
                "part_needed": "Zeolith Heating Element Assembly",
                "status": "Ready for Courier Pickup",
                "urgency": "Normal",
                "distance": "5 km from Munich Depot",
            },
            {
                "id": "ORD-8493",
                "appliance": "Bosch Serie 4 Refrigerator",
                "part_needed": "Inverter Control Board (VCC3)",
                "status": "Telemetry Verified",
                "urgency": "Urgent",
                "distance": "28 km from Munich Depot",
            },
        ],
    }
