import datetime as dt
from decimal import Decimal
from typing import Annotated, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

class ManualStepSchema(BaseModel):
    number: int
    title: str
    description: str

class SaveManualRequest(BaseModel):
    appliance_name: Optional[str] = "Appliance"
    issue_title: str
    overview: str
    steps: List[ManualStepSchema]
    warnings: List[str] = Field(default_factory=list)
    image_url: Optional[str] = None
    is_bookmarked: bool = False

class BookmarkRequest(BaseModel):
    is_bookmarked: bool

class RatingRequest(BaseModel):
    rating: int  # 1 Like, -1 Dislike


class CartAddRequest(BaseModel):
    product_type: Literal["new", "used", "part"]
    product_id: str = Field(min_length=1, max_length=128, pattern=r"^[^/]+$")
    quantity: int = Field(default=1, ge=1, le=99)


class CartQuantityRequest(BaseModel):
    quantity: int = Field(ge=1, le=99)


# Appliance forum (#44). Lengths are checked again after trimming, in forum_service.
class ForumThreadRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    body: Optional[str] = Field(default=None, max_length=4000)
    # A category, or a product (its category is then the product's).
    category: Optional[str] = Field(default=None, max_length=40)
    appliance_model: Optional[str] = Field(default=None, max_length=160)
    product_type: Optional[Literal["new", "used", "part"]] = None
    product_id: Optional[str] = Field(default=None, min_length=1, max_length=128, pattern=r"^[^/]+$")


class ForumThreadEditRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=300)
    body: Optional[str] = Field(default=None, max_length=4000)


class ForumReplyRequest(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


class ForumReportRequest(BaseModel):
    # "unsafe": repair advice that could hurt someone (mains power, gas...).
    reason: Literal["spam", "offensive", "unsafe", "off_topic", "other"]
    note: Optional[str] = Field(default=None, max_length=600)


class ForumModerationRequest(BaseModel):
    action: Literal["hide", "restore"]


class MarketplaceListingRequest(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=30, max_length=800)
    category: str = Field(min_length=2, max_length=80)
    brand: Optional[str] = Field(default=None, max_length=80)
    model: Optional[str] = Field(default=None, max_length=80)
    part_number: Optional[str] = Field(default=None, max_length=80)
    listing_kind: str = Field(pattern="^(appliance|part)$")
    condition: str = Field(pattern="^(unopened|like-new|used-good|parts-only|refurbished)$")
    price: float = Field(gt=0, le=100000)
    image_urls: List[str] = Field(min_length=1, max_length=6)
    diagnostic_media_urls: List[str] = Field(default_factory=list, max_length=8)
    handover_methods: List[str] = Field(min_length=1, max_length=2)
    pickup_zip: Optional[str] = Field(default=None, max_length=20)
    location: Optional[str] = Field(default=None, max_length=120)
    shipping_price_cents: Optional[int] = Field(default=None, ge=0, le=100000)
    # Needed when the item is shipped: the buyer's carrier price depends on it.
    parcel_size: Optional[Literal["small", "medium", "large"]] = None
    quantity: int = Field(default=1, ge=1, le=99)


# Official partner products (#39). Unknown fields are refused, so a client
# cannot send partner_tier, partner_name or created_by.
PartnerProductCategory = Literal[
    "washing machine", "dryer", "dishwasher", "refrigerator", "oven", "hob", "microwave", "coffee machine",
]


class PartnerProductCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: str = Field(min_length=2, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    title: str = Field(min_length=3, max_length=120)
    brand: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=80)
    category: PartnerProductCategory
    description: str = Field(default="", max_length=800)
    price: Decimal = Field(gt=0, le=100000, decimal_places=2)
    stock: int = Field(ge=0, le=100000)
    image_url: Optional[str] = Field(default=None, max_length=500)
    listing_kind: Literal["appliance", "part"] = "appliance"
    sponsored: Optional[bool] = None
    # Admins only: the partner the product belongs to.
    partner_id: Optional[str] = Field(default=None, min_length=1, max_length=80, pattern=r"^[a-z0-9-]+$")


class PartnerProductUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, min_length=3, max_length=120)
    brand: Optional[str] = Field(default=None, min_length=1, max_length=80)
    model: Optional[str] = Field(default=None, min_length=1, max_length=80)
    category: Optional[PartnerProductCategory] = None
    description: Optional[str] = Field(default=None, max_length=800)
    price: Optional[Decimal] = Field(default=None, gt=0, le=100000, decimal_places=2)
    stock: Optional[int] = Field(default=None, ge=0, le=100000)
    image_url: Optional[str] = Field(default=None, max_length=500)
    listing_kind: Optional[Literal["appliance", "part"]] = None
    sponsored: Optional[bool] = None


# Sponsored campaigns (#96). Unknown fields are refused, so a partner cannot
# change the owner or invented statuses.
CampaignProductId = Annotated[
    str, StringConstraints(min_length=1, max_length=130, pattern=r"^[A-Za-z0-9._-]+$")
]
CampaignStatus = Literal["draft", "active", "paused", "ended"]


class CampaignCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=120)
    # Admins only: the partner the campaign belongs to.
    partner_id: Optional[str] = Field(
        default=None, min_length=1, max_length=80, pattern=r"^[a-z0-9-]+$"
    )
    products: List[CampaignProductId] = Field(min_length=1, max_length=100)
    start_date: dt.date
    end_date: dt.date
    daily_budget_cents: int = Field(ge=0, le=100_000_000)
    cost_per_click_cents: int = Field(default=50, ge=1, le=100_000)
    status: CampaignStatus = "draft"


class CampaignUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, max_length=120)
    products: Optional[List[CampaignProductId]] = Field(default=None, min_length=1, max_length=100)
    start_date: Optional[dt.date] = None
    end_date: Optional[dt.date] = None
    daily_budget_cents: Optional[int] = Field(default=None, ge=0, le=100_000_000)
    cost_per_click_cents: Optional[int] = Field(default=None, ge=1, le=100_000)
    status: Optional[CampaignStatus] = None


class MarketplaceListingUpdateRequest(BaseModel):
    """Owner edit of a listing (#35). ``condition`` also accepts the app's labels ("Like new")."""

    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, min_length=3, max_length=120)
    description: Optional[str] = Field(default=None, min_length=30, max_length=800)
    category: Optional[str] = Field(default=None, min_length=2, max_length=80)
    brand: Optional[str] = Field(default=None, max_length=80)
    model: Optional[str] = Field(default=None, max_length=80)
    part_number: Optional[str] = Field(default=None, max_length=80)
    listing_kind: Optional[Literal["appliance", "part"]] = None
    condition: Optional[str] = Field(default=None, min_length=3, max_length=30)
    price: Optional[float] = Field(default=None, gt=0, le=100000)
    image_urls: Optional[List[str]] = Field(default=None, min_length=1, max_length=6)
    handover_methods: Optional[List[Literal["pickup", "shipping"]]] = Field(default=None, min_length=1, max_length=2)
    pickup_zip: Optional[str] = Field(default=None, max_length=20)
    location: Optional[str] = Field(default=None, max_length=120)
    shipping_price_cents: Optional[int] = Field(default=None, ge=0, le=100000)
    parcel_size: Optional[Literal["small", "medium", "large"]] = None
    quantity: Optional[int] = Field(default=None, ge=1, le=99)

# standard / express (official partners), pickup (local pickup) or "ship:<carrier>"
# (a carrier service of a community listing, see shipping.py).
DeliveryMethod = Annotated[str, StringConstraints(pattern=r"^(standard|express|pickup|ship:[a-z_]{2,30})$")]
PickupPointId = Annotated[str, StringConstraints(pattern=r"^[a-z_]{2,30}\.[A-Za-z0-9_-]{2,12}\.[0-9]$")]


class ShippingAddress(BaseModel):
    """Where a shipped order goes: the name is always needed, the street for home delivery."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=80)
    street: Optional[str] = Field(default=None, max_length=120)
    zip: Optional[str] = Field(default=None, max_length=12)
    city: Optional[str] = Field(default=None, max_length=80)
    phone: Optional[str] = Field(default=None, max_length=20, pattern=r"^[+0-9 ]{6,20}$")


class CartSelectionRequest(BaseModel):
    """What the buyer wants to buy now and how: used by the quote and the checkout."""

    model_config = ConfigDict(extra="forbid")

    # Cart lines to buy now (all of them when omitted); the others stay in the cart.
    cart_item_ids: Optional[List[str]] = Field(default=None, max_length=50)
    # seller_id -> delivery method for that seller's group.
    delivery: dict[str, DeliveryMethod] = Field(default_factory=dict, max_length=50)
    # seller_id -> pickup point or locker of the chosen carrier (GET /api/marketplace/shipping/points).
    pickup_points: dict[str, PickupPointId] = Field(default_factory=dict, max_length=50)
    # Needed when a carrier service is chosen (checkout only).
    shipping_address: Optional[ShippingAddress] = None
    payment_method: Optional[Literal["card", "google_pay", "klarna"]] = None


class ConversationStartRequest(BaseModel):
    """"Message the seller" from a second-hand listing."""

    model_config = ConfigDict(extra="forbid")

    listing_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    text: Optional[str] = Field(default=None, max_length=1000)


class ConversationMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)


class OfferRequest(BaseModel):
    """An offer in cents, e.g. 8500 for 85,00 €."""

    model_config = ConfigDict(extra="forbid")

    amount_cents: int = Field(ge=1, le=10_000_000, strict=True)


class MarketplaceSearchResponse(BaseModel):
    items: List[dict]
    next_cursor: Optional[str] = None


class MarketplaceListingResponse(BaseModel):
    id: str
    title: str
    description: str
    category: str
    brand: Optional[str] = None
    model: Optional[str] = None
    part_number: Optional[str] = None
    listing_kind: str
    condition: str
    type: str
    price: float
    image_urls: List[str] = Field(default_factory=list)
    seller_name: str
    partner_name: Optional[str] = None
    sponsored: bool = False
    status: str
    handover_methods: List[str] = Field(default_factory=list)
    pickup_zip: Optional[str] = None
    location: Optional[str] = None
    shipping_price_cents: Optional[int] = None
    parcel_size: Optional[str] = None
    rating: Optional[float] = None
    review_count: Optional[int] = None
    distance_km: Optional[float] = None
    warranty_info: Optional[str] = None
    original_price: Optional[float] = None
    discount_percent: Optional[int] = None


class ListingScanResponse(BaseModel):
    """Model/part label read from a photo by the sell form's scan button."""

    brand: Optional[str] = None
    model: Optional[str] = None
    part_number: Optional[str] = None
    confidence: float = 0.0
    visible_evidence: str = ""


class ListingPolishRequest(BaseModel):
    description: str = Field(min_length=1, max_length=2000)


class ListingPolishResponse(BaseModel):
    description: str


class ListingEstimateRequest(BaseModel):
    """Everything the seller already entered, used to estimate a fair price."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=800)
    category: str = Field(default="", max_length=80)
    brand: str = Field(default="", max_length=80)
    model: str = Field(default="", max_length=80)
    condition: str = Field(default="", max_length=30)
    listing_kind: str = Field(default="", max_length=20)
    photo_count: int = Field(default=0, ge=0, le=8)
    pickup: bool = True
    shipping: bool = True
    location: str = Field(default="", max_length=120)


class ListingEstimateResponse(BaseModel):
    low: float
    high: float
    currency: str = "EUR"
    rationale: str = ""


# Product reviews: 1 to 5 stars and an optional text (checked again after trimming).
class ReviewRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    text: Optional[str] = Field(default=None, max_length=1000)


# Rating of an answer from the app; anything else in the body is ignored.
class FeedbackRequest(BaseModel):
    model_config = {"extra": "ignore"}

    rating: Optional[int] = Field(default=None, ge=1, le=5)
    helpful: Optional[bool] = None
    message_id: Optional[str] = Field(default=None, max_length=128)
    comment: Optional[str] = Field(default=None, max_length=1000)


# Sponsored performance events (Backend#97, app-kotlin #275). No personal data.
class SponsoredEventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["impression", "click", "add_to_cart", "checkout"]
    product_id: str = Field(min_length=1, max_length=128, pattern=r"^[^/]+$")
    partner: Optional[str] = Field(default=None, max_length=120)
    partner_id: Optional[str] = Field(default=None, max_length=120)
    campaign: Optional[str] = Field(default=None, max_length=120)
    surface: str = Field(min_length=1, max_length=40)
    timestamp: int = Field(ge=0)


class SponsoredEventsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: List[SponsoredEventIn] = Field(min_length=1, max_length=200)


# One-off donation (app-kotlin #20). 1 € to 500 € keeps the demo honest.
class DonationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_cents: int = Field(ge=100, le=50000)
