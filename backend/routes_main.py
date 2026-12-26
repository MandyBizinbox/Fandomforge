"""Business routes for FandomForge."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import re
import logging
import json
import os
import urllib.error
import urllib.request
import requests
import hmac
import hashlib
import asyncio
from pymongo.errors import DuplicateKeyError
from copy import deepcopy
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.responses import RedirectResponse, Response

from platform_fee_pricing import (
    creator_amount_for_sale,
    normalize_rate,
    production_fee_amount,
    total_cost_to_produce,
)
from artwork_print_job_pricing import aggregate_artwork_print_jobs
from product_normalization_service import (
    normalize_builder_product_payload,
    strip_server_owned_product_fields,
    copy_production_snapshot,
    product_save_http_exception,
)
from generated_text_artwork import (
    materialize_text_slot,
    materialize_product_artworks,
    copy_text_metadata_to_snapshot,
)
from product_artwork_costing import (
    calculate_artwork_area_cost,
    apply_combined_artwork_costing,
)
from production_operation_pricing import apply_production_operation_pricing

from auth import create_token, get_current_user, hash_password, optional_user, require_role
from models import (
    Attribute,
    AttributeCreate,
    AttributeUpdate,
    ArtworkFile,
    Creator,
    BandCreate,
    BandUpdate,
    CartItem,
    Category,
    CategoryCreate,
    CategoryUpdate,
    CheckoutRequest,
    CheckoutPaymentCreate,
    Commission,
    Order,
    OrderEvent,
    OrderItem,
    OrderNoteCreate,
    OrderStatusUpdate,
    Notification,
    NotificationEmail,
    NotificationUpdate,
    Payment,
    PaymentGatewayConfig,
    PaymentGatewayUpdate,
    PlatformPackageUpdate,
    FeaturePackageDefinition,
    PublicPlatformConfig,
    ModuleToggles,
    Payout,
    PayoutBatch,
    PayoutBatchCreate,
    PayoutBatchItem,
    PayoutBatchMarkPaid,
    PayoutProfile,
    PayoutProfileCreate,
    PayoutProfileUpdate,
    PlatformSettings,
    PrintOption,
    PrintOptionCreate,
    PrintOptionUpdate,
    Printer,
    PrinterApplication,
    PrinterTemplatePrice,
    PrinterTemplatePriceCreate,
    PrinterTemplatePriceUpdate,
    Product,
    ProductCreate,
    ProductType,
    ProductTypeCreate,
    ProductTypeUpdate,
    ProductTemplate,
    ProductTemplateCreate,
    ProductTemplateUpdate,
    ProductUpdate,
    ProductVariation,
    ShippingAddress,
    ShippingMethodConfig,
    ShippingMethodUpdate,
    ShippingMethodAdapterDefinition,
    CheckoutShippingQuoteRequest,
    CheckoutShippingMethod,
    SubscriptionPlan,
    SubscriptionPlanCreate,
    SubscriptionPlanUpdate,
    AccountSubscription,
    AccountSubscriptionAssign,
    AccountSubscriptionUpdate,
    SubscriptionWithOwner,
    Subscription,
    AdminUserCreate,
    BandUserMembership,
    BandUserMembershipCreate,
    BandUserMembershipUpdate,
    ManagerPermissions,
    PrinterUserMembership,
    PrinterUserMembershipCreate,
    PrinterUserMembershipUpdate,
    User,
    UserUpdate,
    UserPasswordUpdate,
    UserWithMemberships,
    WalletTransaction,
    uid,
    utcnow,
)
from payments import get_provider, new_reference
from payment_gateways import adapter_definitions, get_payment_gateway_adapter, PaymentGatewayError
from shipping_methods.registry import get_shipping_method_adapter, registered_shipping_method_adapters
from platform_modules.registry import (
    default_modules,
    get_package,
    normalize_modules,
    package_definitions,
    package_keys,
)
from storage import ALLOWED_ARTWORK, ALLOWED_IMAGE, save_upload
from product_template_csv import (
    apply_import_plan_to_documents,
    build_import_plan,
    export_product_template_zip,
    parse_product_template_import,
    remove_unset_fields,
)

from template_lifecycle import template_delete_impact_payload
from e2e_runtime import with_e2e_mock_gateway
from creator_product_review import (
    REVIEW_DRAFT,
    REVIEW_SUBMITTED,
    reset_product_artwork_review,
    artwork_review_signature,
    review_is_locked,
    review_queue_includes_product,
)


# =============================================================================
# SHARED HELPERS
# =============================================================================

def slugify(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9\s-]", "", s.lower()).strip()
    s = re.sub(r"[\s-]+", "-", s)
    return s or uid()[:8]


def iso_dates(doc: dict) -> dict:
    out = dict(doc)
    for k, v in list(out.items()):
        if isinstance(v, datetime):
            out[k] = v.isoformat()
    return out


def clean_user_doc(doc: dict) -> dict:
    out = dict(doc or {})
    out.pop("_id", None)
    out.pop("password_hash", None)
    return out


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


OWNER_ROLES = {"super_admin", "owner"}
ADMINISH_ROLES = {"super_admin", "owner", "admin", "manager"}


def _is_owner_user(user: User) -> bool:
    return user.role in OWNER_ROLES


def _manager_permissions(user: User) -> Dict[str, bool]:
    try:
        base = ManagerPermissions().model_dump()
    except Exception:
        base = {}
    supplied = getattr(user, "manager_permissions", None) or {}
    base.update({k: bool(v) for k, v in supplied.items()})
    return base


def _require_adminish_user(user: User) -> None:
    if user.role not in ADMINISH_ROLES:
        raise HTTPException(status_code=403, detail="Requires owner, admin or manager access")


def _require_manager_permission(user: User, permission: str) -> None:
    if _is_owner_user(user) or user.role == "admin":
        return
    if user.role != "manager":
        raise HTTPException(status_code=403, detail="Requires manager access")
    if not _manager_permissions(user).get(permission):
        raise HTTPException(status_code=403, detail=f"Manager permission required: {permission}")




def _require_owner_user(user: User) -> None:
    if not _is_owner_user(user):
        raise HTTPException(status_code=403, detail="Owner access required")


def _require_admin_or_manager_permission(user: User, permission: str) -> None:
    _require_manager_permission(user, permission)


def _require_adminish_or_owner(user: User) -> None:
    _require_adminish_user(user)

DEFAULT_PLATFORM_COMMISSION_RATE = 0.15


def _coerce_commission_rate(value: Any, fallback: float = DEFAULT_PLATFORM_COMMISSION_RATE) -> float:
    if value is None or value == "":
        return float(fallback)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(fallback)
    if number > 1:
        number = number / 100
    return max(0.0, min(number, 1.0))


def _commission_percent_to_rate(value: Any, *, strict: bool = True) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError):
        if strict:
            raise HTTPException(status_code=400, detail="Platform commission percent must be a number")
        return None
    if percent < 0 or percent > 100:
        if strict:
            raise HTTPException(status_code=400, detail="Platform commission percent must be between 0 and 100")
        percent = max(0.0, min(percent, 100.0))
    return percent / 100


async def _default_platform_commission_rate(db) -> float:
    doc = await db.settings.find_one({"id": "platform"}, {"_id": 0, "default_commission_rate": 1})
    return _coerce_commission_rate((doc or {}).get("default_commission_rate"), DEFAULT_PLATFORM_COMMISSION_RATE)


def _creator_platform_commission_rate(creator: Optional[dict], default_rate: float = DEFAULT_PLATFORM_COMMISSION_RATE) -> float:
    creator = creator or {}
    percent_rate = _commission_percent_to_rate(creator.get("platform_commission_rate_percent"), strict=False)
    if percent_rate is not None:
        return percent_rate
    if creator.get("commission_rate") is not None:
        return _coerce_commission_rate(creator.get("commission_rate"), default_rate)
    return _coerce_commission_rate(default_rate, DEFAULT_PLATFORM_COMMISSION_RATE)


def _creator_platform_commission_source(creator: Optional[dict], default_rate: float = DEFAULT_PLATFORM_COMMISSION_RATE) -> str:
    creator = creator or {}
    if creator.get("platform_commission_rate_percent") is not None:
        return creator.get("platform_commission_source") or "creator_override"
    if creator.get("commission_rate") is not None:
        rate = _coerce_commission_rate(creator.get("commission_rate"), default_rate)
        return "creator_override" if abs(rate - _coerce_commission_rate(default_rate)) >= 0.0001 else "default"
    return "default"


def _normalize_platform_commission_source(value: Any, *, has_custom_rate: bool = False) -> str:
    source = str(value or "").strip()
    if source in {"default", "creator_override", "monthly_package"}:
        return source
    return "creator_override" if has_custom_rate else "default"

def _normalize_manager_permissions(value: Optional[Dict[str, bool]]) -> Dict[str, bool]:
    base = ManagerPermissions().model_dump()
    if value:
        for key in base:
            if key in value:
                base[key] = bool(value[key])
    return base


def _clean_admin_user(doc: Optional[dict]) -> dict:
    out = clean_user_doc(doc or {})

    # FandomForge compatibility:
    # Older MerchForge/OrderHub data used role="band".
    # The current FandomForge User model expects role="creator".
    # Normalize this at response level so legacy records do not crash admin user lists.
    if out.get("role") == "band":
        out["role"] = "creator"

    if out.get("role") == "manager":
        out["manager_permissions"] = _normalize_manager_permissions(out.get("manager_permissions") or {})
    else:
        out.setdefault("manager_permissions", {})
    return out



# =============================================================================
# PLATFORM MODULE / PACKAGE HELPERS
# =============================================================================


THEME_PALETTE_KEYS = [
    "background_color", "page_text_color", "surface_background_color", "surface_text_color",
    "card_background_color", "card_text_color", "card_border_color", "muted_text_color",
    "input_background_color", "input_text_color", "input_border_color",
    "header_background_color", "header_text_color",
    "button_primary_background_color", "button_primary_text_color", "button_primary_border_color",
    "button_alternate_background_color", "button_alternate_text_color", "button_alternate_border_color",
    "button_secondary_border_color",
]


def _normalize_platform_doc(doc: Optional[dict]) -> dict:
    defaults = PlatformSettings().model_dump()
    base = dict(defaults)
    current = dict(doc or {})
    if current:
        base.update(current)

    configured_palettes = current.get("theme_palettes")
    default_palettes = defaults.get("theme_palettes") or {}
    if isinstance(configured_palettes, dict):
        base["theme_palettes"] = {
            "light": {**(default_palettes.get("light") or {}), **(configured_palettes.get("light") or {})},
            "dark": {**(default_palettes.get("dark") or {}), **(configured_palettes.get("dark") or {})},
        }
    else:
        legacy_dark = dict(default_palettes.get("dark") or {})
        for key in THEME_PALETTE_KEYS:
            value = current.get(key)
            if value not in (None, ""):
                legacy_dark[key] = value
        base["theme_palettes"] = {
            "light": dict(default_palettes.get("light") or {}),
            "dark": legacy_dark,
        }

    if base.get("storefront_theme_mode") not in {"light", "dark", "system"}:
        base["storefront_theme_mode"] = "light"
    if base.get("admin_theme_mode") not in {"light", "dark", "system"}:
        base["admin_theme_mode"] = "dark"
    base["modules"] = normalize_modules(base.get("modules"))
    if base.get("package_key") not in package_keys():
        base["package_key"] = "full_marketplace"
    return base


async def _get_platform_settings_doc(db) -> dict:
    doc = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    normalized = _normalize_platform_doc(doc)
    if not doc:
        await db.settings.insert_one(normalized)
    elif normalized.get("modules") != doc.get("modules") or normalized.get("package_key") != doc.get("package_key"):
        await db.settings.update_one(
            {"id": "platform"},
            {"$set": {"modules": normalized.get("modules"), "package_key": normalized.get("package_key")}},
            upsert=True,
        )
    return normalized


def _module_enabled(settings: dict, module_key: str) -> bool:
    modules = normalize_modules((settings or {}).get("modules"))
    return bool(modules.get(module_key, False))


async def _require_module(db, module_key: str, label: str = "This module") -> dict:
    settings = await _get_platform_settings_doc(db)
    if not _module_enabled(settings, module_key):
        raise HTTPException(status_code=403, detail=f"{label} is disabled for this platform package")
    return settings


# =============================================================================
# PUBLIC PLATFORM / INSTANCE CONFIG + SIGNUP ONBOARDING
# =============================================================================

public_router = APIRouter(prefix="/public")


@public_router.get("/product-types", response_model=List[ProductType])
async def public_product_types(
    request: Request,
    status: str = "active",
    category: Optional[str] = None,
):
    db = request.app.state.db
    q: Dict[str, Any] = {}
    if status and status != "all":
        q["status"] = status
    if category:
        q["category"] = category

    docs = await db.product_types.find(q, {"_id": 0}).sort("name", 1).to_list(500)
    return [ProductType(**doc) for doc in docs]

DEFAULT_HOMEPAGE_SETTINGS = {
    "hero_title": "Launch official merch stores without the production admin",
    "hero_subtitle": "Give creators, clubs and communities a clean storefront, simple checkout and reliable fulfilment workflow.",
    "buyer_cta_label": "Shop Merch",
    "buyer_cta_url": "/shop",
    "creator_cta_label": "Start Selling",
    "creator_cta_url": "/register/creator",
    "printer_cta_label": "Apply as Printer",
    "printer_cta_url": "/register/printer",
    "featured_title": "Featured Products",
    "creators_title": "Creator Stores",
}

DEFAULT_HOMEPAGE_SECTIONS = [
    {
        "id": "hero-main",
        "type": "hero",
        "enabled": True,
        "sort_order": 10,
        "eyebrow": "Merch platform",
        "title": "Launch official merch stores without the production admin",
        "subtitle": "A managed storefront, checkout, artwork and fulfilment system for creators, clubs, events and communities.",
        "body_html": "<p>Sell approved products, route orders to production and keep customers updated from checkout to dispatch.</p>",
        "button_label": "Shop merch",
        "button_url": "/shop",
        "secondary_button_label": "Start selling",
        "secondary_button_url": "/register/creator",
        "image_url": "",
        "settings": {},
    },
    {
        "id": "how-it-works",
        "type": "how_it_works",
        "enabled": True,
        "sort_order": 20,
        "eyebrow": "How it works",
        "title": "From storefront to fulfilment",
        "subtitle": "The platform keeps product setup, artwork, orders and dispatch in one flow.",
        "body_html": "",
        "button_label": "",
        "button_url": "",
        "secondary_button_label": "",
        "secondary_button_url": "",
        "image_url": "",
        "settings": {
            "steps": [
                {"title": "Creators choose products", "text": "Approved templates keep sizes, colours, print areas and costs controlled."},
                {"title": "Buyers place orders", "text": "Checkout captures the selected variation, shipping method and payment status."},
                {"title": "Production gets the pack", "text": "Printers receive artwork, placement data, mockups and fulfilment notes."},
            ]
        },
    },
    {
        "id": "audience-cards",
        "type": "audience_cards",
        "enabled": True,
        "sort_order": 30,
        "eyebrow": "Built for every role",
        "title": "One platform for selling, fulfilment and tracking",
        "subtitle": "Show the right call-to-action based on the modules enabled for this instance.",
        "body_html": "",
        "button_label": "",
        "button_url": "",
        "secondary_button_label": "",
        "secondary_button_url": "",
        "image_url": "",
        "settings": {},
    },
    {
        "id": "featured-products",
        "type": "featured_products",
        "enabled": True,
        "sort_order": 40,
        "eyebrow": "Shop now",
        "title": "Featured Products",
        "subtitle": "Latest products from active creator stores.",
        "body_html": "",
        "button_label": "View all products",
        "button_url": "/shop",
        "secondary_button_label": "",
        "secondary_button_url": "",
        "image_url": "",
        "settings": {"limit": 8},
    },
]

DEFAULT_SIGNUP_SETTINGS = {
    "creator_signup_enabled": True,
    "printer_signup_enabled": True,
    "require_creator_approval": False,
    "require_printer_approval": True,
    "default_creator_plan_id": "",
    "default_printer_plan_id": "",
    "allow_manual_billing": True,
    "allow_paystack_recurring_billing": True,
}

DEFAULT_POLICY_SETTINGS = {
    "terms_and_conditions": "Terms and conditions will be published here.",
    "privacy_policy": "Privacy policy will be published here.",
    "returns_policy": "Returns policy will be published here.",
    "shipping_policy": "Shipping policy will be published here.",
    "creator_terms": "Creator terms will be published here.",
    "printer_terms": "Printer terms will be published here.",
    "intellectual_property_policy": "Approved Intellectual Property Policy content is required before broad creator onboarding.",
    "prohibited_content_policy": "Approved Prohibited Content Policy content is required before broad creator onboarding.",
    "copyright_complaint_procedure": "Approved Copyright Complaint Procedure content is required before broad creator onboarding.",
    "payout_policy": "Approved Payout Policy content is required before creator earnings and payout promises are published.",
    "store_suspension_termination_policy": "Approved Store Suspension and Termination Policy content is required before broad creator onboarding.",
}

PUBLIC_POLICY_KEYS = set(DEFAULT_POLICY_SETTINGS.keys())


def _deep_merge(default: dict, current: Optional[dict]) -> dict:
    merged = dict(default or {})
    for key, value in (current or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _public_platform_payload(settings: dict) -> dict:
    settings = _normalize_platform_doc(settings or {})
    modules = normalize_modules(settings.get("modules") or {})
    homepage = _deep_merge(DEFAULT_HOMEPAGE_SETTINGS, settings.get("homepage") or {})
    raw_sections = settings.get("homepage_sections")
    homepage_sections = raw_sections if isinstance(raw_sections, list) and raw_sections else DEFAULT_HOMEPAGE_SECTIONS
    homepage_sections = sorted([section for section in homepage_sections if isinstance(section, dict)], key=lambda s: int(s.get("sort_order") or 0))
    signup = _deep_merge(DEFAULT_SIGNUP_SETTINGS, settings.get("signup") or {})
    policies = _deep_merge(DEFAULT_POLICY_SETTINGS, settings.get("policies") or {})

    if not modules.get("creators_enabled", True):
        signup["creator_signup_enabled"] = False
    if not modules.get("printers_enabled", True) or not modules.get("printer_marketplace_enabled", True) or modules.get("sole_printer_mode", False):
        signup["printer_signup_enabled"] = False

    return {
        "platform_name": settings.get("platform_name") or "FandomForge",
        "platform_tagline": settings.get("platform_tagline") or "Merch made simple",
        "currency": settings.get("currency") or "ZAR",
        "package_key": settings.get("package_key") or "full_marketplace",
        "modules": modules,
        "support_email": settings.get("support_email") or "",
        "support_phone": settings.get("support_phone") or "",
        "support_whatsapp": settings.get("support_whatsapp") or "",
        "logo_url": settings.get("logo_url") or "",
        "favicon_url": settings.get("favicon_url") or "",
        "primary_color": settings.get("primary_color") or "#FF3B30",
        "accent_color": settings.get("accent_color") or "#FF7A1A",
        "storefront_theme_mode": settings.get("storefront_theme_mode") or "light",
        "admin_theme_mode": settings.get("admin_theme_mode") or "dark",
        "allow_theme_toggle": bool(settings.get("allow_theme_toggle", False)),
        "theme_palettes": settings.get("theme_palettes") or PlatformSettings().model_dump().get("theme_palettes"),
        "theme_mode": settings.get("theme_mode") or "dark",
        "background_color": settings.get("background_color") or "#0A0A0A",
        "page_text_color": settings.get("page_text_color") or "",
        "surface_background_color": settings.get("surface_background_color") or "",
        "surface_text_color": settings.get("surface_text_color") or "",
        "card_background_color": settings.get("card_background_color") or "",
        "card_text_color": settings.get("card_text_color") or "",
        "card_border_color": settings.get("card_border_color") or "",
        "muted_text_color": settings.get("muted_text_color") or "",
        "input_background_color": settings.get("input_background_color") or "",
        "input_text_color": settings.get("input_text_color") or "",
        "input_border_color": settings.get("input_border_color") or "",
        "header_background_color": settings.get("header_background_color") or "#0A0A0A",
        "header_text_color": settings.get("header_text_color") or "#FFFFFF",
        "button_primary_background_color": settings.get("button_primary_background_color") or settings.get("primary_color") or "#FF3B30",
        "button_primary_text_color": settings.get("button_primary_text_color") or "#FFFFFF",
        "button_primary_border_color": settings.get("button_primary_border_color") or "",
        "button_alternate_background_color": settings.get("button_alternate_background_color") or "#FFFFFF",
        "button_alternate_text_color": settings.get("button_alternate_text_color") or "#000000",
        "button_alternate_border_color": settings.get("button_alternate_border_color") or "",
        "button_secondary_border_color": settings.get("button_secondary_border_color") or "",
        "country": settings.get("country") or "ZA",
        "timezone": settings.get("timezone") or "Africa/Johannesburg",
        "business_name": settings.get("business_name") or "",
        "business_registration": settings.get("business_registration") or "",
        "public_contact_email": settings.get("public_contact_email") or settings.get("support_email") or "",
        "public_contact_phone": settings.get("public_contact_phone") or settings.get("support_phone") or "",
        "homepage": homepage,
        "homepage_sections": homepage_sections,
        "signup": signup,
        "policies": policies,
    }


def _public_plan_payload(plan: dict) -> dict:
    return {
        "id": plan.get("id"),
        "name": plan.get("name"),
        "audience": plan.get("audience"),
        "description": plan.get("description") or "",
        "monthly_price": float(plan.get("monthly_price") or 0),
        "billing_cycle": plan.get("billing_cycle") or "monthly",
        "trial_days": int(plan.get("trial_days") or 0),
        "features": plan.get("features") or [],
        "limits": plan.get("limits") or {},
        "allow_product_publishing": bool(plan.get("allow_product_publishing", True)),
        "allow_job_assignment": bool(plan.get("allow_job_assignment", True)),
        "storefront_visible": bool(plan.get("storefront_visible", True)),
        "checkout_enabled": bool(plan.get("checkout_enabled", True)),
    }


class InstanceSettingsUpdate(BaseModel):
    platform_name: Optional[str] = None
    platform_tagline: Optional[str] = None
    logo_url: Optional[str] = None
    favicon_url: Optional[str] = None
    primary_color: Optional[str] = None
    accent_color: Optional[str] = None
    storefront_theme_mode: Optional[Literal["light", "dark", "system"]] = None
    admin_theme_mode: Optional[Literal["light", "dark", "system"]] = None
    allow_theme_toggle: Optional[bool] = None
    theme_palettes: Optional[Dict[str, Dict[str, str]]] = None
    theme_mode: Optional[str] = None
    background_color: Optional[str] = None
    page_text_color: Optional[str] = None
    surface_background_color: Optional[str] = None
    surface_text_color: Optional[str] = None
    card_background_color: Optional[str] = None
    card_text_color: Optional[str] = None
    card_border_color: Optional[str] = None
    muted_text_color: Optional[str] = None
    input_background_color: Optional[str] = None
    input_text_color: Optional[str] = None
    input_border_color: Optional[str] = None
    header_background_color: Optional[str] = None
    header_text_color: Optional[str] = None
    button_primary_background_color: Optional[str] = None
    button_primary_text_color: Optional[str] = None
    button_primary_border_color: Optional[str] = None
    button_alternate_background_color: Optional[str] = None
    button_alternate_text_color: Optional[str] = None
    button_alternate_border_color: Optional[str] = None
    button_secondary_border_color: Optional[str] = None
    support_email: Optional[str] = None
    support_phone: Optional[str] = None
    support_whatsapp: Optional[str] = None
    business_name: Optional[str] = None
    business_registration: Optional[str] = None
    public_contact_email: Optional[str] = None
    public_contact_phone: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    homepage: Optional[Dict[str, Any]] = None
    homepage_sections: Optional[List[Dict[str, Any]]] = None
    signup: Optional[Dict[str, Any]] = None
    policies: Optional[Dict[str, Any]] = None


class SignupUserPayload(BaseModel):
    name: str
    email: str
    phone: Optional[str] = ""
    password: str


class CreatorSignupPayload(BaseModel):
    user: SignupUserPayload
    creator_name: str
    slug: Optional[str] = None
    category: Optional[str] = ""
    bio: Optional[str] = ""
    logo_url: Optional[str] = ""
    contact_email: Optional[str] = ""
    contact_phone: Optional[str] = ""
    socials: Dict[str, str] = Field(default_factory=dict)
    plan_id: Optional[str] = None
    billing_method: Optional[str] = "auto"
    callback_url: Optional[str] = None


class PrinterSignupPayload(BaseModel):
    user: SignupUserPayload
    business_name: str
    trading_name: Optional[str] = ""
    contact_person: Optional[str] = ""
    contact_email: Optional[str] = ""
    phone: Optional[str] = ""
    whatsapp: Optional[str] = ""
    address: Optional[str] = ""
    city: Optional[str] = ""
    province: Optional[str] = ""
    postal_code: Optional[str] = ""
    capabilities: List[str] = Field(default_factory=list)
    print_methods: List[str] = Field(default_factory=list)
    area_tags: List[str] = Field(default_factory=list)
    capability_matrix: List[Dict[str, Any]] = Field(default_factory=list)
    turnaround_time: Optional[str] = ""
    collection_delivery: Optional[str] = ""
    vat_registered: bool = False
    plan_id: Optional[str] = None
    billing_method: Optional[str] = "auto"
    callback_url: Optional[str] = None


async def _find_signup_plan(db, audience: str, plan_id: Optional[str], fallback_plan_id: Optional[str] = None) -> Optional[dict]:
    query_audience = {"$in": [audience, "both"]}
    if plan_id:
        plan = await db.subscription_plans.find_one({"id": plan_id, "status": "active", "audience": query_audience}, {"_id": 0})
        if not plan:
            raise HTTPException(status_code=400, detail="Selected subscription plan is not available")
        return plan
    if fallback_plan_id:
        plan = await db.subscription_plans.find_one({"id": fallback_plan_id, "status": "active", "audience": query_audience}, {"_id": 0})
        if plan:
            return plan
    return await db.subscription_plans.find_one({"status": "active", "audience": query_audience}, {"_id": 0}, sort=[("sort_order", 1), ("monthly_price", 1)])


async def _create_signup_subscription(db, owner_type: str, owner_id: str, plan: Optional[dict], require_approval: bool) -> dict:
    status = "manual" if require_approval else "active"
    payment_method = "manual"
    monthly_fee = 0
    billing_cycle = "monthly"
    trial_ends_at = None
    next_billing_date = None
    access = _subscription_access_from_status(status, owner_type)

    if plan:
        monthly_fee = float(plan.get("monthly_price") or 0)
        billing_cycle = plan.get("billing_cycle") or "monthly"
        if int(plan.get("trial_days") or 0) > 0:
            status = "trial"
            trial_ends_at = utcnow() + timedelta(days=int(plan.get("trial_days") or 0))
            next_billing_date = trial_ends_at
        elif monthly_fee <= 0 and not require_approval:
            status = "free"
            payment_method = "free"
        elif require_approval:
            status = "manual"
        else:
            status = "active"
        access = {
            "can_publish_products": bool(plan.get("allow_product_publishing", True)),
            "can_receive_jobs": bool(plan.get("allow_job_assignment", True)),
            "storefront_visible": bool(plan.get("storefront_visible", True)),
            "checkout_enabled": bool(plan.get("checkout_enabled", True)),
        }
    sub = AccountSubscription(
        owner_type=owner_type,
        owner_id=owner_id,
        plan_id=plan.get("id") if plan else None,
        status=status,
        payment_method=payment_method,
        monthly_fee=monthly_fee,
        billing_cycle=billing_cycle,
        trial_ends_at=trial_ends_at,
        next_billing_date=next_billing_date,
        max_products=(plan.get("limits") or {}).get("max_products") if plan else None,
        max_jobs_per_month=(plan.get("limits") or {}).get("max_jobs_per_month") if plan else None,
        **access,
    )
    await db.account_subscriptions.insert_one(iso_dates(sub.model_dump()))
    return sub.model_dump()


async def _signup_paystack_checkout(db, request: Request, subscription: dict, plan: dict, email: str, callback_url: Optional[str] = None) -> Optional[str]:
    if not plan or float(plan.get("monthly_price") or 0) <= 0:
        return None
    billing = await _get_subscription_billing_settings(db, masked=False)
    if not billing.get("enabled"):
        return None
    plan = await _ensure_subscription_plan_synced_with_paystack(db, plan)
    reference = f"SUB-{new_reference()}"
    amount = _paystack_amount(subscription.get("monthly_fee") or plan.get("monthly_price") or 0)
    init_payload = {
        "email": email,
        "amount": amount,
        "currency": billing.get("currency") or "ZAR",
        "reference": reference,
        "plan": plan.get("paystack_plan_code"),
        "channels": ["card"],
        "callback_url": callback_url or _paystack_subscription_callback_url(request, subscription.get("id")),
        "metadata": {"kind": "subscription", "subscription_id": subscription.get("id"), "owner_type": subscription.get("owner_type"), "owner_id": subscription.get("owner_id"), "plan_id": plan.get("id")},
    }
    res = await _paystack_subscription_request(db, "POST", "/transaction/initialize", init_payload)
    authorization_url = (res.get("data") or {}).get("authorization_url")
    if not authorization_url:
        raise HTTPException(status_code=400, detail="Paystack did not return a checkout URL")
    payment = Payment(subscription_id=subscription.get("id"), amount=float(amount) / 100, provider="paystack", provider_reference=reference, status="requires_action", kind="subscription")
    await db.payments.insert_one(iso_dates(payment.model_dump()))
    await db.account_subscriptions.update_one(
        {"id": subscription.get("id")},
        {
            "$set": iso_dates({
                "payment_method": "paystack",
                "last_payment_status": "pending_authorization",
                "paystack_plan_code": plan.get("paystack_plan_code"),
                "paystack_plan_name": plan.get("name"),
                "paystack_checkout_url": authorization_url,
                "paystack_reference": reference,
                "paystack_synced_at": utcnow(),
                "updated_at": utcnow(),
            })
        },
    )
    return authorization_url


@public_router.get("/platform")
async def public_platform_config(request: Request):
    return _public_platform_payload(await _get_platform_settings_doc(request.app.state.db))


@public_router.get("/subscription-plans")
async def public_subscription_plans(request: Request, audience: str = "creator"):
    db = request.app.state.db
    if audience not in {"creator", "printer"}:
        raise HTTPException(status_code=400, detail="Audience must be creator or printer")
    settings = await _get_platform_settings_doc(db)
    modules = normalize_modules(settings.get("modules") or {})
    if audience == "creator" and not modules.get("creator_subscriptions_enabled", True):
        return []
    if audience == "printer" and (not modules.get("printer_subscriptions_enabled", True) or modules.get("sole_printer_mode", False)):
        return []
    docs = await db.subscription_plans.find({"status": "active", "audience": {"$in": [audience, "both"]}}, {"_id": 0}).sort("sort_order", 1).to_list(100)
    return [_public_plan_payload(d) for d in docs]


class PublicContactPayload(BaseModel):
    name: str
    email: str
    phone: Optional[str] = ""
    topic: Optional[str] = "General enquiry"
    message: str


@public_router.post("/contact")
async def submit_public_contact(payload: PublicContactPayload, request: Request):
    name = (payload.name or "").strip()
    email = normalize_email(payload.email)
    phone = (payload.phone or "").strip()
    topic = (payload.topic or "General enquiry").strip()[:120]
    message = (payload.message or "").strip()

    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="A valid email address is required")
    if len(message) < 5:
        raise HTTPException(status_code=400, detail="Message is too short")

    now = utcnow()
    contact_id = uid()
    support_email = "info@theforgeza.co.za"

    contact_doc = {
        "id": contact_id,
        "source": "public_contact_form",
        "status": "new",
        "name": name,
        "email": email,
        "phone": phone,
        "topic": topic,
        "message": message,
        "created_at": now,
        "updated_at": now,
    }

    await request.app.state.db.contact_messages.insert_one(contact_doc)

    body = "\n".join([
        "New FandomForge website enquiry",
        "",
        f"Name: {name}",
        f"Email: {email}",
        f"Phone / WhatsApp: {phone or 'Not provided'}",
        f"Topic: {topic}",
        "",
        "Message:",
        message,
        "",
        f"Contact message ID: {contact_id}",
    ])

    email_doc = {
        "id": uid(),
        "status": "queued",
        "recipient_email": support_email,
        "subject": f"FandomForge contact form — {topic}",
        "body": body,
        "event_type": "public_contact_form",
        "related_id": contact_id,
        "created_at": now,
        "updated_at": now,
        "provider": "",
        "error": "",
    }

    await request.app.state.db.notification_emails.insert_one(email_doc)

    return {
        "ok": True,
        "message": "Thanks! Your message has been received.",
        "contact_id": contact_id,
    }


@public_router.get("/policies/{policy_key}")
async def public_policy(policy_key: str, request: Request):
    key = policy_key.replace("-", "_")
    if key not in PUBLIC_POLICY_KEYS:
        raise HTTPException(status_code=404, detail="Policy not found")
    payload = _public_platform_payload(await _get_platform_settings_doc(request.app.state.db))
    return {"key": key, "title": key.replace("_", " ").title(), "content": (payload.get("policies") or {}).get(key) or DEFAULT_POLICY_SETTINGS[key], "platform_name": payload.get("platform_name")}


@public_router.post("/signup/creator")
async def public_creator_signup(payload: CreatorSignupPayload, request: Request):
    db = request.app.state.db
    platform = _public_platform_payload(await _get_platform_settings_doc(db))
    modules = platform.get("modules") or {}
    signup = platform.get("signup") or {}
    if not modules.get("creators_enabled", True) or not signup.get("creator_signup_enabled", True):
        raise HTTPException(status_code=403, detail="Creator signup is currently disabled")

    email = normalize_email(payload.user.email)
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Email already registered. Please log in instead.")

    creator_name = (payload.creator_name or "").strip()
    if not creator_name:
        raise HTTPException(status_code=400, detail="Store name is required")

    slug = slugify(payload.slug or creator_name)
    if not slug:
        raise HTTPException(status_code=400, detail="Store URL could not be generated. Please adjust the store name.")
    if await db.creators.find_one({"slug": slug}):
        raise HTTPException(status_code=400, detail="That storefront URL is already taken")

    user = User(email=email, name=payload.user.name, role="creator", status="active")
    user_doc = user.model_dump()
    user_doc["created_at"] = user_doc["created_at"].isoformat()
    user_doc["phone"] = payload.user.phone or ""
    user_doc["password_hash"] = hash_password(payload.user.password)

    creator = Creator(
        name=creator_name,
        slug=slug,
        bio=payload.bio or "",
        logo_url=payload.logo_url or None,
        socials=payload.socials or {},
        user_id=user.id,
        status="pending" if signup.get("require_creator_approval") else "active",
        subscription_status="inactive",
    )
    band_doc = creator.model_dump()
    band_doc["created_at"] = band_doc["created_at"].isoformat()
    band_doc.update({
        "category": payload.category or "",
        "contact_email": payload.contact_email or email,
        "contact_phone": payload.contact_phone or payload.user.phone or "",
    })

    try:
        await db.users.insert_one(user_doc)
        await db.creators.insert_one(band_doc)
        await db.band_members.insert_one(iso_dates(BandUserMembership(band_id=creator.id, user_id=user.id, role="owner", is_primary_owner=True, status="active").model_dump()))
        plan = await _find_signup_plan(db, "creator", payload.plan_id, signup.get("default_creator_plan_id"))
        subscription = await _create_signup_subscription(db, "creator", creator.id, plan, bool(signup.get("require_creator_approval")))
    except Exception as e:
        await db.users.delete_one({"id": user.id})
        await db.creators.delete_one({"id": creator.id})
        await db.band_members.delete_many({"user_id": user.id})
        raise HTTPException(status_code=400, detail=f"User creation failed: {e}")

    checkout_url = None
    billing_error = None
    if plan and float(plan.get("monthly_price") or 0) > 0 and signup.get("allow_paystack_recurring_billing", True):
        try:
            checkout_url = await _signup_paystack_checkout(db, request, subscription, plan, email, payload.callback_url)
        except HTTPException as e:
            billing_error = str(e.detail)
        except Exception as e:
            billing_error = str(e)

        if billing_error:
            failed_access = _subscription_access_from_status("billing_setup_required", "creator")
            await db.account_subscriptions.update_one(
                {"id": subscription.get("id")},
                {"$set": iso_dates({
                    "status": "billing_setup_required",
                    "payment_method": "paystack",
                    "last_payment_status": "billing_setup_failed",
                    "billing_setup_error": billing_error,
                    "updated_at": utcnow(),
                    **failed_access,
                })},
            )
            subscription = await db.account_subscriptions.find_one({"id": subscription.get("id")}, {"_id": 0}) or subscription
            await _sync_owner_subscription_status(db, subscription)

    token = create_token(user.id, user.email, user.role)
    status = "requires_payment" if checkout_url else ("billing_setup_required" if billing_error else ("pending_approval" if creator.status == "pending" else "active"))
    response = {
        "status": status,
        "account_type": "creator",
        "access_token": token,
        "token_type": "bearer",
        "user": clean_user_doc(user_doc),
        "creator": {k: v for k, v in band_doc.items() if k != "_id"},
        "subscription": subscription,
        "checkout_url": checkout_url,
        "authorization_url": checkout_url,
        "redirect_to": checkout_url or "/creator",
    }
    if billing_error:
        response["billing_error"] = billing_error
    return response


@public_router.post("/signup/printer")
async def public_printer_signup(payload: PrinterSignupPayload, request: Request):
    db = request.app.state.db
    platform = _public_platform_payload(await _get_platform_settings_doc(db))
    modules = platform.get("modules") or {}
    signup = platform.get("signup") or {}
    if not modules.get("printers_enabled", True) or not modules.get("printer_marketplace_enabled", True) or modules.get("sole_printer_mode", False) or not signup.get("printer_signup_enabled", True):
        raise HTTPException(status_code=403, detail="Printer signup is currently disabled")

    email = normalize_email(payload.user.email)
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Email already registered. Please log in instead.")

    user = User(email=email, name=payload.user.name, role="printer", status="active")
    capability_data = _normalise_printer_capability_fields({
        "capabilities": payload.capabilities,
        "print_methods": payload.print_methods,
        "area_tags": payload.area_tags,
        "capability_matrix": payload.capability_matrix,
        "turnaround_time": payload.turnaround_time,
    })
    user_doc = user.model_dump()
    user_doc["created_at"] = user_doc["created_at"].isoformat()
    user_doc["phone"] = payload.user.phone or ""
    user_doc["password_hash"] = hash_password(payload.user.password)

    printer = Printer(
        company_name=payload.trading_name or payload.business_name,
        contact_email=payload.contact_email or email,
        phone=payload.phone or payload.user.phone or "",
        location=", ".join([x for x in [payload.city, payload.province] if x]),
        capabilities=capability_data["capabilities"],
        print_methods=capability_data["print_methods"],
        area_tags=capability_data["area_tags"],
        capability_matrix=capability_data["capability_matrix"],
        user_id=user.id,
        status="pending" if signup.get("require_printer_approval", True) else "active",
    )
    printer_doc = printer.model_dump()
    printer_doc["created_at"] = printer_doc["created_at"].isoformat()
    printer_doc.update({
        "business_name": payload.business_name,
        "trading_name": payload.trading_name or payload.business_name,
        "contact_person": payload.contact_person or payload.user.name,
        "whatsapp": payload.whatsapp or payload.user.phone or "",
        "address": payload.address or "",
        "city": payload.city or "",
        "province": payload.province or "",
        "postal_code": payload.postal_code or "",
        "print_methods": capability_data["print_methods"],
        "area_tags": capability_data["area_tags"],
        "capability_matrix": capability_data["capability_matrix"],
        "turnaround_time": payload.turnaround_time or "",
        "collection_delivery": "BobGo and Pudo account required",
        "vat_registered": bool(payload.vat_registered),
    })

    try:
        await db.users.insert_one(user_doc)
        await db.printers.insert_one(printer_doc)
        await db.printer_members.insert_one(iso_dates(PrinterUserMembership(printer_id=printer.id, user_id=user.id, role="owner", is_primary_owner=True, status="active").model_dump()))
        plan = await _find_signup_plan(db, "printer", payload.plan_id, signup.get("default_printer_plan_id"))
        subscription = await _create_signup_subscription(db, "printer", printer.id, plan, bool(signup.get("require_printer_approval", True)))
    except Exception as e:
        await db.users.delete_one({"id": user.id})
        await db.printers.delete_one({"id": printer.id})
        await db.printer_members.delete_many({"user_id": user.id})
        raise HTTPException(status_code=400, detail=f"User creation failed: {e}")

    checkout_url = None
    billing_error = None
    if plan and float(plan.get("monthly_price") or 0) > 0 and signup.get("allow_paystack_recurring_billing", True):
        try:
            checkout_url = await _signup_paystack_checkout(db, request, subscription, plan, email, payload.callback_url)
        except HTTPException as e:
            billing_error = str(e.detail)
        except Exception as e:
            billing_error = str(e)

        if billing_error:
            failed_access = _subscription_access_from_status("billing_setup_required", "printer")
            await db.account_subscriptions.update_one(
                {"id": subscription.get("id")},
                {"$set": iso_dates({
                    "status": "billing_setup_required",
                    "payment_method": "paystack",
                    "last_payment_status": "billing_setup_failed",
                    "billing_setup_error": billing_error,
                    "updated_at": utcnow(),
                    **failed_access,
                })},
            )
            subscription = await db.account_subscriptions.find_one({"id": subscription.get("id")}, {"_id": 0}) or subscription
            await _sync_owner_subscription_status(db, subscription)

    token = create_token(user.id, user.email, user.role)
    status = "requires_payment" if checkout_url else ("billing_setup_required" if billing_error else ("pending_approval" if printer.status == "pending" else "active"))
    response = {
        "status": status,
        "account_type": "printer",
        "access_token": token,
        "token_type": "bearer",
        "user": clean_user_doc(user_doc),
        "printer": {k: v for k, v in printer_doc.items() if k != "_id"},
        "subscription": subscription,
        "checkout_url": checkout_url,
        "authorization_url": checkout_url,
        "redirect_to": checkout_url or "/printer",
    }
    if billing_error:
        response["billing_error"] = billing_error
    return response



def _event_dt(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def order_event_doc(event: OrderEvent) -> dict:
    data = event.model_dump()
    data["created_at"] = _event_dt(data.get("created_at"))
    return data


def notification_doc(notification: Notification) -> dict:
    data = notification.model_dump()
    data["created_at"] = _event_dt(data.get("created_at"))
    data["read_at"] = _event_dt(data.get("read_at"))
    return data


def notification_email_doc(email: NotificationEmail) -> dict:
    data = email.model_dump()
    data["created_at"] = _event_dt(data.get("created_at"))
    data["sent_at"] = _event_dt(data.get("sent_at"))
    return data



def public_base_url(request: Optional[Request] = None) -> str:
    """Return the public site origin used for customer-facing links."""
    if request is None:
        return (os.environ.get("PUBLIC_APP_URL") or os.environ.get("FRONTEND_URL") or "https://www.fandomforge.co.za").rstrip("/")
    base = str(request.base_url).rstrip("/")
    if base.endswith("/api"):
        base = base[:-4]
    return base


def tracking_url_for_order(request: Optional[Request], order: dict) -> str:
    token = order.get("tracking_token") or ""
    if not token:
        return ""
    return f"{public_base_url(request)}/order-tracking/{token}"


async def ensure_order_tracking_token(db, order: dict) -> dict:
    """Backfill a public tracking token for older orders created before Sprint 8."""
    if order.get("tracking_token"):
        return order

    token = uid()
    await db.orders.update_one({"id": order["id"]}, {"$set": {"tracking_token": token}})
    updated = dict(order)
    updated["tracking_token"] = token
    return updated


def customer_order_status_label(status: str) -> str:
    return {
        "pending_payment": "Awaiting payment",
        "payment_overdue": "Payment overdue",
        "paid": "Order received",
        "awaiting_artwork_review": "Preparing artwork",
        "sent_to_printer": "Sent to production",
        "in_production": "Being made",
        "ready_for_dispatch": "Ready for dispatch",
        "shipped": "On the way",
        "completed": "Completed",
        "cancelled": "Cancelled",
        "refunded": "Refunded",
    }.get(status or "", (status or "Order received").replace("_", " ").title())


def customer_item_status_label(status: str) -> str:
    return {
        "pending": "Waiting for production",
        "accepted": "Accepted by printer",
        "in_production": "Being made",
        "ready": "Ready for dispatch",
        "shipped": "Shipped",
        "delivered": "Delivered",
    }.get(status or "", (status or "Pending").replace("_", " ").title())


def customer_order_timeline(order: dict) -> List[dict]:
    status = order.get("status") or "pending_payment"
    status_order = [
        "pending_payment",
        "paid",
        "sent_to_printer",
        "in_production",
        "ready_for_dispatch",
        "shipped",
        "completed",
    ]
    current_index = status_order.index(status) if status in status_order else 1
    if status in ("cancelled", "refunded"):
        current_index = -1

    steps = [
        {"key": "pending_payment", "label": "Order placed", "description": "We received your order details."},
        {"key": "paid", "label": "Payment received", "description": "Your order is confirmed."},
        {"key": "sent_to_printer", "label": "Sent to production", "description": "The production team has the artwork and product details."},
        {"key": "in_production", "label": "Being made", "description": "Your item is currently in production."},
        {"key": "ready_for_dispatch", "label": "Ready for dispatch", "description": "Your order is being prepared for collection/courier."},
        {"key": "shipped", "label": "On the way", "description": "Your order has been dispatched."},
        {"key": "completed", "label": "Completed", "description": "Your order has been completed."},
    ]

    for idx, step in enumerate(steps):
        step["complete"] = current_index >= idx
        step["current"] = current_index == idx

    if status in ("cancelled", "refunded"):
        steps.append({
            "key": status,
            "label": customer_order_status_label(status),
            "description": "This order is no longer active.",
            "complete": True,
            "current": True,
        })

    return steps


def order_item_customer_image(item: dict) -> str:
    design = ((item.get("customization") or {}).get("design_json") or {})
    snapshot = item.get("production_snapshot") or {}
    return (
        (item.get("customization") or {}).get("preview_image")
        or item.get("mockup_url")
        or item.get("mockup_image_url")
        or item.get("primary_mockup_image_url")
        or snapshot.get("mockup_image_url")
        or snapshot.get("primary_mockup_image_url")
        or ((snapshot.get("artwork") or {}).get("mockup_image_url"))
        or ((design.get("mockup_images") or [""])[0] if isinstance(design.get("mockup_images"), list) and design.get("mockup_images") else "")
        or ((item.get("mockup_images") or [""])[0] if isinstance(item.get("mockup_images"), list) and item.get("mockup_images") else "")
        or ""
    )


def order_item_customer_variation_label(item: dict) -> str:
    design = ((item.get("customization") or {}).get("design_json") or {})
    if design.get("variation_label"):
        return design["variation_label"]
    snapshot = item.get("production_snapshot") or {}
    variation = snapshot.get("variation") or {}
    if variation.get("label"):
        return variation["label"]
    attrs = variation.get("attributes") or design.get("attribute_values") or item.get("attribute_values") or {}
    attr_label = " / ".join([f"{k}: {v}" for k, v in attrs.items() if str(v).strip()])
    if attr_label:
        return attr_label
    return " / ".join([part for part in [item.get("size"), item.get("color")] if part]) or "Selected variation"


def customer_order_payload(order: dict, request: Request) -> dict:
    tracking_numbers = [item.get("tracking_number") for item in order.get("items", []) if item.get("tracking_number")]
    return {
        "order_number": order.get("order_number"),
        "tracking_token": order.get("tracking_token"),
        "tracking_url": tracking_url_for_order(request, order),
        "buyer_email": order.get("buyer_email"),
        "status": order.get("status"),
        "status_label": customer_order_status_label(order.get("status")),
        "payment_status": order.get("payment_status"),
        "payment_provider": order.get("payment_provider"),
        "created_at": order.get("created_at"),
        "updated_at": order.get("updated_at"),
        "total": order.get("total"),
        "subtotal": order.get("subtotal"),
        "shipping_address": {
            "full_name": (order.get("shipping_address") or {}).get("full_name"),
            "city": (order.get("shipping_address") or {}).get("city"),
            "province": (order.get("shipping_address") or {}).get("state"),
            "country": (order.get("shipping_address") or {}).get("country"),
        },
        "shipping_total": order.get("shipping_total", 0),
        "shipping_method_key": order.get("shipping_method_key"),
        "shipping_method_name": order.get("shipping_method_name"),
        "shipping_method_type": order.get("shipping_method_type"),
        "courier_name": order.get("courier_name"),
        "tracking_number": order.get("tracking_number"),
        "tracking_url": order.get("tracking_url"),
        "waybill_number": order.get("waybill_number"),
        "tracking_numbers": tracking_numbers,
        "timeline": customer_order_timeline(order),
        "items": [
            {
                "id": item.get("id"),
                "product_title": item.get("product_title"),
                "variation_id": item.get("variation_id"),
                "variation_label": order_item_customer_variation_label(item),
                "quantity": item.get("quantity"),
                "unit_price": item.get("unit_price"),
                "line_total": round(float(item.get("unit_price") or 0) * int(item.get("quantity") or 0), 2),
                "mockup_url": order_item_customer_image(item),
                "production_status": item.get("production_status"),
                "production_status_label": customer_item_status_label(item.get("production_status")),
                "tracking_number": item.get("tracking_number"),
                "courier_name": item.get("courier_name") or order.get("courier_name"),
                "tracking_url": item.get("tracking_url") or order.get("tracking_url"),
                "waybill_number": item.get("waybill_number") or order.get("waybill_number"),
            }
            for item in order.get("items", [])
        ],
    }


async def queue_customer_order_email(db, *, order: dict, subject: str, body: str, html_body: str = "") -> None:
    try:
        email_address = order.get("buyer_email")
        if not email_address:
            return
        email = NotificationEmail(
            notification_id=None,
            recipient_user_id=order.get("buyer_id"),
            recipient_email=email_address,
            subject=subject,
            body=body,
            status="queued",
            created_at=utcnow(),
        )
        email_doc = notification_email_doc(email)
        if html_body:
            email_doc["html_body"] = html_body
        await db.notification_emails.insert_one(email_doc)
    except Exception:
        logging.getLogger("fandomforge.customer_emails").exception("Failed to queue customer email")


def notification_type_for_event(kind: str) -> str:
    if kind in ("artwork_reviewed",):
        return "artwork"
    if kind in ("order_created", "manual_order_created", "order_status_changed"):
        return "order"
    if kind in ("production_status_changed", "printer_assigned", "tracking_updated"):
        return "production"
    if kind in ("payment_updated",):
        return "payment"
    if kind in ("internal_note",):
        return "note"
    return "system"


def notification_link_for_role(role: str, event: OrderEvent) -> str:
    order_id = event.order_id
    if event.kind == "artwork_reviewed" or (event.metadata or {}).get("link_kind") == "artwork_review":
        if role in ("admin", "super_admin"):
            return "/admin/artwork-review"
        if role in ("creator", "creator"):
            return f"/creator/products/{event.product_id}" if event.product_id else "/creator/products"
    if order_id:
        if role in ("admin", "super_admin"):
            return f"/admin/orders/{order_id}"
        if role in ("creator", "creator"):
            return f"/creator/orders/{order_id}"
        if role == "printer":
            return f"/printer/orders/{order_id}"
    if role in ("admin", "super_admin"):
        return "/admin/activity"
    if role in ("creator", "creator"):
        return "/creator/activity"
    if role == "printer":
        return "/printer/activity"
    return "/account"


async def notification_recipient_users_for_event(db, event: OrderEvent) -> List[dict]:
    recipients: Dict[str, dict] = {}
    audience = set(event.audience or ["admin"])
    if "all" in audience:
        audience.update(["admin", "creator", "printer"])

    if "admin" in audience:
        admins = await db.users.find(
            {"role": {"$in": ["admin", "super_admin"]}, "status": {"$ne": "archived"}},
            {"_id": 0},
        ).to_list(500)
        for admin_user in admins:
            recipients[admin_user["id"]] = admin_user

    if event.band_id and ("creator" in audience or "creator" in audience):
        creator = await db.creators.find_one({"id": event.band_id}, {"_id": 0})
        if creator and creator.get("user_id"):
            owner = await db.users.find_one({"id": creator["user_id"]}, {"_id": 0})
            if owner:
                recipients[owner["id"]] = owner
        members = await db.band_members.find({"band_id": event.band_id, "status": "active"}, {"_id": 0}).to_list(500)
        member_user_ids = [m.get("user_id") for m in members if m.get("user_id")]
        if member_user_ids:
            users = await db.users.find({"id": {"$in": member_user_ids}}, {"_id": 0}).to_list(500)
            for member_user in users:
                recipients[member_user["id"]] = member_user

    if event.printer_id and "printer" in audience:
        printer = await db.printers.find_one({"id": event.printer_id}, {"_id": 0})
        if printer and printer.get("user_id"):
            printer_user = await db.users.find_one({"id": printer["user_id"]}, {"_id": 0})
            if printer_user:
                recipients[printer_user["id"]] = printer_user

    if event.metadata.get("recipient_user_id"):
        direct = await db.users.find_one({"id": event.metadata["recipient_user_id"]}, {"_id": 0})
        if direct:
            recipients[direct["id"]] = direct

    if event.actor_user_id and event.actor_user_id in recipients and len(recipients) > 1:
        recipients.pop(event.actor_user_id, None)

    return list(recipients.values())


async def create_notifications_for_event(db, event: OrderEvent, *, queue_email: bool = True) -> None:
    try:
        recipients = await notification_recipient_users_for_event(db, event)
        if not recipients:
            return

        now = utcnow()
        notification_docs = []
        email_docs = []
        for recipient in recipients:
            role = recipient.get("role") or "buyer"
            notification = Notification(
                recipient_user_id=recipient.get("id"),
                recipient_role=role,
                recipient_email=recipient.get("email"),
                title=event.title,
                message=event.message or "",
                type=notification_type_for_event(event.kind),
                event_kind=event.kind,
                link_url=event.metadata.get("link_url") or notification_link_for_role(role, event),
                related_order_id=event.order_id,
                related_order_number=event.order_number,
                related_order_item_id=event.order_item_id,
                related_product_id=event.product_id,
                related_product_title=event.product_title,
                band_id=event.band_id,
                printer_id=event.printer_id,
                metadata=event.metadata or {},
                created_at=now,
            )
            notification_docs.append(notification_doc(notification))

            if queue_email and recipient.get("email"):
                email = NotificationEmail(
                    notification_id=notification.id,
                    recipient_user_id=recipient.get("id"),
                    recipient_email=recipient["email"],
                    subject=event.title,
                    body=(event.message or event.title),
                    status="queued",
                    created_at=now,
                )
                email_docs.append(notification_email_doc(email))

        if notification_docs:
            await db.notifications.insert_many(notification_docs)
        if email_docs:
            await db.notification_emails.insert_many(email_docs)
    except Exception:
        logging.getLogger("fandomforge.notifications").exception("Failed to create notifications")


async def add_order_event(
    db,
    *,
    order: Optional[dict] = None,
    order_id: Optional[str] = None,
    order_item: Optional[dict] = None,
    actor: Optional[User] = None,
    kind: str = "system",
    title: str,
    message: str = "",
    audience: Optional[List[str]] = None,
    metadata: Optional[dict] = None,
):
    """Add a durable order/activity event without breaking the main workflow."""
    try:
        if not order and order_id:
            order = await db.orders.find_one({"id": order_id}, {"_id": 0})

        event = OrderEvent(
            order_id=(order or {}).get("id") or order_id,
            order_number=(order or {}).get("order_number"),
            order_item_id=(order_item or {}).get("id"),
            product_id=(order_item or {}).get("product_id"),
            product_title=(order_item or {}).get("product_title"),
            band_id=(order_item or {}).get("band_id"),
            printer_id=(order_item or {}).get("printer_id"),
            actor_user_id=getattr(actor, "id", None) if actor else None,
            actor_role=getattr(actor, "role", None) if actor else None,
            kind=kind,
            title=title,
            message=message,
            audience=audience or ["admin"],
            metadata=metadata or {},
        )
        await db.order_events.insert_one(order_event_doc(event))
        await create_notifications_for_event(db, event)
    except Exception:
        logger = logging.getLogger("fandomforge.events")
        logger.exception("Failed to add order event")


async def get_order_for_user_access(db, order_id: str, user: User) -> dict:
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if user.role == "super_admin":
        return order

    if user.role in ("creator", "creator"):
        creator = await get_creator_account_for_user(db, user)
        if any(item.get("band_id") == creator["id"] for item in order.get("items", [])):
            return order

    if user.role == "printer":
        printer = await db.printers.find_one({"user_id": user.id}, {"_id": 0})
        if printer and any(item.get("printer_id") == printer["id"] for item in order.get("items", [])):
            return order

    if order.get("buyer_id") == user.id:
        return order

    raise HTTPException(status_code=403, detail="No access to this order")


async def order_event_query_for_user(db, user: User, order_id: Optional[str] = None) -> Dict:
    q: Dict = {}
    if order_id:
        q["order_id"] = order_id

    if user.role == "super_admin":
        return q

    if user.role in ("creator", "creator"):
        creator = await get_creator_account_for_user(db, user)
        q["band_id"] = creator["id"]
        q["audience"] = {"$in": ["creator", "all"]}
        return q

    if user.role == "printer":
        printer = await db.printers.find_one({"user_id": user.id}, {"_id": 0})
        if not printer:
            raise HTTPException(status_code=404, detail="No printer profile")
        q["printer_id"] = printer["id"]
        q["audience"] = {"$in": ["printer", "all"]}
        return q

    q["actor_user_id"] = user.id
    return q

def validate_user_role(role: str) -> None:
    if role not in ("buyer", "customer", "creator", "creator", "printer", "admin", "manager", "owner", "super_admin"):
        raise HTTPException(status_code=400, detail="Invalid role")


def validate_user_status(status: str) -> None:
    if status not in ("active", "suspended", "pending", "archived"):
        raise HTTPException(status_code=400, detail="Invalid status")


def validate_creator_member_role(role: str) -> None:
    if role not in ("admin", "manager", "products", "orders", "viewer"):
        raise HTTPException(status_code=400, detail="Invalid creator member role")


def validate_creator_member_permissions(permissions: List[str]) -> None:
    allowed_permissions = {
        "manage_members",
        "manage_products",
        "view_orders",
        "manage_orders",
        "manage_settings",
        "view_earnings",
    }

    for permission in permissions:
        if permission not in allowed_permissions:
            raise HTTPException(status_code=400, detail=f"Invalid permission: {permission}")


async def get_creator_account_for_user(
    db,
    user: User,
    permission: Optional[str] = None,
) -> dict:
    """
    Returns the creator account a user can access.

    Owner:
      creators.user_id == user.id

    Team member:
      db.band_members contains an active membership.

    permission examples:
      manage_members
      manage_products
      view_orders
      manage_orders
      manage_settings
      view_earnings
    """
    owner_band = await db.creators.find_one({"user_id": user.id}, {"_id": 0})
    if owner_band:
        return owner_band

    member = await db.band_members.find_one(
        {"user_id": user.id, "status": "active"},
        {"_id": 0},
    )

    if not member:
        raise HTTPException(status_code=404, detail="No creator account access")

    member_role = member.get("role", "viewer")
    permissions = member.get("permissions", [])

    if permission:
        allowed = (
            member_role in ("owner", "admin")
            or permission in permissions
            or "*" in permissions
        )
        if not allowed:
            raise HTTPException(status_code=403, detail="Insufficient creator account permission")

    creator = await db.creators.find_one({"id": member["band_id"]}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=404, detail="Creator account not found")

    return creator


async def user_can_access_band(
    db,
    user: User,
    band_id: str,
    permission: Optional[str] = None,
) -> bool:
    if user.role == "super_admin":
        return True

    owner = await db.creators.find_one({"id": band_id, "user_id": user.id}, {"_id": 0})
    if owner:
        return True

    member = await db.band_members.find_one(
        {"band_id": band_id, "user_id": user.id, "status": "active"},
        {"_id": 0},
    )

    if not member:
        return False

    if not permission:
        return True

    permissions = member.get("permissions", [])
    return member.get("role") in ("owner", "admin") or permission in permissions or "*" in permissions


async def get_band_for_product_access(
    db,
    user: User,
    product: dict,
    permission: str,
) -> Optional[dict]:
    if user.role == "super_admin":
        return await db.creators.find_one({"id": product["band_id"]}, {"_id": 0})

    allowed = await user_can_access_band(db, user, product["band_id"], permission=permission)
    if not allowed:
        return None

    return await db.creators.find_one({"id": product["band_id"]}, {"_id": 0})


# =============================================================================
# CREATORS / CREATORS
# =============================================================================



# =============================================================================
# WALLET / PAYOUT HELPERS
# =============================================================================

def _public_owner_label(owner_type: str, owner_id: str) -> str:
    return f"{owner_type}:{owner_id[:8]}" if owner_id else owner_type


async def _owner_display_name(db, owner_type: str, owner_id: str) -> str:
    if owner_type == "platform":
        return "Platform"

    if owner_type == "creator" and owner_id:
        creator = await db.creators.find_one({"id": owner_id}, {"_id": 0, "name": 1, "slug": 1})
        if creator:
            return creator.get("name") or creator.get("slug") or _public_owner_label(owner_type, owner_id)

    if owner_type == "printer" and owner_id:
        printer = await db.printers.find_one({"id": owner_id}, {"_id": 0, "company_name": 1, "contact_email": 1})
        if printer:
            return printer.get("company_name") or printer.get("contact_email") or _public_owner_label(owner_type, owner_id)

    return _public_owner_label(owner_type, owner_id)


async def _enrich_owner_fields(db, row: dict) -> dict:
    out = dict(row or {})
    owner_type = out.get("owner_type")
    owner_id = out.get("owner_id")
    out["owner_display_name"] = await _owner_display_name(db, owner_type, owner_id)
    out["owner_public_label"] = _public_owner_label(owner_type, owner_id)
    metadata = dict(out.get("metadata") or {})
    metadata.setdefault("owner_name", out["owner_display_name"])
    metadata.setdefault("owner_label", out["owner_public_label"])
    out["metadata"] = metadata
    return out


async def ensure_wallet_transactions_for_order(db, order_doc: dict) -> None:
    """Create idempotent wallet ledger entries from an order's financial item fields."""
    if not order_doc:
        return

    order_id = order_doc.get("id")
    order_number = order_doc.get("order_number")
    if not order_id:
        return

    for item in order_doc.get("items", []) or []:
        order_item_id = item.get("id")
        band_id = item.get("band_id")
        printer_id = item.get("printer_id")

        entries = []
        commission = float(item.get("commission_amount") or 0)
        creator_earning = float(item.get("band_earnings") or 0)
        printer_payout = float(item.get("printer_payout") or 0)

        if commission > 0:
            entries.append(WalletTransaction(
                owner_type="platform",
                owner_id="platform",
                order_id=order_id,
                order_number=order_number,
                order_item_id=order_item_id,
                amount=round(commission, 2),
                type="platform_commission",
                status="available",
                description=f"Platform commission for order {order_number}",
                source_collection="orders",
                source_id=order_id,
            ))

        if band_id and creator_earning > 0:
            entries.append(WalletTransaction(
                owner_type="creator",
                owner_id=band_id,
                order_id=order_id,
                order_number=order_number,
                order_item_id=order_item_id,
                amount=round(creator_earning, 2),
                type="creator_earning",
                status="available",
                description=f"Creator earning for order {order_number}",
                source_collection="orders",
                source_id=order_id,
            ))

        if printer_id and printer_payout > 0:
            entries.append(WalletTransaction(
                owner_type="printer",
                owner_id=printer_id,
                order_id=order_id,
                order_number=order_number,
                order_item_id=order_item_id,
                amount=round(printer_payout, 2),
                type="printer_payout",
                status="available",
                description=f"Printer payout for order {order_number}",
                source_collection="orders",
                source_id=order_id,
            ))

        for entry in entries:
            existing = await db.wallet_transactions.find_one({
                "order_id": entry.order_id,
                "order_item_id": entry.order_item_id,
                "owner_type": entry.owner_type,
                "owner_id": entry.owner_id,
                "type": entry.type,
            })
            if not existing:
                await db.wallet_transactions.insert_one(iso_dates(entry.model_dump()))


async def rebuild_wallet_ledger_from_paid_orders(db) -> int:
    count = 0
    cursor = db.orders.find({"payment_status": "paid"}, {"_id": 0})
    async for order in cursor:
        before = await db.wallet_transactions.count_documents({})
        await ensure_wallet_transactions_for_order(db, order)
        after = await db.wallet_transactions.count_documents({})
        count += max(0, after - before)
    return count




# =============================================================================
# CHECKOUT SHIPPING SETTINGS / QUOTES
# =============================================================================


def _default_shipping_methods() -> Dict[str, dict]:
    defaults: Dict[str, dict] = {}
    for key, adapter in registered_shipping_method_adapters().items():
        config = adapter.default_config()
        config["key"] = key
        config["adapter_key"] = config.get("adapter_key") or key
        defaults[key] = config
    return defaults


def _shipping_adapter_for_config(config: dict):
    adapter_key = (config.get("adapter_key") or config.get("key") or config.get("method_type") or "manual_shipping").strip()
    try:
        return get_shipping_method_adapter(adapter_key)
    except KeyError:
        # Safe fallback for legacy/unknown configs. This prevents one bad courier
        # entry from breaking checkout entirely.
        return get_shipping_method_adapter("manual_shipping")


def _mask_shipping_method_for_admin(config: dict) -> dict:
    masked = dict(config or {})
    settings = dict(masked.get("settings") or {})
    adapter = _shipping_adapter_for_config(masked)
    for field in adapter.settings_schema or []:
        if field.get("type") == "password" and settings.get(field.get("key")):
            settings[field.get("key")] = "********"
    masked["settings"] = settings
    return masked


def _merge_shipping_config(default: dict, current: dict) -> dict:
    item = {**(default or {}), **(current or {})}
    item["key"] = (default or {}).get("key") or (current or {}).get("key")
    item["adapter_key"] = item.get("adapter_key") or item.get("key")
    item["public_config"] = {**((default or {}).get("public_config") or {}), **((current or {}).get("public_config") or {})}
    item["settings"] = {**((default or {}).get("settings") or {}), **((current or {}).get("settings") or {})}
    adapter = _shipping_adapter_for_config(item)
    return adapter.validate_config(item)


def _quote_shipping_method(config: dict, subtotal: float, address: Optional[dict], items: Optional[List[dict]] = None) -> Optional[dict]:
    adapter = _shipping_adapter_for_config(config)
    return adapter.quote(config=config, subtotal=subtotal, items=items or [], shipping_address=address)


async def _get_shipping_methods(db) -> Dict[str, dict]:
    doc = await _get_platform_settings_doc(db)
    existing = dict(doc.get("shipping_methods") or {})
    defaults = _default_shipping_methods()
    merged: Dict[str, dict] = {}
    for key, default in defaults.items():
        merged[key] = _merge_shipping_config(default, dict(existing.get(key) or {}))

    # Preserve custom/future code-level adapter configs that may exist in DB.
    # If their adapter is not registered anymore they will still be shown as
    # manual fallback in admin, but checkout will not crash.
    for key, current in existing.items():
        if key not in merged:
            current = dict(current or {})
            current["key"] = key
            current["adapter_key"] = current.get("adapter_key") or key
            merged[key] = _merge_shipping_config(current, current)
    return merged


def _item_creator_id(item: dict) -> Optional[str]:
    """Return the storefront/creator id from a cart item.

    Legacy naming still uses band_id in several frontend cart payloads.
    """
    return (
        item.get("creator_id")
        or item.get("band_id")
        or item.get("store_id")
        or item.get("owner_id")
    )


def _normalise_creator_group_delivery_settings(value: Optional[dict]) -> dict:
    settings = dict(value or {})
    adapter = get_shipping_method_adapter("group_delivery")
    config = adapter.default_config()
    config["enabled"] = bool(settings.get("enabled"))
    config["settings"] = settings
    cleaned = adapter.validate_config(config)
    return dict(cleaned.get("settings") or {})


async def _single_creator_for_cart_items(db, *, items: Optional[List[dict]] = None) -> Optional[dict]:
    rows = [dict(item or {}) for item in (items or [])]
    if not rows:
        return None

    creator_ids = {str(cid).strip() for cid in (_item_creator_id(item) for item in rows) if cid}
    if len(creator_ids) != 1:
        return None

    creator_id = next(iter(creator_ids))
    creator = await db.bands.find_one({"id": creator_id}, {"_id": 0})
    if not creator:
        creator = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    return creator


async def _creator_group_delivery_quote(
    db,
    *,
    subtotal: float,
    shipping_address: Optional[dict] = None,
    items: Optional[List[dict]] = None,
) -> Optional[dict]:
    creator = await _single_creator_for_cart_items(db, items=items)
    if not creator:
        return None

    settings = dict(creator.get("group_delivery") or {})
    if not settings.get("enabled"):
        return None

    adapter = get_shipping_method_adapter("group_delivery")
    config = adapter.default_config()
    config["enabled"] = True
    config["settings"] = _normalise_creator_group_delivery_settings(settings)

    quote = adapter.quote(
        config=config,
        subtotal=subtotal,
        items=items or [],
        shipping_address=shipping_address,
    )
    if not quote:
        return None

    quote["creator_id"] = creator.get("id")
    quote["creator_name"] = creator.get("name") or ""
    return quote


async def _creator_bulk_collection_quote(db, *, items: Optional[List[dict]] = None) -> Optional[dict]:
    rows = [dict(item or {}) for item in (items or [])]
    if not rows:
        return None

    creator_ids = {str(cid).strip() for cid in (_item_creator_id(item) for item in rows) if cid}
    if len(creator_ids) != 1:
        return None

    creator_id = next(iter(creator_ids))

    creator = await db.bands.find_one({"id": creator_id}, {"_id": 0})
    if not creator:
        creator = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    if not creator:
        return None

    settings = (
        creator.get("bulk_group_collection")
        or creator.get("bulk_collection")
        or creator.get("group_collection")
        or {}
    )

    if not settings.get("enabled"):
        return None

    raw_slots = settings.get("slots") or []
    slots = []
    for slot in raw_slots:
        if not isinstance(slot, dict):
            continue
        if slot.get("enabled") is False:
            continue

        slot_id = str(slot.get("id") or "").strip()
        label = str(slot.get("label") or "").strip()
        date = str(slot.get("date") or "").strip()
        start_time = str(slot.get("start_time") or "").strip()
        end_time = str(slot.get("end_time") or "").strip()

        if not slot_id or not label:
            continue

        slots.append({
            "id": slot_id,
            "label": label,
            "date": date,
            "start_time": start_time,
            "end_time": end_time,
            "cutoff_at": slot.get("cutoff_at"),
            "max_orders": slot.get("max_orders"),
            "enabled": True,
        })

    if not slots:
        return None

    title = settings.get("title") or "Collect in Bulk at Group"

    return {
        "key": "creator_bulk_collection",
        "adapter_key": "creator_bulk_collection",
        "display_name": title,
        "label": title,
        "description": settings.get("description") or "Collect your order at the selected group collection slot.",
        "method_type": "collection",
        "amount": float(settings.get("amount") or 0),
        "sort_order": int(settings.get("sort_order") or 5),
        "tracking_url_template": "",
        "slots": slots,
        "collection_location_name": settings.get("location_name") or "",
        "collection_address": settings.get("address") or "",
        "collection_instructions": settings.get("instructions") or "",
    }


async def _shipping_quotes(db, *, subtotal: float, shipping_address: Optional[dict] = None, items: Optional[List[dict]] = None) -> List[dict]:
    methods = await _get_shipping_methods(db)
    quotes = []

    group_delivery = await _creator_group_delivery_quote(db, subtotal=subtotal, shipping_address=shipping_address, items=items)
    if group_delivery:
        quotes.append(group_delivery)

    bulk_collection = await _creator_bulk_collection_quote(db, items=items)
    if bulk_collection:
        quotes.append(bulk_collection)

    for config in methods.values():
        quote = _quote_shipping_method(config, subtotal, shipping_address, items=items)
        if quote:
            quotes.append(quote)

    quotes.sort(key=lambda q: int(q.get("sort_order") or 100))
    return quotes

def _tracking_url_from_template(template: Optional[str], tracking_number: Optional[str]) -> Optional[str]:
    if not template or not tracking_number:
        return None
    return str(template).replace("{tracking_number}", str(tracking_number)).replace("{waybill_number}", str(tracking_number))


async def _shop_paystack_secret_key(db) -> Optional[str]:
    """Return the Paystack key used only for buyer shop checkout orders.

    This must never fall back to owner subscription billing or payout keys.
    """
    settings = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    gateway = ((settings or {}).get("payment_gateways") or {}).get("paystack") or {}
    gateway_secret = ((gateway.get("settings") or {}).get("secret_key") or "").strip()
    if gateway_secret and gateway_secret not in SECRET_PLACEHOLDERS:
        return gateway_secret
    return os.environ.get("PAYSTACK_SHOP_SECRET_KEY") or ""


async def _payout_paystack_secret_key(db) -> Optional[str]:
    """Return the Paystack key used only for platform payout operations.

    Legacy installations stored this on the platform settings document as
    paystack_secret_key. We keep that location for payouts, but no longer allow
    shop checkout or subscription billing to silently reuse it.
    """
    settings = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    secret = (settings or {}).get("paystack_secret_key")
    if secret and str(secret).strip() and str(secret).strip() not in SECRET_PLACEHOLDERS:
        return str(secret).strip()
    return os.environ.get("PAYSTACK_PAYOUT_SECRET_KEY") or os.environ.get("PAYSTACK_SECRET_KEY") or os.environ.get("PAYSTACK_SECRET") or ""


def _mask_platform_settings(doc: Optional[dict]) -> dict:
    data = dict(doc or {})
    data.setdefault("id", "platform")
    data = _normalize_platform_doc(data)
    configured = bool(data.get("paystack_secret_key")) or bool(os.environ.get("PAYSTACK_SECRET_KEY") or os.environ.get("PAYSTACK_SECRET"))
    data["paystack_secret_configured"] = configured
    if data.get("paystack_secret_key"):
        data["paystack_secret_key"] = "********"
    else:
        data["paystack_secret_key"] = None
    gateways = data.get("payment_gateways") or {}
    if isinstance(gateways, dict):
        data["payment_gateways"] = {key: _mask_gateway_config(value) for key, value in gateways.items()}
    return data


async def _paystack_request(db, method: str, path: str, payload: Optional[dict] = None) -> dict:
    secret = await _payout_paystack_secret_key(db)
    if not secret:
        raise HTTPException(status_code=400, detail="Paystack payout secret key is not configured. Add it in Billing & Finance → Wallet / Payouts.")

    url = f"https://api.paystack.co{path}"
    data = None
    headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            body = res.read().decode("utf-8")
            return json.loads(body or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"message": body}
        raise HTTPException(status_code=400, detail=parsed.get("message") or "Paystack request failed")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Paystack request failed: {e}")


class PaystackSettingsUpdate(BaseModel):
    paystack_enabled: Optional[bool] = None
    paystack_mode: Optional[str] = None
    paystack_public_key: Optional[str] = None
    paystack_secret_key: Optional[str] = None
    clear_secret_key: bool = False


# =============================================================================
# CHECKOUT PAYMENT GATEWAY SETTINGS / PROVIDER HELPERS
# =============================================================================

SECRET_SETTING_KEYS = {"secret_key", "private_key", "webhook_secret", "passphrase", "merchant_key", "client_secret", "secret_token"}


def _default_payment_gateways() -> Dict[str, dict]:
    gateways = {
        "manual_eft": {
            "key": "manual_eft",
            "enabled": True,
            "display_name": "Manual EFT",
            "description": "Pay by bank transfer. Your order will start production after payment is confirmed.",
            "mode": "test",
            "sort_order": 10,
            "public_config": {},
            "settings": {
                "bank_name": "",
                "account_holder": "",
                "account_number": "",
                "branch_code": "",
                "reference_format": "Use your order number as payment reference.",
                "instructions": "Please make an EFT payment using your order number as reference. Your order will be processed once payment is confirmed.",
                "expiry_days": 3,
            },
            "secret_configured": False,
        },
        "paystack": {
            "key": "paystack",
            "enabled": False,
            "display_name": "Paystack",
            "description": "Pay securely by card or supported Paystack payment methods.",
            "mode": "test",
            "sort_order": 20,
            "public_config": {
                "public_key": "",
                "channels": ["card"],
                "currency": "ZAR",
            },
            "settings": {
                "secret_key": "",
                "payment_description_prefix": "FandomForge Order",
            },
            "secret_configured": False,
        },
        "payfast": {
            "key": "payfast",
            "enabled": False,
            "display_name": "PayFast Payment",
            "description": "Pay securely by card, Instant EFT or supported PayFast payment methods.",
            "mode": "test",
            "sort_order": 20,
            "public_config": {},
            "settings": {
                "merchant_id": "",
                "merchant_key": "",
                "passphrase": "",
                "payment_description_prefix": "FandomForge Order",
            },
            "secret_configured": False,
        },
        "peach": {
            "key": "peach",
            "enabled": False,
            "display_name": "Peach Payment",
            "description": "Pay securely through Peach Payments hosted checkout.",
            "mode": "test",
            "sort_order": 30,
            "public_config": {
                "currency": "ZAR",
            },
            "settings": {
                "entity_id": "",
                "client_id": "",
                "client_secret": "",
                "merchant_id": "",
                "secret_token": "",
                "payment_type": "DB",
            },
            "secret_configured": False,
        },
        "yoco": {
            "key": "yoco",
            "enabled": False,
            "display_name": "Yoco",
            "description": "Pay securely by card with Yoco.",
            "mode": "test",
            "sort_order": 30,
            "public_config": {"public_key": ""},
            "settings": {"secret_key": ""},
            "secret_configured": False,
        },
    }
    return with_e2e_mock_gateway(gateways)


def _gateway_has_secret(config: dict) -> bool:
    settings = config.get("settings") or {}
    for key in SECRET_SETTING_KEYS:
        value = settings.get(key)
        if value and str(value).strip() and str(value).strip() not in ["********", "••••••••"]:
            return True
    return False


def _mask_gateway_config(config: dict) -> dict:
    data = dict(config or {})
    settings = dict(data.get("settings") or {})
    secret_configured = False
    for key in SECRET_SETTING_KEYS:
        value = settings.get(key)
        if value and str(value).strip() and str(value).strip() not in ["********", "••••••••"]:
            settings[key] = "********"
            secret_configured = True
    data["settings"] = settings
    data["secret_configured"] = secret_configured or bool(data.get("secret_configured"))
    return data


def _public_gateway_config(config: dict) -> dict:
    data = _mask_gateway_config(config)
    return {
        "key": data.get("key"),
        "enabled": bool(data.get("enabled")),
        "display_name": data.get("display_name") or data.get("key"),
        "description": data.get("description") or "",
        "mode": data.get("mode") or "test",
        "sort_order": int(data.get("sort_order") or 100),
        "public_config": data.get("public_config") or {},
    }


async def _get_platform_settings_doc(db) -> dict:
    doc = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    if not doc:
        doc = PlatformSettings().model_dump()
        await db.settings.update_one({"id": "platform"}, {"$set": iso_dates(doc)}, upsert=True)
    return doc


async def _get_payment_gateways(db, mask: bool = True) -> Dict[str, dict]:
    doc = await _get_platform_settings_doc(db)
    existing = dict(doc.get("payment_gateways") or {})
    defaults = _default_payment_gateways()
    merged: Dict[str, dict] = {}
    for key, default in defaults.items():
        current = dict(existing.get(key) or {})
        item = {**default, **current}
        item["key"] = key
        item["public_config"] = {**(default.get("public_config") or {}), **(current.get("public_config") or {})}
        item["settings"] = {**(default.get("settings") or {}), **(current.get("settings") or {})}
        merged[key] = _mask_gateway_config(item) if mask else item
    return merged


async def _get_gateway_config(db, gateway_key: str, masked: bool = False) -> dict:
    gateways = await _get_payment_gateways(db, mask=masked)
    gateway = gateways.get(gateway_key)
    if not gateway:
        raise HTTPException(status_code=404, detail="Payment gateway not found")
    return gateway


def _gateway_secret(config: dict, key: str = "secret_key") -> str:
    value = (config.get("settings") or {}).get(key) or ""
    value = str(value).strip()
    if value in ["********", "••••••••"]:
        return ""
    return value


async def _paystack_checkout_request(db, method: str, path: str, payload: Optional[dict] = None) -> dict:
    config = await _get_gateway_config(db, "paystack", masked=False)
    secret = _gateway_secret(config, "secret_key") or await _shop_paystack_secret_key(db)
    if not secret:
        raise HTTPException(status_code=400, detail="Paystack shop checkout secret key is not configured in Shop Settings → Checkout Payment Methods.")
    url = f"https://api.paystack.co{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return json.loads(res.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"message": body}
        raise HTTPException(status_code=400, detail=parsed.get("message") or "Paystack request failed")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Paystack request failed: {e}")


# =============================================================================
# OWNER SUBSCRIPTION BILLING SETTINGS
# =============================================================================

SECRET_PLACEHOLDERS = {"********", "••••••••"}


def _default_subscription_billing_settings() -> Dict[str, Any]:
    return {
        "id": "subscription_billing",
        "provider": "paystack",
        "enabled": False,
        "mode": "test",
        "public_key": "",
        "secret_key": "",
        "currency": "ZAR",
        "statement_descriptor": "FandomForge Subscription",
        "created_at": utcnow(),
        "updated_at": utcnow(),
    }


def _mask_subscription_billing_settings(doc: Optional[dict]) -> dict:
    data = {**_default_subscription_billing_settings(), **(doc or {})}
    secret_configured = bool(str(data.get("secret_key") or "").strip()) or bool(os.environ.get("PAYSTACK_SUBSCRIPTION_SECRET_KEY"))
    data["secret_configured"] = secret_configured
    if data.get("secret_key"):
        data["secret_key"] = "********"
    data.pop("webhook_secret", None)
    data["webhook_secret_configured"] = data["secret_configured"]
    return data


async def _get_subscription_billing_settings(db, masked: bool = True) -> dict:
    doc = await db.settings.find_one({"id": "subscription_billing"}, {"_id": 0})
    if not doc:
        doc = _default_subscription_billing_settings()
        await db.settings.update_one({"id": "subscription_billing"}, {"$set": iso_dates(doc)}, upsert=True)
    return _mask_subscription_billing_settings(doc) if masked else {**_default_subscription_billing_settings(), **doc}


async def _subscription_billing_secret(db) -> str:
    settings = await _get_subscription_billing_settings(db, masked=False)
    secret = str(settings.get("secret_key") or settings.get("paystack_secret_key") or "").strip()
    if secret and secret not in SECRET_PLACEHOLDERS:
        return secret
    return os.environ.get("PAYSTACK_SUBSCRIPTION_SECRET_KEY") or os.environ.get("PAYSTACK_OWNER_SECRET_KEY") or os.environ.get("PAYSTACK_SECRET_KEY") or os.environ.get("PAYSTACK_SECRET") or ""


async def _subscription_billing_webhook_secret(db) -> str:
    # Paystack signs webhooks with the same secret key as the integration.
    # Keep this helper for route clarity, but do not store a separate webhook secret.
    return await _subscription_billing_secret(db)


async def _paystack_subscription_request(db, method: str, path: str, payload: Optional[dict] = None) -> dict:
    settings = await _get_subscription_billing_settings(db, masked=False)
    if not settings.get("enabled"):
        raise HTTPException(
            status_code=400,
            detail="Owner subscription billing is disabled. Enable it in Admin → Settings → Owner Subscription Billing.",
        )

    secret = await _subscription_billing_secret(db)
    if not secret:
        raise HTTPException(
            status_code=400,
            detail="Owner Paystack subscription secret key is not configured in Admin → Settings → Owner Subscription Billing.",
        )
    if not str(secret).startswith(("sk_test_", "sk_live_")):
        raise HTTPException(
            status_code=400,
            detail="Owner Paystack subscription secret key is invalid. It must start with sk_test_ or sk_live_.",
        )

    url = f"https://api.paystack.co{path}"
    headers = {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "FandomForge-FandomForge/1.0 (+https://www.fandomforge.co.za)",
    }

    try:
        response = requests.request(
            method.upper(),
            url,
            headers=headers,
            json=payload if payload is not None else None,
            timeout=30,
        )
        raw_body = response.text or ""
        try:
            parsed = response.json()
        except Exception:
            parsed = {
                "status": False,
                "message": raw_body[:1000] or f"Paystack returned HTTP {response.status_code}",
                "raw_body": raw_body[:2000],
            }

        log_doc = {
            "id": uid(),
            "provider": "paystack",
            "kind": "subscription_billing",
            "method": method.upper(),
            "path": path,
            "status_code": response.status_code,
            "ok": response.status_code < 400 and parsed.get("status") is not False,
            "request_payload": {k: v for k, v in (payload or {}).items() if k not in {"authorization", "secret_key"}},
            "response": parsed,
            "raw_body": raw_body[:2000],
            "created_at": utcnow().isoformat(),
        }
        try:
            await db.payment_provider_logs.insert_one(log_doc)
        except Exception:
            pass

        if response.status_code >= 400 or parsed.get("status") is False:
            message = parsed.get("message") or parsed.get("error") or parsed.get("raw_body") or f"Paystack returned HTTP {response.status_code}"
            code = parsed.get("code")
            meta = parsed.get("meta") or {}
            next_step = meta.get("nextStep") or meta.get("next_step")
            detail_parts = [str(message)]
            if code:
                detail_parts.append(f"code: {code}")
            if next_step:
                detail_parts.append(f"next step: {next_step}")
            raise HTTPException(status_code=400, detail=" | ".join(detail_parts))

        return parsed
    except HTTPException:
        raise
    except requests.RequestException as e:
        raise HTTPException(status_code=400, detail=f"Paystack subscription request failed: {e}")


class SubscriptionBillingSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    mode: Optional[str] = None
    public_key: Optional[str] = None
    secret_key: Optional[str] = None
    currency: Optional[str] = None
    statement_descriptor: Optional[str] = None
    clear_secret_key: bool = False


async def _mark_order_paid_from_payment(db, payment: dict, provider_payload: Optional[dict] = None, *, claim_id: Optional[str] = None) -> Optional[dict]:
    from payment_confirmation import validate_payment_confirmation
    if not payment or not payment.get("order_id"):
        if payment:
            validate_payment_confirmation(payment, None, provider_payload)
        return None
    order = await db.orders.find_one({"id": payment["order_id"]}, {"_id": 0})
    # Do not let an old gateway attempt supersede a newer manual payment,
    # or allow concurrent webhooks to finalize while an admin holds the claim.
    if order and order.get("payment_id") and order["payment_id"] != payment.get("id"):
        raise HTTPException(status_code=409, detail="Payment attempt is no longer active for this order")
    if order and order.get("manual_payment_claim") and order["manual_payment_claim"] != claim_id:
        raise HTTPException(status_code=409, detail="Order payment reconciliation is in progress")
    validate_payment_confirmation(payment, order, provider_payload)
    if not order:
        return None
    if order.get("payment_status") == "paid":
        return order
    if order.get("payment_status") == "refunded" or order.get("status") in {"cancelled", "refunded"}:
        raise HTTPException(status_code=409, detail="Order cannot be paid in its current state")

    now = datetime.now(timezone.utc).isoformat()
    # Advance only checkout-stage orders; preserve fulfilment already in progress.
    # Use a conditional update so concurrent webhook/admin confirmations cannot
    # create duplicate wallet allocations, events, or customer notifications.
    update_fields = {
        "payment_status": "paid",
        "payment_reference": payment.get("provider_reference"),
        "provider_payment_id": payment.get("provider_payment_id"),
        "updated_at": now,
    }
    if order.get("status") in {"pending_payment", "payment_overdue", "payment_failed"}:
        update_fields["status"] = "sent_to_printer"

    condition = {
        "id": order["id"],
        "payment_status": {"$nin": ["paid", "refunded"]},
        "status": {"$nin": ["cancelled", "refunded"]},
    }
    if order.get("payment_id"):
        condition["payment_id"] = payment["id"]
    if claim_id:
        condition["manual_payment_claim"] = claim_id
    else:
        condition["manual_payment_claim"] = {"$exists": False}
    if "status" in update_fields:
        condition["status"] = order.get("status")

    result = await db.orders.update_one(condition, {"$set": update_fields})
    if result.modified_count != 1:
        latest = await db.orders.find_one({"id": order["id"]}, {"_id": 0})
        if latest and latest.get("payment_status") == "paid":
            return latest
        raise HTTPException(status_code=409, detail="Order changed during payment confirmation")

    await db.payments.update_one(
        {"id": payment["id"]},
        {"$set": {"status": "completed", "completed_at": now, "provider_payload": provider_payload or {}}},
    )
    refreshed = await db.orders.find_one({"id": order["id"]}, {"_id": 0})
    if refreshed:
        await ensure_wallet_transactions_for_order(db, refreshed)
        await add_order_event(
            db,
            order=refreshed,
            actor=None,
            kind="payment_updated",
            title="Payment confirmed",
            message=f"Payment for order {refreshed.get('order_number')} was confirmed.",
            audience=["admin", "creator", "printer", "buyer", "all"],
            metadata={"provider": payment.get("provider"), "reference": payment.get("provider_reference")},
        )
        await queue_customer_order_email(
            db,
            order=refreshed,
            subject=f"Payment confirmed for {refreshed.get('order_number')}",
            body=f"Payment for your order {refreshed.get('order_number')} has been confirmed. Track it here: {tracking_url_for_order(None, refreshed)}",
        )
    return refreshed


async def _payment_summary_for_order(db, order: dict) -> Optional[dict]:
    if not order:
        return None
    payment = None
    payment_id = order.get("payment_id")
    if payment_id:
        payment = await db.payments.find_one({"id": payment_id}, {"_id": 0})
    if not payment:
        payment = await db.payments.find_one({"order_id": order.get("id")}, {"_id": 0}, sort=[("created_at", -1)])
    if not payment:
        return None
    return {
        "id": payment.get("id"),
        "kind": payment.get("kind"),
        "provider": payment.get("provider") or order.get("payment_provider"),
        "status": payment.get("status"),
        "amount": payment.get("amount"),
        "currency": payment.get("currency") or "ZAR",
        "reference": payment.get("provider_reference"),
        "provider_payment_id": payment.get("provider_payment_id"),
        "created_at": payment.get("created_at"),
        "completed_at": payment.get("completed_at"),
        "manual_method": payment.get("manual_method") if payment.get("provider") == "manual" else None,
        "manual_reference": payment.get("manual_reference") if payment.get("provider") == "manual" else None,
    }


async def _attach_order_payment_summary(db, order: dict) -> dict:
    if not order:
        return order
    summary = await _payment_summary_for_order(db, order)
    if summary:
        order = dict(order)
        order["payment_details"] = summary
        order["payment_reference"] = summary.get("reference") or order.get("payment_reference")
        order["provider_payment_id"] = summary.get("provider_payment_id") or order.get("provider_payment_id")
    return order


async def _profile_for_owner(db, owner_type: str, owner_id: str) -> Optional[dict]:
    return await db.payout_profiles.find_one({
        "owner_type": owner_type,
        "owner_id": owner_id,
        "is_default": True,
    }, {"_id": 0})


CREATOR_VISIBILITIES = {"public", "unlisted", "private"}
CREATOR_SELF_SERVICE_FIELDS = {
    "name",
    "slug",
    "category",
    "bio",
    "logo_url",
    "banner_url",
    "profile_image_url",
    "contact_email",
    "contact_phone",
    "website_url",
    "socials",
    "group_delivery",
    "visibility",
    "show_on_platform_gallery",
    "allow_search_indexing",
}


def normalize_creator_visibility(value: Optional[str]) -> str:
    visibility = (value or "unlisted").strip().lower()
    return visibility if visibility in CREATOR_VISIBILITIES else "unlisted"


def public_creator_discovery_query(status: Optional[str] = None) -> Dict[str, Any]:
    return {
        "status": status or "active",
        "visibility": "public",
        "show_on_platform_gallery": True,
    }


def apply_creator_visibility_defaults(data: Dict[str, Any]) -> Dict[str, Any]:
    data["visibility"] = normalize_creator_visibility(data.get("visibility"))
    data["show_on_platform_gallery"] = bool(data.get("show_on_platform_gallery", False))
    data["allow_search_indexing"] = bool(data.get("allow_search_indexing", False))
    return data


def creator_gallery_item(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    creator = apply_creator_visibility_defaults(dict(doc or {}))
    if creator.get("visibility") == "private" or not creator.get("show_on_platform_gallery"):
        return None

    return {
        "id": creator.get("id"),
        "display_name": creator.get("gallery_display_name") or creator.get("name") or "FandomForge creator",
        "logo_url": creator.get("gallery_logo_url") or creator.get("logo_url"),
        "banner_url": creator.get("gallery_banner_url") or creator.get("banner_url"),
    }


@public_router.get("/creators/gallery")
async def public_creator_gallery(request: Request):
    db = request.app.state.db
    docs = await db.creators.find(
        {
            "status": "active",
            "show_on_platform_gallery": True,
            "$or": [
                {"visibility": {"$ne": "private"}},
                {"visibility": {"$exists": False}},
            ],
        },
        {
            "_id": 0,
            "id": 1,
            "name": 1,
            "logo_url": 1,
            "banner_url": 1,
            "visibility": 1,
            "show_on_platform_gallery": 1,
            "gallery_display_name": 1,
            "gallery_logo_url": 1,
            "gallery_banner_url": 1,
        },
    ).sort("created_at", -1).to_list(24)

    return [item for item in (creator_gallery_item(doc) for doc in docs) if item]


bands_router = APIRouter(prefix="/creators")


class CreatorMemberCreate(BaseModel):
    email: str
    name: Optional[str] = None
    password: Optional[str] = None
    role: str = "manager"
    permissions: List[str] = ["manage_products", "view_orders"]


class CreatorMemberUpdate(BaseModel):
    role: Optional[str] = None
    permissions: Optional[List[str]] = None
    status: Optional[str] = None


@bands_router.post("", response_model=Creator)
async def create_band(
    payload: BandCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db

    existing = await db.creators.find_one({"user_id": user.id}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="You already have a creator profile")

    slug = slugify(payload.slug or payload.name)
    if await db.creators.find_one({"slug": slug}, {"_id": 0}):
        slug = f"{slug}-{uid()[:4]}"

    creator = Creator(**payload.model_dump(), user_id=user.id, slug=slug)
    doc = apply_creator_visibility_defaults(iso_dates(creator.model_dump()))
    await db.creators.insert_one(doc)

    if user.role == "buyer":
        await db.users.update_one({"id": user.id}, {"$set": {"role": "creator"}})

    return creator


@bands_router.get("", response_model=List[Creator])
async def list_bands(
    request: Request,
    status: Optional[str] = None,
):
    db = request.app.state.db
    q = public_creator_discovery_query(status)
    docs = await db.creators.find(q, {"_id": 0}).to_list(200)
    return [Creator(**d) for d in docs]


@bands_router.get("/me", response_model=Creator)
async def get_my_band(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user)
    return Creator(**creator)


@bands_router.patch("/me", response_model=Creator)
async def update_my_band(
    payload: BandUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_settings")

    updates = {
        key: value
        for key, value in payload.model_dump(exclude_none=True).items()
        if key in CREATOR_SELF_SERVICE_FIELDS
    }

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if "group_delivery" in updates:
        updates["group_delivery"] = _normalise_creator_group_delivery_settings(updates.get("group_delivery"))

    await db.creators.update_one({"id": creator["id"]}, {"$set": updates})
    doc = await db.creators.find_one({"id": creator["id"]}, {"_id": 0})
    return Creator(**doc)


@bands_router.get("/me/users")
async def list_creator_users(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_members")

    owner_doc = await db.users.find_one({"id": creator["user_id"]}, {"_id": 0})
    members = await db.band_members.find({"band_id": creator["id"]}, {"_id": 0}).to_list(500)

    user_ids = [m["user_id"] for m in members]
    user_docs = await db.users.find({"id": {"$in": user_ids}}, {"_id": 0}).to_list(500)
    users_by_id = {u["id"]: clean_user_doc(u) for u in user_docs}

    out = []

    if owner_doc:
        out.append({
            "membership_id": None,
            "user": clean_user_doc(owner_doc),
            "role": "owner",
            "permissions": ["*"],
            "status": "active",
            "is_owner": True,
        })

    for member in members:
        member_user = users_by_id.get(member["user_id"])
        if not member_user:
            continue

        out.append({
            "membership_id": member["id"],
            "user": member_user,
            "role": member.get("role", "viewer"),
            "permissions": member.get("permissions", []),
            "status": member.get("status", "active"),
            "is_owner": False,
        })

    return out


@bands_router.post("/me/users")
async def add_creator_user(
    payload: CreatorMemberCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_members")

    validate_creator_member_role(payload.role)
    validate_creator_member_permissions(payload.permissions)

    email = normalize_email(payload.email)
    if not email:
        raise HTTPException(status_code=400, detail="Email is required")

    existing_user = await db.users.find_one({"email": email}, {"_id": 0})

    if not existing_user:
        if not payload.password:
            raise HTTPException(status_code=400, detail="Password required when creating a new user")

        new_user = User(
            email=email,
            name=payload.name or email.split("@")[0],
            role="creator",
            status="active",
        )

        doc = new_user.model_dump()
        doc["created_at"] = doc["created_at"].isoformat()
        doc["password_hash"] = hash_password(payload.password)

        await db.users.insert_one(doc)
        existing_user = doc
    else:
        if existing_user.get("role") == "buyer":
            await db.users.update_one({"id": existing_user["id"]}, {"$set": {"role": "creator"}})
            existing_user["role"] = "creator"

    if existing_user["id"] == creator["user_id"]:
        raise HTTPException(status_code=400, detail="User is already the owner of this creator account")

    existing_member = await db.band_members.find_one({
        "band_id": creator["id"],
        "user_id": existing_user["id"],
    })

    if existing_member:
        raise HTTPException(status_code=400, detail="User is already added to this creator account")

    member = {
        "id": uid(),
        "band_id": creator["id"],
        "user_id": existing_user["id"],
        "role": payload.role,
        "permissions": payload.permissions,
        "status": "active",
        "created_at": utcnow().isoformat(),
    }

    await db.band_members.insert_one(member)

    return {
        "membership_id": member["id"],
        "user": clean_user_doc(existing_user),
        "role": member["role"],
        "permissions": member["permissions"],
        "status": member["status"],
        "is_owner": False,
    }


@bands_router.patch("/me/users/{member_user_id}")
async def update_creator_user(
    member_user_id: str,
    payload: CreatorMemberUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_members")

    if member_user_id == creator["user_id"]:
        raise HTTPException(status_code=400, detail="Owner permissions cannot be changed here")

    member = await db.band_members.find_one(
        {"band_id": creator["id"], "user_id": member_user_id},
        {"_id": 0},
    )

    if not member:
        raise HTTPException(status_code=404, detail="Creator member not found")

    updates = payload.model_dump(exclude_none=True)

    if "role" in updates:
        validate_creator_member_role(updates["role"])

    if "status" in updates:
        validate_user_status(updates["status"])

    if "permissions" in updates:
        validate_creator_member_permissions(updates["permissions"])

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    await db.band_members.update_one(
        {"band_id": creator["id"], "user_id": member_user_id},
        {"$set": updates},
    )

    updated = await db.band_members.find_one(
        {"band_id": creator["id"], "user_id": member_user_id},
        {"_id": 0},
    )
    member_user = await db.users.find_one({"id": member_user_id}, {"_id": 0})

    return {
        "membership_id": updated["id"],
        "user": clean_user_doc(member_user),
        "role": updated.get("role", "viewer"),
        "permissions": updated.get("permissions", []),
        "status": updated.get("status", "active"),
        "is_owner": False,
    }


@bands_router.delete("/me/users/{member_user_id}")
async def remove_creator_user(
    member_user_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_members")

    if member_user_id == creator["user_id"]:
        raise HTTPException(status_code=400, detail="Owner cannot be removed")

    result = await db.band_members.delete_one({
        "band_id": creator["id"],
        "user_id": member_user_id,
    })

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Creator member not found")

    return {"status": "removed"}


@bands_router.get("/slug/{slug}", response_model=Creator)
async def get_band_by_slug(slug: str, request: Request):
    db = request.app.state.db
    doc = await db.creators.find_one({"slug": slug}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Creator not found")
    return Creator(**doc)


@bands_router.get("/{band_id}/products", response_model=List[Product])
async def band_products(
    band_id: str,
    request: Request,
    published: bool = True,
):
    db = request.app.state.db
    q = {"band_id": band_id}

    if published:
        q["published"] = True

    docs = await db.products.find(q, {"_id": 0}).to_list(500)
    return [Product(**_decorate_product_effective_pricing(d)) for d in docs]


# =============================================================================
# PRINTERS
# =============================================================================

printers_router = APIRouter(prefix="/printers")


@printers_router.post("/apply", response_model=Printer)
async def apply_printer(
    payload: PrinterApplication,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    await _require_module(db, "printers_enabled", "Printer applications")

    existing = await db.printers.find_one({"user_id": user.id}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="Already applied")

    printer = Printer(**payload.model_dump(), user_id=user.id)
    await db.printers.insert_one(iso_dates(printer.model_dump()))

    if user.role == "buyer":
        await db.users.update_one({"id": user.id}, {"$set": {"role": "printer"}})

    return printer


@printers_router.get("/me", response_model=Printer)
async def my_printer(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    doc = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="No printer profile")

    return Printer(**doc)


@printers_router.get("", response_model=List[Printer])
async def list_printers(
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    await _require_module(db, "printers_enabled", "Printer network")
    docs = await db.printers.find({}, {"_id": 0}).to_list(200)
    return [Printer(**d) for d in docs]


@printers_router.get("/me/orders", response_model=List[Order])
async def my_printer_orders(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    await _require_module(db, "printers_enabled", "Printer dashboard")
    printer = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not printer:
        raise HTTPException(status_code=404, detail="No printer profile")

    docs = await db.orders.find(
        {"items.printer_id": printer["id"]},
        {"_id": 0},
    ).sort("created_at", -1).to_list(500)

    return [Order(**d) for d in docs]


# =============================================================================
# PRODUCT TEMPLATES / ADMIN BLANK CATALOG
# =============================================================================

product_templates_router = APIRouter(prefix="/product-templates")


def normalize_template_payload(data: dict) -> dict:
    """Normalize admin product template payloads and keep legacy fields compatible."""
    data = dict(data)

    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Template name is required")

    data["name"] = name
    data["slug"] = slugify(data.get("slug") or name)
    data["product_type_id"] = (data.get("product_type_id") or "").strip()

    if not (data.get("category") or "").strip():
        raise HTTPException(status_code=400, detail="Category is required")

    base_blank_cost = data.get("base_blank_cost")
    base_price = data.get("base_price")

    if base_blank_cost in (None, 0) and base_price not in (None, 0):
        data["base_blank_cost"] = float(base_price)

    if base_price in (None, 0) and data.get("base_blank_cost") not in (None, 0):
        data["base_price"] = float(data["base_blank_cost"])

    for key in ("available_sizes", "available_colors", "mockup_images", "attribute_ids", "print_option_ids"):
        data[key] = [
            str(item).strip() for item in data.get(key, []) if str(item).strip()
        ]

    # Template print rule compatibility:
    # Older records may have selected print rules embedded in print_options
    # or assigned directly on print_areas without also mirroring them into
    # template.print_option_ids. Keep the template-level ID list authoritative
    # by deriving it from all three locations.
    derived_print_option_ids = set(data.get("print_option_ids") or [])

    for option in data.get("print_options") or []:
        if isinstance(option, dict) and option.get("id"):
            derived_print_option_ids.add(str(option.get("id")).strip())

    for area in data.get("print_areas") or []:
        if not isinstance(area, dict):
            continue
        for option_id in area.get("allowed_print_option_ids") or []:
            if str(option_id).strip():
                derived_print_option_ids.add(str(option_id).strip())

    data["print_option_ids"] = sorted(derived_print_option_ids)

    if data.get("product_image_url") and not data.get("mockup_url"):
        data["mockup_url"] = data.get("product_image_url")

    if data.get("mockup_url") and data.get("mockup_url") not in data.get("mockup_images", []):
        data["mockup_images"] = [data["mockup_url"], *data.get("mockup_images", [])]

    def dump_nested(value):
        return value if isinstance(value, dict) else value.model_dump()

    if not isinstance(data.get("selected_attribute_values"), dict):
        data["selected_attribute_values"] = {}

    data["mockup_screens"] = [dump_nested(screen) for screen in data.get("mockup_screens", [])]
    for screen in data["mockup_screens"]:
        if isinstance(screen, dict):
            screen["view_key"] = screen.get("view_key") or screen.get("view") or "front"
            screen["view"] = screen.get("view") or screen.get("view_key") or "front"

    data["variations"] = [dump_nested(variation) for variation in data.get("variations", [])]

    # Phase 1B: keep old blank cost fields compatible with the new
    # platform_blank_cost / creator_blank_price split.
    template_blank_costing = _resolve_blank_costing({}, data)
    data["platform_blank_cost"] = data.get("platform_blank_cost") or template_blank_costing["platform_blank_cost"]
    data["creator_blank_price"] = data.get("creator_blank_price") or template_blank_costing["creator_blank_price"]

    for variation in data["variations"]:
        if isinstance(variation, dict):
            costing = _resolve_blank_costing(variation, data)
            variation["platform_blank_cost"] = variation.get("platform_blank_cost") or costing["platform_blank_cost"]
            variation["creator_blank_price"] = variation.get("creator_blank_price") or costing["creator_blank_price"]
            variation["platform_blank_profit"] = costing["platform_blank_profit"]
            variation["platform_blank_margin_percent"] = costing["platform_blank_margin_percent"]

            # Legacy compatibility for older UI components.
            if not variation.get("base_blank_cost"):
                variation["base_blank_cost"] = costing["platform_blank_cost"]
            if not variation.get("cost"):
                variation["cost"] = costing["platform_blank_cost"]

    data["print_areas"] = [dump_nested(area) for area in data.get("print_areas", [])]
    for area in data["print_areas"]:
        if isinstance(area, dict):
            area["view_key"] = area.get("view_key") or area.get("screen_view") or "front"
            area["screen_view"] = area.get("screen_view") or area.get("view_key") or "front"
            area["area_key"] = area.get("area_key") or "custom"
            area = _normalise_print_area_coordinates(area)
            area["standard_print_size_key"] = area.get("standard_print_size_key") or area.get("print_size") or "custom"
            area["print_size"] = area.get("print_size") or area.get("standard_print_size_key") or "custom"
            area["dpi"] = int(area.get("dpi") or 300)
            area["fit_mode"] = area.get("fit_mode") or "contain"
            area["required"] = bool(area.get("required") or False)
            area["allowed_print_option_ids"] = [
                str(option_id).strip()
                for option_id in area.get("allowed_print_option_ids", [])
                if str(option_id).strip()
            ]

    # Re-derive once more after print areas have been normalised.
    derived_print_option_ids = set(data.get("print_option_ids") or [])
    for area in data["print_areas"]:
        if isinstance(area, dict):
            derived_print_option_ids.update(area.get("allowed_print_option_ids") or [])
    data["print_option_ids"] = sorted(str(option_id).strip() for option_id in derived_print_option_ids if str(option_id).strip())

    data["print_options"] = [dump_nested(option) for option in data.get("print_options", [])]

    for option in data["print_options"]:
        if isinstance(option, dict):
            costing = _resolve_print_costing(option, None, option.get("print_cost_max") or 0)
            option["platform_print_cost"] = option.get("platform_print_cost") or costing["platform_print_cost"]
            option["creator_print_price"] = option.get("creator_print_price") or costing["creator_print_price"]
            option["platform_print_profit"] = costing["platform_print_profit"]
            option["platform_print_margin_percent"] = costing["platform_print_margin_percent"]

            # Legacy compatibility.
            if not option.get("print_cost_max"):
                option["print_cost_max"] = costing["platform_print_cost"]

    # Keep legacy option field names compatible with the new global Print Option CRUD.
    for option in data["print_options"]:
        if option.get("print_method") and not option.get("method"):
            option["method"] = option["print_method"]
        if option.get("method") and not option.get("print_method"):
            option["print_method"] = option["method"]

    return data


PUBLIC_TEMPLATE_INTERNAL_COST_KEYS = {
    "platform_blank_cost",
    "base_blank_cost",
    "cost",
    "supplier_cost",
    "internal_cost",
    "cost_price",
    "platform_blank_profit",
    "platform_blank_margin_percent",
    "platform_blank_markup_type",
    "platform_blank_markup_value",
}


def _creator_safe_product_template_doc(template: dict) -> dict:
    from product_template_visibility import (
        strip_template_visibility_controls,
    )

    row = strip_template_visibility_controls(template)
    costing = _resolve_blank_costing({}, row)
    creator_price = row.get("creator_blank_price") or costing["creator_blank_price"]

    for key in PUBLIC_TEMPLATE_INTERNAL_COST_KEYS:
        row.pop(key, None)

    row["creator_blank_price"] = creator_price
    row["base_price"] = creator_price

    safe_variations = []
    for variation in row.get("variations") or []:
        variation_row = dict(variation or {})
        variation_costing = _resolve_blank_costing(variation_row, template or {})
        variation_creator_price = variation_row.get("creator_blank_price") or variation_costing["creator_blank_price"]
        for key in PUBLIC_TEMPLATE_INTERNAL_COST_KEYS:
            variation_row.pop(key, None)
        variation_row["creator_blank_price"] = variation_creator_price
        safe_variations.append(variation_row)
    row["variations"] = safe_variations

    return row


def _template_image_for_area(template: dict, print_area: Optional[dict] = None) -> Optional[str]:
    screens = template.get("mockup_screens") or []

    if print_area and print_area.get("screen_id"):
        for screen in screens:
            if screen.get("id") == print_area.get("screen_id") and screen.get("image_url"):
                return screen.get("image_url")

    for screen in screens:
        if screen.get("is_primary") and screen.get("image_url"):
            return screen.get("image_url")

    for screen in screens:
        if screen.get("image_url"):
            return screen.get("image_url")

    return template.get("product_image_url") or template.get("mockup_url") or ((template.get("mockup_images") or [None])[0])


def _variation_label_attrs(variation: dict) -> dict:
    attrs = variation.get("attributes") or variation.get("attribute_values") or {}
    if attrs:
        return attrs

    fallback = {}
    if variation.get("size"):
        fallback["Size"] = variation.get("size")
    if variation.get("color"):
        fallback["Colour"] = variation.get("color")
    return fallback


def _template_variation_to_product_variation(variation: dict, submitted: Optional[dict] = None) -> dict:
    attrs = _variation_label_attrs(variation)
    submitted = submitted or {}

    raw_price_override = submitted.get("price_override")
    price_override = None
    if raw_price_override is not None and str(raw_price_override).strip() != "":
        try:
            price_override = float(raw_price_override)
        except (TypeError, ValueError):
            price_override = None

    template_variation_id = variation.get("id") or submitted.get("template_variation_id")

    # Preserve the editor's variation gallery, not the product-wide cover.
    # Only carry references for this variation; do not copy arbitrary submitted
    # pricing, review or manufacturing fields into the normalized model.
    identities = {str(key) for key in (template_variation_id, submitted.get("id")) if key}
    mockups = []
    for row in submitted.get("variation_mockups") or []:
        if not isinstance(row, dict) or not isinstance(row.get("image_url"), str) or not row["image_url"].strip():
            continue
        owners = row.get("variation_ids") or [row.get("variation_id")]
        if not isinstance(owners, list) or not any(str(key) in identities for key in owners if key):
            continue
        # The group holds the full assignment. Do not duplicate the entire
        # size run or arbitrary client-supplied metadata on every SKU.
        mockups.append({
            **{key: row[key] for key in (
                "id", "image_url", "screen_id", "view_key", "artwork_group_id", "source", "role"
            ) if isinstance(row.get(key), str)},
            "variation_id": template_variation_id,
            "variation_ids": [template_variation_id] if template_variation_id else [],
        })
    if submitted.get("variation_mockups"):
        images = list(dict.fromkeys(row["image_url"] for row in mockups))
        primary = submitted.get("primary_mockup_image_url")
        if primary not in images:
            primary = images[0] if images else None
    else:
        primary = submitted.get("primary_mockup_image_url") or submitted.get("mockup_image_url")
        images = list(dict.fromkeys(url for url in [primary, *(submitted.get("mockup_images") or [])] if url))
        primary = images[0] if images else None

    return ProductVariation(
        id=submitted.get("id") or template_variation_id or uid(),
        primary_mockup_image_url=primary,
        mockup_image_url=primary,
        mockup_images=images,
        variation_mockups=mockups,
        template_variation_id=template_variation_id,
        sku=submitted.get("sku") or variation.get("sku") or uid()[:8].upper(),
        stock_status=submitted.get("stock_status") or "made_to_order",
        price_override=price_override,
        attribute_values=attrs,
        size=attrs.get("Size") or attrs.get("size") or variation.get("size") or "",
        color=attrs.get("Colour") or attrs.get("Color") or attrs.get("colour") or attrs.get("color") or variation.get("color") or "",
    ).model_dump()


def _find_print_option_from_template_or_global(template: dict, print_option_id: Optional[str], global_options: List[dict]) -> Optional[dict]:
    if not print_option_id:
        return None

    for option in global_options:
        if option.get("id") == print_option_id:
            return option

    for option in template.get("print_options") or []:
        if option.get("id") == print_option_id:
            return option

    return None


def _product_template_print_area_map(template: dict) -> dict:
    return {str(area.get("id")): area for area in template.get("print_areas") or [] if area.get("id")}


def _product_print_option_map(template: dict, global_options: list) -> dict:
    out = {}
    for option in global_options or []:
        if option.get("id"):
            out[str(option.get("id"))] = option
    for option in template.get("print_options") or []:
        if option.get("id"):
            out[str(option.get("id"))] = option
    return out



def _calculate_area_print_cost_core(slot: dict, area: dict, option: dict) -> dict:
    calculation_type = option.get("calculation_type") or slot.get("calculation_type") or "fixed"

    placement = slot.get("placement") or {}
    area_width_mm = float(area.get("width_mm") or slot.get("width_mm") or option.get("width_mm") or 0)
    area_height_mm = float(area.get("height_mm") or slot.get("height_mm") or option.get("height_mm") or 0)
    placement_width_pct = float(placement.get("width", placement.get("width_pct", 100)) or 100)
    placement_height_pct = float(placement.get("height", placement.get("height_pct", 100)) or 100)
    box_width_mm = area_width_mm * (placement_width_pct / 100)
    box_height_mm = area_height_mm * (placement_height_pct / 100)

    artwork_width_px = float(slot.get("original_width_px") or slot.get("artwork_width_px") or 0)
    artwork_height_px = float(slot.get("original_height_px") or slot.get("artwork_height_px") or 0)
    aspect_ratio = artwork_width_px / artwork_height_px if artwork_width_px > 0 and artwork_height_px > 0 else float(slot.get("artwork_aspect_ratio") or 0)

    print_width_mm = box_width_mm
    print_height_mm = box_height_mm
    pricing_source = "print_area_fallback"

    if aspect_ratio > 0 and box_width_mm > 0 and box_height_mm > 0:
        pricing_source = "actual_artwork_size"
        box_ratio = box_width_mm / box_height_mm
        if box_ratio > aspect_ratio:
            print_height_mm = box_height_mm
            print_width_mm = print_height_mm * aspect_ratio
        else:
            print_width_mm = box_width_mm
            print_height_mm = print_width_mm / aspect_ratio

    area_cm2 = (print_width_mm / 10) * (print_height_mm / 10)

    if calculation_type == "fixed":
        cost = float(option.get("print_cost_max") or slot.get("print_cost_max") or 0)
        return {
            "calculation_type": calculation_type,
            "print_area_width_mm": round(area_width_mm, 1),
            "print_area_height_mm": round(area_height_mm, 1),
            "artwork_width_mm": round(print_width_mm, 1),
            "artwork_height_mm": round(print_height_mm, 1),
            "charged_width_mm": round(print_width_mm, 1),
            "charged_height_mm": round(print_height_mm, 1),
            "charged_area_cm2": round(area_cm2, 2),
            "pricing_source": pricing_source,
            "placement_box_width_mm": round(box_width_mm, 1),
            "placement_box_height_mm": round(box_height_mm, 1),
            "artwork_aspect_ratio": round(aspect_ratio, 4),
            "print_width_mm": round(print_width_mm, 1),
            "print_height_mm": round(print_height_mm, 1),
            "area_cm2": round(area_cm2, 2),
            "raw_print_cost": round(cost, 2),
            "calculated_print_cost": round(cost, 2),
        }

    cost_per_cm2 = float(option.get("cost_per_cm2") or slot.get("cost_per_cm2") or 0)

    if calculation_type == "area_from_sheet" and not cost_per_cm2:
        sheet_area_cm2 = (float(option.get("sheet_width_mm") or slot.get("sheet_width_mm") or 0) / 10) * (float(option.get("sheet_height_mm") or slot.get("sheet_height_mm") or 0) / 10)
        sheet_cost = float(option.get("sheet_cost") or slot.get("sheet_cost") or 0)
        cost_per_cm2 = sheet_cost / sheet_area_cm2 if sheet_area_cm2 > 0 else 0

    raw = area_cm2 * cost_per_cm2
    raw *= 1 + (float(option.get("waste_percentage") or slot.get("waste_percentage") or 0) / 100)
    raw *= 1 + (float(option.get("markup_percentage") or slot.get("markup_percentage") or 0) / 100)

    minimum = float(option.get("minimum_print_cost") or slot.get("minimum_print_cost") or 0)
    final = max(raw, minimum)

    return {
        "calculation_type": calculation_type,
        "print_area_width_mm": round(area_width_mm, 1),
        "print_area_height_mm": round(area_height_mm, 1),
        "artwork_width_mm": round(print_width_mm, 1),
        "artwork_height_mm": round(print_height_mm, 1),
        "charged_width_mm": round(print_width_mm, 1),
        "charged_height_mm": round(print_height_mm, 1),
        "charged_area_cm2": round(area_cm2, 2),
        "pricing_source": pricing_source,
        "placement_box_width_mm": round(box_width_mm, 1),
        "placement_box_height_mm": round(box_height_mm, 1),
        "artwork_aspect_ratio": round(aspect_ratio, 4),
        "print_width_mm": round(print_width_mm, 1),
        "print_height_mm": round(print_height_mm, 1),
        "area_cm2": round(area_cm2, 2),
        "raw_print_cost": round(raw, 2),
        "calculated_print_cost": round(final, 2),
    }


def _calculate_area_print_cost(slot: dict, area: dict, option: dict) -> dict:
    return calculate_artwork_area_cost(_calculate_area_print_cost_core, slot, area, option)

def _enrich_and_validate_product_artwork_slots_core(template: dict, global_print_options: list, groups: list, flat_artworks: list) -> None:
    area_map = _product_template_print_area_map(template)
    option_map = _product_print_option_map(template, global_print_options)

    def enrich(slot: dict) -> None:
        if not slot or not slot.get("print_area_id"):
            return

        area = area_map.get(str(slot.get("print_area_id")))
        if not area:
            raise HTTPException(status_code=400, detail="Artwork slot uses an invalid print area")

        option_id = slot.get("print_option_id")
        if not option_id:
            return

        option = option_map.get(str(option_id))
        if not option:
            raise HTTPException(status_code=400, detail="Artwork slot uses an invalid print option")

        allowed = area.get("allowed_print_option_ids") or template.get("print_option_ids") or []
        if allowed and option.get("id") not in allowed:
            raise HTTPException(status_code=400, detail="Artwork slot print option is not allowed for its print area")

        slot["area_key"] = slot.get("area_key") or area.get("area_key") or area.get("view_key") or area.get("screen_view") or ""
        slot["screen_id"] = slot.get("screen_id") or area.get("screen_id") or ""
        slot["screen_view"] = slot.get("screen_view") or area.get("screen_view") or area.get("view_key") or ""
        slot["print_method"] = option.get("print_method") or slot.get("print_method") or ""
        slot["method_key"] = option.get("method_key") or slot.get("method_key") or ""
        slot["print_size"] = option.get("print_size") or slot.get("print_size") or area.get("print_size") or ""
        slot["print_cost_max"] = float(option.get("print_cost_max") or slot.get("print_cost_max") or 0)
        slot["standard_print_size_key"] = (
            slot.get("standard_print_size_key")
            or area.get("standard_print_size_key")
            or option.get("standard_print_size_key")
            or ""
        )

        # For dynamic print options, option width/height is often 0.
        # Treat 0/None as missing and use the selected print area's real dimensions.
        slot["width_mm"] = (
            slot.get("width_mm")
            or area.get("width_mm")
            or option.get("width_mm")
            or 0
        )
        slot["height_mm"] = (
            slot.get("height_mm")
            or area.get("height_mm")
            or option.get("height_mm")
            or 0
        )

        slot["dpi"] = int(option.get("dpi") or slot.get("dpi") or area.get("dpi") or 300)
        slot["fit_mode"] = option.get("fit_mode") or slot.get("fit_mode") or area.get("fit_mode") or "contain"
        slot["production_notes"] = option.get("production_notes") or slot.get("production_notes") or ""

        costing = _calculate_area_print_cost(slot, area, option)
        slot["calculation_type"] = costing["calculation_type"]
        slot["placement_box_width_mm"] = costing.get("placement_box_width_mm", costing.get("print_width_mm", 0))
        slot["placement_box_height_mm"] = costing.get("placement_box_height_mm", costing.get("print_height_mm", 0))
        slot["artwork_aspect_ratio"] = costing.get("artwork_aspect_ratio", 0)
        slot["print_width_mm"] = costing["print_width_mm"]
        slot["print_height_mm"] = costing["print_height_mm"]
        slot["area_cm2"] = costing["area_cm2"]
        slot["raw_print_cost"] = costing["raw_print_cost"]
        slot["calculated_print_cost"] = costing["calculated_print_cost"]
        for costing_key in (
            "print_area_width_mm",
            "print_area_height_mm",
            "artwork_width_mm",
            "artwork_height_mm",
            "charged_width_mm",
            "charged_height_mm",
            "charged_area_cm2",
            "pricing_source",
        ):
            slot[costing_key] = costing.get(costing_key)
        slot["print_cost_max"] = costing["calculated_print_cost"]
        slot["cost_per_cm2"] = float(option.get("cost_per_cm2") or slot.get("cost_per_cm2") or 0)
        slot["minimum_print_cost"] = float(option.get("minimum_print_cost") or slot.get("minimum_print_cost") or 0)
        slot["waste_percentage"] = float(option.get("waste_percentage") or slot.get("waste_percentage") or 0)
        slot["markup_percentage"] = float(option.get("markup_percentage") or slot.get("markup_percentage") or 0)
        slot["sheet_width_mm"] = float(option.get("sheet_width_mm") or slot.get("sheet_width_mm") or 0)
        slot["sheet_height_mm"] = float(option.get("sheet_height_mm") or slot.get("sheet_height_mm") or 0)
        slot["sheet_cost"] = float(option.get("sheet_cost") or slot.get("sheet_cost") or 0)
        slot["combine_same_method_layers"] = option.get("combine_same_method_layers", slot.get("combine_same_method_layers"))
        slot["combine_layers"] = option.get("combine_layers", slot.get("combine_layers"))
        slot["additive_layer_pricing"] = option.get("additive_layer_pricing", slot.get("additive_layer_pricing"))
        slot["same_method_layer_policy"] = option.get("same_method_layer_policy") or slot.get("same_method_layer_policy")
        slot["layer_pricing_mode"] = option.get("layer_pricing_mode") or slot.get("layer_pricing_mode")

        resolved_print_costing = _resolve_print_costing(option, slot, slot.get("calculated_print_cost") or 0)
        slot["platform_print_cost"] = resolved_print_costing["platform_print_cost"]
        slot["creator_print_price"] = resolved_print_costing["creator_print_price"]
        slot["platform_print_profit"] = resolved_print_costing["platform_print_profit"]
        slot["platform_print_margin_percent"] = resolved_print_costing["platform_print_margin_percent"]

    for group in groups or []:
        for slot in group.get("artworks") or []:
            enrich(slot)

    by_id = {slot.get("id"): slot for group in groups or [] for slot in group.get("artworks") or [] if slot.get("id")}

    for slot in flat_artworks or []:
        if slot.get("id") in by_id:
            slot.update(by_id[slot.get("id")])
        else:
            enrich(slot)


def _enrich_and_validate_product_artwork_slots(template: dict, global_print_options: list, groups: list, flat_artworks: list) -> None:
    _enrich_and_validate_product_artwork_slots_core(template, global_print_options, groups, flat_artworks)
    import sys
    routes_module = sys.modules[__name__]
    apply_combined_artwork_costing(routes_module, template, global_print_options, groups)
    by_id = {
        slot.get("id"): slot
        for group in groups or []
        for slot in group.get("artworks") or []
        if slot.get("id")
    }
    for slot in flat_artworks or []:
        if slot.get("id") in by_id:
            slot.update(by_id[slot.get("id")])


def _normalize_product_artwork_slot_core(row: dict, index: int = 0) -> dict:
    row = dict(row or {})
    if not row.get("id"):
        row["id"] = uid()
    row["sort_order"] = int(row.get("sort_order") or index)
    placement = row.get("placement") or {}
    if placement and not isinstance(placement, dict):
        placement = placement.model_dump()
    row["placement"] = placement or {
        "screen_id": row.get("screen_id") or "",
        "print_area_id": row.get("print_area_id") or "",
        "x": 0,
        "y": 0,
        "width": 100,
        "height": 100,
        "rotation": 0,
        "scale": 1,
    }
    if not row["placement"].get("print_area_id"):
        row["placement"]["print_area_id"] = row.get("print_area_id") or ""
    if not row["placement"].get("screen_id"):
        row["placement"]["screen_id"] = row.get("screen_id") or ""
    return row


def _normalize_product_artwork_slot(row: dict, index: int = 0) -> dict:
    slot = _normalize_product_artwork_slot_core(row, index)
    return materialize_text_slot(slot)


def _normalize_product_artwork_groups(groups: list, fallback_artworks: list, is_admin: bool = False) -> tuple[list, list]:
    """Normalise grouped artwork and return (groups, flattened_artworks)."""
    normalised_groups = []
    flattened = []

    for group_index, group in enumerate(groups or []):
        row = group if isinstance(group, dict) else group.model_dump()
        row = dict(row or {})
        if not row.get("id"):
            row["id"] = uid()
        row["label"] = row.get("label") or "Artwork group"
        row["scope_type"] = row.get("scope_type") or "custom"
        row["variation_ids"] = [str(v) for v in row.get("variation_ids") or [] if str(v).strip()]
        row["sort_order"] = int(row.get("sort_order") or group_index)
        row["artworks"] = [
            _normalize_product_artwork_slot(item if isinstance(item, dict) else item.model_dump(), item_index)
            for item_index, item in enumerate(row.get("artworks") or [])
            if (item if isinstance(item, dict) else item.model_dump()).get("print_area_id")
        ]
        primary_mockup = row.get("primary_mockup_image_url") or next((a.get("mockup_image_url") for a in row["artworks"] if a.get("mockup_image_url")), None)
        row["primary_mockup_image_url"] = primary_mockup
        normalised_groups.append(row)
        flattened.extend(row["artworks"])

    if not normalised_groups and fallback_artworks:
        fallback = [
            _normalize_product_artwork_slot(item if isinstance(item, dict) else item.model_dump(), item_index)
            for item_index, item in enumerate(fallback_artworks or [])
            if (item if isinstance(item, dict) else item.model_dump()).get("print_area_id")
        ]
        if fallback:
            normalised_groups.append({
                "id": "default-all",
                "label": "Default artwork",
                "scope_type": "all",
                "attribute_key": None,
                "attribute_value": None,
                "variation_ids": [],
                "inherits_from": None,
                "artworks": fallback,
                "primary_mockup_image_url": next((a.get("mockup_image_url") for a in fallback if a.get("mockup_image_url")), None),
                "sort_order": 0,
            })
            flattened.extend(fallback)

    return normalised_groups, flattened


def _resolve_artwork_group_for_variation(product: dict, variation_id: str, variation_attrs: dict) -> dict:
    groups = product.get("artwork_groups") or []
    if not groups:
        return {}

    # 1. exact variation/custom match
    for group in groups:
        if group.get("scope_type") in ("variation", "custom") and variation_id in (group.get("variation_ids") or []):
            return group

    # 2. attribute-level match, e.g. Colour = Red
    for group in groups:
        key = group.get("attribute_key")
        value = group.get("attribute_value")
        if group.get("scope_type") == "attribute" and key and value and str(variation_attrs.get(key, "")).lower() == str(value).lower():
            return group

    # 3. group with all scope
    for group in groups:
        if group.get("scope_type") == "all":
            return group

    return groups[0]


ARTWORK_REVIEW_STATUSES = {"pending_review", "approved", "rejected"}

def _artwork_slot_has_file(slot: dict) -> bool:
    return bool((slot or {}).get("original_url"))

def _product_artwork_slots(product_or_data: dict) -> list:
    """Return all uploaded artwork slots from grouped and flat product data."""
    seen = set()
    out = []
    for group in (product_or_data or {}).get("artwork_groups") or []:
        for slot in group.get("artworks") or []:
            if not _artwork_slot_has_file(slot):
                continue
            key = slot.get("id") or f"{group.get('id')}:{slot.get('print_area_id')}:{slot.get('original_url')}"
            if key in seen:
                continue
            seen.add(key)
            out.append(slot)
    for slot in (product_or_data or {}).get("artworks") or []:
        if not _artwork_slot_has_file(slot):
            continue
        key = slot.get("id") or f"flat:{slot.get('print_area_id')}:{slot.get('original_url')}"
        if key in seen:
            continue
        seen.add(key)
        out.append(slot)
    return out

def _derive_artwork_review_status(product_or_data: dict) -> str:
    slots = _product_artwork_slots(product_or_data)
    if not slots:
        return "not_required"
    statuses = [(slot.get("status") or "pending_review") for slot in slots]
    if any(status == "rejected" for status in statuses):
        return "rejected"
    if any(status != "approved" for status in statuses):
        return "pending_review"
    return "approved"

def _ensure_artwork_review_defaults(groups: list, flat_artworks: list, is_admin: bool = False) -> None:
    """Mutates artwork status defaults in grouped and flat artwork slots."""
    by_id = {}
    for group in groups or []:
        for slot in group.get("artworks") or []:
            if not _artwork_slot_has_file(slot):
                continue
            if not slot.get("status") or (is_admin and slot.get("status") == "pending_review"):
                slot["status"] = "approved" if is_admin else "pending_review"
            if slot.get("id"):
                by_id[slot["id"]] = slot
    for slot in flat_artworks or []:
        if not _artwork_slot_has_file(slot):
            continue
        if slot.get("id") in by_id:
            slot.update(by_id[slot["id"]])
        elif not slot.get("status") or (is_admin and slot.get("status") == "pending_review"):
            slot["status"] = "approved" if is_admin else "pending_review"

def _artwork_review_counts(product_or_data: dict) -> dict:
    slots = _product_artwork_slots(product_or_data)
    return {
        "total": len(slots),
        "pending_review": sum(1 for slot in slots if (slot.get("status") or "pending_review") == "pending_review"),
        "approved": sum(1 for slot in slots if slot.get("status") == "approved"),
        "rejected": sum(1 for slot in slots if slot.get("status") == "rejected"),
    }


def _variation_submission_keys(row: dict) -> list:
    attrs = row.get("attribute_values") or row.get("attributes") or {}
    attr_key = "|".join(f"{k}:{v}" for k, v in sorted(attrs.items()))

    keys = [
        row.get("template_variation_id"),
        row.get("id"),
        row.get("sku"),
        attr_key if attr_key else None,
    ]

    return [str(key) for key in keys if key is not None and str(key).strip()]


def _standard_template_product_variation(template: dict, submitted_variations: list | None = None) -> dict:
    submitted = next((row for row in submitted_variations or [] if isinstance(row, dict)), {})
    costing = _resolve_blank_costing(submitted or {}, template or {})
    return {
        "id": submitted.get("id") or "standard",
        "template_variation_id": submitted.get("template_variation_id"),
        "sku": submitted.get("sku"),
        "size": submitted.get("size") or "One Size",
        "color": submitted.get("color") or submitted.get("colour") or "Default",
        "attribute_values": submitted.get("attribute_values") or submitted.get("attributes") or {},
        "attributes": submitted.get("attributes") or submitted.get("attribute_values") or {},
        "stock_status": submitted.get("stock_status") or "made_to_order",
        "price_override": submitted.get("price_override"),
        "creator_blank_price": submitted.get("creator_blank_price") or costing["creator_blank_price"],
        "base_price": submitted.get("base_price") or costing["creator_blank_price"],
        "label": submitted.get("label") or "Standard",
    }


def _template_product_variations_with_overrides(submitted_variations: list, selected_variations: list) -> list:
    submitted_lookup = {}

    for row in submitted_variations or []:
        if not isinstance(row, dict):
            try:
                row = row.model_dump()
            except Exception:
                continue

        for key in _variation_submission_keys(row):
            submitted_lookup[key] = row

    out = []
    for template_variation in selected_variations or []:
        attrs = _variation_label_attrs(template_variation)
        attr_key = "|".join(f"{k}:{v}" for k, v in sorted(attrs.items()))

        submitted = (
            submitted_lookup.get(str(template_variation.get("id")))
            or submitted_lookup.get(str(template_variation.get("sku")))
            or submitted_lookup.get(attr_key)
            or {}
        )

        out.append(_template_variation_to_product_variation(template_variation, submitted))

    return out


async def _normalize_template_product_payload_core(db, data: dict, creator: dict, user: User, allow_admin_publish: bool = False) -> dict:
    """
    Normalizes sellable creator/admin products created from admin product templates.
    Keeps old product fields populated so Shop/ProductCard/Cart continue to work.
    """
    data = dict(data)
    template_id = data.get("template_id")

    if not template_id:
        if "variations" in data:
            data["variations"] = [v if isinstance(v, dict) else v.model_dump() for v in data.get("variations") or []]
        return data

    template = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not template:
        raise HTTPException(status_code=400, detail="Product template not found")

    if template.get("status") == "archived":
        raise HTTPException(status_code=400, detail="Archived templates cannot be used")

    selected_variation_ids = [str(v) for v in data.get("selected_template_variation_ids") or [] if str(v).strip()]
    template_variations = template.get("variations") or []

    if not selected_variation_ids and template_variations:
        selected_variation_ids = [v.get("id") for v in template_variations if v.get("status", "active") == "active"]

    selected_variations = [v for v in template_variations if v.get("id") in selected_variation_ids]
    if template_variations and not selected_variations:
        raise HTTPException(status_code=400, detail="Select at least one valid template variation")

    print_area_id = data.get("selected_print_area_id")
    print_area = None
    if print_area_id:
        print_area = next((a for a in template.get("print_areas") or [] if a.get("id") == print_area_id), None)
        if not print_area:
            raise HTTPException(status_code=400, detail="Selected print area is not valid for this template")

    global_print_options = await db.print_options.find({}, {"_id": 0}).to_list(500)
    print_option = _find_print_option_from_template_or_global(template, data.get("selected_print_option_id"), global_print_options)

    if data.get("selected_print_option_id") and not print_option:
        raise HTTPException(status_code=400, detail="Selected print option is not valid")

    if print_area and print_option:
        allowed = print_area.get("allowed_print_option_ids") or template.get("print_option_ids") or []
        if allowed and print_option.get("id") not in allowed:
            raise HTTPException(status_code=400, detail="Selected print method is not allowed for this print area")

    blank_costings = [_resolve_blank_costing(variation, template) for variation in selected_variations]
    if blank_costings:
        selected_blank_costing = max(blank_costings, key=lambda row: row["creator_blank_price"])
    else:
        selected_blank_costing = _resolve_blank_costing({}, template)

    blank_cost = selected_blank_costing["platform_blank_cost"]
    creator_blank_price = selected_blank_costing["creator_blank_price"]
    # Artwork can now exist in groups, with different print options per group/area.
    artwork_groups_input = data.get("artwork_groups") or []
    is_admin_user = user.role in ("super_admin", "admin")
    artwork_groups, grouped_flat_artworks = _normalize_product_artwork_groups(artwork_groups_input, data.get("artworks") or [], is_admin_user)
    _enrich_and_validate_product_artwork_slots(template, global_print_options, artwork_groups, grouped_flat_artworks)
    _ensure_artwork_review_defaults(artwork_groups, grouped_flat_artworks, is_admin=is_admin_user)

    calculated_print_jobs = aggregate_artwork_print_jobs(
        artwork_groups
    )

    if calculated_print_jobs:
        platform_print_cost = round(
            sum(row["platform_print_cost"] for row in calculated_print_jobs),
            2,
        )
        creator_print_price = round(
            sum(row["creator_print_price"] for row in calculated_print_jobs),
            2,
        )
    else:
        fallback_print = float((print_option or {}).get("print_cost_max") or data.get("print_cost") or 0)
        print_costing = _resolve_print_costing(print_option, None, fallback_print)
        platform_print_cost = print_costing["platform_print_cost"]
        creator_print_price = print_costing["creator_print_price"]

    print_cost = creator_print_price

    retail = float(data.get("selling_price") or 0)
    default_commission_rate = await _default_platform_commission_rate(db)
    commission_rate = _creator_platform_commission_rate(creator, default_commission_rate)
    commission_source = _creator_platform_commission_source(creator, default_commission_rate)
    costing = _platform_costing_breakdown(
        blank_cost,
        platform_print_cost,
        commission_rate,
        retail,
        quantity=1,
        creator_blank_price=creator_blank_price,
        creator_print_price=creator_print_price,
    )
    commission = costing["commission_unit"]
    production_cost = costing["production_unit_cost"]
    creator_profit = costing["creator_profit_unit"]

    normalized_artworks = grouped_flat_artworks

    explicit_mockup_selection = "mockup_images" in data
    supplied_mockups = list(data.get("mockup_images") or [])
    mockups = list(dict.fromkeys(
        image for image in supplied_mockups if image
    ))

    mockup = (
        data.get("primary_mockup_image_url")
        or data.get("mockup_image_url")
        or (mockups[0] if mockups else None)
        or next(
            (
                row.get("mockup_image_url")
                for row in normalized_artworks
                if row.get("mockup_image_url")
            ),
            None,
        )
        or _template_image_for_area(template, print_area)
    )

    if not explicit_mockup_selection:
        for artwork_row in normalized_artworks:
            image = artwork_row.get("mockup_image_url")
            if image and image not in mockups:
                mockups.append(image)

    if mockup and mockup not in mockups:
        mockups = [mockup, *mockups]

    data["artwork_review_status"] = _derive_artwork_review_status({**data, "artwork_groups": artwork_groups, "artworks": normalized_artworks})

    data.update({
        "category": data.get("category") or template.get("category") or "",
        "attribute_ids": data.get("attribute_ids") or template.get("attribute_ids") or [],
        "selected_template_variation_ids": selected_variation_ids,
        "variations": _template_product_variations_with_overrides(data.get("variations") or [], selected_variations) or data.get("variations") or ([] if template_variations else [_standard_template_product_variation(template, data.get("variations") or [])]),
        "print_cost": print_cost,
        "mockup_image_url": mockup,
        "primary_mockup_image_url": mockup,
        "mockup_images": mockups,
        "artworks": normalized_artworks,
        "artwork_groups": artwork_groups,
        "estimated_blank_cost": costing["blank_payout_unit"],
        "estimated_print_cost": costing["print_payout_unit"],
        "estimated_total_cost": costing["production_unit_cost"],

        "platform_blank_cost": costing["platform_blank_cost"],
        "creator_blank_price": costing["creator_blank_price"],
        "platform_print_cost": costing["platform_print_cost"],
        "creator_print_price": costing["creator_print_price"],
        "creator_product_cost": costing["creator_product_cost"],
        "customer_selling_price": retail,
        "platform_blank_profit": costing["platform_blank_profit"],
        "platform_print_profit": costing["platform_print_profit"],
        "estimated_platform_profit": costing["estimated_platform_profit"],

        "commission_rate": commission_rate,
        "estimated_commission": commission,
        "estimated_creator_profit": creator_profit,
        "pricing_override_approved": bool(data.get("pricing_override_approved") or False),
        "pricing_override_reason": data.get("pricing_override_reason"),
        "pricing_override_by": data.get("pricing_override_by"),
        "pricing_override_at": data.get("pricing_override_at"),
        "pricing_override_role": data.get("pricing_override_role"),
        "manual_pricing_overrides": data.get("manual_pricing_overrides") or {},
        "costing_breakdown": {
            "blank_supplier_cost": costing["blank_supplier_cost"],
            "platform_blank_cost": costing["platform_blank_cost"],
            "creator_blank_price": costing["creator_blank_price"],
            "platform_print_cost": costing["platform_print_cost"],
            "creator_print_price": costing["creator_print_price"],
            "platform_blank_profit": costing["platform_blank_profit"],
            "platform_print_profit": costing["platform_print_profit"],
            "estimated_platform_profit": costing["estimated_platform_profit"],
            "blank_markup_rate": 0.10,
            "print_markup_rate": 0.10,
            "blank_payout_unit": costing["blank_payout_unit"],
            "print_payout_unit": costing["print_payout_unit"],
            "production_subtotal_unit": costing["production_subtotal_unit"],
            "production_unit_cost": costing["production_unit_cost"],
            "minimum_selling_price": costing["minimum_selling_price"],
            "platform_fee_basis": "blank_plus_printing",
            "platform_commission_rate_percent": round(commission_rate * 100, 4),
            "platform_commission_source": commission_source,
        },
        "artwork_review_status": data.get("artwork_review_status") or "not_required",
        "publish_on_approval": bool(data.get("publish_on_approval") or False),
        "requires_creator_pricing_approval": bool(data.get("requires_creator_pricing_approval") or False),
        "creator_pricing_approval_status": data.get("creator_pricing_approval_status") or "not_required",
    })

    if not is_admin_user and template.get("requires_artwork", True):
        review_status = data.get("artwork_review_status") or _derive_artwork_review_status(data)
        if review_status == "not_required":
            review_status = "pending_review"
            data["artwork_review_status"] = review_status
        if review_status != "approved":
            data["published"] = False

    pricing_override_approved = bool(data.get("pricing_override_approved"))

    if data.get("published"):
        review_status = data.get("artwork_review_status") or _derive_artwork_review_status(data)
        if review_status == "not_required":
            raise HTTPException(status_code=400, detail="Artwork is required before publishing")
        if review_status != "approved":
            raise HTTPException(status_code=400, detail="Artwork must be approved before publishing")
        effective_rows = _product_variation_pricing_rows(data, template, commission_rate)
        pricing_below_minimum = any(float(row.get("effective_creator_amount") or 0) < 0 for row in effective_rows)
        if pricing_below_minimum and not pricing_override_approved:
            raise HTTPException(status_code=400, detail="Selling price is below the minimum profitable price")

    artwork = data.get("artwork") or {}

    if "placement" in data and data["placement"] and not isinstance(data["placement"], dict):
        data["placement"] = data["placement"].model_dump()

    if "artwork" in data and data["artwork"] and not isinstance(data["artwork"], dict):
        data["artwork"] = data["artwork"].model_dump()

    if "artworks" in data:
        data["artworks"] = [row if isinstance(row, dict) else row.model_dump() for row in data.get("artworks") or []]

    if "artwork_groups" in data:
        data["artwork_groups"] = [row if isinstance(row, dict) else row.model_dump() for row in data.get("artwork_groups") or []]

    # Keep legacy single-artwork fields populated from the first artwork slot for older screens/order logic.
    if data.get("artworks") and not (data.get("artwork") or {}).get("original_url"):
        first_artwork = next((row for row in data["artworks"] if row.get("original_url")), data["artworks"][0])
        data["artwork"] = {
            "original_url": first_artwork.get("original_url"),
            "file_name": first_artwork.get("file_name"),
            "mime_type": first_artwork.get("mime_type"),
            "status": first_artwork.get("status"),
            "notes": first_artwork.get("notes"),
        }
        data["placement"] = first_artwork.get("placement") or data.get("placement") or {}
        data["selected_print_area_id"] = data.get("selected_print_area_id") or first_artwork.get("print_area_id")
        data["selected_print_option_id"] = data.get("selected_print_option_id") or first_artwork.get("print_option_id")

    return data


async def normalize_template_product_payload(db, data: dict, creator: dict, user: User, allow_admin_publish: bool = False) -> dict:
    product_data = await normalize_builder_product_payload(
        db=db, data=data, creator=creator, user=user,
        allow_admin_publish=allow_admin_publish,
        core_normalizer=_normalize_template_product_payload_core,
    )
    return await apply_production_operation_pricing(
        db,
        product_data,
        resolve_marked_price=_resolve_marked_price,
        platform_costing_breakdown=_platform_costing_breakdown,
    )


@product_templates_router.get("")
async def public_product_templates(
    request: Request,
    category: Optional[str] = None,
    product_type_id: Optional[str] = None,
):
    from product_template_visibility import creator_template_query

    db = request.app.state.db
    q: Dict = creator_template_query({
        "status": "active",
    })

    if category:
        q["category"] = category
    if product_type_id:
        q["product_type_id"] = product_type_id

    docs = await db.product_templates.find(q, {"_id": 0}).sort("name", 1).to_list(500)
    return [_creator_safe_product_template_doc(d) for d in docs]


def _compact_creator_catalogue_template(template: dict) -> dict:
    """Remove editor-only configuration from a creator catalogue listing.

    Keep runtime scalar geometry, print-option IDs and image URL availability.
    Full manufacturing configuration is returned by the per-template endpoint.
    """
    compact = dict(template)
    variations = []
    for variation in template.get("variations") or []:
        row = dict(variation)
        overrides = row.get("print_area_overrides") or {}
        if isinstance(overrides, dict):
            slim_overrides = {}
            for key, value in overrides.items():
                if key == "__production_configuration__" and isinstance(value, dict):
                    screens = []
                    for screen in value.get("screens") or value.get("mockup_screens") or []:
                        if isinstance(screen, dict):
                            screens.append({
                                k: v for k, v in screen.items()
                                if k in ("id", "name", "view_key", "view", "screen_view",
                                         "image_url", "status", "archived", "deleted",
                                         "disabled", "sort_order")
                            })
                    areas = []
                    for area in value.get("print_areas") or []:
                        if not isinstance(area, dict):
                            continue
                        # Preserve numeric print geometry, availability, area
                        # identifiers and print-option linkage. Drop nested
                        # editor/media blobs while retaining small shape arrays.
                        area_keys = (
                            "id", "name", "area_key", "view_key", "screen_view",
                            "screen_id", "status", "archived", "deleted", "disabled",
                            "shape", "shape_type", "x", "y", "width", "height",
                            "x_pct", "y_pct", "width_pct", "height_pct",
                            "width_mm", "height_mm", "print_width_mm",
                            "print_height_mm", "print_area_width_mm",
                            "print_area_height_mm", "allowed_print_option_ids",
                            "rotation", "rotation_deg", "points", "polygon_points",
                            "radius", "radius_pct", "radius_mm",
                        )
                        areas.append({k: area[k] for k in area_keys if k in area})
                    slim_overrides[key] = {
                        "version": value.get("version", 3),
                        "screens": screens,
                        "print_areas": areas,
                    }
                elif isinstance(value, dict):
                    # Legacy per-area overrides remain runtime inputs.
                    slim_overrides[key] = {
                        k: v for k, v in value.items()
                        if isinstance(v, (str, int, float, bool, type(None)))
                    }
            row["print_area_overrides"] = slim_overrides
        variations.append(row)
    compact["variations"] = variations
    return compact


# Read-only, creator-safe lightweight listing. The full template route remains unchanged
# for editing, costing and production. Only catalogue-card data crosses the wire.
@product_templates_router.get("/catalogue-cards")
async def creator_catalogue_cards(
    request: Request,
    category: Optional[str] = None,
    product_type_id: Optional[str] = None,
):
    from product_template_visibility import creator_template_query

    db = request.app.state.db
    query = creator_template_query({"status": "active"})
    if category:
        query["category"] = category
    if product_type_id:
        query["product_type_id"] = product_type_id

    # Keep variation pricing inputs but return a slim runtime representation
    # instead of 900+ complete manufacturing configuration snapshots.
    projection = dict(PRODUCT_TEMPLATE_LIST_PROJECTION)
    projection.update({
        "title": 1,
        "category_id": 1,
        "category_slug": 1,
        "supplier_brand": 1,
        "description": 1,
        "short_description": 1,
        "variations.name": 1,
        "variations.label": 1,
        "variations.attribute_values": 1,
        "variations.options": 1,
        "variations.size": 1,
        "variations.colour": 1,
        "variations.color": 1,
        "variations.colour_hex": 1,
        "variations.color_hex": 1,
        "variations.swatch_hex": 1,
        "variations.hex": 1,
    })
    docs = await db.product_templates.find(query, projection).sort("name", 1).to_list(500)
    return [
        _compact_creator_catalogue_template(_creator_safe_product_template_doc(doc))
        for doc in docs
    ]


@product_templates_router.get("/{template_id}")
async def public_product_template(
    template_id: str,
    request: Request,
):
    from product_template_visibility import creator_template_query

    db = request.app.state.db
    doc = await db.product_templates.find_one(
        creator_template_query({
            "id": template_id,
            "status": "active",
        }),
        {"_id": 0},
    )

    if not doc:
        raise HTTPException(status_code=404, detail="Product template not found")

    return _creator_safe_product_template_doc(doc)



# =============================================================================
# PRODUCTS
# =============================================================================

products_router = APIRouter(prefix="/products")


@products_router.post("", response_model=Product)
async def create_product(
    payload: ProductCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_products")

    from product_template_visibility import (
        can_access_hidden_templates,
        creator_template_query,
    )

    if (
        payload.template_id
        and not can_access_hidden_templates(user)
    ):
        available_template = await db.product_templates.find_one(
            creator_template_query({
                "id": payload.template_id,
                "status": "active",
            }),
            {
                "_id": 0,
                "id": 1,
            },
        )

        if not available_template:
            raise HTTPException(
                status_code=400,
                detail="Product template is not available to creators",
            )

    data = await normalize_template_product_payload(
        db=db,
        data=payload.model_dump(),
        creator=creator,
        user=user,
        allow_admin_publish=False,
    )

    if data.get("review_submission_status") == REVIEW_DRAFT:
        data, _ = reset_product_artwork_review(
            data,
            submission_status=REVIEW_DRAFT,
        )

    default_printer = await db.printers.find_one({"status": "active"}, {"_id": 0})
    slug = slugify(data["title"]) + "-" + uid()[:4]

    if not data.get("variations"):
        if data.get("template_id"):
            template = await db.product_templates.find_one({"id": data.get("template_id")}, {"_id": 0}) or {}
            data["variations"] = [_standard_template_product_variation(template, [])]
        else:
            data["variations"] = [
                ProductVariation(size="M", color="Black").model_dump(),
                ProductVariation(size="L", color="Black").model_dump(),
                ProductVariation(size="XL", color="Black").model_dump(),
            ]

    now = utcnow()
    product = Product(
        **data,
        band_id=creator["id"],
        slug=slug,
        assigned_printer_id=default_printer["id"] if default_printer else None,
        created_by_user_id=user.id,
        created_by_role=user.role,
        created_at=now,
        updated_at=now,
    )

    await db.products.insert_one(iso_dates(product.model_dump()))
    return product


@products_router.get("", response_model=List[Product])
async def list_products(
    request: Request,
    published: bool = True,
    band_id: Optional[str] = None,
):
    db = request.app.state.db
    q = {}

    if published:
        q["published"] = True

    if band_id:
        q["band_id"] = band_id

    public_creator_docs = await db.creators.find(public_creator_discovery_query(), {"_id": 0, "id": 1}).to_list(500)
    public_creator_ids = [creator["id"] for creator in public_creator_docs if creator.get("id")]
    if band_id:
        if band_id not in public_creator_ids:
            return []
    else:
        q["band_id"] = {"$in": public_creator_ids}

    docs = await db.products.find(q, {"_id": 0}).sort("created_at", -1).to_list(500)
    return [Product(**_decorate_product_effective_pricing(d)) for d in docs]


@products_router.get("/mine", response_model=List[Product])
async def my_products(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_products")
    docs = await db.products.find({"band_id": creator["id"]}, {"_id": 0}).to_list(500)
    return [Product(**_decorate_product_effective_pricing(d)) for d in docs]


@products_router.post("/{product_id}/approve-pricing", response_model=Product)
async def approve_product_pricing_update(
    product_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    creator = await get_band_for_product_access(db, user, product, permission="manage_products")
    if not creator:
        raise HTTPException(status_code=403, detail="Not your product")

    now = utcnow().isoformat()
    updates = {
        "requires_creator_pricing_approval": False,
        "creator_pricing_approval_status": "approved",
        "updated_at": now,
    }

    await db.products.update_one({"id": product_id}, {"$set": updates})
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})
    template = None
    if doc.get("template_id"):
        template = await db.product_templates.find_one({"id": doc.get("template_id")}, {"_id": 0})
    return Product(**_decorate_product_effective_pricing(doc, template=template))


@products_router.get("/{product_id}", response_model=Product)
async def get_product(
    product_id: str,
    request: Request,
):
    db = request.app.state.db
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="Product not found")

    template = None
    if doc.get("template_id"):
        template = await db.product_templates.find_one({"id": doc.get("template_id")}, {"_id": 0})
    return Product(**_decorate_product_effective_pricing(doc, template=template))


@products_router.post("/{product_id}/submit-review", response_model=Product)
async def submit_product_for_review(
    product_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    creator = await get_band_for_product_access(db, user, product, permission="manage_products")
    if not creator:
        raise HTTPException(status_code=403, detail="Not your product")

    if review_is_locked(product):
        raise HTTPException(status_code=409, detail="This product is already in review")
    if product.get("artwork_review_status") == "approved":
        raise HTTPException(status_code=409, detail="Artwork is already approved. Publish the product instead of resubmitting unchanged artwork.")

    if not (product.get("title") or "").strip():
        raise HTTPException(status_code=400, detail="Add a product title before sending for review")
    if not float(product.get("selling_price") or 0):
        raise HTTPException(status_code=400, detail="Set a selling price before sending for review")
    if not (product.get("mockup_images") or []):
        raise HTTPException(status_code=400, detail="Generate at least one mockup before sending for review")

    now = utcnow().isoformat()
    submitted, artwork_count = reset_product_artwork_review(
        product,
        submission_status=REVIEW_SUBMITTED,
        submitted_at=now,
    )
    if artwork_count == 0:
        raise HTTPException(status_code=400, detail="Add artwork before sending for review")

    update_doc = {
        "artwork_groups": submitted.get("artwork_groups") or [],
        "artworks": submitted.get("artworks") or [],
        "artwork": submitted.get("artwork"),
        "artwork_review_status": submitted.get("artwork_review_status"),
        "artwork_review_notes": None,
        "review_submission_status": REVIEW_SUBMITTED,
        "review_submitted_at": now,
        "published": False,
        "updated_at": now,
    }
    await db.products.update_one({"id": product_id}, {"$set": iso_dates(update_doc)})
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})
    template = None
    if doc.get("template_id"):
        template = await db.product_templates.find_one({"id": doc.get("template_id")}, {"_id": 0})
    return Product(**_decorate_product_effective_pricing(doc, template=template))


def _restore_unchanged_artwork_review_flat(existing: list, incoming: list) -> list:
    old = {row.get("id"): row for row in existing if row.get("id")}
    review_fields = ("status", "reviewed_by_user_id", "reviewed_at", "review_note", "rejection_reason")
    output = []
    for row in incoming:
        copy = dict(row)
        previous = old.get(row.get("id"))
        if previous:
            for field in review_fields:
                if field in previous:
                    copy[field] = previous[field]
                else:
                    copy.pop(field, None)
        output.append(copy)
    return output


def _restore_unchanged_artwork_review(existing_groups: list, incoming_groups: list) -> list:
    old_slots = [slot for group in existing_groups for slot in group.get("artworks") or []]
    return [
        {**group, "artworks": _restore_unchanged_artwork_review_flat(old_slots, group.get("artworks") or [])}
        for group in incoming_groups
    ]


@products_router.patch("/{product_id}", response_model=Product)
async def update_product(
    product_id: str,
    payload: ProductUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    creator = await get_band_for_product_access(db, user, product, permission="manage_products")
    if not creator:
        raise HTTPException(status_code=403, detail="Not your product")

    updates = payload.model_dump(exclude_none=True)

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if user.role not in ("super_admin", "admin") and review_is_locked(product):
        raise HTTPException(
            status_code=409,
            detail="This product is in review and cannot be edited until review is complete",
        )

    is_creator_edit = user.role not in ("super_admin", "admin")
    merged = {**product, **updates}
    artwork_changed = is_creator_edit and (
        artwork_review_signature(product) != artwork_review_signature(merged)
        or (updates.get("template_id") is not None and updates["template_id"] != product.get("template_id"))
    )
    if is_creator_edit:
        # Approval and publication are server-owned, not client-controlled.
        for field in (
            "artwork_review_status", "artwork_review_notes", "review_submission_status",
            "review_submitted_at", "published", "publish_on_approval",
        ):
            merged[field] = product.get(field)
        # A dedicated publish PATCH is an explicit creator action.
        # Ordinary Studio saves send published=False as stale form state,
        # so only allow publication toggles through a dedicated PATCH.
        if not artwork_changed and set(updates) == {"published"}:
            merged["published"] = bool(updates["published"])
        if artwork_changed:
            # Changed artwork must become a draft before publish validation runs.
            merged["published"] = False
            merged["review_submission_status"] = REVIEW_DRAFT
            merged["review_submitted_at"] = None
            merged, _ = reset_product_artwork_review(
                merged, submission_status=REVIEW_DRAFT
            )
        else:
            merged["artwork_groups"] = _restore_unchanged_artwork_review(
                product.get("artwork_groups") or [], merged.get("artwork_groups") or []
            )
            merged["artworks"] = _restore_unchanged_artwork_review_flat(
                product.get("artworks") or [], merged.get("artworks") or []
            )
    normalized = await normalize_template_product_payload(
        db=db,
        data=merged,
        creator=creator,
        user=user,
        allow_admin_publish=user.role in ("super_admin", "admin"),
    )

    if artwork_changed:
        normalized, _ = reset_product_artwork_review(
            normalized,
            submission_status=REVIEW_DRAFT,
        )

    update_doc = {k: v for k, v in normalized.items() if k not in ("id", "band_id", "slug", "created_at", "created_by_user_id", "created_by_role")}
    update_doc["updated_at"] = utcnow().isoformat()

    await db.products.update_one({"id": product_id}, {"$set": update_doc})
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})
    template = None
    if doc.get("template_id"):
        template = await db.product_templates.find_one({"id": doc.get("template_id")}, {"_id": 0})
    return Product(**_decorate_product_effective_pricing(doc, template=template))


@products_router.delete("/{product_id}")
async def delete_product(
    product_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})

    if not product:
        raise HTTPException(status_code=404, detail="Not found")

    allowed = await user_can_access_band(db, user, product["band_id"], permission="manage_products")
    if not allowed:
        raise HTTPException(status_code=403, detail="Not your product")

    await db.products.delete_one({"id": product_id})
    await db.artworks.delete_many({"product_id": product_id})

    return {"status": "deleted"}


# =============================================================================
# ARTWORK
# =============================================================================

artworks_router = APIRouter(prefix="/artworks")


@artworks_router.post("/upload", response_model=ArtworkFile)
async def upload_artwork(
    request: Request,
    product_id: str = Form(...),
    placement: str = Form("front"),
    notes: str = Form(""),
    dimensions: str = Form(""),
    dpi: int = Form(300),
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
):
    db = request.app.state.db

    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    allowed = await user_can_access_band(db, user, product["band_id"], permission="manage_products")
    if not allowed:
        raise HTTPException(status_code=403, detail="Not your product")

    url = await save_upload(file, f"artwork/{product_id}", allowed=ALLOWED_ARTWORK)
    is_admin_user = user.role in ("super_admin", "admin")
    slot_status = "approved" if is_admin_user else "pending_review"

    art = ArtworkFile(
        product_id=product_id,
        file_url=url,
        file_name=file.filename or "artwork",
        placement=placement,
        notes=notes,
        dimensions=dimensions or None,
        dpi=dpi,
        status="approved" if is_admin_user else "pending",
    )

    await db.artworks.insert_one(iso_dates(art.model_dump()))

    template = None
    if product.get("template_id"):
        template = await db.product_templates.find_one({"id": product.get("template_id")}, {"_id": 0})

    if template:
        print_areas = template.get("print_areas") or []
        selected_area_id = product.get("selected_print_area_id")
        area = next((row for row in print_areas if row.get("id") == selected_area_id), None)
        area = area or next((row for row in print_areas if row.get("required")), None)
        area = area or (print_areas[0] if print_areas else None)

        if area and area.get("id"):
            global_print_options = await db.print_options.find({}, {"_id": 0}).to_list(500)
            area_allowed_options = [str(option_id) for option_id in area.get("allowed_print_option_ids") or [] if str(option_id).strip()]
            selected_option_id = product.get("selected_print_option_id")
            option_id = selected_option_id if selected_option_id in area_allowed_options else None
            option_id = option_id or (area_allowed_options[0] if area_allowed_options else None)
            option_id = option_id or ((template.get("print_option_ids") or [None])[0])
            option_id = option_id or next((row.get("id") for row in template.get("print_options") or [] if row.get("id")), None)

            slot = {
                "id": f"art-{uid()[:14]}",
                "print_area_id": area.get("id"),
                "print_option_id": option_id,
                "screen_id": area.get("screen_id") or "",
                "screen_view": area.get("screen_view") or area.get("view_key") or placement,
                "original_url": url,
                "file_name": file.filename or "artwork",
                "mime_type": file.content_type or "",
                "status": slot_status,
                "dpi": dpi,
                "notes": notes or "Creator uploaded artwork",
                "placement": {
                    "screen_id": area.get("screen_id") or "",
                    "print_area_id": area.get("id"),
                    "x": 0,
                    "y": 0,
                    "width": 100,
                    "height": 100,
                    "rotation": 0,
                    "scale": 1,
                },
            }

            groups = product.get("artwork_groups") or []
            default_group = next((group for group in groups if group.get("id") == "default-all"), None)
            if not default_group:
                default_group = {
                    "id": "default-all",
                    "label": "Default artwork",
                    "scope_type": "all",
                    "attribute_key": None,
                    "attribute_value": None,
                    "variation_ids": [],
                    "inherits_from": None,
                    "artworks": [],
                    "primary_mockup_image_url": None,
                    "sort_order": 0,
                }
                groups.append(default_group)

            default_group.setdefault("artworks", []).append(slot)
            groups, flat_artworks = _normalize_product_artwork_groups(groups, [], is_admin=is_admin_user)
            _enrich_and_validate_product_artwork_slots(template, global_print_options, groups, flat_artworks)
            _ensure_artwork_review_defaults(groups, flat_artworks, is_admin=False)

            product_update = {
                "artwork_groups": groups,
                "artworks": flat_artworks,
                "artwork_review_status": _derive_artwork_review_status({**product, "artwork_groups": groups, "artworks": flat_artworks}),
                "selected_print_area_id": product.get("selected_print_area_id") or area.get("id"),
                "selected_print_option_id": product.get("selected_print_option_id") or option_id,
                "updated_at": utcnow().isoformat(),
            }
            if flat_artworks:
                first_artwork = next((row for row in flat_artworks if row.get("original_url")), flat_artworks[0])
                product_update["artwork"] = {
                    "original_url": first_artwork.get("original_url"),
                    "file_name": first_artwork.get("file_name"),
                    "mime_type": first_artwork.get("mime_type"),
                    "status": first_artwork.get("status"),
                    "notes": first_artwork.get("notes"),
                }
                mockups = product.get("mockup_images") or []
                if (
                    not mockups
                    and first_artwork.get("mockup_image_url")
                ):
                    product_update["mockup_images"] = [
                        first_artwork.get("mockup_image_url")
                    ]
                    product_update["mockup_image_url"] = first_artwork.get(
                        "mockup_image_url"
                    )
                    product_update["primary_mockup_image_url"] = first_artwork.get(
                        "mockup_image_url"
                    )

            if not is_admin_user and product_update["artwork_review_status"] != "approved":
                product_update["published"] = False

            await db.products.update_one({"id": product_id}, {"$set": iso_dates(product_update)})

    return art


@artworks_router.get("/product/{product_id}", response_model=List[ArtworkFile])
async def list_artwork(
    product_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db

    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    allowed = await user_can_access_band(db, user, product["band_id"], permission="manage_products")
    if not allowed and user.role != "super_admin":
        raise HTTPException(status_code=403, detail="Not your product")

    docs = await db.artworks.find({"product_id": product_id}, {"_id": 0}).to_list(100)
    return [ArtworkFile(**d) for d in docs]


@artworks_router.patch("/{artwork_id}/status", response_model=ArtworkFile)
async def update_artwork_status(
    artwork_id: str,
    status: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    if status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="Invalid status")

    db = request.app.state.db
    await db.artworks.update_one({"id": artwork_id}, {"$set": {"status": status}})

    doc = await db.artworks.find_one({"id": artwork_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Artwork not found")

    return ArtworkFile(**doc)


# =============================================================================
# FILE UPLOAD
# =============================================================================

files_router = APIRouter(prefix="/files")


@files_router.post("/image")
async def upload_image(
    file: UploadFile = File(...),
    subdir: str = Form("general"),
    user: User = Depends(get_current_user),
):
    url = await save_upload(file, f"images/{subdir}", allowed=ALLOWED_IMAGE)
    return {"url": url}


# =============================================================================
# ORDERS / CHECKOUT
# =============================================================================

orders_router = APIRouter(prefix="/orders")


def _first(value, fallback=None):
    return value if value not in (None, "") else fallback


def _find_by_id(rows, item_id):
    if not item_id:
        return None
    for row in rows or []:
        if row.get("id") == item_id:
            return row
    return None


def _money_round(value) -> float:
    return round(float(value or 0), 2)


def _platform_markup(value, rate: float = 0.10) -> float:
    return _money_round(float(value or 0) * (1 + rate))


def _resolve_marked_price(
    platform_cost: float,
    explicit_creator_price: Optional[float] = None,
    markup_type: Optional[str] = "manual",
    markup_value: Optional[float] = 0,
    default_rate: float = 0.10,
) -> float:
    """
    Resolve the price charged into the creator builder.

    platform_cost:
        The true internal/platform cost.

    explicit_creator_price:
        The actual creator-facing cost, if manually supplied.

    markup_type:
        manual, percentage, or fixed_amount.

    Backwards compatible fallback:
        If no creator price/markup is supplied, apply the old 10% markup.
    """
    platform_cost = float(platform_cost or 0)

    if explicit_creator_price not in (None, ""):
        try:
            creator_price = float(explicit_creator_price or 0)
            if creator_price > 0:
                return _money_round(creator_price)
        except (TypeError, ValueError):
            pass

    try:
        markup_value = float(markup_value or 0)
    except (TypeError, ValueError):
        markup_value = 0

    markup_type = markup_type or "manual"

    if markup_type == "percentage" and markup_value:
        return _money_round(platform_cost * (1 + (markup_value / 100)))

    if markup_type == "fixed_amount" and markup_value:
        return _money_round(platform_cost + markup_value)

    return _platform_markup(platform_cost, default_rate)


def _resolve_blank_costing(variation: Optional[dict] = None, template: Optional[dict] = None) -> dict:
    """
    Resolve blank costing using the new platform/creator split while preserving
    legacy fields.

    Important rule:
    If a variation has its own platform/cost/base_blank_cost, its creator price
    must be calculated from that variation cost unless the variation itself has
    an explicit creator_blank_price.

    This prevents a lower template-level creator price from creating negative
    profit on more expensive variations.
    """
    variation = variation or {}
    template = template or {}

    variation_platform_cost = (
        variation.get("platform_blank_cost")
        or variation.get("base_blank_cost")
        or variation.get("cost")
    )

    template_platform_cost = (
        template.get("platform_blank_cost")
        or template.get("base_blank_cost")
        or template.get("base_price")
    )

    platform_cost = variation_platform_cost or template_platform_cost or 0

    explicit_creator_price = variation.get("creator_blank_price")
    if explicit_creator_price in (None, "", 0) and not variation_platform_cost:
        explicit_creator_price = template.get("creator_blank_price")

    creator_price = _resolve_marked_price(
        platform_cost,
        explicit_creator_price,
        variation.get("platform_blank_markup_type") or template.get("platform_blank_markup_type") or "manual",
        variation.get("platform_blank_markup_value") or template.get("platform_blank_markup_value") or 0,
        default_rate=0.10,
    )

    platform_cost = _money_round(platform_cost)
    creator_price = _money_round(creator_price)
    profit = _money_round(creator_price - platform_cost)
    margin_percent = _money_round((profit / platform_cost) * 100) if platform_cost else 0

    return {
        "platform_blank_cost": platform_cost,
        "creator_blank_price": creator_price,
        "platform_blank_profit": profit,
        "platform_blank_margin_percent": margin_percent,
    }


def _resolve_print_costing(print_option: Optional[dict] = None, artwork_slot: Optional[dict] = None, fallback_print_cost: float = 0) -> dict:
    """
    Resolve print costing using the new platform/creator split while preserving
    legacy print_cost_max / calculated_print_cost fields.

    Supports:
    - fixed / legacy print_cost_max
    - area_fixed_rate using width_mm x height_mm x cost_per_cm2
    - full_sheet / area_from_sheet when sheet dimensions and sheet cost exist
    """
    print_option = print_option or {}
    artwork_slot = artwork_slot or {}

    calculation_type = (
        artwork_slot.get("calculation_type")
        or print_option.get("calculation_type")
        or ""
    )

    width_mm = (
        artwork_slot.get("print_width_mm")
        or artwork_slot.get("width_mm")
        or artwork_slot.get("placement_box_width_mm")
        or print_option.get("width_mm")
        or 0
    )
    height_mm = (
        artwork_slot.get("print_height_mm")
        or artwork_slot.get("height_mm")
        or artwork_slot.get("placement_box_height_mm")
        or print_option.get("height_mm")
        or 0
    )

    try:
        width_mm = float(width_mm or 0)
        height_mm = float(height_mm or 0)
    except (TypeError, ValueError):
        width_mm = 0
        height_mm = 0

    area_cm2 = 0
    if width_mm > 0 and height_mm > 0:
        area_cm2 = (width_mm * height_mm) / 100

    calculated_platform_cost = 0

    if calculation_type == "area_fixed_rate" and area_cm2:
        calculated_platform_cost = area_cm2 * float(print_option.get("cost_per_cm2") or artwork_slot.get("cost_per_cm2") or 0)

    elif calculation_type in ("area_from_sheet", "full_sheet") and area_cm2:
        sheet_width_mm = float(print_option.get("sheet_width_mm") or artwork_slot.get("sheet_width_mm") or 0)
        sheet_height_mm = float(print_option.get("sheet_height_mm") or artwork_slot.get("sheet_height_mm") or 0)
        sheet_cost = float(print_option.get("sheet_cost") or artwork_slot.get("sheet_cost") or 0)
        sheet_area_cm2 = ((sheet_width_mm * sheet_height_mm) / 100) if sheet_width_mm and sheet_height_mm else 0

        if calculation_type == "full_sheet" and sheet_cost:
            calculated_platform_cost = sheet_cost
        elif sheet_area_cm2 and sheet_cost:
            calculated_platform_cost = (area_cm2 / sheet_area_cm2) * sheet_cost

    waste_percentage = float(print_option.get("waste_percentage") or artwork_slot.get("waste_percentage") or 0)
    if calculated_platform_cost and waste_percentage:
        calculated_platform_cost = calculated_platform_cost * (1 + (waste_percentage / 100))

    minimum_print_cost = float(print_option.get("minimum_print_cost") or artwork_slot.get("minimum_print_cost") or 0)
    if calculated_platform_cost and minimum_print_cost:
        calculated_platform_cost = max(calculated_platform_cost, minimum_print_cost)

    platform_cost = (
        artwork_slot.get("platform_print_cost")
        or artwork_slot.get("calculated_print_cost")
        or artwork_slot.get("raw_print_cost")
        or print_option.get("platform_print_cost")
        or calculated_platform_cost
        or print_option.get("print_cost_max")
        or fallback_print_cost
        or 0
    )

    creator_price = _resolve_marked_price(
        platform_cost,
        artwork_slot.get("creator_print_price") or print_option.get("creator_print_price"),
        print_option.get("platform_print_markup_type") or "manual",
        print_option.get("platform_print_markup_value") or 0,
        default_rate=0.10,
    )

    platform_cost = _money_round(platform_cost)
    creator_price = _money_round(creator_price)
    profit = _money_round(creator_price - platform_cost)
    margin_percent = _money_round((profit / platform_cost) * 100) if platform_cost else 0

    return {
        "platform_print_cost": platform_cost,
        "creator_print_price": creator_price,
        "platform_print_profit": profit,
        "platform_print_margin_percent": margin_percent,
        "area_cm2": _money_round(area_cm2),
        "calculation_type": calculation_type,
    }


def _minimum_selling_price_for_cost(
    production_cost: float,
    commission_rate: float,
) -> float:
    return _money_round(
        total_cost_to_produce(production_cost, commission_rate)
    )


def _platform_costing_breakdown(
    blank_supplier_cost: float,
    platform_print_cost: float,
    commission_rate: float,
    selling_price: float = 0,
    quantity: int = 1,
    creator_blank_price: Optional[float] = None,
    creator_print_price: Optional[float] = None,
) -> dict:
    """
    Platform fee model:

    production subtotal = creator-facing blank + creator-facing printing
    platform fee = production subtotal × configured rate
    creator cost to produce = production subtotal + platform fee

    Retail selling price does not change the platform fee.
    """

    qty = max(int(quantity or 1), 1)

    platform_blank_cost = _money_round(blank_supplier_cost)
    platform_print_cost = _money_round(platform_print_cost)

    blank_payout_unit = _resolve_marked_price(
        platform_blank_cost,
        creator_blank_price,
        default_rate=0.10,
    )
    print_payout_unit = _resolve_marked_price(
        platform_print_cost,
        creator_print_price,
        default_rate=0.10,
    )

    production_subtotal_unit = _money_round(
        blank_payout_unit + print_payout_unit
    )
    rate = float(normalize_rate(commission_rate))
    commission_unit = _money_round(
        production_fee_amount(production_subtotal_unit, rate)
    )
    creator_product_cost = _money_round(
        total_cost_to_produce(production_subtotal_unit, rate)
    )

    platform_unit_cost = _money_round(
        platform_blank_cost + platform_print_cost
    )
    blank_profit_unit = _money_round(
        blank_payout_unit - platform_blank_cost
    )
    print_profit_unit = _money_round(
        print_payout_unit - platform_print_cost
    )
    estimated_platform_profit_unit = _money_round(
        blank_profit_unit + print_profit_unit + commission_unit
    )

    retail = float(selling_price or 0)
    creator_profit_unit = _money_round(
        creator_amount_for_sale(
            retail,
            production_subtotal_unit,
            rate,
        )
    )

    return {
        "blank_supplier_cost": platform_blank_cost,
        "platform_print_cost": platform_print_cost,
        "blank_payout_unit": blank_payout_unit,
        "print_payout_unit": print_payout_unit,

        "platform_blank_cost": platform_blank_cost,
        "creator_blank_price": blank_payout_unit,
        "creator_print_price": print_payout_unit,
        "platform_blank_profit_unit": blank_profit_unit,
        "platform_print_profit_unit": print_profit_unit,
        "platform_unit_cost": platform_unit_cost,
        "production_subtotal_unit": production_subtotal_unit,
        "creator_product_cost": creator_product_cost,
        "estimated_platform_profit_unit": estimated_platform_profit_unit,

        "production_unit_cost": creator_product_cost,
        "minimum_selling_price": creator_product_cost,
        "commission_rate": rate,
        "commission_unit": commission_unit,
        "creator_profit_unit": creator_profit_unit,

        "production_cost": _money_round(creator_product_cost * qty),
        "printer_payout": _money_round(production_subtotal_unit * qty),
        "platform_commission": _money_round(commission_unit * qty),
        "creator_profit": _money_round(creator_profit_unit * qty),

        "platform_blank_profit": _money_round(blank_profit_unit * qty),
        "platform_print_profit": _money_round(print_profit_unit * qty),
        "estimated_platform_profit": _money_round(
            estimated_platform_profit_unit * qty
        ),
        "platform_fee_basis": "blank_plus_printing",
    }


def _variation_label(variation: dict) -> str:
    attrs = variation.get("attributes") or variation.get("attribute_values") or {}
    if attrs:
        return " / ".join(f"{k}: {v}" for k, v in attrs.items() if str(v).strip())
    parts = [variation.get("size"), variation.get("color"), variation.get("sku")]
    return " / ".join(str(p) for p in parts if p) or "Variation"


def _manual_pricing_key(variation: Optional[dict] = None) -> str:
    if not variation:
        return "default"
    for key in ("id", "template_variation_id", "sku"):
        value = variation.get(key)
        if value:
            return str(value)
    return "default"


def _manual_pricing_overrides(product: Optional[dict] = None) -> dict:
    overrides = (product or {}).get("manual_pricing_overrides") or {}
    return overrides if isinstance(overrides, dict) else {}


def _active_manual_pricing_override(product: dict, variation: Optional[dict] = None) -> tuple[str, Optional[dict]]:
    overrides = _manual_pricing_overrides(product)
    exact_key = _manual_pricing_key(variation)
    for key in (exact_key, "default"):
        override = overrides.get(key)
        if isinstance(override, dict) and override.get("enabled") is True:
            return key, override
    return exact_key, None


def _safe_non_negative_number(value: Any, field_name: str, allow_none: bool = True) -> Optional[float]:
    if value is None or value == "":
        if allow_none:
            return None
        raise HTTPException(status_code=400, detail=f"{field_name} is required")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field_name} must be numeric")
    if number < 0:
        raise HTTPException(status_code=400, detail=f"{field_name} must be zero or greater")
    return _money_round(number)


def _effective_product_pricing(
    product: dict,
    variation: Optional[dict] = None,
    template: Optional[dict] = None,
    commission_rate: Optional[float] = None,
    quantity: int = 1,
) -> dict:
    variation_key, override = _active_manual_pricing_override(product, variation)
    template_variation = None
    if template and variation:
        template_variation = (
            _find_by_id((template or {}).get("variations") or [], variation.get("template_variation_id"))
            or _find_by_id((template or {}).get("variations") or [], variation.get("id"))
        )

    blank_costing = _resolve_blank_costing(template_variation or variation, template)
    calculated_base_cost = _money_round(blank_costing.get("creator_blank_price") or product.get("creator_blank_price") or product.get("estimated_blank_cost") or 0)
    calculated_platform_blank_cost = _money_round(blank_costing.get("platform_blank_cost") or product.get("platform_blank_cost") or 0)
    calculated_print_cost = _money_round(product.get("creator_print_price") or product.get("print_cost") or product.get("estimated_print_cost") or 0)
    calculated_platform_print_cost = _money_round(product.get("platform_print_cost") or calculated_print_cost)
    calculated_selling_price = _money_round(
        (variation or {}).get("price_override")
        if (variation or {}).get("price_override") is not None
        else product.get("selling_price") or product.get("customer_selling_price") or 0
    )

    manual_active = bool(override)
    effective_base_cost = _money_round(override.get("base_product_cost") if manual_active and override.get("base_product_cost") is not None else calculated_base_cost)
    effective_print_cost = _money_round(override.get("print_cost") if manual_active and override.get("print_cost") is not None else calculated_print_cost)
    effective_selling_price = _money_round(override.get("selling_price") if manual_active and override.get("selling_price") is not None else calculated_selling_price)
    rate = float(commission_rate if commission_rate is not None else product.get("commission_rate") or 0.15)

    costing = _platform_costing_breakdown(
        calculated_platform_blank_cost,
        calculated_platform_print_cost,
        rate,
        effective_selling_price,
        quantity,
        creator_blank_price=effective_base_cost,
        creator_print_price=effective_print_cost,
    )
    creator_amount = _money_round(
        override.get("creator_amount")
        if manual_active and override.get("creator_amount") is not None
        else costing["creator_profit_unit"]
    )

    return {
        "variation_key": variation_key,
        "variation_label": _variation_label(variation or {}) if variation else "Default product pricing",
        "calculated_base_product_cost": calculated_base_cost,
        "calculated_print_cost": calculated_print_cost,
        "calculated_selling_price": calculated_selling_price,
        "calculated_minimum_selling_price": _minimum_selling_price_for_cost(calculated_base_cost + calculated_print_cost, rate),
        "calculated_creator_amount": _money_round(
            creator_amount_for_sale(
                calculated_selling_price,
                calculated_base_cost + calculated_print_cost,
                rate,
            )
        ),
        "effective_base_product_cost": effective_base_cost,
        "effective_print_cost": effective_print_cost,
        "effective_selling_price": effective_selling_price,
        "effective_platform_commission_amount": costing["commission_unit"],
        "effective_creator_amount": creator_amount,
        "effective_minimum_selling_price": costing["minimum_selling_price"],
        "manual_override_active": manual_active,
        "manual_override_reason": override.get("reason") if manual_active else None,
        "manual_override_updated_by": override.get("updated_by") if manual_active else None,
        "manual_override_updated_by_role": override.get("updated_by_role") if manual_active else None,
        "manual_override_updated_at": override.get("updated_at") if manual_active else None,
        "manual_override": override if manual_active else None,
        "costing": costing,
    }


def _product_variation_pricing_rows(product: dict, template: Optional[dict] = None, commission_rate: Optional[float] = None) -> List[dict]:
    variations = product.get("variations") or []
    if not variations:
        variations = [{"id": "default", "attribute_values": {}, "size": "Default", "color": ""}]
    return [
        _effective_product_pricing(product, variation, template, commission_rate, quantity=1)
        for variation in variations
    ]


def _decorate_product_effective_pricing(product: dict, *, template: Optional[dict] = None, expose_manual_overrides: bool = False) -> dict:
    doc = {**(product or {})}
    rows = _product_variation_pricing_rows(doc, template, doc.get("commission_rate"))
    rows_by_key = {row["variation_key"]: row for row in rows}
    default_row = rows_by_key.get("default") or (rows[0] if rows else _effective_product_pricing(doc, None, template, doc.get("commission_rate")))

    doc["effective_selling_price"] = default_row["effective_selling_price"]
    doc["effective_creator_amount"] = default_row["effective_creator_amount"]
    doc["manual_pricing_override_active"] = any(row["manual_override_active"] for row in rows)
    decorated_variations = []
    for variation in doc.get("variations") or []:
        key = _manual_pricing_key(variation)
        row = rows_by_key.get(key) or rows_by_key.get("default") or default_row
        decorated_variations.append({
            **variation,
            "effective_selling_price": row["effective_selling_price"],
            "effective_creator_amount": row["effective_creator_amount"],
            "manual_pricing_override_active": row["manual_override_active"],
        })
    doc["variations"] = decorated_variations
    if not expose_manual_overrides:
        doc.pop("manual_pricing_overrides", None)
    return doc


async def _product_pricing_control_response(db, product: dict) -> dict:
    template = None
    if product.get("template_id"):
        template = await db.product_templates.find_one({"id": product.get("template_id")}, {"_id": 0})
    creator = await db.creators.find_one({"id": product.get("band_id")}, {"_id": 0})
    rate = float(product.get("commission_rate") or _creator_platform_commission_rate(creator, DEFAULT_PLATFORM_COMMISSION_RATE))
    rows = _product_variation_pricing_rows(product, template, rate)
    return {
        "product": _decorate_product_effective_pricing(product, template=template, expose_manual_overrides=True),
        "creator": {
            "id": (creator or {}).get("id"),
            "name": (creator or {}).get("name") or (creator or {}).get("display_name"),
            "commission_rate": rate,
        },
        "commission_rate": rate,
        "manual_pricing_overrides": _manual_pricing_overrides(product),
        "variations": rows,
    }




AREA_KEY_EQUIVALENTS = {
    "front": {"front", "front_full", "left_chest", "right_chest", "pocket"},
    "front_full": {"front", "front_full"},
    "back": {"back", "back_full"},
    "back_full": {"back", "back_full"},
    "sleeve": {"sleeve", "left_sleeve", "right_sleeve"},
    "left_sleeve": {"sleeve", "left_sleeve", "right_sleeve"},
    "right_sleeve": {"sleeve", "left_sleeve", "right_sleeve"},
    "neck_label": {"neck_label"},
    "pocket": {"pocket", "front"},
}


def _normalised_area_key_from_text(value: str) -> str:
    key = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")

    if "neck" in key and "label" in key:
        return "neck_label"
    if "left" in key and "sleeve" in key:
        return "left_sleeve"
    if "right" in key and "sleeve" in key:
        return "right_sleeve"
    if "sleeve" in key:
        return "sleeve"
    if "back" in key:
        return "back_full" if "full" in key else "back"
    if "front" in key:
        return "front_full" if "full" in key or "a4" in key else "front"
    if "pocket" in key:
        return "pocket"

    return key


def _area_key_for_snapshot_slot_or_area(slot_or_area: dict) -> str:
    row = slot_or_area or {}
    return _normalised_area_key_from_text(
        row.get("area_key")
        or row.get("view_key")
        or row.get("screen_view")
        or row.get("name")
        or row.get("print_size")
        or ""
    )


def _area_keys_equivalent(left: str, right: str) -> bool:
    left_key = _normalised_area_key_from_text(left)
    right_key = _normalised_area_key_from_text(right)

    if not left_key or not right_key:
        return False

    if left_key == right_key:
        return True

    return right_key in AREA_KEY_EQUIVALENTS.get(left_key, {left_key}) or left_key in AREA_KEY_EQUIVALENTS.get(right_key, {right_key})


def _filter_prices_by_area_key(template: dict, prices: list, wanted_area_key: str) -> list:
    if not wanted_area_key:
        return prices

    area_by_id = {
        str(area.get("id")): area
        for area in (template or {}).get("print_areas") or []
        if area.get("id")
    }

    matches = []
    for price in prices or []:
        price_area = area_by_id.get(str(price.get("print_area_id") or ""))
        price_area_key = _area_key_for_snapshot_slot_or_area(price_area or {"area_key": price.get("area_key")})

        if _area_keys_equivalent(wanted_area_key, price_area_key):
            matches.append(price)

    return matches


def _primary_priced_artwork_slot_for_product(product: dict) -> dict:
    """Return the artwork slot that should drive printer pricing.

    Prefer the same slot the product marked as primary/top-level, then any uploaded slot.
    """
    selected_area_id = product.get("selected_print_area_id")
    selected_option_id = product.get("selected_print_option_id")

    slots = []
    for group in product.get("artwork_groups") or []:
        slots.extend(group.get("artworks") or [])
    slots.extend(product.get("artworks") or [])

    seen = set()
    unique_slots = []
    for slot in slots:
        key = slot.get("id") or f"{slot.get('print_area_id')}:{slot.get('print_option_id')}:{slot.get('original_url')}"
        if key in seen:
            continue
        seen.add(key)
        unique_slots.append(slot)

    if selected_area_id and selected_option_id:
        match = next(
            (
                slot for slot in unique_slots
                if slot.get("print_area_id") == selected_area_id
                and slot.get("print_option_id") == selected_option_id
                and slot.get("original_url")
            ),
            None,
        )
        if match:
            return match

    if selected_area_id:
        match = next(
            (
                slot for slot in unique_slots
                if slot.get("print_area_id") == selected_area_id
                and slot.get("print_option_id")
                and slot.get("original_url")
            ),
            None,
        )
        if match:
            return match

    return next((slot for slot in unique_slots if slot.get("print_option_id") and slot.get("original_url")), {}) or {}


PROVINCE_ALIASES = {
    "western cape": "western_cape",
    "wc": "western_cape",
    "cape town": "western_cape",
    "w cape": "western_cape",
    "eastern cape": "eastern_cape",
    "ec": "eastern_cape",
    "kwazulu natal": "kwazulu_natal",
    "kwazulu-natal": "kwazulu_natal",
    "kzn": "kwazulu_natal",
    "gauteng": "gauteng",
    "gp": "gauteng",
    "free state": "free_state",
    "fs": "free_state",
    "north west": "north_west",
    "nw": "north_west",
    "northern cape": "northern_cape",
    "nc": "northern_cape",
    "limpopo": "limpopo",
    "lp": "limpopo",
    "mpumalanga": "mpumalanga",
    "mp": "mpumalanga",
}


def _normalise_province(value: str) -> str:
    raw = str(value or "").strip().lower().replace("_", " ").replace("-", " ")
    raw = " ".join(raw.split())
    return PROVINCE_ALIASES.get(raw, raw.replace(" ", "_"))


def _delivery_province_from_shipping_address(shipping_address: Optional[dict]) -> str:
    address = shipping_address or {}
    return _normalise_province(
        address.get("state")
        or address.get("province")
        or address.get("region")
        or ""
    )


def _printer_province_key(printer: dict) -> str:
    return _normalise_province(
        printer.get("province")
        or printer.get("state")
        or printer.get("location")
        or ""
    )


def _capability_matrix_matches(printer: dict, method_key: str, area_key: str) -> bool:
    wanted_method = _normalise_print_method_key(method_key)
    wanted_area = _normalise_area_tag(area_key)

    for row in printer.get("capability_matrix") or []:
        if not row or row.get("active") is False:
            continue

        row_method = _normalise_print_method_key(row.get("method_key") or row.get("print_method") or row.get("method"))
        row_area = _normalise_area_tag(row.get("area_tag") or row.get("area_key") or row.get("tag"))

        if row_method == wanted_method and _area_keys_equivalent(wanted_area, row_area):
            return True

    # Compatibility fallback for existing printers where matrix is not populated yet.
    methods = [_normalise_print_method_key(value) for value in (printer.get("print_methods") or [])]
    areas = [_normalise_area_tag(value) for value in (printer.get("area_tags") or [])]

    if wanted_method in methods and not areas:
        return True

    return wanted_method in methods and any(_area_keys_equivalent(wanted_area, area) for area in areas)


async def _printer_active_workload_count(db, printer_id: str) -> int:
    active_statuses = [
        "paid",
        "awaiting_artwork_review",
        "sent_to_printer",
        "in_production",
        "ready_for_dispatch",
    ]

    return await db.orders.count_documents({
        "status": {"$in": active_statuses},
        "items": {
            "$elemMatch": {
                "printer_id": printer_id,
                "production_status": {"$in": ["pending", "accepted", "in_production", "ready"]},
            }
        },
    })


async def _best_capable_printer_for_product(
    db,
    product: dict,
    template: Optional[dict] = None,
    shipping_address: Optional[dict] = None,
) -> Optional[dict]:
    """Assign by capability first, then province, then workload.

    Rule:
    1. Printer must be active and match artwork method + area.
    2. Same province as delivery wins.
    3. If multiple remain, lowest active workload wins.
    4. If no same-province capable printer exists, use any capable active printer.
    """
    primary_slot = _primary_priced_artwork_slot_for_product(product)

    method_key = (
        primary_slot.get("method_key")
        or primary_slot.get("print_method")
        or ""
    )
    area_key = _area_key_for_snapshot_slot_or_area(primary_slot)

    if not area_key:
        area_id = primary_slot.get("print_area_id") or product.get("selected_print_area_id")
        if area_id and template:
            template_area = _find_by_id((template or {}).get("print_areas") or [], area_id) or {}
            area_key = _area_key_for_snapshot_slot_or_area(template_area)

    if not method_key:
        return None

    delivery_province = _delivery_province_from_shipping_address(shipping_address)

    printers = await db.printers.find(
        {"status": "active"},
        {"_id": 0},
    ).to_list(1000)

    capable = [
        printer for printer in printers
        if _capability_matrix_matches(printer, method_key, area_key)
    ]

    if not capable:
        return None

    same_province = [
        printer for printer in capable
        if delivery_province and _printer_province_key(printer) == delivery_province
    ]

    candidate_pool = same_province or capable

    ranked = []
    for printer in candidate_pool:
        workload = await _printer_active_workload_count(db, printer.get("id"))
        same_province_rank = 0 if delivery_province and _printer_province_key(printer) == delivery_province else 1
        ranked.append((same_province_rank, workload, printer.get("company_name") or "", printer))

    ranked.sort(key=lambda row: (row[0], row[1], row[2]))
    return ranked[0][3] if ranked else None


async def _best_printer_price_for_product(db, product: dict, template: Optional[dict] = None) -> Optional[dict]:
    """Return the lowest active printer price matching this product's template/area/method.

    Priority:
      1. Product assigned printer with exact template + artwork area + artwork print option
      2. Product assigned printer with template + artwork print option, any area
      3. Any printer with exact template + artwork area + artwork print option
      4. Any printer with template + artwork print option, any area
    """
    template_id = product.get("template_id")
    primary_slot = _primary_priced_artwork_slot_for_product(product)

    print_option_id = (
        primary_slot.get("print_option_id")
        or product.get("selected_print_option_id")
    )
    print_area_id = (
        primary_slot.get("print_area_id")
        or product.get("selected_print_area_id")
    )
    print_area_key = _area_key_for_snapshot_slot_or_area(primary_slot)

    if not print_area_key and print_area_id and template:
        template_area = _find_by_id((template or {}).get("print_areas") or [], print_area_id) or {}
        print_area_key = _area_key_for_snapshot_slot_or_area(template_area)

    if not template_id or not print_option_id:
        return None

    base_query = {
        "product_template_id": template_id,
        "print_option_id": print_option_id,
        "status": "active",
    }

    assigned_printer_id = product.get("assigned_printer_id")
    if assigned_printer_id:
        assigned_query = {**base_query, "printer_id": assigned_printer_id}
        if print_area_id:
            assigned_exact = await db.printer_template_prices.find_one({**assigned_query, "print_area_id": print_area_id}, {"_id": 0})
            if assigned_exact:
                return assigned_exact

        if print_area_key:
            assigned_candidates = await db.printer_template_prices.find(assigned_query, {"_id": 0}).to_list(500)
            assigned_key_matches = _filter_prices_by_area_key(template or {}, assigned_candidates, print_area_key)
            if assigned_key_matches:
                assigned_key_matches.sort(key=lambda row: float(row.get("total_price") or (float(row.get("blank_price") or 0) + float(row.get("print_price") or 0))))
                return assigned_key_matches[0]

        assigned_any = await db.printer_template_prices.find_one({
            **assigned_query,
            "$or": [
                {"print_area_id": {"$exists": False}},
                {"print_area_id": None},
                {"print_area_id": ""},
            ],
        }, {"_id": 0})
        if assigned_any:
            return assigned_any

        assigned_fallback = await db.printer_template_prices.find_one(assigned_query, {"_id": 0})
        if assigned_fallback:
            return assigned_fallback

    docs = []
    if print_area_id:
        docs = await db.printer_template_prices.find({**base_query, "print_area_id": print_area_id}, {"_id": 0}).to_list(500)

    if not docs and print_area_key:
        area_key_candidates = await db.printer_template_prices.find(base_query, {"_id": 0}).to_list(500)
        docs = _filter_prices_by_area_key(template or {}, area_key_candidates, print_area_key)

    if not docs:
        docs = await db.printer_template_prices.find({
            **base_query,
            "$or": [
                {"print_area_id": {"$exists": False}},
                {"print_area_id": None},
                {"print_area_id": ""},
            ],
        }, {"_id": 0}).to_list(500)

    if not docs:
        docs = await db.printer_template_prices.find(base_query, {"_id": 0}).to_list(500)

    if not docs:
        return None

    docs.sort(key=lambda row: float(row.get("total_price") or (float(row.get("blank_price") or 0) + float(row.get("print_price") or 0))))
    return docs[0]


def _merge_printer_price_into_snapshot(snapshot: dict, printer_price: Optional[dict], quantity: int) -> dict:
    if not printer_price:
        return snapshot

    qty = max(quantity, 1)
    blank_price = float(printer_price.get("blank_price") or 0)
    print_price = float(printer_price.get("print_price") or 0)
    total_unit = float(printer_price.get("total_price") or (blank_price + print_price))

    variation = dict(snapshot.get("variation") or {})
    variation["blank_cost"] = blank_price or variation.get("blank_cost") or 0

    print_option = dict(snapshot.get("print_option") or {})
    print_option["printer_price_id"] = printer_price.get("id")
    print_option["printer_print_price"] = print_price

    snapshot["variation"] = variation
    snapshot["print_option"] = print_option
    snapshot["printer_price_id"] = printer_price.get("id")
    snapshot["production_cost"] = total_unit * qty
    snapshot["printer_payout"] = total_unit * qty
    snapshot["printer_production_notes"] = printer_price.get("production_notes")
    return snapshot


def _snapshot_print_option_from_artwork_or_product(product: dict, template: dict, artwork: dict) -> dict:
    option_id = (
        artwork.get("print_option_id")
        or product.get("selected_print_option_id")
        or ""
    )

    option = _find_by_id(template.get("print_options") or [], option_id) or {}

    if not option and option_id:
        option = {"id": option_id}

    enriched = {
        **option,
        "id": option.get("id") or option_id,
        "print_method": artwork.get("print_method") or option.get("print_method") or option.get("method") or "",
        "method_key": artwork.get("method_key") or option.get("method_key") or "",
        "print_size": artwork.get("print_size") or option.get("print_size") or "",
        "print_cost_max": float(artwork.get("print_cost_max") or option.get("print_cost_max") or 0),
        "standard_print_size_key": artwork.get("standard_print_size_key") or option.get("standard_print_size_key") or "",
        "width_mm": artwork.get("width_mm") if artwork.get("width_mm") is not None else option.get("width_mm"),
        "height_mm": artwork.get("height_mm") if artwork.get("height_mm") is not None else option.get("height_mm"),
        "dpi": int(artwork.get("dpi") or option.get("dpi") or 300),
        "fit_mode": artwork.get("fit_mode") or option.get("fit_mode") or "contain",
        "production_notes": artwork.get("production_notes") or option.get("production_notes") or "",
        "print_positions": option.get("print_positions") or [],
    }

    return enriched


def _snapshot_print_area_from_artwork_or_product(product: dict, template: dict, artwork: dict) -> dict:
    area_id = (
        artwork.get("print_area_id")
        or product.get("selected_print_area_id")
        or ""
    )

    area = _find_by_id(template.get("print_areas") or [], area_id) or {}

    return {
        **area,
        "id": area.get("id") or area_id,
        "name": area.get("name") or artwork.get("area_key") or "",
        "area_key": artwork.get("area_key") or area.get("area_key") or area.get("view_key") or area.get("screen_view") or "",
        "screen_id": artwork.get("screen_id") or area.get("screen_id") or "",
        "screen_view": artwork.get("screen_view") or area.get("screen_view") or area.get("view_key") or "",
        "print_size": area.get("print_size") or artwork.get("print_size") or "",
        "x": area.get("x"),
        "y": area.get("y"),
        "width": area.get("width"),
        "height": area.get("height"),
        "width_mm": area.get("width_mm"),
        "height_mm": area.get("height_mm"),
        "dpi": area.get("dpi") or 300,
        "fit_mode": area.get("fit_mode") or "contain",
    }


def _build_production_snapshot_core(product: dict, template: Optional[dict], product_variation: Optional[dict], quantity: int) -> dict:
    template = template or {}
    product_variation = product_variation or {}

    selected_template_variation_ids = product.get("selected_template_variation_ids") or []
    template_variations = template.get("variations") or []
    selected_template_variation = None

    # Prefer the actual customer-selected product variation.
    # Older products may store many selected_template_variation_ids, so using
    # the first selected template variation can snapshot the wrong size/colour.
    if product_variation.get("attribute_values"):
        attrs = product_variation.get("attribute_values") or {}
        for row in template_variations:
            if (row.get("attributes") or {}) == attrs:
                selected_template_variation = row
                break

    if not selected_template_variation and product_variation.get("id"):
        selected_template_variation = _find_by_id(template_variations, product_variation.get("id"))

    if not selected_template_variation and selected_template_variation_ids:
        selected_template_variation = _find_by_id(template_variations, selected_template_variation_ids[0])

    if not selected_template_variation:
        selected_template_variation = product_variation

    artworks = product.get("artworks") or []
    artwork_group = _resolve_artwork_group_for_variation(
        product,
        selected_template_variation.get("id") or product_variation.get("id"),
        selected_template_variation.get("attributes") or product_variation.get("attribute_values") or {},
    )
    group_artworks = artwork_group.get("artworks") or []

    primary_artwork = next((row for row in group_artworks if row.get("print_area_id") == product.get("selected_print_area_id") and row.get("original_url")), None)
    if not primary_artwork:
        primary_artwork = next((row for row in group_artworks if row.get("original_url")), None)
    if not primary_artwork:
        primary_artwork = next((row for row in artworks if row.get("print_area_id") == product.get("selected_print_area_id") and row.get("original_url")), None)
    if not primary_artwork:
        primary_artwork = next((row for row in artworks if row.get("original_url")), None)

    artwork = primary_artwork or product.get("artwork") or {}
    print_area = _snapshot_print_area_from_artwork_or_product(product, template, artwork)
    print_option = _snapshot_print_option_from_artwork_or_product(product, template, artwork)

    placement = artwork.get("placement") or product.get("placement") or {}
    mockup_url = artwork.get("mockup_image_url") or product.get("primary_mockup_image_url") or product.get("mockup_image_url") or (product.get("mockup_images") or [None])[0] or template.get("product_image_url") or template.get("mockup_url")

    blank_costing = _resolve_blank_costing(selected_template_variation, template)

    primary_slot_print_costing = _resolve_print_costing(
        print_option,
        artwork,
        artwork.get("calculated_print_cost")
        or artwork.get("print_cost_max")
        or product.get("platform_print_cost")
        or product.get("print_cost")
        or 0,
    )

    blank_supplier_cost = float(
        product.get("platform_blank_cost")
        or blank_costing["platform_blank_cost"]
        or 0
    )
    creator_blank_price = float(
        product.get("creator_blank_price")
        or blank_costing["creator_blank_price"]
        or 0
    )

    platform_print_cost = float(
        product.get("platform_print_cost")
        or primary_slot_print_costing["platform_print_cost"]
        or 0
    )
    creator_print_price = float(
        product.get("creator_print_price")
        or primary_slot_print_costing["creator_print_price"]
        or 0
    )

    commission_rate = float(product.get("commission_rate") or 0.15)
    selling_price = float(product.get("selling_price") or product.get("customer_selling_price") or 0)

    costing = _platform_costing_breakdown(
        blank_supplier_cost,
        platform_print_cost,
        commission_rate,
        selling_price,
        quantity,
        creator_blank_price=creator_blank_price,
        creator_print_price=creator_print_price,
    )

    blank_cost = costing["blank_payout_unit"]
    print_cost = costing["print_payout_unit"]
    production_cost = costing["production_cost"]
    platform_commission = costing["platform_commission"]
    creator_profit = costing["creator_profit"]
    printer_payout = costing["printer_payout"]

    return {
        "template_id": template.get("id") or product.get("template_id"),
        "template_name": template.get("name"),
        "template_category": template.get("category"),
        "blank_brand": template.get("brand"),
        "blank_sku": template.get("blank_sku"),
        "supplier_name": template.get("supplier_name"),
        "supplier_url": template.get("supplier_url"),
        "supplier_notes": template.get("supplier_notes"),
        "product_image_url": template.get("product_image_url") or template.get("mockup_url"),
        "mockup_image_url": mockup_url,
        "selected_template_variation_ids": selected_template_variation_ids,
        "variation": {
            "id": selected_template_variation.get("id") or product_variation.get("id"),
            "label": _variation_label(selected_template_variation),
            "attributes": selected_template_variation.get("attributes") or product_variation.get("attribute_values") or {},
            "sku": selected_template_variation.get("sku") or product_variation.get("sku"),
            "supplier_sku": selected_template_variation.get("supplier_sku"),
            "blank_supplier_cost": costing["blank_supplier_cost"],
            "platform_blank_cost": costing["platform_blank_cost"],
            "creator_blank_price": costing["creator_blank_price"],
            "platform_blank_profit": costing["platform_blank_profit"],
            "blank_cost": blank_cost,
            "blank_payout_unit": costing["blank_payout_unit"],
            "size": product_variation.get("size") or selected_template_variation.get("size"),
            "color": product_variation.get("color") or selected_template_variation.get("color"),
        },
        "print_area": {
            "id": print_area.get("id"),
            "name": print_area.get("name"),
            "area_key": print_area.get("area_key"),
            "screen_id": print_area.get("screen_id"),
            "screen_view": print_area.get("screen_view"),
            "print_size": print_area.get("print_size"),
            "x": print_area.get("x"),
            "y": print_area.get("y"),
            "width": print_area.get("width"),
            "height": print_area.get("height"),
            "width_mm": print_area.get("width_mm"),
            "height_mm": print_area.get("height_mm"),
            "dpi": print_area.get("dpi") or 300,
            "fit_mode": print_area.get("fit_mode") or "contain",
        },
        "print_option": {
            "id": print_option.get("id") or product.get("selected_print_option_id"),
            "print_method": print_option.get("print_method") or print_option.get("method"),
            "method_key": print_option.get("method_key"),
            "print_size": print_option.get("print_size"),
            "print_cost_max": float(print_option.get("print_cost_max") or platform_print_cost or print_cost),
            "platform_print_cost": costing["platform_print_cost"],
            "creator_print_price": costing["creator_print_price"],
            "platform_print_profit": costing["platform_print_profit"],
            "standard_print_size_key": print_option.get("standard_print_size_key"),
            "width_mm": print_option.get("width_mm"),
            "height_mm": print_option.get("height_mm"),
            "dpi": print_option.get("dpi") or 300,
            "fit_mode": print_option.get("fit_mode") or "contain",
            "production_notes": print_option.get("production_notes") or "",
            "print_positions": print_option.get("print_positions") or [],
        },
        "artwork": {
            "id": artwork.get("id"),
            "print_area_id": artwork.get("print_area_id") or product.get("selected_print_area_id"),
            "print_option_id": artwork.get("print_option_id") or product.get("selected_print_option_id"),
            "print_method": artwork.get("print_method") or print_option.get("print_method"),
            "method_key": artwork.get("method_key") or print_option.get("method_key"),
            "print_size": artwork.get("print_size") or print_option.get("print_size"),
            "platform_print_cost": costing["platform_print_cost"],
            "creator_print_price": costing["creator_print_price"],
            "platform_print_profit": costing["platform_print_profit"],
            "standard_print_size_key": artwork.get("standard_print_size_key") or print_option.get("standard_print_size_key"),
            "width_mm": artwork.get("width_mm") or print_option.get("width_mm"),
            "height_mm": artwork.get("height_mm") or print_option.get("height_mm"),
            "dpi": artwork.get("dpi") or print_option.get("dpi") or 300,
            "fit_mode": artwork.get("fit_mode") or print_option.get("fit_mode") or "contain",
            "mockup_image_url": artwork.get("mockup_image_url"),
            "url": artwork.get("original_url") or product.get("artwork_file_url"),
            "file_name": artwork.get("file_name"),
            "mime_type": artwork.get("mime_type"),
            "status": artwork.get("status"),
            "notes": artwork.get("notes"),
        },
        "artwork_group": {
            "id": artwork_group.get("id"),
            "label": artwork_group.get("label"),
            "scope_type": artwork_group.get("scope_type"),
            "attribute_key": artwork_group.get("attribute_key"),
            "attribute_value": artwork_group.get("attribute_value"),
            "variation_ids": artwork_group.get("variation_ids") or [],
            "primary_mockup_image_url": artwork_group.get("primary_mockup_image_url"),
        },
        "artworks": [
            {
                "id": row.get("id"),
                "print_area_id": row.get("print_area_id"),
                "print_option_id": row.get("print_option_id"),
                "print_method": row.get("print_method"),
                "method_key": row.get("method_key"),
                "print_size": row.get("print_size"),
                "print_cost_max": row.get("print_cost_max"),
                "platform_print_cost": row.get("platform_print_cost"),
                "creator_print_price": row.get("creator_print_price"),
                "platform_print_profit": row.get("platform_print_profit"),
                "standard_print_size_key": row.get("standard_print_size_key"),
                "width_mm": row.get("width_mm"),
                "height_mm": row.get("height_mm"),
                "dpi": row.get("dpi") or 300,
                "fit_mode": row.get("fit_mode") or "contain",
                "screen_id": row.get("screen_id"),
                "screen_view": row.get("screen_view"),
                "url": row.get("original_url"),
                "file_name": row.get("file_name"),
                "mime_type": row.get("mime_type"),
                "status": row.get("status"),
                "placement": row.get("placement") or {},
                "mockup_image_url": row.get("mockup_image_url"),
                "notes": row.get("notes"),
            }
            for row in artworks
        ],
        "placement": placement,
        "costing_model": "platform_controlled_v1",
        "costing_breakdown": {
            "blank_supplier_cost": costing["blank_supplier_cost"],
            "platform_blank_cost": costing["platform_blank_cost"],
            "creator_blank_price": costing["creator_blank_price"],
            "platform_print_cost": costing["platform_print_cost"],
            "creator_print_price": costing["creator_print_price"],
            "platform_blank_profit": costing["platform_blank_profit"],
            "platform_print_profit": costing["platform_print_profit"],
            "estimated_platform_profit": costing["estimated_platform_profit"],
            "creator_product_cost": costing["creator_product_cost"],
            "blank_markup_rate": 0.10,
            "print_markup_rate": 0.10,
            "blank_payout_unit": costing["blank_payout_unit"],
            "print_payout_unit": costing["print_payout_unit"],
            "production_unit_cost": costing["production_unit_cost"],
            "minimum_selling_price": costing["minimum_selling_price"],
        },
        "production_cost": production_cost,
        "printer_payout": printer_payout,
        "creator_profit": creator_profit,
        "platform_commission": platform_commission,
        "platform_blank_profit": costing["platform_blank_profit"],
        "platform_print_profit": costing["platform_print_profit"],
        "estimated_platform_profit": costing["estimated_platform_profit"],
        "creator_product_cost": costing["creator_product_cost"],
    }


def _build_production_snapshot(product: dict, template, product_variation, quantity: int) -> dict:
    prepared_product = materialize_product_artworks(product or {})
    snapshot = _build_production_snapshot_core(prepared_product, template, product_variation, quantity)
    snapshot = copy_production_snapshot(prepared_product, snapshot)
    return copy_text_metadata_to_snapshot(snapshot, prepared_product)




class ManualOrderCreateItem(BaseModel):
    product_id: str
    variation_id: str
    quantity: int = 1


class ManualOrderCreate(BaseModel):
    items: List[ManualOrderCreateItem]
    shipping_address: ShippingAddress
    mark_paid: bool = True


async def _finalize_paid_manual_order(db, order: Order, order_items: List[OrderItem], user_id: Optional[str] = None) -> None:
    now = datetime.now(timezone.utc).isoformat()

    await db.orders.update_one(
        {"id": order.id},
        {"$set": {"payment_status": "paid", "status": "sent_to_printer", "updated_at": now}},
    )

    for item in order_items:
        await db.commissions.insert_one(iso_dates(Commission(
            order_id=order.id,
            order_item_id=item.id,
            band_id=item.band_id,
            amount=item.commission_amount,
            rate=item.commission_rate,
        ).model_dump()))

        if item.printer_id:
            await db.payouts.insert_one(iso_dates(Payout(
                printer_id=item.printer_id,
                order_id=order.id,
                order_item_id=item.id,
                amount=item.printer_payout,
            ).model_dump()))

    refreshed_order = await db.orders.find_one({"id": order.id}, {"_id": 0})
    if refreshed_order:
        await ensure_wallet_transactions_for_order(db, refreshed_order)

    pay = Payment(
        order_id=order.id,
        user_id=user_id,
        amount=order.total,
        provider="manual",
        provider_reference=new_reference(),
        status="completed",
        kind="order",
    )

    pdoc = iso_dates(pay.model_dump())
    pdoc["completed_at"] = now
    await db.payments.insert_one(pdoc)


async def _manual_order_cart_items_for_products(db, lines: List[ManualOrderCreateItem], allowed_band_id: Optional[str] = None) -> List[CartItem]:
    if not lines:
        raise HTTPException(status_code=400, detail="At least one item required")

    cart_items: List[CartItem] = []

    for line in lines:
        if line.quantity < 1:
            raise HTTPException(status_code=400, detail="Quantity must be at least 1")

        product = await db.products.find_one({"id": line.product_id}, {"_id": 0})
        if not product:
            raise HTTPException(status_code=400, detail=f"Product not found: {line.product_id}")

        if allowed_band_id and product.get("band_id") != allowed_band_id:
            raise HTTPException(status_code=403, detail="You can only create manual orders for your own products")

        variation = next((v for v in product.get("variations", []) if v.get("id") == line.variation_id), None)
        if not variation:
            raise HTTPException(status_code=400, detail=f"Variation not found for product: {product.get('title')}")

        template = None
        if product.get("template_id"):
            template = await db.product_templates.find_one({"id": product.get("template_id")}, {"_id": 0})
        effective_pricing = _effective_product_pricing(product, variation, template, product.get("commission_rate"), line.quantity)
        attrs = variation.get("attribute_values") or {}
        cart_items.append(CartItem(
            product_id=product["id"],
            product_title=product["title"],
            band_id=product["band_id"],
            variation_id=variation["id"],
            size=variation.get("size") or attrs.get("Size") or attrs.get("size") or "",
            color=variation.get("color") or attrs.get("Colour") or attrs.get("Color") or attrs.get("colour") or attrs.get("color") or "",
            unit_price=float(effective_pricing["effective_selling_price"] or 0),
            quantity=line.quantity,
            mockup_url=(product.get("mockup_images") or [None])[0],
        ))

    return cart_items


async def _create_manual_order_document(db, payload: ManualOrderCreate, user_id: Optional[str] = None, allowed_band_id: Optional[str] = None) -> Order:
    cart_items = await _manual_order_cart_items_for_products(db, payload.items, allowed_band_id=allowed_band_id)
    order_items, subtotal = await _build_order_items(db, cart_items)

    order = Order(
        buyer_id=None,
        buyer_email=payload.shipping_address.email,
        items=order_items,
        subtotal=subtotal,
        total=subtotal,
        shipping_address=payload.shipping_address,
        payment_provider="manual",
        status="pending_payment",
    )

    doc = order.model_dump()
    doc["created_at"] = doc["created_at"].isoformat()
    doc["updated_at"] = doc["updated_at"].isoformat()

    if selected_collection_slot:
        doc["collection_slot_id"] = selected_collection_slot.get("id")
        doc["collection_slot"] = selected_collection_slot
        doc["collection_location_name"] = selected_shipping.get("collection_location_name") or ""
        doc["collection_address"] = selected_shipping.get("collection_address") or ""
        doc["collection_instructions"] = selected_shipping.get("collection_instructions") or ""
    # Atomic reservation. The MongoDB _id index prevents two concurrent
    # requests with the same checkout attempt from creating separate orders.
    attempt_id = str(payload.checkout_attempt_id or "").strip()
    claim_id = hashlib.sha256(attempt_id.encode("utf-8")).hexdigest() if attempt_id else None
    if claim_id:
        fingerprint_data = payload.model_dump(exclude={"checkout_attempt_id"})
        payload_fingerprint = hashlib.sha256(
            json.dumps(fingerprint_data, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        try:
            await db.checkout_attempts.insert_one({
                "_id": claim_id,
                "fingerprint": payload_fingerprint,
                "state": "processing",
                "created_at": utcnow().isoformat(),
            })
        except DuplicateKeyError:
            for _ in range(30):
                prior = await db.checkout_attempts.find_one({"_id": claim_id})
                if prior and prior.get("fingerprint") != payload_fingerprint:
                    raise HTTPException(status_code=409, detail="This checkout attempt belongs to a different cart or address.")
                if prior and prior.get("state") == "completed" and prior.get("response"):
                    return prior["response"]
                await asyncio.sleep(0.5)
            raise HTTPException(
                status_code=409,
                detail="This checkout attempt is already being processed. Please wait and check your order confirmation before retrying.",
            )
    if claim_id:
        doc["checkout_attempt_id"] = claim_id
    await db.orders.insert_one(doc)
    if claim_id:
        await db.checkout_attempts.update_one(
            {"_id": claim_id}, {"$set": {"order_id": order.id}}
        )
    await add_order_event(
        db,
        order=doc,
        order_id=order.id,
        actor=None,
        kind="manual_order_created",
        title="Manual order created",
        message=f"Manual order {order.order_number} was created.",
        audience=["admin", "creator", "printer", "all"],
        metadata={"source": "manual", "total": order.total},
    )
    await queue_customer_order_email(
        db,
        order=doc,
        subject=f"Order {order.order_number} received",
        body=f"Your order {order.order_number} has been created. You will receive status updates as it moves through production.",
    )

    if payload.mark_paid:
        await _finalize_paid_manual_order(db, order, order_items, user_id=user_id)

    saved = await db.orders.find_one({"id": order.id}, {"_id": 0})
    return Order(**saved)


async def _build_order_items(db, items: List[CartItem], shipping_address: Optional[dict] = None) -> tuple[List[OrderItem], float]:
    out: List[OrderItem] = []
    subtotal = 0.0
    default_rate = await _default_platform_commission_rate(db)

    for ci in items:
        product = await db.products.find_one({"id": ci.product_id}, {"_id": 0})
        if not product:
            raise HTTPException(status_code=400, detail=f"Product not found: {ci.product_id}")

        creator = await db.creators.find_one({"id": product["band_id"]}, {"_id": 0})
        rate = _creator_platform_commission_rate(creator, default_rate)

        product_variation = None
        for v in product.get("variations", []) or []:
            if v.get("id") == ci.variation_id:
                product_variation = v
                break

        template = None
        if product.get("template_id"):
            template = await db.product_templates.find_one({"id": product.get("template_id")}, {"_id": 0})

        # Phase 3.8B: assignment is capability-controlled.
        # Pricing/payout remains platform-controlled.
        capable_printer = await _best_capable_printer_for_product(
            db,
            product,
            template,
            shipping_address,
        )

        printer_price = None  # legacy pricing is no longer used for payout or assignment
        assigned_printer_id = (
            product.get("assigned_printer_id")
            or (capable_printer or {}).get("id")
        )

        # Simple/manual products do not have template artwork slots, so the
        # capability matcher cannot infer a printer. For launch safety, route
        # them to the first active/default printer instead of leaving the order
        # unassigned.
        is_simple_manual_product = (
            product.get("product_mode") == "simple_manual"
            or product.get("production_mode") == "manual_no_template"
            or product.get("quick_product") is True
        )
        if is_simple_manual_product and not assigned_printer_id:
            default_printer = await db.printers.find_one({"status": "active"}, {"_id": 0})
            if default_printer:
                capable_printer = default_printer
                assigned_printer_id = default_printer.get("id")

        template_variation = None
        if template:
            template_variation = _find_by_id((template or {}).get("variations") or [], ci.variation_id)

        blank_costing = _resolve_blank_costing(
            template_variation or product_variation,
            template,
        )

        platform_blank_cost = float(product.get("platform_blank_cost") or blank_costing["platform_blank_cost"] or product.get("estimated_blank_supplier_cost") or product.get("blank_supplier_cost") or 0)
        creator_blank_price = float(product.get("creator_blank_price") or blank_costing["creator_blank_price"] or 0)

        primary_slot = _primary_priced_artwork_slot_for_product(product)
        primary_print_option = {}
        if template:
            primary_print_option = _snapshot_print_option_from_artwork_or_product(product, template, primary_slot)

        print_costing = _resolve_print_costing(
            primary_print_option,
            primary_slot,
            primary_slot.get("calculated_print_cost")
            or primary_slot.get("print_cost_max")
            or product.get("platform_print_cost")
            or product.get("print_cost")
            or 0,
        )

        platform_print_cost = float(
            product.get("platform_print_cost")
            or print_costing["platform_print_cost"]
            or 0
        )
        creator_print_price = float(
            product.get("creator_print_price")
            or print_costing["creator_print_price"]
            or 0
        )

        effective_pricing = _effective_product_pricing(product, product_variation, template, rate, ci.quantity)
        unit_price = float(effective_pricing["effective_selling_price"])
        costing = effective_pricing["costing"]

        print_cost = costing["print_payout_unit"]
        production_unit_cost = costing["production_unit_cost"]
        commission_amount = costing["commission_unit"]
        band_earnings = float(effective_pricing["effective_creator_amount"])
        printer_payout = costing["production_unit_cost"]

        production_snapshot = _build_production_snapshot(product, template, product_variation, ci.quantity)
        production_snapshot["costing_model"] = "platform_controlled_v2"
        production_snapshot["costing_breakdown"] = {
            "blank_supplier_cost": costing["blank_supplier_cost"],
            "platform_blank_cost": costing["platform_blank_cost"],
            "creator_blank_price": costing["creator_blank_price"],
            "platform_print_cost": costing["platform_print_cost"],
            "creator_print_price": costing["creator_print_price"],
            "platform_blank_profit": costing["platform_blank_profit"],
            "platform_print_profit": costing["platform_print_profit"],
            "estimated_platform_profit": costing["estimated_platform_profit"],
            "creator_product_cost": costing["creator_product_cost"],
            "blank_markup_rate": 0.10,
            "print_markup_rate": 0.10,
            "blank_payout_unit": costing["blank_payout_unit"],
            "print_payout_unit": costing["print_payout_unit"],
            "production_unit_cost": costing["production_unit_cost"],
            "minimum_selling_price": costing["minimum_selling_price"],
            "manual_pricing_override_active": effective_pricing["manual_override_active"],
            "manual_pricing_override_reason": effective_pricing["manual_override_reason"],
        }
        production_snapshot["production_cost"] = costing["production_cost"]
        production_snapshot["printer_payout"] = costing["printer_payout"]
        production_snapshot["platform_commission"] = costing["platform_commission"]
        production_snapshot["creator_profit"] = _money_round(band_earnings * ci.quantity)
        production_snapshot["platform_blank_profit"] = costing["platform_blank_profit"]
        production_snapshot["platform_print_profit"] = costing["platform_print_profit"]
        production_snapshot["estimated_platform_profit"] = costing["estimated_platform_profit"]
        production_snapshot["creator_product_cost"] = costing["creator_product_cost"]
        production_snapshot["assignment_model"] = "capability_province_v1"
        if capable_printer:
            production_snapshot["assigned_printer"] = {
                "id": capable_printer.get("id"),
                "company_name": capable_printer.get("company_name"),
                "city": capable_printer.get("city"),
                "province": capable_printer.get("province"),
                "province_key": _printer_province_key(capable_printer),
            }
            production_snapshot["delivery_province_key"] = _delivery_province_from_shipping_address(shipping_address)
        if printer_price:
            production_snapshot["printer_price_id_legacy_assignment"] = printer_price.get("id")

        artwork_file_url = (production_snapshot.get("artwork") or {}).get("url")

        oi = OrderItem(
            product_id=product["id"],
            product_title=product["title"],
            band_id=product["band_id"],
            printer_id=assigned_printer_id,
            variation_id=ci.variation_id,
            size=ci.size,
            color=ci.color,
            quantity=ci.quantity,
            unit_price=unit_price,
            print_cost_unit=print_cost,
            commission_rate=rate,
            commission_amount=commission_amount * ci.quantity,
            band_earnings=band_earnings * ci.quantity,
            printer_payout=printer_payout * ci.quantity,
            customization=ci.customization,
            artwork_file_url=artwork_file_url,
            production_snapshot=production_snapshot,
        )

        if not oi.artwork_file_url:
            art = await db.artworks.find_one(
                {"product_id": product["id"], "status": "approved"},
                {"_id": 0},
            )
            if art:
                oi.artwork_file_url = art["file_url"]
                if oi.production_snapshot:
                    oi.production_snapshot.artwork["url"] = art["file_url"]
                    oi.production_snapshot.artwork["file_name"] = art.get("file_name")
                    oi.production_snapshot.artwork["status"] = art.get("status")

        subtotal += unit_price * ci.quantity
        out.append(oi)

    return out, round(subtotal, 2)


@orders_router.post("/checkout", response_model=dict)
async def checkout(
    payload: CheckoutRequest,
    request: Request,
    user: User = Depends(optional_user),
):
    db = request.app.state.db

    if not payload.items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    shipping_address_data = payload.shipping_address.model_dump() if hasattr(payload.shipping_address, "model_dump") else payload.shipping_address
    order_items, subtotal = await _build_order_items(db, payload.items, shipping_address_data)
    shipping_quotes = await _shipping_quotes(db, subtotal=subtotal, shipping_address=payload.shipping_address.model_dump(), items=[item.model_dump() if hasattr(item, "model_dump") else dict(item) for item in (payload.items or [])])
    selected_shipping_key = (payload.shipping_method_key or (shipping_quotes[0]["key"] if shipping_quotes else "manual_shipping")).strip()
    selected_shipping = next((q for q in shipping_quotes if q.get("key") == selected_shipping_key), None)
    if not selected_shipping:
        raise HTTPException(status_code=400, detail="Selected shipping method is not available for this address/order")

    selected_collection_slot = None
    if selected_shipping.get("key") == "creator_bulk_collection":
        collection_slot_id = str(getattr(payload, "collection_slot_id", "") or "").strip()
        if not collection_slot_id:
            raise HTTPException(status_code=400, detail="Choose a collection slot for group collection")

        for slot in selected_shipping.get("slots") or []:
            if str(slot.get("id") or "") == collection_slot_id and slot.get("enabled") is not False:
                selected_collection_slot = slot
                break

        if not selected_collection_slot:
            raise HTTPException(status_code=400, detail="Selected collection slot is not available")

    shipping_total = float(selected_shipping.get("amount") or 0)
    order_total = round(float(subtotal or 0) + shipping_total, 2)

    order = Order(
        buyer_id=user.id if user else None,
        buyer_email=payload.shipping_address.email,
        items=order_items,
        subtotal=subtotal,
        shipping_total=shipping_total,
        total=order_total,
        shipping_method_key=selected_shipping.get("key"),
        shipping_adapter_key=selected_shipping.get("adapter_key"),
        shipping_method_name=selected_shipping.get("display_name"),
        shipping_method_type=selected_shipping.get("method_type"),
        shipping_tracking_url_template=selected_shipping.get("tracking_url_template"),
        group_delivery_batch_date=selected_shipping.get("group_delivery_batch_date"),
        group_delivery_interval_days=selected_shipping.get("group_delivery_interval_days"),
        group_delivery_point_name=selected_shipping.get("group_delivery_point_name"),
        group_delivery_address_line_1=selected_shipping.get("group_delivery_address_line_1"),
        group_delivery_suburb=selected_shipping.get("group_delivery_suburb"),
        group_delivery_town=selected_shipping.get("group_delivery_town"),
        group_delivery_province=selected_shipping.get("group_delivery_province"),
        group_delivery_postal_code=selected_shipping.get("group_delivery_postal_code"),
        group_delivery_customer_instructions=selected_shipping.get("group_delivery_customer_instructions"),
        shipping_address=payload.shipping_address,
        payment_provider=payload.payment_provider,
    )

    doc = order.model_dump()
    doc["created_at"] = doc["created_at"].isoformat()
    doc["updated_at"] = doc["updated_at"].isoformat()
    attempt_id = str(payload.checkout_attempt_id or "").strip()
    claim_id = hashlib.sha256(attempt_id.encode("utf-8")).hexdigest() if attempt_id else None
    if claim_id:
        fingerprint = hashlib.sha256(json.dumps(
            payload.model_dump(exclude={"checkout_attempt_id"}), sort_keys=True, default=str
        ).encode("utf-8")).hexdigest()
        try:
            await db.checkout_attempts.insert_one({
                "_id": claim_id, "fingerprint": fingerprint,
                "state": "processing", "created_at": utcnow().isoformat(),
            })
        except DuplicateKeyError:
            for _ in range(30):
                previous = await db.checkout_attempts.find_one({"_id": claim_id})
                if previous and previous.get("fingerprint") != fingerprint:
                    raise HTTPException(status_code=409, detail="Checkout attempt was already used for another cart.")
                if previous and previous.get("state") == "completed" and previous.get("response"):
                    return previous["response"]
                await asyncio.sleep(0.5)
            raise HTTPException(status_code=409, detail="Checkout is still processing; retry after checking the order confirmation.")
    if claim_id:
        doc["checkout_attempt_id"] = claim_id
    await db.orders.insert_one(doc)
    if claim_id:
        await db.checkout_attempts.update_one({"_id": claim_id}, {"$set": {"order_id": order.id}})
    await add_order_event(
        db,
        order=doc,
        actor=user,
        kind="order_created",
        title="Order created",
        message=f"Order {order.order_number} was created through checkout.",
        audience=["admin", "creator", "printer", "all"],
        metadata={"source": "checkout", "total": order.total},
    )
    # Receipt is queued only after the gateway attempt and existing-order
    # recovery link have been prepared successfully.

    gateway_key = (payload.payment_provider or "manual_eft").strip()
    gateway = await _get_gateway_config(db, gateway_key, masked=False)
    if not gateway.get("enabled"):
        raise HTTPException(status_code=400, detail="Selected payment method is not enabled")

    ref = new_reference()
    base = str(request.base_url).rstrip("/")
    tracking_url = tracking_url_for_order(request, doc)

    payment_status = "pending"
    payment_url = f"{base}/order-confirmation/{order.id}"
    payment_action = "manual"
    gateway_response: Dict[str, Any] = {}
    provider_payment_id = None

    adapter_order = {
        **doc,
        "id": order.id,
        "order_number": order.order_number,
        "buyer_email": order.buyer_email,
        "total": order.total,
        "subtotal": order.subtotal,
        "shipping_total": order.shipping_total,
        "tracking_token": doc.get("tracking_token"),
    }
    callback_url = f"{base}/order-confirmation/{order.id}?reference={ref}"
    urls = {
        "reference": ref,
        "return_url": callback_url,
        "success_url": callback_url,
        "cancel_url": f"{base}/checkout",
        "failure_url": f"{base}/order-confirmation/{order.id}?reference={ref}&payment=failed",
        "webhook_url": f"{base}/api/payments/webhooks/{gateway_key}",
    }

    try:
        adapter = get_payment_gateway_adapter(gateway_key)
    except KeyError:
        if gateway_key == "mock":
            provider = get_provider("mock")
            init = provider.initiate(
                amount=order.total,
                description=f"FandomForge Order {order.order_number}",
                reference=ref,
                return_url=callback_url,
                cancel_url=f"{base}/cart",
                notify_url=f"{base}/api/payments/webhook?provider=mock",
                email=order.buyer_email,
            )
            payment_url = init["payment_url"]
            gateway_response = init
            payment_action = "mock"
        else:
            raise HTTPException(status_code=400, detail="Payment gateway is not implemented yet")
    else:
        try:
            init = await adapter.initialize_payment(adapter_order, gateway, urls)
        except PaymentGatewayError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        ref = init.get("reference") or ref
        payment_url = init.get("payment_url") or payment_url
        payment_action = init.get("payment_action") or ("redirect" if init.get("hosted_checkout") else "manual")
        provider_payment_id = init.get("payment_id")
        gateway_response = init.get("manual_payment_details") or init.get("raw") or init

    payment = Payment(
        order_id=order.id,
        user_id=user.id if user else None,
        amount=order.total,
        provider=gateway_key,
        provider_reference=ref,
        status=payment_status,
        kind="order",
    )

    payment_doc = iso_dates(payment.model_dump())
    payment_doc["gateway_response"] = gateway_response
    payment_doc["provider_payment_id"] = provider_payment_id
    await db.payments.insert_one(payment_doc)
    await db.orders.update_one(
        {"id": order.id},
        {"$set": {
            "payment_id": payment.id,
            "payment_provider": gateway_key,
            "payment_reference": ref,
            "provider_payment_id": provider_payment_id,
        }},
    )

    checkout_response = {
        "order_id": order.id,
        "order_number": order.order_number,
        "tracking_token": doc.get("tracking_token"),
        "tracking_url": tracking_url,
        "payment_url": payment_url,
        "payment_action": payment_action,
        "gateway": _public_gateway_config(gateway),
        "provider": gateway_key,
        "reference": ref,
        "total": order.total,
        "manual_payment_details": gateway_response if gateway_key == "manual_eft" else None,
    }
    if claim_id:
        await db.checkout_attempts.update_one(
            {"_id": claim_id},
            {"$set": {
                "state": "completed", "response": checkout_response,
                "completed_at": utcnow().isoformat(),
            }},
        )
    # Only newly completed gateway checkouts enter the reminder lifecycle.
    # Legacy pending orders are never bulk-enrolled or cancelled.
    from pending_payment_worker import enabled as payment_recovery_enabled
    if gateway_key in {"payfast", "paystack", "peach"} and payment_recovery_enabled():
        await db.orders.update_one(
            {"id": order.id, "payment_id": payment.id, "payment_status": "pending"},
            {"$set": {
                "payment_recovery_enabled": True,
                "payment_reminder_stage": 0,
                "payment_recovery_version": "v1",
            }},
        )
        try:
            from pending_payment_recovery import order_received_email
            from pending_payment_routes import make_recovery_link
            from pending_payment_worker import origin as payment_recovery_origin
            saved_order = await db.orders.find_one({"id": order.id}, {"_id": 0})
            recovery_link = await make_recovery_link(
                db, saved_order, stage=0, origin=payment_recovery_origin(),
            )
            mail = order_received_email(saved_order, recovery_url=recovery_link)
            await queue_customer_order_email(
                db, order=saved_order, subject=mail["subject"],
                body=mail["body"], html_body=mail["html_body"],
            )
        except Exception:
            logging.getLogger("fandomforge.payment_recovery").exception(
                "Order recovery email failed for %s; checkout payment remains valid", order.id
            )
            await queue_customer_order_email(
                db, order=doc,
                subject=f"Order {order.order_number} received",
                body=f"We received your order. Track it here: {tracking_url_for_order(request, doc)}",
            )
    else:
        await queue_customer_order_email(
            db,
            order=doc,
            subject=f"Order {order.order_number} received",
            body=f"Your order {order.order_number} has been received. Track it here: {tracking_url_for_order(request, doc)}",
        )
    return checkout_response


@orders_router.post("/{order_id}/mock-complete", response_model=Order)
async def mock_complete(
    order_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    """Admin-only helper for controlled test payment completion."""
    if user.role != "super_admin":
        raise HTTPException(status_code=403, detail="Insufficient permission")

    db = request.app.state.db

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order["payment_status"] == "paid":
        return Order(**order)

    now = datetime.now(timezone.utc).isoformat()

    await db.orders.update_one(
        {"id": order_id},
        {"$set": {"payment_status": "paid", "status": "sent_to_printer", "updated_at": now}},
    )

    if order.get("payment_id"):
        await db.payments.update_one(
            {"id": order["payment_id"]},
            {"$set": {"status": "completed", "completed_at": now}},
        )

    for item in order["items"]:
        await db.commissions.insert_one(iso_dates(Commission(
            order_id=order_id,
            order_item_id=item["id"],
            band_id=item["band_id"],
            amount=item["commission_amount"],
            rate=item["commission_rate"],
        ).model_dump()))

        if item.get("printer_id"):
            await db.payouts.insert_one(iso_dates(Payout(
                printer_id=item["printer_id"],
                order_id=order_id,
                order_item_id=item["id"],
                amount=item["printer_payout"],
            ).model_dump()))

    refreshed_order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if refreshed_order:
        await ensure_wallet_transactions_for_order(db, refreshed_order)

    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**doc)


@orders_router.get("/mine", response_model=List[Order])
async def my_orders(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    docs = await db.orders.find({"buyer_id": user.id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return [Order(**d) for d in docs]


@orders_router.get("/creator", response_model=List[Order])
async def band_orders(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="view_orders")

    docs = await db.orders.find(
        {"items.band_id": creator["id"]},
        {"_id": 0},
    ).sort("created_at", -1).to_list(500)

    return [Order(**d) for d in docs]




@orders_router.post("/creator", response_model=Order)
async def create_band_manual_order(
    payload: ManualOrderCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_orders")
    return await _create_manual_order_document(
        db=db,
        payload=payload,
        user_id=user.id,
        allowed_band_id=creator["id"],
    )


@orders_router.get("/tracking/{tracking_token}")
async def public_order_tracking(
    tracking_token: str,
    request: Request,
):
    db = request.app.state.db
    doc = await db.orders.find_one({"tracking_token": tracking_token}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="Order tracking link not found")

    doc = await ensure_order_tracking_token(db, doc)
    return customer_order_payload(doc, request)


@orders_router.get("/{order_id}", response_model=Order)
async def get_order(
    order_id: str,
    request: Request,
):
    db = request.app.state.db
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="Not found")

    doc = await ensure_order_tracking_token(db, doc)
    doc = await _attach_order_payment_summary(db, doc)
    return Order(**doc)


@orders_router.patch("/{order_id}/status", response_model=Order)
async def update_order_status(
    order_id: str,
    payload: OrderStatusUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Not found")

    updates = {"updated_at": datetime.now(timezone.utc).isoformat()}

    if payload.status:
        if user.role not in ("super_admin", "printer"):
            raise HTTPException(status_code=403, detail="Insufficient permission")
        updates["status"] = payload.status

    if payload.item_id and (payload.item_production_status or payload.tracking_number or payload.courier_name or payload.tracking_url or payload.waybill_number):
        items = order["items"]

        for i, item in enumerate(items):
            if item["id"] == payload.item_id:
                if user.role == "printer":
                    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})
                    if not pr or pr["id"] != item.get("printer_id"):
                        raise HTTPException(status_code=403, detail="Not assigned")

                if payload.item_production_status:
                    items[i]["production_status"] = payload.item_production_status

                if payload.tracking_number:
                    items[i]["tracking_number"] = payload.tracking_number
                    if not payload.tracking_url:
                        generated_url = _tracking_url_from_template(order.get("shipping_tracking_url_template"), payload.tracking_number)
                        if generated_url:
                            items[i]["tracking_url"] = generated_url
                if payload.courier_name:
                    items[i]["courier_name"] = payload.courier_name
                if payload.tracking_url:
                    items[i]["tracking_url"] = payload.tracking_url
                if payload.waybill_number:
                    items[i]["waybill_number"] = payload.waybill_number
                if payload.item_production_status == "shipped" and not items[i].get("dispatched_at"):
                    items[i]["dispatched_at"] = datetime.now(timezone.utc).isoformat()

                break

        updates["items"] = items

    if payload.tracking_number or payload.courier_name or payload.tracking_url or payload.waybill_number:
        if payload.tracking_number:
            updates["tracking_number"] = payload.tracking_number
            if not payload.tracking_url:
                generated_url = _tracking_url_from_template(order.get("shipping_tracking_url_template"), payload.tracking_number)
                if generated_url:
                    updates["tracking_url"] = generated_url
        if payload.courier_name:
            updates["courier_name"] = payload.courier_name
        if payload.tracking_url:
            updates["tracking_url"] = payload.tracking_url
        if payload.waybill_number:
            updates["waybill_number"] = payload.waybill_number
        if payload.status == "shipped":
            updates["shipped_at"] = datetime.now(timezone.utc).isoformat()

    await db.orders.update_one({"id": order_id}, {"$set": updates})
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})

    if payload.status:
        await add_order_event(
            db,
            order=doc,
            actor=user,
            kind="order_status_changed",
            title="Order status updated",
            message=f"Order status changed to {payload.status.replace('_', ' ')}.",
            audience=["admin", "creator", "printer", "all"],
            metadata={"status": payload.status},
        )

    if payload.item_id and (payload.item_production_status or payload.tracking_number or payload.courier_name or payload.tracking_url or payload.waybill_number):
        changed_item = next((item for item in doc.get("items", []) if item.get("id") == payload.item_id), None)
        if changed_item:
            if payload.item_production_status:
                await add_order_event(
                    db,
                    order=doc,
                    order_item=changed_item,
                    actor=user,
                    kind="production_status_changed",
                    title="Production status updated",
                    message=f"{changed_item.get('product_title', 'Item')} moved to {payload.item_production_status.replace('_', ' ')}.",
                    audience=["admin", "creator", "printer", "all"],
                    metadata={"production_status": payload.item_production_status},
                )
            if payload.tracking_number:
                await add_order_event(
                    db,
                    order=doc,
                    order_item=changed_item,
                    actor=user,
                    kind="tracking_updated",
                    title="Tracking updated",
                    message=f"Tracking number added: {payload.tracking_number}",
                    audience=["admin", "creator", "printer", "all"],
                    metadata={
                        "tracking_number": payload.tracking_number,
                        "courier_name": payload.courier_name,
                        "tracking_url": payload.tracking_url or doc.get("tracking_url"),
                        "waybill_number": payload.waybill_number,
                    },
                )

    doc = await ensure_order_tracking_token(db, doc)
    customer_link = tracking_url_for_order(request, doc)

    if payload.status:
        await queue_customer_order_email(
            db,
            order=doc,
            subject=f"Order {doc.get('order_number')} update",
            body=f"Your order {doc.get('order_number')} status is now: {customer_order_status_label(payload.status)}. Track it here: {customer_link}",
        )

    if payload.tracking_number:
        await queue_customer_order_email(
            db,
            order=doc,
            subject=f"Tracking added for order {doc.get('order_number')}",
            body=f"Tracking number {payload.tracking_number} has been added to your order {doc.get('order_number')}. Track it here: {customer_link}",
        )

    return Order(**doc)


class ManualOrderPaymentRecord(BaseModel):
    """Admin attestation of full offline funds received; NOT a gateway verification."""
    method: str = Field(min_length=1)
    reference: str = Field(min_length=2, max_length=160)
    note: str = Field(default="", max_length=1000)
    confirmed_received: bool = False


@orders_router.get("/{order_id}/payment-history")
async def admin_order_payment_history(
    order_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    """Return a safe, ordered view of payment attempts for admin reconciliation.

    Do not expose gateway secrets, full raw webhook payloads or customer banking data.
    """
    db = request.app.state.db
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    payments = await db.payments.find(
        {"order_id": order_id}, {"_id": 0}
    ).sort("created_at", -1).to_list(100)
    return {
        "order_id": order_id,
        "order_number": order.get("order_number"),
        "payment_status": order.get("payment_status"),
        "order_total": order.get("total"),
        "payments": [{
            "id": payment.get("id"),
            "provider": payment.get("provider"),
            "status": payment.get("status"),
            "amount": payment.get("amount"),
            "currency": payment.get("currency") or "ZAR",
            "reference": payment.get("provider_reference"),
            "provider_payment_id": payment.get("provider_payment_id"),
            "manual_method": payment.get("manual_method"),
            "manual_reference": payment.get("manual_reference"),
            "recorded_by": payment.get("recorded_by"),
            "created_at": payment.get("created_at"),
            "completed_at": payment.get("completed_at"),
            "is_active": order.get("payment_id") == payment.get("id"),
        } for payment in payments],
    }


@orders_router.post("/{order_id}/reconcile-payfast")
async def admin_reconcile_order_payfast(
    order_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    """Verify the original PayFast attempt with merchant transaction history.

    A local payment ID or user-entered transaction number is not evidence.
    Only a confirmed PayFast FUNDS_RECEIVED credit with matching amount and
    currency can finalize an order. Missing history leaves the order unpaid.
    """
    db = request.app.state.db
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.get("payment_status") in {"paid", "refunded"}:
        raise HTTPException(status_code=409, detail="Order is already paid or refunded")
    if order.get("status") in {"cancelled", "refunded", "completed"}:
        raise HTTPException(status_code=409, detail="Order status prevents payment reconciliation")

    payment = await db.payments.find_one(
        {"order_id": order_id, "provider": "payfast", "id": order.get("payment_id")},
        {"_id": 0},
    )
    if not payment:
        raise HTTPException(status_code=409, detail="No active PayFast payment attempt is linked to this order")

    reference = str(payment.get("provider_reference") or "").strip()
    if not reference:
        raise HTTPException(status_code=409, detail="PayFast payment is missing its merchant reference")

    claim = uid()
    reserved = await db.orders.update_one(
        {
            "id": order_id,
            "payment_id": payment["id"],
            "payment_status": {"$nin": ["paid", "refunded"]},
            "status": {"$nin": ["cancelled", "refunded", "completed"]},
            "manual_payment_claim": {"$exists": False},
        },
        {"$set": {"manual_payment_claim": claim}},
    )
    if not reserved.modified_count:
        raise HTTPException(status_code=409, detail="Order payment changed or is being reconciled")

    try:
        gateway = await _get_gateway_config(db, "payfast", masked=False)
        adapter = get_payment_gateway_adapter("payfast")
        try:
            result = await adapter.verify_payment(reference, gateway)
        except PaymentGatewayError as exc:
            raise HTTPException(status_code=502, detail=f"PayFast verification unavailable: {exc}") from exc

        if not result.get("paid"):
            await add_order_event(
                db, order=order, actor=user, kind="payment_updated",
                title="PayFast reconciliation attempted",
                message="No confirmed matching PayFast settlement was found. Order remains unpaid.",
                audience=["admin"],
                metadata={"provider": "payfast", "reference": reference, "result": "unconfirmed"},
            )
            return {
                "verified": False,
                "payment_status": order.get("payment_status"),
                "message": "No confirmed PayFast credit found. No order changes made.",
            }

        # Independently enforce PayFast amount/order/currency checks before mutation.
        from payment_confirmation import validate_payment_confirmation
        current = await db.orders.find_one(
            {"id": order_id, "payment_id": payment["id"], "manual_payment_claim": claim},
            {"_id": 0},
        )
        if not current or current.get("payment_status") in {"paid", "refunded"}:
            raise HTTPException(status_code=409, detail="Order changed during reconciliation")
        validate_payment_confirmation(payment, current, result)
        updated = await _mark_order_paid_from_payment(db, payment, result, claim_id=claim)
        if not updated:
            raise HTTPException(status_code=500, detail="Verified PayFast payment could not be applied")
        await add_order_event(
            db, order=updated, actor=user, kind="payment_updated",
            title="PayFast payment reconciled",
            message="Admin reconciled the order using verified PayFast merchant transaction history.",
            audience=["admin"],
            metadata={
                "provider": "payfast", "reference": reference,
                "payment_id": payment["id"], "verified_by": user.id,
            },
        )
        return {
            "verified": True,
            "payment_status": updated.get("payment_status"),
            "message": "PayFast credit verified and order marked paid.",
        }
    finally:
        await db.orders.update_one(
            {"id": order_id, "manual_payment_claim": claim},
            {"$unset": {"manual_payment_claim": ""}},
        )


@orders_router.post("/{order_id}/manual-payment", response_model=Order)
async def record_manual_order_payment(
    order_id: str,
    payload: ManualOrderPaymentRecord,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    """Record a full payment received externally, preserving gateway history.

    This is deliberately not a PayFast reconciliation action: staff must verify
    actual receipt through independent bank, cash or POS evidence.
    """
    method = payload.method.strip().lower()
    reference = payload.reference.strip()
    note = payload.note.strip()
    if method not in {"eft", "cash", "card_terminal", "other"}:
        raise HTTPException(status_code=422, detail="Select EFT, cash, card terminal or other")
    if len(reference) < 2:
        raise HTTPException(status_code=422, detail="A receipt or bank reference is required")
    if not payload.confirmed_received:
        raise HTTPException(status_code=422, detail="Confirm that full payment was independently received")

    db = request.app.state.db
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.get("payment_status") == "paid":
        raise HTTPException(status_code=409, detail="Order has already been paid")
    if order.get("payment_status") == "refunded" or order.get("status") in {"cancelled", "refunded", "completed"}:
        raise HTTPException(status_code=409, detail="Order status does not permit a manual payment")
    if float(order.get("total") or 0) <= 0:
        raise HTTPException(status_code=422, detail="Order must have a positive total")

    # A claim prevents two admins from recording the same offline payment.
    claim = uid()
    reserved = await db.orders.update_one(
        {
            "id": order_id,
            "payment_status": {"$nin": ["paid", "refunded"]},
            "status": {"$nin": ["cancelled", "refunded", "completed"]},
            "manual_payment_claim": {"$exists": False},
        },
        {"$set": {"manual_payment_claim": claim}},
    )
    if not reserved.modified_count:
        raise HTTPException(status_code=409, detail="Order payment is being recorded or has changed")

    try:
        current = await db.orders.find_one({"id": order_id}, {"_id": 0})
        if not current or current.get("payment_status") in {"paid", "refunded"}:
            raise HTTPException(status_code=409, detail="Order payment status changed; reload the order")

        now = datetime.now(timezone.utc).isoformat()
        payment = Payment(
            order_id=order_id,
            user_id=user.id,
            amount=float(current["total"]),
            currency="ZAR",
            provider="manual",
            provider_reference=f"manual-{uid()}",
            status="completed",
            kind="order",
        )
        payment_doc = iso_dates(payment.model_dump())
        payment_doc.update({
            "completed_at": now,
            "manual_method": method,
            "manual_reference": reference,
            "manual_note": note,
            "recorded_by": user.id,
            "recorded_at": now,
            "previous_provider": current.get("payment_provider"),
            "previous_payment_id": current.get("payment_id"),
            "previous_reference": current.get("payment_reference"),
        })
        await db.payments.insert_one(payment_doc)
        await db.orders.update_one(
            {"id": order_id, "manual_payment_claim": claim},
            {"$set": {
                "payment_id": payment.id,
                "payment_provider": "manual",
                "payment_reference": payment.provider_reference,
                "provider_payment_id": None,
                "manual_payment_method": method,
                "manual_payment_reference": reference,
                "updated_at": now,
            }},
        )
        updated = await _mark_order_paid_from_payment(db, payment_doc, {
            "source": "admin_offline_payment",
            "method": method,
            "reference": reference,
            "recorded_by": user.id,
        }, claim_id=claim)
        if not updated:
            raise HTTPException(status_code=500, detail="Could not finalize offline payment")

        await add_order_event(
            db,
            order=updated,
            actor=user,
            kind="payment_updated",
            title="Offline payment recorded by admin",
            message=f"Full payment confirmed by {user.id} ({method}), receipt: {reference}.",
            audience=["admin"],
            metadata={
                "method": method, "reference": reference, "note": note,
                "payment_id": payment.id, "recorded_by": user.id,
                "amount": payment.amount,
                "previous_provider": current.get("payment_provider"),
            },
        )
        return Order(**(await _attach_order_payment_summary(db, updated)))
    finally:
        await db.orders.update_one(
            {"id": order_id, "manual_payment_claim": claim},
            {"$unset": {"manual_payment_claim": ""}},
        )


@orders_router.post("/{order_id}/assign-printer")
async def assign_printer(
    order_id: str,
    printer_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Not found")

    items = order["items"]

    for i in range(len(items)):
        items[i]["printer_id"] = printer_id

    await db.orders.update_one({"id": order_id}, {"$set": {"items": items}})
    updated = await db.orders.find_one({"id": order_id}, {"_id": 0})
    printer = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    await add_order_event(
        db,
        order=updated,
        actor=user,
        kind="printer_assigned",
        title="Printer assigned",
        message=f"Printer assigned: {(printer or {}).get('company_name', printer_id)}.",
        audience=["admin", "creator", "printer", "all"],
        metadata={"printer_id": printer_id, "printer_name": (printer or {}).get("company_name")},
    )
    return {"status": "ok"}



@orders_router.get("/{order_id}/timeline", response_model=List[OrderEvent])
async def order_timeline(
    order_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    await get_order_for_user_access(db, order_id, user)
    q = await order_event_query_for_user(db, user, order_id=order_id)
    docs = await db.order_events.find(q, {"_id": 0}).sort("created_at", 1).to_list(500)
    return [OrderEvent(**doc) for doc in docs]


@orders_router.post("/{order_id}/notes", response_model=OrderEvent)
async def add_order_note(
    order_id: str,
    payload: OrderNoteCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    order = await get_order_for_user_access(db, order_id, user)

    message = (payload.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Note message is required")

    audience = payload.audience or ["admin"]
    if user.role not in ("super_admin", "admin"):
        # Creators/printers may add notes, but cannot create admin-only hidden workflow notes for everyone else.
        if user.role in ("creator", "creator"):
            audience = [a for a in audience if a in ("admin", "creator", "all")] or ["admin", "creator"]
        elif user.role == "printer":
            audience = [a for a in audience if a in ("admin", "printer", "all")] or ["admin", "printer"]
        else:
            audience = ["admin"]

    item = None
    if payload.order_item_id:
        item = next((it for it in order.get("items", []) if it.get("id") == payload.order_item_id), None)

    event = OrderEvent(
        order_id=order["id"],
        order_number=order.get("order_number"),
        order_item_id=(item or {}).get("id"),
        product_id=(item or {}).get("product_id"),
        product_title=(item or {}).get("product_title"),
        band_id=(item or {}).get("band_id"),
        printer_id=(item or {}).get("printer_id"),
        actor_user_id=user.id,
        actor_role=user.role,
        kind="internal_note",
        title="Internal note",
        message=message,
        audience=audience,
        metadata={"manual": True},
    )
    await db.order_events.insert_one(order_event_doc(event))
    await create_notifications_for_event(db, event)
    return event


@orders_router.delete("/{order_id}")
async def delete_order(
    order_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Not found")

    await db.orders.delete_one({"id": order_id})
    await db.commissions.delete_many({"order_id": order_id})
    await db.payouts.delete_many({"order_id": order_id})

    if order.get("payment_id"):
        await db.payments.delete_one({"id": order["payment_id"]})

    return {"status": "deleted"}


# =============================================================================
# PAYMENTS
# =============================================================================

payments_router = APIRouter(prefix="/payments")
platform_billing_router = APIRouter(prefix="/platform-billing")


@payments_router.post("/webhook")
async def payment_webhook(request: Request):
    # This historical endpoint used to default to an unauthenticated mock
    # provider. Retain the PayFast URL but use the canonical signed ITN path.
    provider_name = str(request.query_params.get("provider") or "").strip().lower()
    if provider_name != "payfast":
        raise HTTPException(status_code=410, detail="Legacy mock payment callbacks are disabled.")
    return await gateway_payment_webhook("payfast", request)


async def _record_late_verified_payfast_credit(db, payment: dict, order: dict, provider_payment_id, payload: dict, event: str | None):
    """Retain verified funds as a single manual-review item, never creator/printer earnings."""
    now = datetime.now(timezone.utc).isoformat()
    await db.payments.update_one(
        {"id": payment["id"]},
        {"$set": {
            "status": "completed",
            "completed_at": now,
            "provider_payment_id": provider_payment_id,
            "late_payment_requires_review": True,
            "provider_payload": payload,
        }},
    )
    await db.payment_reconciliation_exceptions.update_one(
        {"idempotency_key": f"late-credit:{payment['id']}"},
        {"$setOnInsert": {
            "idempotency_key": f"late-credit:{payment['id']}",
            "kind": "paid_after_cancellation",
            "order_id": order["id"],
            "payment_id": payment["id"],
            "status": "open",
            "amount": payment.get("amount"),
            "provider": "payfast",
            "created_at": now,
        }},
        upsert=True,
    )
    return {"ok": True, "processed": True, "status": "late_paid_requires_review", "event": event}


@payments_router.post("/webhooks/{gateway_key}")
async def gateway_payment_webhook(gateway_key: str, request: Request):
    db = request.app.state.db
    gateway_key = (gateway_key or "").strip().lower()
    raw_body = await request.body()

    if gateway_key != "paystack":
        content_type = (request.headers.get("content-type") or "").lower()
        try:
            if "application/x-www-form-urlencoded" in content_type or gateway_key in {"payfast", "peach"}:
                from urllib.parse import parse_qs
                parsed = parse_qs(raw_body.decode("utf-8") or "", keep_blank_values=True)
                payload = {key: (values[-1] if isinstance(values, list) and values else values) for key, values in parsed.items()}
            else:
                payload = json.loads(raw_body.decode("utf-8") or "{}")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid payment webhook payload")
        payload["__request_url"] = str(request.url)
        try:
            gateway = await _get_gateway_config(db, gateway_key, masked=False)
            adapter = get_payment_gateway_adapter(gateway_key)
            result = await adapter.handle_webhook(payload, dict(request.headers), gateway, raw_body)
        except KeyError:
            raise HTTPException(status_code=404, detail="Payment gateway not found")
        except PaymentGatewayError as exc:
            # Record the validation category for incident diagnosis. Never log
            # webhook payloads, signatures, gateway credentials or passphrases.
            reason = str(exc).lower()
            reason_code = (
                "invalid_signature" if "signature" in reason
                else "merchant_mismatch" if "merchant" in reason
                else "confirmation_failed" if "server validation" in reason
                else "confirmation_unreachable" if "connection failed" in reason
                else "gateway_validation_failed"
            )
            logging.getLogger(__name__).warning(
                "Payment webhook rejected gateway=%s reason=%s",
                gateway_key, reason_code,
            )
            raise HTTPException(status_code=403, detail=str(exc))

        reference = result.get("reference")
        provider_payment_id = result.get("payment_id")
        payment = None
        if reference:
            payment = await db.payments.find_one({"provider_reference": reference}, {"_id": 0})
        if not payment and provider_payment_id:
            payment = await db.payments.find_one({"provider_payment_id": provider_payment_id}, {"_id": 0})
        result_order_id = result.get("order_id") or result.get("raw", {}).get("order_id")
        if not payment and result_order_id:
            payment = await db.payments.find_one({"order_id": result_order_id, "provider": gateway_key}, {"_id": 0})

        if not payment:
            return {"ok": True, "processed": False, "status": "payment_not_found"}

        if str(payment.get("provider") or "").lower() != gateway_key:
            raise HTTPException(status_code=409, detail="Payment provider does not match the webhook.")
        if result.get("paid") and gateway_key == "payfast":
            from payment_confirmation import validate_payment_confirmation
            order = await db.orders.find_one({"id": payment.get("order_id")}, {"_id": 0})
            validate_payment_confirmation(payment, order, payload)
            if order.get("status") == "cancelled":
                return await _record_late_verified_payfast_credit(
                    db, payment, order, provider_payment_id, payload, result.get("event")
                )

        now = datetime.now(timezone.utc).isoformat()
        if result.get("paid"):
            # The order CAS is authoritative: do not mark the payment completed
            # before we know the order can still accept it. This also closes the
            # window where a cancellation races between payment and order writes.
            try:
                await _mark_order_paid_from_payment(db, payment, payload)
            except HTTPException as exc:
                if gateway_key != "payfast" or exc.status_code != 409:
                    raise
                latest = await db.orders.find_one({"id": payment.get("order_id")}, {"_id": 0})
                if not latest or latest.get("status") != "cancelled":
                    raise
                from payment_confirmation import validate_payment_confirmation
                validate_payment_confirmation(payment, latest, payload)
                return await _record_late_verified_payfast_credit(
                    db, payment, latest, provider_payment_id, payload, result.get("event")
                )
        elif result.get("status") == "failed":
            await db.payments.update_one(
                {"id": payment["id"]},
                {"$set": {"status": "failed", "completed_at": None, "provider_payload": payload, "provider_payment_id": provider_payment_id}},
            )
            if payment.get("order_id"):
                await db.orders.update_one({"id": payment["order_id"], "payment_id": payment["id"], "payment_status": {"$nin": ["paid", "refunded"]}}, {"$set": {"payment_status": "failed", "provider_payment_id": provider_payment_id, "updated_at": now}})
        else:
            await db.payments.update_one(
                {"id": payment["id"]},
                {"$set": {"provider_payload": payload, "provider_payment_id": provider_payment_id}},
            )

        return {"ok": True, "processed": True, "status": result.get("status"), "event": result.get("event")}

    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = payload.get("event")
    data = payload.get("data") or {}
    metadata = data.get("metadata") or {}
    is_subscription_event = bool(metadata.get("kind") == "subscription" or metadata.get("subscription_id") or data.get("subscription_code") or event in ["subscription.create", "subscription.enable", "subscription.disable", "subscription.cancel", "subscription.not_renew", "invoice.payment_failed"])
    if "/platform-billing/" in str(request.url.path):
        is_subscription_event = True

    # Some Paystack charge.success events may not include enough metadata to
    # classify the context before verification. Use the locally-created payment
    # reference to select the correct secret without ever falling back between
    # shop checkout and owner subscription billing.
    context_reference = data.get("reference")
    context_payment = None
    if context_reference:
        context_payment = await db.payments.find_one({"provider_reference": context_reference}, {"_id": 0})
        if context_payment and (context_payment.get("kind") == "subscription" or context_payment.get("subscription_id")):
            is_subscription_event = True

    signature = request.headers.get("x-paystack-signature")
    expected_secret = await (_subscription_billing_webhook_secret(db) if is_subscription_event else _shop_paystack_secret_key(db))
    if not expected_secret:
        detail = "Owner Paystack subscription secret key is not configured." if is_subscription_event else "Shop Paystack checkout secret key is not configured."
        raise HTTPException(status_code=400, detail=detail)
    if not _verify_paystack_signature(expected_secret, raw_body, signature):
        raise HTTPException(status_code=403, detail="Invalid Paystack signature for this Paystack context")

    data = payload.get("data") or {}
    reference = data.get("reference")
    metadata = data.get("metadata") or {}
    subscription_id = metadata.get("subscription_id") or data.get("subscription_id")
    subscription_code = data.get("subscription_code") or data.get("subscription")

    payment = context_payment
    if reference and not payment:
        payment = await db.payments.find_one({"provider_reference": reference}, {"_id": 0})

    if not subscription_id and payment and payment.get("subscription_id"):
        subscription_id = payment.get("subscription_id")

    subscription = None
    if subscription_id:
        subscription = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    if not subscription and subscription_code:
        subscription = await db.account_subscriptions.find_one({"paystack_subscription_code": subscription_code}, {"_id": 0})

    now = datetime.now(timezone.utc).isoformat()

    if event == "charge.success" and data.get("status") == "success":
        if payment:
            await db.payments.update_one(
                {"id": payment["id"]},
                {"$set": {"status": "completed", "completed_at": now, "provider_payload": payload}},
            )
            if payment.get("order_id"):
                await _mark_order_paid_from_payment(db, payment, payload)
        if subscription:
            await _mark_subscription_paid_from_paystack(db, subscription, data, event=event)

    elif event in ["subscription.create", "subscription.enable"] and subscription:
        updates = {
            "status": "active",
            "payment_method": "paystack",
            "paystack_subscription_code": _paystack_subscription_code_from_payload(data, subscription.get("paystack_subscription_code")),
            "paystack_email_token": _paystack_email_token_from_payload(data, subscription.get("paystack_email_token")),
            "paystack_plan_code": _paystack_plan_code_from_payload(data, subscription.get("paystack_plan_code")),
            "paystack_last_event": event,
            "paystack_synced_at": utcnow(),
            "updated_at": utcnow(),
        }
        updates.update(_subscription_access_from_status("active", subscription.get("owner_type") or "creator"))
        await db.account_subscriptions.update_one({"id": subscription["id"]}, {"$set": iso_dates(updates)})
        doc = await db.account_subscriptions.find_one({"id": subscription["id"]}, {"_id": 0})
        await _sync_owner_subscription_status(db, doc)

    elif event in ["invoice.payment_failed", "charge.failed", "subscription.not_renew"]:
        if payment:
            await db.payments.update_one({"id": payment["id"]}, {"$set": {"status": "failed", "completed_at": None, "provider_payload": payload}})
            if payment.get("order_id"):
                await db.orders.update_one({"id": payment["order_id"], "payment_id": payment["id"], "payment_status": {"$nin": ["paid", "refunded"]}}, {"$set": {"payment_status": "failed", "updated_at": now}})
        if subscription:
            await _mark_subscription_failed_from_paystack(db, subscription, event, payload)

    elif event in ["subscription.disable", "subscription.cancel"] and subscription:
        updates = {
            "status": "cancelled",
            "cancelled_at": utcnow(),
            "last_payment_status": "cancelled",
            "paystack_last_event": event,
            "paystack_synced_at": utcnow(),
            "updated_at": utcnow(),
        }
        updates.update(_subscription_access_from_status("cancelled", subscription.get("owner_type") or "creator"))
        await db.account_subscriptions.update_one({"id": subscription["id"]}, {"$set": iso_dates(updates)})
        doc = await db.account_subscriptions.find_one({"id": subscription["id"]}, {"_id": 0})
        await _sync_owner_subscription_status(db, doc)

    return {"ok": True}


@platform_billing_router.post("/webhooks/paystack")
async def platform_billing_paystack_webhook(request: Request):
    """Dedicated webhook URL for owner subscription billing Paystack events.

    This route intentionally shares the processing function with the legacy
    /payments/webhooks/paystack route, but forces the owner-billing context via
    the request path so signature verification uses the owner Paystack secret.
    """
    return await gateway_payment_webhook("paystack", request)




@payments_router.get("/paystack/callback")
async def paystack_shop_checkout_callback(request: Request, reference: Optional[str] = None, trxref: Optional[str] = None):
    """Static Paystack dashboard callback URL for buyer checkout payments.

    Paystack also receives a per-order callback_url during transaction initialization,
    but dashboard setup screens require a stable URL. This endpoint verifies the
    Paystack reference, updates the matching order payment, and redirects the
    buyer to the correct order confirmation page.
    """
    payment_reference = (reference or trxref or "").strip()
    base = str(request.base_url).rstrip("/")
    if not payment_reference:
        return RedirectResponse(url=f"{base}/checkout?payment=missing_reference", status_code=302)

    db = request.app.state.db
    payment = await db.payments.find_one({
        "provider": "paystack",
        "provider_reference": payment_reference,
        "$or": [{"kind": "order"}, {"order_id": {"$exists": True}}],
    }, {"_id": 0})
    if not payment:
        return RedirectResponse(url=f"{base}/checkout?payment=not_found&reference={payment_reference}", status_code=302)

    status = "pending"
    try:
        gateway = await _get_gateway_config(db, "paystack", masked=False)
        adapter = get_payment_gateway_adapter("paystack")
        result = await adapter.verify_payment(payment_reference, gateway)
        status = result.get("status") or status
        if result.get("paid"):
            await _mark_order_paid_from_payment(db, payment, result)
            status = "paid"
        elif result.get("status") == "failed":
            now = datetime.now(timezone.utc).isoformat()
            await db.payments.update_one({"id": payment["id"]}, {"$set": {"status": "failed", "provider_payload": result, "updated_at": now}})
            if payment.get("order_id"):
                await db.orders.update_one({"id": payment["order_id"], "payment_id": payment["id"], "payment_status": {"$nin": ["paid", "refunded"]}}, {"$set": {"payment_status": "failed", "updated_at": now}})
            status = "failed"
    except Exception as exc:
        logging.exception("Paystack shop callback verification failed for %s", payment_reference)
        status = "verify_error"

    order_id = payment.get("order_id")
    if order_id:
        return RedirectResponse(url=f"{base}/order-confirmation/{order_id}?reference={payment_reference}&payment={status}", status_code=302)
    return RedirectResponse(url=f"{base}/checkout?payment={status}&reference={payment_reference}", status_code=302)

@payments_router.get("/verify/{payment_reference}")
async def verify_payment(payment_reference: str, request: Request):
    db = request.app.state.db
    payment = await db.payments.find_one({"provider_reference": payment_reference}, {"_id": 0})
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")

    provider = payment.get("provider")
    if provider == "paystack":
        res = await _paystack_checkout_request(db, "GET", f"/transaction/verify/{payment_reference}")
        data = res.get("data") or {}
        if res.get("status") and data.get("status") == "success":
            order = await _mark_order_paid_from_payment(db, payment, res)
            return {"ok": True, "status": "paid", "order_id": payment.get("order_id"), "order_status": order.get("status") if order else None}
        await db.payments.update_one({"id": payment["id"]}, {"$set": {"status": "failed", "provider_payload": res}})
        return {"ok": False, "status": data.get("status") or "failed", "order_id": payment.get("order_id")}

    if provider:
        try:
            gateway = await _get_gateway_config(db, provider, masked=False)
            adapter = get_payment_gateway_adapter(provider)
            result = await adapter.verify_payment(payment_reference, gateway)
            if result.get("paid"):
                order = await _mark_order_paid_from_payment(db, payment, result)
                return {"ok": True, "status": "paid", "order_id": payment.get("order_id"), "order_status": order.get("status") if order else None}
        except (KeyError, PaymentGatewayError):
            pass

    return {"ok": True, "status": payment.get("status"), "order_id": payment.get("order_id")}


@payments_router.post("/subscribe", response_model=dict)
async def band_subscribe(
    request: Request,
    user: User = Depends(get_current_user),
):
    """MVP: mock-activates creator subscription for 30 days."""
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user, permission="manage_settings")

    end = datetime.now(timezone.utc) + timedelta(days=30)
    sub = Subscription(
        band_id=creator["id"],
        amount=creator.get("monthly_fee", 19.99),
        current_period_end=end,
    )

    doc = sub.model_dump()
    doc["current_period_end"] = doc["current_period_end"].isoformat()
    doc["created_at"] = doc["created_at"].isoformat()

    await db.subscriptions.insert_one(doc)
    await db.creators.update_one(
        {"id": creator["id"]},
        {"$set": {"subscription_status": "active", "status": "active"}},
    )

    pay = Payment(
        subscription_id=sub.id,
        user_id=user.id,
        amount=sub.amount,
        provider="mock",
        provider_reference=new_reference(),
        status="completed",
        kind="subscription",
    )

    pdoc = iso_dates(pay.model_dump())
    pdoc["completed_at"] = datetime.now(timezone.utc).isoformat()
    await db.payments.insert_one(pdoc)

    return {"status": "active", "until": end.isoformat()}


# =============================================================================
# ADMIN
# =============================================================================

admin_router = APIRouter(prefix="/admin")


@admin_router.get("/instance-settings")
async def admin_instance_settings(request: Request, user: User = Depends(get_current_user)):
    _require_manager_permission(user, "manage_platform_branding")
    return _public_platform_payload(await _get_platform_settings_doc(request.app.state.db))


@admin_router.patch("/instance-settings")
async def admin_update_instance_settings(payload: InstanceSettingsUpdate, request: Request, user: User = Depends(get_current_user)):
    _require_manager_permission(user, "manage_platform_branding")
    db = request.app.state.db
    current = await _get_platform_settings_doc(db)
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    for key in ["homepage", "signup", "policies", "theme_palettes"]:
        if key in updates:
            if key == "homepage": updates[key] = _deep_merge((current or {}).get(key) or DEFAULT_HOMEPAGE_SETTINGS, updates[key] or {})
            if key == "signup": updates[key] = _deep_merge((current or {}).get(key) or DEFAULT_SIGNUP_SETTINGS, updates[key] or {})
            if key == "policies": updates[key] = _deep_merge((current or {}).get(key) or DEFAULT_POLICY_SETTINGS, updates[key] or {})
            if key == "theme_palettes":
                defaults = PlatformSettings().model_dump().get("theme_palettes") or {}
                existing = (current or {}).get("theme_palettes") or defaults
                updates[key] = _deep_merge(existing, updates[key] or {})
    if "homepage_sections" in updates:
        sections = updates.get("homepage_sections") or []
        if not isinstance(sections, list):
            raise HTTPException(status_code=400, detail="Homepage sections must be a list")
        cleaned_sections = []
        for index, section in enumerate(sections):
            if not isinstance(section, dict):
                continue
            clean = dict(section)
            clean["id"] = clean.get("id") or uid()
            clean["type"] = clean.get("type") or "rich_text"
            clean["enabled"] = bool(clean.get("enabled", True))
            clean["sort_order"] = int(clean.get("sort_order") or ((index + 1) * 10))
            clean["settings"] = clean.get("settings") if isinstance(clean.get("settings"), dict) else {}
            cleaned_sections.append(clean)
        updates["homepage_sections"] = cleaned_sections
    updates["updated_at"] = utcnow()
    await db.settings.update_one({"id": "platform"}, {"$set": iso_dates(updates)}, upsert=True)
    return _public_platform_payload(await _get_platform_settings_doc(db))


class AdminUserCreate(BaseModel):
    email: str
    password: str
    name: str
    role: str = "buyer"
    status: str = "active"
    manager_permissions: Dict[str, bool] = {}


class AdminUserUpdate(BaseModel):
    email: Optional[str] = None
    password: Optional[str] = None
    name: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None
    avatar_url: Optional[str] = None
    manager_permissions: Optional[Dict[str, bool]] = None


class AdminOrderCreateItem(BaseModel):
    product_id: str
    variation_id: str
    quantity: int = 1


class AdminOrderCreate(BaseModel):
    items: List[AdminOrderCreateItem]
    shipping_address: ShippingAddress
    mark_paid: bool = True


class AdminProductCreate(ProductCreate):
    band_id: str
    assigned_printer_id: Optional[str] = None


class AdminProductPricingOverrideUpdate(BaseModel):
    approved: bool
    reason: str


class AdminManualPricingOverrideRow(BaseModel):
    variation_key: str = "default"
    enabled: bool = True
    base_product_cost: Optional[float] = None
    print_cost: Optional[float] = None
    selling_price: Optional[float] = None
    creator_amount: Optional[float] = None
    reason: Optional[str] = None


class AdminProductPricingControlUpdate(BaseModel):
    overrides: List[AdminManualPricingOverrideRow] = Field(default_factory=list)


class AdminCreatorCreate(BaseModel):
    name: str
    slug: Optional[str] = None
    category: Optional[str] = ""
    bio: Optional[str] = ""
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    profile_image_url: Optional[str] = None
    contact_email: Optional[str] = ""
    contact_phone: Optional[str] = ""
    website_url: Optional[str] = ""
    socials: Dict[str, str] = {}
    status: str = "active"
    subscription_status: str = "inactive"
    monthly_fee: float = 19.99
    commission_rate: float = 0.15
    platform_commission_rate_percent: Optional[float] = None
    platform_commission_source: Optional[str] = None
    monthly_package_enabled: bool = False
    monthly_package_name: Optional[str] = None
    user_id: Optional[str] = None
    visibility: str = "unlisted"
    show_on_platform_gallery: bool = False
    gallery_logo_url: Optional[str] = None
    gallery_banner_url: Optional[str] = None
    gallery_display_name: Optional[str] = None
    allow_search_indexing: bool = False


class AdminCreatorUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    category: Optional[str] = None
    bio: Optional[str] = None
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    profile_image_url: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    website_url: Optional[str] = None
    socials: Optional[Dict[str, str]] = None
    status: Optional[str] = None
    subscription_status: Optional[str] = None
    monthly_fee: Optional[float] = None
    commission_rate: Optional[float] = None
    platform_commission_rate_percent: Optional[float] = None
    platform_commission_source: Optional[str] = None
    monthly_package_enabled: Optional[bool] = None
    monthly_package_name: Optional[str] = None
    user_id: Optional[str] = None
    visibility: Optional[str] = None
    show_on_platform_gallery: Optional[bool] = None
    gallery_logo_url: Optional[str] = None
    gallery_banner_url: Optional[str] = None
    gallery_display_name: Optional[str] = None
    allow_search_indexing: Optional[bool] = None


class AdminPrinterCreate(BaseModel):
    company_name: str
    trading_name: Optional[str] = None
    contact_person: Optional[str] = None
    contact_email: str
    phone: Optional[str] = None
    business_phone: Optional[str] = None
    whatsapp: Optional[str] = None
    location: Optional[str] = None
    city: Optional[str] = None
    province: Optional[str] = None
    capabilities: List[str] = []
    print_methods: List[str] = []
    area_tags: List[str] = []
    capability_matrix: List[Dict[str, Any]] = []
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    profile_image_url: Optional[str] = None
    website_url: Optional[str] = None
    production_notes: Optional[str] = ""
    status: str = "active"
    user_id: Optional[str] = None


class AdminPrinterUpdate(BaseModel):
    company_name: Optional[str] = None
    trading_name: Optional[str] = None
    contact_person: Optional[str] = None
    contact_email: Optional[str] = None
    phone: Optional[str] = None
    business_phone: Optional[str] = None
    whatsapp: Optional[str] = None
    location: Optional[str] = None
    city: Optional[str] = None
    province: Optional[str] = None
    capabilities: Optional[List[str]] = None
    print_methods: Optional[List[str]] = None
    area_tags: Optional[List[str]] = None
    capability_matrix: Optional[List[Dict[str, Any]]] = None
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    profile_image_url: Optional[str] = None
    website_url: Optional[str] = None
    production_notes: Optional[str] = None
    status: Optional[str] = None
    user_id: Optional[str] = None


class AdminAccountUserLink(BaseModel):
    user_id: str
    role: str = "owner"
    permissions: List[str] = []
    status: str = "active"



class ArtworkReviewUpdate(BaseModel):
    status: str
    notes: Optional[str] = None
    print_cost_override: Optional[float] = None
    print_cost_override_reason: Optional[str] = None


def _template_lookup_maps(template: Optional[dict]) -> tuple[dict, dict, dict]:
    template = template or {}
    areas = {str(area.get("id")): area for area in template.get("print_areas") or [] if area.get("id")}
    screens = {str(screen.get("id")): screen for screen in template.get("mockup_screens") or [] if screen.get("id")}
    template_options = {str(option.get("id")): option for option in template.get("print_options") or [] if option.get("id")}
    return areas, screens, template_options


def _format_print_option_label(option: Optional[dict]) -> str:
    if not option:
        return "Unassigned"
    method = option.get("print_method") or option.get("method") or "Print"
    size = option.get("print_size") or ""
    cost = option.get("print_cost_max")
    label = f"{method} {size}".strip()
    if cost not in (None, ""):
        label = f"{label} · max R {float(cost):.2f}"
    return label


async def _build_artwork_review_rows(db, status: Optional[str] = None, product_id: Optional[str] = None) -> list:
    product_query: Dict[str, Any] = {}
    if product_id:
        product_query["id"] = product_id

    products = await db.products.find(product_query, {"_id": 0}).sort("updated_at", -1).to_list(1000)
    products = [product for product in products if review_queue_includes_product(product)]
    band_ids = list({p.get("band_id") for p in products if p.get("band_id")})
    template_ids = list({p.get("template_id") for p in products if p.get("template_id")})

    creators = await db.creators.find({"id": {"$in": band_ids}}, {"_id": 0}).to_list(1000) if band_ids else []
    templates = await db.product_templates.find({"id": {"$in": template_ids}}, {"_id": 0}).to_list(1000) if template_ids else []
    print_options = await db.print_options.find({}, {"_id": 0}).to_list(1000)

    bands_by_id = {b.get("id"): b for b in creators}
    templates_by_id = {t.get("id"): t for t in templates}
    global_options_by_id = {str(o.get("id")): o for o in print_options if o.get("id")}

    rows = []
    for product in products:
        template = templates_by_id.get(product.get("template_id"), {})
        areas_by_id, screens_by_id, template_options_by_id = _template_lookup_maps(template)
        creator = bands_by_id.get(product.get("band_id"), {})
        groups = product.get("artwork_groups") or []

        for group in groups:
            for slot in group.get("artworks") or []:
                if not _artwork_slot_has_file(slot):
                    continue
                slot_status = slot.get("status") or "pending_review"
                if status and status != "all" and slot_status != status:
                    continue

                area = areas_by_id.get(str(slot.get("print_area_id")), {})
                screen = screens_by_id.get(str(slot.get("screen_id")), {})
                option = template_options_by_id.get(str(slot.get("print_option_id"))) or global_options_by_id.get(str(slot.get("print_option_id")))

                rows.append({
                    "product_id": product.get("id"),
                    "product_title": product.get("title"),
                    "product_published": product.get("published", False),
                    "product_artwork_review_status": product.get("artwork_review_status") or _derive_artwork_review_status(product),
                    "band_id": product.get("band_id"),
                    "band_name": creator.get("name") or "Unknown creator",
                    "template_id": product.get("template_id"),
                    "template_name": template.get("name") or "Unknown template",
                    "group_id": group.get("id"),
                    "group_label": group.get("label") or "Artwork group",
                    "group_scope_type": group.get("scope_type"),
                    "group_attribute_key": group.get("attribute_key"),
                    "group_attribute_value": group.get("attribute_value"),
                    "variation_ids": group.get("variation_ids") or [],
                    "artwork_id": slot.get("id"),
                    "artwork_status": slot_status,
                    "file_url": slot.get("original_url"),
                    "file_name": slot.get("file_name"),
                    "mime_type": slot.get("mime_type"),
                    "mockup_image_url": slot.get("mockup_image_url"),
                    "print_area_id": slot.get("print_area_id"),
                    "print_area_name": area.get("name") or slot.get("print_area_id") or "Print area",
                    "print_area_size": area.get("print_size"),
                    "screen_id": slot.get("screen_id"),
                    "screen_name": screen.get("name") or slot.get("screen_view") or area.get("screen_view"),
                    "screen_view": slot.get("screen_view") or area.get("screen_view"),
                    "print_option_id": slot.get("print_option_id"),
                    "print_option_label": _format_print_option_label(option),
                    "placement": slot.get("placement") or {},
                    "calculated_print_cost": slot.get("calculated_print_cost"),
                    "creator_print_price": slot.get("creator_print_price"),
                    "print_cost_override": slot.get("print_cost_override"),
                    "print_cost_override_reason": slot.get("print_cost_override_reason"),
                    "print_cost_overridden_by": slot.get("print_cost_overridden_by"),
                    "print_cost_overridden_at": slot.get("print_cost_overridden_at"),
                    "print_area_width_mm": slot.get("print_area_width_mm"),
                    "print_area_height_mm": slot.get("print_area_height_mm"),
                    "artwork_width_mm": slot.get("artwork_width_mm"),
                    "artwork_height_mm": slot.get("artwork_height_mm"),
                    "charged_width_mm": slot.get("charged_width_mm"),
                    "charged_height_mm": slot.get("charged_height_mm"),
                    "charged_area_cm2": slot.get("charged_area_cm2"),
                    "pricing_source": slot.get("pricing_source"),
                    "notes": slot.get("notes"),
                    "review_note": slot.get("review_note"),
                    "rejection_reason": slot.get("rejection_reason"),
                    "reviewed_by_user_id": slot.get("reviewed_by_user_id"),
                    "reviewed_at": slot.get("reviewed_at"),
                    "updated_at": product.get("updated_at"),
                })

    return rows


def _product_requires_creator_pricing_approval(product: dict) -> bool:
    if product.get("pricing_override_approved"):
        return False
    try:
        rows = _product_variation_pricing_rows(product, None, product.get("commission_rate"))
        if rows:
            below_minimum = any(float(row.get("effective_creator_amount") or 0) < 0 for row in rows)
            if not below_minimum:
                return False
            return True
    except Exception:
        pass
    return bool(product.get("requires_creator_pricing_approval") or product.get("creator_pricing_approval_status") == "pending_creator_approval")


def _apply_auto_publish_after_artwork_review(product: dict) -> dict:
    if product.get("artwork_review_status") == "rejected" or _product_requires_creator_pricing_approval(product):
        product["published"] = False
    return product


def _update_product_artwork_slot_status(
    product: dict,
    group_id: str,
    artwork_id: str,
    reviewer: User,
    status: str,
    notes: Optional[str],
    print_cost_override: Optional[float] = None,
    print_cost_override_reason: Optional[str] = None,
) -> dict:
    if status not in ARTWORK_REVIEW_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid artwork review status")

    groups = product.get("artwork_groups") or []
    flat = product.get("artworks") or []
    found = False
    now = utcnow().isoformat()

    for group in groups:
        if group.get("id") != group_id:
            continue
        for slot in group.get("artworks") or []:
            if slot.get("id") != artwork_id:
                continue
            found = True
            slot["status"] = status
            slot["reviewed_by_user_id"] = reviewer.id
            slot["reviewed_at"] = now
            slot["review_note"] = notes or ""
            if status == "rejected":
                slot["rejection_reason"] = notes or "Artwork rejected"
            elif status == "approved":
                slot["rejection_reason"] = None

            if print_cost_override is not None and status == "approved":
                override_value = round(float(print_cost_override), 2)
                if override_value < 0:
                    raise HTTPException(status_code=400, detail="Print cost override cannot be negative")
                current_cost = float(slot.get("creator_print_price") or slot.get("calculated_print_cost") or slot.get("print_cost_max") or 0)
                slot["print_cost_override"] = override_value
                slot["print_cost_override_reason"] = print_cost_override_reason or notes or "Admin print cost override"
                slot["print_cost_overridden_by"] = reviewer.id
                slot["print_cost_overridden_at"] = now
                slot["creator_print_price"] = override_value
                slot["calculated_print_cost"] = override_value
                slot["print_cost_max"] = override_value
                if abs(current_cost - override_value) >= 0.01:
                    product["requires_creator_pricing_approval"] = True
                    product["creator_pricing_approval_status"] = "pending_creator_approval"
                    product["print_cost_override"] = override_value
                    product["print_cost_override_reason"] = print_cost_override_reason or notes or "Admin print cost override"
                    product["print_cost_overridden_by"] = reviewer.id
                    product["print_cost_overridden_at"] = now
                    product["published"] = False
            break

    if not found:
        raise HTTPException(status_code=404, detail="Artwork slot not found")

    # Keep legacy flattened artwork list in sync.
    by_id = {}
    for group in groups:
        for slot in group.get("artworks") or []:
            if slot.get("id"):
                by_id[slot["id"]] = slot
    for index, slot in enumerate(flat):
        if slot.get("id") in by_id:
            flat[index] = {**slot, **by_id[slot["id"]]}

    product["artwork_groups"] = groups
    product["artworks"] = flat
    product["artwork_review_status"] = _derive_artwork_review_status(product)
    product["artwork_review_notes"] = notes or product.get("artwork_review_notes")
    product["updated_at"] = now

    override_total = round(sum(float(slot.get("creator_print_price") or slot.get("calculated_print_cost") or slot.get("print_cost_max") or 0) for slot in _product_artwork_slots(product)), 2)
    if override_total > 0:
        product["print_cost"] = override_total
        product["creator_print_price"] = override_total
        product["estimated_print_cost"] = override_total
        product["estimated_total_cost"] = round(float(product.get("estimated_blank_cost") or product.get("creator_blank_price") or 0) + override_total, 2)
        product["creator_product_cost"] = round(float(product.get("creator_blank_price") or product.get("estimated_blank_cost") or 0) + override_total, 2)

    _apply_auto_publish_after_artwork_review(product)

    if product.get("artwork") and isinstance(product["artwork"], dict):
        # Sync old single-artwork field when it points at the same file.
        for slot in _product_artwork_slots(product):
            if slot.get("original_url") == product["artwork"].get("original_url"):
                product["artwork"]["status"] = slot.get("status")
                product["artwork"]["notes"] = slot.get("review_note") or slot.get("notes")
                break

    return product



@admin_router.post("/product-templates/duplicate/{template_id}", response_model=ProductTemplate)
async def admin_duplicate_product_template_safe(
    template_id: str,
    request: Request,
    user: User = Depends(require_role("admin", "super_admin", "manager")),
):
    db = request.app.state.db
    original = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not original:
        raise HTTPException(status_code=404, detail="Product template not found")

    copied = dict(original)
    copied.pop("_id", None)

    new_template_id = uid()
    original_name = original.get("name") or "Product Template"
    original_slug = original.get("slug") or original_name.lower().strip().replace(" ", "-")

    copied["id"] = new_template_id
    copied["name"] = f"{original_name} Copy"
    copied["slug"] = f"{original_slug}-copy-{new_template_id[:6]}"
    copied["status"] = "draft"
    copied["created_by"] = user.id

    from datetime import datetime, timezone
    timestamp = datetime.now(timezone.utc).isoformat()

    copied["created_at"] = timestamp
    copied["updated_at"] = timestamp

    screen_id_map = {}
    new_screens = []
    for screen in copied.get("mockup_screens") or []:
        row = dict(screen)
        old_id = str(row.get("id") or "")
        row["id"] = uid()
        if old_id:
            screen_id_map[old_id] = row["id"]
        new_screens.append(row)
    copied["mockup_screens"] = new_screens

    area_id_map = {}
    new_areas = []
    for area in copied.get("print_areas") or []:
        row = dict(area)
        old_id = str(row.get("id") or "")
        row["id"] = uid()

        old_screen_id = str(row.get("screen_id") or "")
        if old_screen_id and old_screen_id in screen_id_map:
            row["screen_id"] = screen_id_map[old_screen_id]

        if old_id:
            area_id_map[old_id] = row["id"]

        new_areas.append(row)
    copied["print_areas"] = new_areas

    new_variations = []
    for variation in copied.get("variations") or []:
        row = dict(variation)
        row["id"] = uid()

        overrides = row.get("mockup_screen_overrides") or {}
        if isinstance(overrides, dict):
            remapped = {}
            for key, value in overrides.items():
                remapped_key = screen_id_map.get(str(key), key)
                remapped[remapped_key] = value
            row["mockup_screen_overrides"] = remapped

        new_variations.append(row)
    copied["variations"] = new_variations

    await db.product_templates.insert_one(copied)
    return copied


# =============================================================================
# PRODUCT TYPE BLUEPRINTS / ADMIN PRODUCTION BLUEPRINTS
# =============================================================================


def _normalise_print_area_coordinates(area: dict) -> dict:
    x = area.get("x_pct", area.get("x", 0))
    y = area.get("y_pct", area.get("y", 0))
    width = area.get("width_pct", area.get("width", 0))
    height = area.get("height_pct", area.get("height", 0))

    area["x_pct"] = float(x or 0)
    area["y_pct"] = float(y or 0)
    area["width_pct"] = float(width or 0)
    area["height_pct"] = float(height or 0)

    # Legacy mirrors for old frontend/backend paths.
    area["x"] = area["x_pct"]
    area["y"] = area["y_pct"]
    area["width"] = area["width_pct"]
    area["height"] = area["height_pct"]

    return area

def normalize_product_type_payload(data: dict) -> dict:
    """Normalize Product Type Blueprint payloads."""
    data = dict(data)

    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Product type name is required")

    data["name"] = name
    data["slug"] = slugify(data.get("slug") or name)

    def dump_nested(value):
        return value if isinstance(value, dict) else value.model_dump()

    for key in ("attribute_ids", "print_option_ids", "allowed_print_size_keys"):
        data[key] = [
            str(item).strip() for item in data.get(key, []) if str(item).strip()
        ]

    if not isinstance(data.get("default_attribute_values"), dict):
        data["default_attribute_values"] = {}

    data["mockup_screens"] = [dump_nested(screen) for screen in data.get("mockup_screens", [])]
    for screen in data["mockup_screens"]:
        if isinstance(screen, dict):
            screen["view_key"] = screen.get("view_key") or screen.get("view") or "front"
            screen["view"] = screen.get("view") or screen.get("view_key") or "front"

    data["print_areas"] = [dump_nested(area) for area in data.get("print_areas", [])]
    for area in data["print_areas"]:
        if isinstance(area, dict):
            area["view_key"] = area.get("view_key") or area.get("screen_view") or "front"
            area["screen_view"] = area.get("screen_view") or area.get("view_key") or "front"
            area["area_key"] = area.get("area_key") or "custom"
            area = _normalise_print_area_coordinates(area)
            area["standard_print_size_key"] = area.get("standard_print_size_key") or area.get("print_size") or "custom"
            area["print_size"] = area.get("print_size") or area.get("standard_print_size_key") or "custom"
            area["dpi"] = int(area.get("dpi") or 300)
            area["fit_mode"] = area.get("fit_mode") or "contain"
            area["required"] = bool(area.get("required") or False)

    data["supports_neck_label"] = bool(data.get("supports_neck_label") or False)
    data["supports_sleeves"] = bool(data.get("supports_sleeves") or False)
    data["supports_wraparound"] = bool(data.get("supports_wraparound") or False)
    data["status"] = data.get("status") or "active"

    return data


@admin_router.get("/product-types", response_model=List[ProductType])
async def admin_product_types(
    request: Request,
    status: Optional[str] = None,
    category: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db

    q: Dict = {}
    if status:
        q["status"] = status
    if category:
        q["category"] = category

    docs = await db.product_types.find(q, {"_id": 0}).sort("name", 1).to_list(1000)
    return [ProductType(**doc) for doc in docs]


@admin_router.post("/product-types", response_model=ProductType)
async def admin_create_product_type(
    payload: ProductTypeCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db

    data = normalize_product_type_payload(payload.model_dump())
    now = utcnow()

    existing = await db.product_types.find_one({"slug": data["slug"]}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="A product type with this slug already exists")

    product_type = ProductType(**data, created_at=now, updated_at=now)
    await db.product_types.insert_one(iso_dates(product_type.model_dump()))
    return product_type


@admin_router.get("/product-types/{product_type_id}", response_model=ProductType)
async def admin_get_product_type(
    product_type_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db

    doc = await db.product_types.find_one({"id": product_type_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Product type not found")

    return ProductType(**doc)


@admin_router.patch("/product-types/{product_type_id}", response_model=ProductType)
async def admin_update_product_type(
    product_type_id: str,
    payload: ProductTypeUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db

    existing = await db.product_types.find_one({"id": product_type_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product type not found")

    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    merged = {**existing, **updates}
    normalized = normalize_product_type_payload(merged)
    normalized["updated_at"] = utcnow().isoformat()

    slug_owner = await db.product_types.find_one(
        {"slug": normalized["slug"], "id": {"$ne": product_type_id}},
        {"_id": 0},
    )
    if slug_owner:
        raise HTTPException(status_code=400, detail="Another product type already uses this slug")

    await db.product_types.update_one({"id": product_type_id}, {"$set": normalized})
    doc = await db.product_types.find_one({"id": product_type_id}, {"_id": 0})
    return ProductType(**doc)


@admin_router.delete("/product-types/{product_type_id}")
async def admin_delete_product_type(
    product_type_id: str,
    request: Request,
    force: bool = False,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db

    existing = await db.product_types.find_one({"id": product_type_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product type not found")

    linked_templates = await db.product_templates.count_documents({"product_type_id": product_type_id})

    if linked_templates and not force:
        await db.product_types.update_one(
            {"id": product_type_id},
            {"$set": {"status": "archived", "updated_at": utcnow().isoformat()}},
        )
        return {
            "status": "archived",
            "linked_templates": linked_templates,
            "message": "Product type has linked templates, so it was archived instead of deleted.",
        }

    await db.product_types.delete_one({"id": product_type_id})
    return {"status": "deleted", "linked_templates": linked_templates}

PRODUCT_TEMPLATE_LIST_PROJECTION: Dict[str, int] = {
    "_id": 0,
    "id": 1,
    "name": 1,
    "brand": 1,
    "blank_sku": 1,
    "status": 1,
    "category": 1,
    "product_type_id": 1,
    "product_type": 1,
    "product_type_slug": 1,
    "product_type_name": 1,
    "creator_catalogue_thumbnail_url": 1,
    "product_image_url": 1,
    "mockup_url": 1,
    "mockup_images": 1,
    "creator_blank_price": 1,
    "base_blank_cost": 1,
    "base_price": 1,
    "platform_blank_cost": 1,
    "creator_visible": 1,
    "admin_visible": 1,
    "template_gallery": 1,
    "print_options": 1,
    "print_option_ids": 1,
    "print_areas": 1,
    "variation_production_rules": 1,
    "production_rules": 1,
    "mockup_screens.id": 1,
    "mockup_screens.status": 1,
    "mockup_screens.archived": 1,
    "mockup_screens.deleted": 1,
    "mockup_screens.image_url": 1,
    "mockup_screens.view_key": 1,
    "mockup_screens.view": 1,
    "mockup_screens.screen_view": 1,
    "mockup_screens.name": 1,
    "variations.id": 1,
    "variations.attributes": 1,
    "variations.enabled": 1,
    "variations.status": 1,
    "variations.archived": 1,
    "variations.deleted": 1,
    "variations.image_url": 1,
    "variations.product_image_url": 1,
    "variations.mockup_image_url": 1,
    "variations.mockup_screen_overrides": 1,
    "variations.view_overrides": 1,
    "variations.creator_blank_price": 1,
    "variations.base_blank_cost": 1,
    "variations.platform_blank_cost": 1,
    "variations.cost": 1,
    "variations.print_area_overrides": 1,
    "variations.print_area_override": 1,
    "variations.print_width_mm": 1,
    "variations.width_mm": 1,
    "variations.print_area_width_mm": 1,
    "variations.print_height_mm": 1,
    "variations.height_mm": 1,
    "variations.print_area_height_mm": 1,
}


@admin_router.get("/product-templates/summary")
async def admin_product_template_summaries(
    request: Request,
    status: Optional[str] = None,
    category: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    q: Dict = {}

    if status:
        q["status"] = status

    if category:
        q["category"] = category

    return await (
        db.product_templates
        .find(q, PRODUCT_TEMPLATE_LIST_PROJECTION)
        .sort("name", 1)
        .to_list(1000)
    )


@admin_router.get("/product-templates", response_model=List[ProductTemplate])
async def admin_product_templates(
    request: Request,
    status: Optional[str] = None,
    category: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    q: Dict = {}

    if status:
        q["status"] = status

    if category:
        q["category"] = category

    docs = await db.product_templates.find(q, {"_id": 0}).sort("name", 1).to_list(1000)
    return [ProductTemplate(**d) for d in docs]


@admin_router.post("/product-templates", response_model=ProductTemplate)
async def admin_create_product_template(
    payload: ProductTemplateCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    data = normalize_template_payload(payload.model_dump())
    now = utcnow()

    existing = await db.product_templates.find_one({"slug": data["slug"]}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="A product template with this slug already exists")

    template = ProductTemplate(**data, created_at=now, updated_at=now)
    await db.product_templates.insert_one(iso_dates(template.model_dump()))
    return template



PRODUCT_TEMPLATE_CSV_MAX_UPLOAD_BYTES = 10 * 1024 * 1024


async def _read_product_template_csv_upload(
    file: UploadFile,
) -> bytes:
    filename = str(file.filename or "").strip()

    if not filename:
        raise HTTPException(
            status_code=400,
            detail="The uploaded file has no filename.",
        )

    content = await file.read(
        PRODUCT_TEMPLATE_CSV_MAX_UPLOAD_BYTES + 1
    )

    if len(content) > PRODUCT_TEMPLATE_CSV_MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="CSV import files may not exceed 10 MB.",
        )

    if not content:
        raise HTTPException(
            status_code=400,
            detail="The uploaded file is empty.",
        )

    return content


def _product_template_csv_query(
    status: Optional[str],
    category: Optional[str],
    template_ids: Optional[str],
) -> Dict[str, Any]:
    query: Dict[str, Any] = {}

    if status:
        query["status"] = status

    if category:
        query["category"] = category

    if template_ids:
        ids = sorted({
            value.strip()
            for value in template_ids.split(",")
            if value.strip()
        })

        if ids:
            query["id"] = {"$in": ids}

    return query


@admin_router.get("/product-templates/csv/export")
async def admin_export_product_templates_csv(
    request: Request,
    status: Optional[str] = None,
    category: Optional[str] = None,
    template_ids: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(
        user,
        "manage_product_templates",
    )

    db = request.app.state.db

    query = _product_template_csv_query(
        status=status,
        category=category,
        template_ids=template_ids,
    )

    documents = (
        await db.product_templates
        .find(query, {"_id": 0})
        .sort("name", 1)
        .to_list(1000)
    )

    payload = export_product_template_zip(documents)

    timestamp = utcnow().strftime("%Y%m%d-%H%M%S")
    filename = (
        "fandomforge-product-templates-"
        f"{timestamp}.zip"
    )

    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition":
                f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@admin_router.post("/product-templates/csv/preview")
async def admin_preview_product_templates_csv(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
):
    _require_manager_permission(
        user,
        "manage_product_templates",
    )

    content = await _read_product_template_csv_upload(file)

    try:
        package = parse_product_template_import(
            file.filename or "",
            content,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        ) from error

    db = request.app.state.db

    documents = await db.product_templates.find(
        {},
        {"_id": 0},
    ).to_list(1000)

    plan = build_import_plan(
        documents,
        package,
    )

    return {
        "filename": file.filename,
        **plan,
    }


@admin_router.post("/product-templates/csv/apply")
async def admin_apply_product_templates_csv(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
):
    _require_manager_permission(
        user,
        "manage_product_templates",
    )

    content = await _read_product_template_csv_upload(file)

    try:
        package = parse_product_template_import(
            file.filename or "",
            content,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        ) from error

    db = request.app.state.db

    current_documents = await db.product_templates.find(
        {},
        {"_id": 0},
    ).to_list(1000)

    current_by_id = {
        str(document.get("id") or ""): document
        for document in current_documents
        if str(document.get("id") or "")
    }

    plan = build_import_plan(
        current_documents,
        package,
    )

    if plan["errors"]:
        raise HTTPException(
            status_code=400,
            detail={
                "message":
                    "CSV import contains validation errors.",
                "preview": plan,
            },
        )

    if not plan["can_apply"]:
        raise HTTPException(
            status_code=400,
            detail={
                "message":
                    "CSV import contains no applicable changes.",
                "preview": plan,
            },
        )

    touched_ids = plan["touched_template_ids"]

    # Re-read touched documents immediately before mutation and compare
    # their exact updated_at values to the preview source.
    latest_documents = await db.product_templates.find(
        {
            "id": {
                "$in": touched_ids,
            },
        },
        {"_id": 0},
    ).to_list(1000)

    latest_by_id = {
        str(document.get("id") or ""): document
        for document in latest_documents
        if str(document.get("id") or "")
    }

    concurrency_errors = []

    for template_id in touched_ids:
        original = current_by_id.get(template_id)
        latest = latest_by_id.get(template_id)

        if original is None or latest is None:
            concurrency_errors.append({
                "template_id": template_id,
                "message":
                    "Template disappeared before import apply.",
            })
            continue

        if original.get("updated_at") != latest.get("updated_at"):
            concurrency_errors.append({
                "template_id": template_id,
                "message":
                    "Template changed during import preview.",
            })

    if concurrency_errors:
        raise HTTPException(
            status_code=409,
            detail={
                "message":
                    "Templates changed before the import could apply.",
                "errors": concurrency_errors,
            },
        )

    applied_at = utcnow().isoformat()

    try:
        prepared = apply_import_plan_to_documents(
            latest_documents,
            plan,
            applied_at,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    prepared_documents = prepared["documents"]
    top_level_unsets = prepared["top_level_unsets"]

    validated_documents = {}

    for template_id, document in prepared_documents.items():
        normalized = normalize_template_payload(document)
        normalized["updated_at"] = applied_at

        try:
            ProductTemplate(**normalized)
        except Exception as error:
            raise HTTPException(
                status_code=400,
                detail={
                    "message":
                        "CSV changes produced an invalid template.",
                    "template_id": template_id,
                    "error": str(error),
                },
            ) from error

        validated_documents[template_id] = remove_unset_fields(
            normalized,
            top_level_unsets.get(template_id, []),
        )

    timestamp = utcnow().strftime("%Y%m%d-%H%M%S")
    backup_path = (
        "/tmp/"
        "fandomforge-product-template-csv-backup-"
        f"{timestamp}.json"
    )

    backup_payload = {
        "generated_at": utcnow().isoformat(),
        "reason": "product_template_csv_import",
        "filename": file.filename,
        "summary": plan["summary"],
        "template_ids": touched_ids,
        "documents": [
            latest_by_id[template_id]
            for template_id in touched_ids
        ],
    }

    with open(
        backup_path,
        "w",
        encoding="utf-8",
    ) as backup_file:
        json.dump(
            backup_payload,
            backup_file,
            indent=2,
            default=str,
        )

    updated_count = 0

    for template_id in touched_ids:
        original = latest_by_id[template_id]
        normalized = validated_documents[template_id]

        concurrency_filter: Dict[str, Any] = {
            "id": template_id,
        }

        if "updated_at" in original:
            concurrency_filter["updated_at"] = (
                original.get("updated_at")
            )
        else:
            concurrency_filter["updated_at"] = {
                "$exists": False,
            }

        update_document: Dict[str, Any] = {
            "$set": normalized,
        }

        unset_fields = top_level_unsets.get(
            template_id,
            [],
        )

        if unset_fields:
            update_document["$unset"] = {
                field: ""
                for field in unset_fields
            }

        result = await db.product_templates.update_one(
            concurrency_filter,
            update_document,
        )

        if result.matched_count != 1:
            raise HTTPException(
                status_code=409,
                detail={
                    "message":
                        "A template changed during import apply. "
                        "The backup path is included for recovery.",
                    "template_id": template_id,
                    "backup_path": backup_path,
                    "templates_updated_before_conflict":
                        updated_count,
                },
            )

        updated_count += 1

    report_path = (
        "/tmp/"
        "fandomforge-product-template-csv-import-"
        f"{timestamp}.json"
    )

    import_report = {
        "applied_at": applied_at,
        "filename": file.filename,
        "backup_path": backup_path,
        "summary": plan["summary"],
        "template_ids": touched_ids,
        "templates_updated": updated_count,
    }

    with open(
        report_path,
        "w",
        encoding="utf-8",
    ) as report_file:
        json.dump(
            import_report,
            report_file,
            indent=2,
            default=str,
        )

    updated_documents = await db.product_templates.find(
        {
            "id": {
                "$in": touched_ids,
            },
        },
        {"_id": 0},
    ).sort("name", 1).to_list(1000)

    return {
        "status": "applied",
        "filename": file.filename,
        "summary": plan["summary"],
        "templates_updated": updated_count,
        "backup_path": backup_path,
        "report_path": report_path,
        "templates": updated_documents,
    }



@admin_router.get("/product-templates/{template_id}", response_model=ProductTemplate)
async def admin_get_product_template(
    template_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="Product template not found")

    return ProductTemplate(**doc)


@admin_router.patch("/product-templates/{template_id}", response_model=ProductTemplate)
async def admin_update_product_template(
    template_id: str,
    payload: ProductTemplateUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})

    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    updates = payload.model_dump(exclude_none=True)

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    merged = {**existing, **updates}
    normalized = normalize_template_payload(merged)
    normalized["updated_at"] = utcnow().isoformat()

    slug_owner = await db.product_templates.find_one(
        {"slug": normalized["slug"], "id": {"$ne": template_id}},
        {"_id": 0},
    )
    if slug_owner:
        raise HTTPException(status_code=400, detail="Another product template already uses this slug")

    await db.product_templates.update_one({"id": template_id}, {"$set": normalized})
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.put("/product-templates/{template_id}", response_model=ProductTemplate)
async def admin_replace_product_template(
    template_id: str,
    payload: ProductTemplateCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    return await admin_update_product_template(
        template_id=template_id,
        payload=ProductTemplateUpdate(**payload.model_dump()),
        request=request,
        user=user,
    )


@admin_router.get("/product-templates/{template_id}/delete-impact")
async def admin_product_template_delete_impact(
    template_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db

    template = await db.product_templates.find_one(
        {"id": template_id},
        {"_id": 0, "id": 1, "name": 1, "status": 1},
    )
    if not template:
        raise HTTPException(status_code=404, detail="Product template not found")

    total_products = await db.products.count_documents({"template_id": template_id})
    published_products = await db.products.count_documents({
        "template_id": template_id,
        "published": True,
    })

    return template_delete_impact_payload(
        template,
        linked_products=total_products,
        sellable_products=published_products,
    )


@admin_router.delete("/product-templates/{template_id}")
async def admin_delete_product_template(
    template_id: str,
    request: Request,
    force: bool = False,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})

    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    linked_products = await db.products.count_documents({"template_id": template_id})

    if linked_products and not force:
        await db.product_templates.update_one(
            {"id": template_id},
            {"$set": {"status": "archived", "updated_at": utcnow().isoformat()}},
        )
        return {
            "status": "archived",
            "linked_products": linked_products,
            "message": "Template has linked products, so it was archived instead of deleted.",
        }

    await db.product_templates.delete_one({"id": template_id})
    return {"status": "deleted", "linked_products": linked_products}


class TemplateVariationBulkUpdate(BaseModel):
    variations: List[dict]


class TemplateScreenBulkUpdate(BaseModel):
    mockup_screens: List[dict]


class TemplatePrintAreaBulkUpdate(BaseModel):
    print_areas: List[dict]


class TemplateVariationPatch(BaseModel):
    sku: Optional[str] = None
    attributes: Optional[Dict[str, str]] = None
    cost: Optional[float] = None
    base_blank_cost: Optional[float] = None
    supplier_sku: Optional[str] = None
    image_url: Optional[str] = None
    # PATCH is sparse. A null value removes that screen only. Full-template
    # and bulk replacement routes continue to accept complete snapshots.
    mockup_screen_overrides: Optional[Dict[str, Optional[str]]] = None
    enabled: Optional[bool] = None
    sort_order: Optional[int] = None
    status: Optional[str] = None


class TemplatePrintAreaPatch(BaseModel):
    name: Optional[str] = None
    screen_id: Optional[str] = None
    screen_view: Optional[str] = None
    print_size: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    width_mm: Optional[float] = None
    height_mm: Optional[float] = None
    allowed_print_option_ids: Optional[List[str]] = None
    notes: Optional[str] = None


def _apply_variation_view_patch(template: dict, variation: dict, patch: dict) -> dict:
    """Change named screens only, keeping compiled V3 screens and legacy overrides in sync."""
    overrides = dict(variation.get("mockup_screen_overrides") or {})
    area_overrides = dict(variation.get("print_area_overrides") or {})
    config_key = "__production_configuration__"
    stored = area_overrides.get(config_key)
    compiled = isinstance(stored, dict)
    if compiled and (template.get("variation_inheritance") or {}).get("mode") == "attribute" and patch:
        raise HTTPException(status_code=409, detail="Edit the owning image profile or switch to individual production.")
    field = "screens" if not compiled or "screens" in stored else "mockup_screens"
    screens = [dict(item) for item in (stored.get(field) or [])] if compiled else []
    defaults = template.get("mockup_screens") or []
    views = screens if compiled else defaults
    screen_ids = {row.get("id") for row in views}
    touched = set()
    for raw_key, value in patch.items():
        key = raw_key.strip()
        if not key:
            raise HTTPException(status_code=422, detail="A screen key cannot be empty")
        matches = [row for row in views if row.get("id") == key]
        if not matches:
            matches = [row for row in views if key in (
                row.get("view_key"), row.get("view"), row.get("name"), row.get("screen_view")
            )]
        if len(matches) > 1 or (not matches and compiled):
            raise HTTPException(status_code=422, detail="Specify a single configured screen ID")
        screen = matches[0] if matches else {}
        screen_id = screen.get("id") or key
        if screen_id in touched:
            raise HTTPException(status_code=422, detail="A screen was supplied more than once")
        touched.add(screen_id)
        # Never remove a sibling's override through a shared legacy alias.
        for alias in ("view_key", "view", "name", "screen_view"):
            name = screen.get(alias)
            if name and name not in screen_ids and sum(
                name in (item.get("view_key"), item.get("view"), item.get("name"), item.get("screen_view"))
                for item in views
            ) == 1:
                overrides.pop(name, None)
        image = (value or "").strip()
        if image:
            overrides[screen_id] = image
        else:
            overrides.pop(screen_id, None)
        if compiled:
            anchor = next((item for item in defaults if item.get("id") == screen_id), {})
            screen["image_url"] = image or anchor.get("image_url") or variation.get("image_url") or ""

    result = {**variation, "mockup_screen_overrides": overrides}
    if compiled:
        area_overrides[config_key] = {**stored, field: screens}
        result["print_area_overrides"] = area_overrides
    return result


def _normalize_template_nested_lists(template: dict) -> dict:
    """Re-run full ProductTemplate validation after targeted nested updates."""
    normalized = normalize_template_payload(template)
    normalized["updated_at"] = utcnow().isoformat()
    return normalized


@admin_router.patch("/product-templates/{template_id}/variations", response_model=ProductTemplate)
async def admin_replace_template_variations(
    template_id: str,
    payload: TemplateVariationBulkUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    existing["variations"] = payload.variations
    normalized = _normalize_template_nested_lists(existing)
    await db.product_templates.update_one({"id": template_id}, {"$set": normalized})
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.patch("/product-templates/{template_id}/variations/{variation_id}", response_model=ProductTemplate)
async def admin_update_template_variation(
    template_id: str,
    variation_id: str,
    payload: TemplateVariationPatch,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    updates = payload.model_dump(exclude_none=True)
    screen_patch = updates.pop("mockup_screen_overrides", None)
    original_rows = existing.get("variations") or []
    changed = False
    variations = list(original_rows)
    for idx, variation in enumerate(variations):
        if variation.get("id") == variation_id:
            updated = {**variation, **updates}
            if screen_patch is not None:
                updated = _apply_variation_view_patch(existing, updated, screen_patch)
            variations[idx] = updated
            changed = True
            break

    if not changed:
        raise HTTPException(status_code=404, detail="Template variation not found")

    existing["variations"] = variations
    normalized = _normalize_template_nested_lists(deepcopy(existing))
    # Do not silently overwrite a concurrent full-template save or sibling update.
    guard = {"id": template_id, "variations": original_rows}
    if "updated_at" in existing:
        guard["updated_at"] = existing["updated_at"]
    result = await db.product_templates.update_one(
        guard,
        {"$set": {"variations": normalized["variations"], "updated_at": normalized["updated_at"]}},
    )
    if not result.matched_count:
        raise HTTPException(status_code=409, detail="Template variations changed. Reload before retrying.")
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.patch("/product-templates/{template_id}/mockup-screens", response_model=ProductTemplate)
async def admin_replace_template_mockup_screens(
    template_id: str,
    payload: TemplateScreenBulkUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    existing["mockup_screens"] = payload.mockup_screens
    normalized = _normalize_template_nested_lists(existing)
    await db.product_templates.update_one({"id": template_id}, {"$set": normalized})
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.patch("/product-templates/{template_id}/print-areas", response_model=ProductTemplate)
async def admin_replace_template_print_areas(
    template_id: str,
    payload: TemplatePrintAreaBulkUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    existing["print_areas"] = payload.print_areas
    normalized = _normalize_template_nested_lists(existing)
    await db.product_templates.update_one({"id": template_id}, {"$set": normalized})
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.patch("/product-templates/{template_id}/print-areas/{area_id}", response_model=ProductTemplate)
async def admin_update_template_print_area(
    template_id: str,
    area_id: str,
    payload: TemplatePrintAreaPatch,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    updates = payload.model_dump(exclude_none=True)
    changed = False
    areas = existing.get("print_areas", []) or []
    for idx, area in enumerate(areas):
        if area.get("id") == area_id:
            areas[idx] = {**area, **updates}
            changed = True
            break

    if not changed:
        raise HTTPException(status_code=404, detail="Print area not found")

    existing["print_areas"] = areas
    normalized = _normalize_template_nested_lists(existing)
    await db.product_templates.update_one({"id": template_id}, {"$set": normalized})
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.delete("/product-templates/{template_id}/print-areas/{area_id}", response_model=ProductTemplate)
async def admin_delete_template_print_area(
    template_id: str,
    area_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_product_templates")
    db = request.app.state.db
    existing = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Product template not found")

    areas = [area for area in (existing.get("print_areas", []) or []) if area.get("id") != area_id]
    if len(areas) == len(existing.get("print_areas", []) or []):
        raise HTTPException(status_code=404, detail="Print area not found")

    existing["print_areas"] = areas
    normalized = _normalize_template_nested_lists(existing)
    await db.product_templates.update_one({"id": template_id}, {"$set": normalized})
    doc = await db.product_templates.find_one({"id": template_id}, {"_id": 0})
    return ProductTemplate(**doc)


@admin_router.get("/access/overview")
async def admin_access_overview(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_users")
    _require_adminish_user(user)
    db = request.app.state.db
    users_total = await db.users.count_documents({})
    managers_total = await db.users.count_documents({"role": "manager"})
    band_members_total = await db.band_members.count_documents({})
    printer_members_total = await db.printer_members.count_documents({})
    return {
        "users_total": users_total,
        "managers_total": managers_total,
        "band_members_total": band_members_total,
        "printer_members_total": printer_members_total,
        "current_user_role": user.role,
        "current_user_manager_permissions": _manager_permissions(user) if user.role == "manager" else {},
    }


@admin_router.get("/users", response_model=List[User])
async def admin_list_users(
    request: Request,
    role: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_users")
    db = request.app.state.db
    q: Dict = {}

    if role:
        q["role"] = role

    if status:
        q["status"] = status

    if search:
        q["$or"] = [
            {"email": {"$regex": search, "$options": "i"}},
            {"name": {"$regex": search, "$options": "i"}},
        ]

    docs = await db.users.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return [User(**_clean_admin_user(doc)) for doc in docs]


@admin_router.post("/users", response_model=User)
async def admin_create_user(
    payload: AdminUserCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_users")
    db = request.app.state.db
    email = normalize_email(payload.email)

    validate_user_role(payload.role)
    validate_user_status(payload.status)

    if payload.role in OWNER_ROLES and not _is_owner_user(user):
        raise HTTPException(status_code=403, detail="Only the owner can create owner/super admin users")

    existing = await db.users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=400, detail="Email already exists")

    new_user = User(
        email=email,
        name=payload.name,
        role=payload.role,
        status=payload.status,
        manager_permissions=_normalize_manager_permissions(payload.manager_permissions) if payload.role == "manager" else {},
    )

    doc = new_user.model_dump()
    doc["created_at"] = doc["created_at"].isoformat()
    doc["password_hash"] = hash_password(payload.password)

    await db.users.insert_one(doc)
    return User(**_clean_admin_user(doc))


@admin_router.get("/users/{user_id}", response_model=UserWithMemberships)
async def admin_get_user(
    user_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_users")
    db = request.app.state.db
    doc = await db.users.find_one({"id": user_id}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="User not found")

    creators = await _band_membership_rows_for_user(db, user_id)
    printers = await _printer_membership_rows_for_user(db, user_id)
    data = _clean_admin_user(doc)
    data["band_memberships"] = creators
    data["printer_memberships"] = printers
    return UserWithMemberships(**data)


@admin_router.patch("/users/{user_id}", response_model=User)
async def admin_update_user(
    user_id: str,
    payload: AdminUserUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_users")
    db = request.app.state.db

    target = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    if target.get("role") in OWNER_ROLES and not _is_owner_user(user):
        raise HTTPException(status_code=403, detail="Only the owner can update owner/super admin users")

    updates = payload.model_dump(exclude_none=True)

    if "email" in updates:
        updates["email"] = normalize_email(updates["email"])
        existing = await db.users.find_one({"email": updates["email"], "id": {"$ne": user_id}})
        if existing:
            raise HTTPException(status_code=400, detail="Email already exists")

    if "role" in updates:
        validate_user_role(updates["role"])
        if updates["role"] in OWNER_ROLES and not _is_owner_user(user):
            raise HTTPException(status_code=403, detail="Only the owner can assign owner/super admin roles")

    if "status" in updates:
        validate_user_status(updates["status"])

    if updates.get("password"):
        updates["password_hash"] = hash_password(updates.pop("password"))

    next_role = updates.get("role", target.get("role"))
    if "manager_permissions" in updates:
        updates["manager_permissions"] = _normalize_manager_permissions(updates.get("manager_permissions") or {}) if next_role == "manager" else {}

    if next_role != "manager" and "role" in updates:
        updates["manager_permissions"] = {}

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    updates["updated_at"] = utcnow().isoformat()
    await db.users.update_one({"id": user_id}, {"$set": updates})
    doc = await db.users.find_one({"id": user_id}, {"_id": 0})

    return User(**_clean_admin_user(doc))


@admin_router.delete("/users/{user_id}")
async def admin_delete_user(
    user_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_users")
    db = request.app.state.db

    if user.id == user_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own admin account")

    target = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    if target.get("role") in OWNER_ROLES and not _is_owner_user(user):
        raise HTTPException(status_code=403, detail="Only the owner can remove owner/super admin users")

    await db.users.update_one({"id": user_id}, {"$set": {"status": "archived", "updated_at": utcnow().isoformat()}})
    await db.band_members.update_many({"user_id": user_id}, {"$set": {"status": "removed", "updated_at": utcnow().isoformat()}})
    await db.printer_members.update_many({"user_id": user_id}, {"$set": {"status": "removed", "updated_at": utcnow().isoformat()}})

    return {"status": "archived"}


async def _band_membership_rows_for_user(db, user_id: str) -> List[dict]:
    memberships = await db.band_members.find({"user_id": user_id}, {"_id": 0}).to_list(500)
    band_ids = [m.get("band_id") for m in memberships if m.get("band_id")]
    creators = await db.creators.find({"id": {"$in": band_ids}}, {"_id": 0}).to_list(500) if band_ids else []
    bands_by_id = {b.get("id"): b for b in creators}
    return [{**m, "creator": bands_by_id.get(m.get("band_id"))} for m in memberships]


async def _printer_membership_rows_for_user(db, user_id: str) -> List[dict]:
    memberships = await db.printer_members.find({"user_id": user_id}, {"_id": 0}).to_list(500)
    printer_ids = [m.get("printer_id") for m in memberships if m.get("printer_id")]
    printers = await db.printers.find({"id": {"$in": printer_ids}}, {"_id": 0}).to_list(500) if printer_ids else []
    printers_by_id = {p.get("id"): p for p in printers}
    return [{**m, "printer": printers_by_id.get(m.get("printer_id"))} for m in memberships]


async def _band_user_rows(db, band_id: str) -> List[dict]:
    creator = await db.creators.find_one({"id": band_id}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")
    members = await db.band_members.find({"band_id": band_id}, {"_id": 0}).sort("created_at", 1).to_list(500)
    user_ids = [creator.get("user_id")] + [m.get("user_id") for m in members if m.get("user_id")]
    user_docs = await db.users.find({"id": {"$in": [x for x in user_ids if x]}}, {"_id": 0}).to_list(500)
    users_by_id = {u.get("id"): _clean_admin_user(u) for u in user_docs}
    rows = []
    if creator.get("user_id") and users_by_id.get(creator.get("user_id")):
        rows.append({
            "membership_id": None,
            "band_id": band_id,
            "user_id": creator.get("user_id"),
            "user": users_by_id.get(creator.get("user_id")),
            "role": "owner",
            "permissions": ["*"],
            "status": "active",
            "is_primary_owner": True,
        })
    for member in members:
        rows.append({
            "membership_id": member.get("id"),
            "band_id": band_id,
            "user_id": member.get("user_id"),
            "user": users_by_id.get(member.get("user_id")),
            "role": member.get("role", "viewer"),
            "permissions": member.get("permissions", []),
            "status": member.get("status", "active"),
            "is_primary_owner": False,
        })
    return rows


async def _printer_user_rows(db, printer_id: str) -> List[dict]:
    printer = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")
    members = await db.printer_members.find({"printer_id": printer_id}, {"_id": 0}).sort("created_at", 1).to_list(500)
    user_ids = [printer.get("user_id")] + [m.get("user_id") for m in members if m.get("user_id")]
    user_docs = await db.users.find({"id": {"$in": [x for x in user_ids if x]}}, {"_id": 0}).to_list(500)
    users_by_id = {u.get("id"): _clean_admin_user(u) for u in user_docs}
    rows = []
    if printer.get("user_id") and users_by_id.get(printer.get("user_id")):
        rows.append({
            "membership_id": None,
            "printer_id": printer_id,
            "user_id": printer.get("user_id"),
            "user": users_by_id.get(printer.get("user_id")),
            "role": "owner",
            "permissions": ["*"],
            "status": "active",
            "is_primary_owner": True,
        })
    for member in members:
        rows.append({
            "membership_id": member.get("id"),
            "printer_id": printer_id,
            "user_id": member.get("user_id"),
            "user": users_by_id.get(member.get("user_id")),
            "role": member.get("role", "viewer"),
            "permissions": member.get("permissions", []),
            "status": member.get("status", "active"),
            "is_primary_owner": False,
        })
    return rows


@admin_router.get("/creators/{band_id}/users")
async def admin_list_band_users(
    band_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_band_users")
    return await _band_user_rows(request.app.state.db, band_id)


@admin_router.post("/creators/{band_id}/users")
async def admin_add_band_user(
    band_id: str,
    payload: BandUserMembershipCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_band_users")
    db = request.app.state.db
    creator = await db.creators.find_one({"id": band_id}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")
    if payload.user_id == creator.get("user_id"):
        raise HTTPException(status_code=400, detail="User is already the primary owner")
    target = await db.users.find_one({"id": payload.user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if await db.band_members.find_one({"band_id": band_id, "user_id": payload.user_id}):
        raise HTTPException(status_code=400, detail="User already belongs to this creator")
    member = BandUserMembership(
        band_id=band_id,
        user_id=payload.user_id,
        role=payload.role,
        permissions=payload.permissions,
        is_primary_owner=payload.is_primary_owner,
        status=payload.status,
    )
    doc = iso_dates(member.model_dump())
    await db.band_members.insert_one(doc)
    if target.get("role") in ("buyer", "customer"):
        await db.users.update_one({"id": payload.user_id}, {"$set": {"role": "creator"}})
    return (await _band_user_rows(db, band_id))


@admin_router.patch("/creators/{band_id}/users/{membership_id}")
async def admin_update_band_user(
    band_id: str,
    membership_id: str,
    payload: BandUserMembershipUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_band_users")
    db = request.app.state.db
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    updates["updated_at"] = utcnow().isoformat()
    result = await db.band_members.update_one({"id": membership_id, "band_id": band_id}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Creator user membership not found")
    return (await _band_user_rows(db, band_id))


@admin_router.delete("/creators/{band_id}/users/{membership_id}")
async def admin_remove_band_user(
    band_id: str,
    membership_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_band_users")
    db = request.app.state.db
    result = await db.band_members.delete_one({"id": membership_id, "band_id": band_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Creator user membership not found")
    return (await _band_user_rows(db, band_id))


@admin_router.get("/printers/{printer_id}/users")
async def admin_list_printer_users(
    printer_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_users")
    return await _printer_user_rows(request.app.state.db, printer_id)


@admin_router.post("/printers/{printer_id}/users")
async def admin_add_printer_user(
    printer_id: str,
    payload: PrinterUserMembershipCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_users")
    db = request.app.state.db
    printer = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")
    if payload.user_id == printer.get("user_id"):
        raise HTTPException(status_code=400, detail="User is already the primary owner")
    target = await db.users.find_one({"id": payload.user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if await db.printer_members.find_one({"printer_id": printer_id, "user_id": payload.user_id}):
        raise HTTPException(status_code=400, detail="User already belongs to this printer")
    member = PrinterUserMembership(
        printer_id=printer_id,
        user_id=payload.user_id,
        role=payload.role,
        permissions=payload.permissions,
        is_primary_owner=payload.is_primary_owner,
        status=payload.status,
    )
    doc = iso_dates(member.model_dump())
    await db.printer_members.insert_one(doc)
    if target.get("role") in ("buyer", "customer"):
        await db.users.update_one({"id": payload.user_id}, {"$set": {"role": "printer"}})
    return (await _printer_user_rows(db, printer_id))


@admin_router.patch("/printers/{printer_id}/users/{membership_id}")
async def admin_update_printer_user(
    printer_id: str,
    membership_id: str,
    payload: PrinterUserMembershipUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_users")
    db = request.app.state.db
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    updates["updated_at"] = utcnow().isoformat()
    result = await db.printer_members.update_one({"id": membership_id, "printer_id": printer_id}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Printer user membership not found")
    return (await _printer_user_rows(db, printer_id))


@admin_router.delete("/printers/{printer_id}/users/{membership_id}")
async def admin_remove_printer_user(
    printer_id: str,
    membership_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_users")
    db = request.app.state.db
    result = await db.printer_members.delete_one({"id": membership_id, "printer_id": printer_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Printer user membership not found")
    return (await _printer_user_rows(db, printer_id))


@admin_router.get("/stats")
async def admin_stats(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_reports")
    _require_adminish_user(user)
    db = request.app.state.db

    creators = await db.creators.count_documents({})
    bands_active = await db.creators.count_documents({"status": "active"})
    printers = await db.printers.count_documents({})
    products = await db.products.count_documents({})
    orders_total = await db.orders.count_documents({})
    orders_paid = await db.orders.count_documents({"payment_status": "paid"})
    commissions = await db.commissions.find({}, {"_id": 0}).to_list(10000)
    payouts_due = await db.payouts.find({"status": "due"}, {"_id": 0}).to_list(10000)
    subs = await db.payments.find({"kind": "subscription", "status": "completed"}, {"_id": 0}).to_list(10000)

    return {
        "creators": creators,
        "bands_active": bands_active,
        "printers": printers,
        "products": products,
        "orders_total": orders_total,
        "orders_paid": orders_paid,
        "commission_revenue": round(sum(c["amount"] for c in commissions), 2),
        "subscription_revenue": round(sum(p["amount"] for p in subs), 2),
        "payouts_due": round(sum(p["amount"] for p in payouts_due), 2),
    }


def _clean_account_asset_value(value):
    return value if value not in ("", None) else None


def _clean_socials(value):
    return value if isinstance(value, dict) else {}

PRINT_METHOD_ALIASES = {
    "dtf": "dtf",
    "direct to film": "dtf",
    "sublimation": "sublimation",
    "embroidery": "embroidery",
    "vinyl": "vinyl",
    "screen print": "screen_print",
    "screen_print": "screen_print",
    "screen printing": "screen_print",
    "dtg": "dtg",
    "laser": "laser",
    "uv print": "uv_print",
    "uv_print": "uv_print",
}

AREA_TAG_ALIASES = {
    "front": "front",
    "front_full": "front",
    "back": "back",
    "back_full": "back",
    "sleeve": "sleeve",
    "left_sleeve": "sleeve",
    "right_sleeve": "sleeve",
    "neck": "neck_label",
    "neck_label": "neck_label",
    "neck label": "neck_label",
    "pocket": "pocket",
}


def _normalise_key(value: str) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _normalise_print_method_key(value: str) -> str:
    raw = str(value or "").strip().lower().replace("-", " ").replace("_", " ")
    return PRINT_METHOD_ALIASES.get(raw, _normalise_key(value))


def _normalise_area_tag(value: str) -> str:
    raw = str(value or "").strip().lower().replace("-", " ").replace("_", " ")
    return AREA_TAG_ALIASES.get(raw, _normalise_key(value))


def _clean_string_list(values) -> list:
    out = []
    for value in values or []:
        cleaned = str(value or "").strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _normalise_printer_capability_fields(data: dict) -> dict:
    data = dict(data or {})

    data["capabilities"] = _clean_string_list(data.get("capabilities") or [])
    data["print_methods"] = list(dict.fromkeys([
        _normalise_print_method_key(value)
        for value in data.get("print_methods") or []
        if str(value or "").strip()
    ]))
    data["area_tags"] = list(dict.fromkeys([
        _normalise_area_tag(value)
        for value in data.get("area_tags") or []
        if str(value or "").strip()
    ]))

    matrix = []
    for row in data.get("capability_matrix") or []:
        if not isinstance(row, dict):
            continue
        method_key = _normalise_print_method_key(row.get("method_key") or row.get("print_method") or row.get("method"))
        area_tag = _normalise_area_tag(row.get("area_tag") or row.get("area_key") or row.get("tag"))
        if not method_key or not area_tag:
            continue

        matrix.append({
            "method_key": method_key,
            "area_tag": area_tag,
            "active": bool(row.get("active", True)),
            "turnaround_time": str(row.get("turnaround_time") or data.get("turnaround_time") or "").strip(),
            "notes": str(row.get("notes") or "").strip(),
        })

    # If no explicit matrix is supplied, build active combinations from methods × area tags.
    if not matrix and data["print_methods"] and data["area_tags"]:
        for method_key in data["print_methods"]:
            for area_tag in data["area_tags"]:
                matrix.append({
                    "method_key": method_key,
                    "area_tag": area_tag,
                    "active": True,
                    "turnaround_time": str(data.get("turnaround_time") or "").strip(),
                    "notes": "",
                })

    # Matrix should also keep print_methods and area_tags complete.
    for row in matrix:
        if row["method_key"] not in data["print_methods"]:
            data["print_methods"].append(row["method_key"])
        if row["area_tag"] not in data["area_tags"]:
            data["area_tags"].append(row["area_tag"])

    unique = {}
    for row in matrix:
        unique[f'{row["method_key"]}::{row["area_tag"]}'] = row
    data["capability_matrix"] = list(unique.values())

    return data




async def _ensure_user_exists(db, user_id: Optional[str]) -> Optional[dict]:
    if not user_id:
        return None
    doc = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=400, detail="Linked user not found")
    return doc


def _normalise_account_status(status: Optional[str], fallback: str = "active") -> str:
    value = (status or fallback).strip()
    validate_user_status(value)
    return value


@admin_router.post("/creators", response_model=Creator)
async def admin_create_creator_account(
    payload: AdminCreatorCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_bands")
    db = request.app.state.db

    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Creator name is required")

    linked_user = await _ensure_user_exists(db, payload.user_id)
    slug = slugify(payload.slug or name)

    if await db.creators.find_one({"slug": slug}, {"_id": 0}):
        slug = f"{slug}-{uid()[:4]}"

    now = utcnow()
    commission_percent = payload.platform_commission_rate_percent
    commission_rate = _commission_percent_to_rate(commission_percent)
    if commission_rate is None:
        commission_rate = _coerce_commission_rate(payload.commission_rate, DEFAULT_PLATFORM_COMMISSION_RATE)
    commission_source = _normalize_platform_commission_source(
        payload.platform_commission_source,
        has_custom_rate=commission_percent is not None or abs(commission_rate - DEFAULT_PLATFORM_COMMISSION_RATE) >= 0.0001,
    )

    creator = Creator(
        name=name,
        slug=slug,
        category=payload.category or "",
        bio=payload.bio or "",
        logo_url=_clean_account_asset_value(payload.logo_url),
        banner_url=_clean_account_asset_value(payload.banner_url),
        profile_image_url=_clean_account_asset_value(payload.profile_image_url),
        contact_email=payload.contact_email or (linked_user or {}).get("email", ""),
        contact_phone=payload.contact_phone or "",
        website_url=payload.website_url or "",
        socials=_clean_socials(payload.socials),
        user_id=payload.user_id or "",
        visibility=normalize_creator_visibility(payload.visibility),
        show_on_platform_gallery=bool(payload.show_on_platform_gallery),
        gallery_logo_url=_clean_account_asset_value(payload.gallery_logo_url),
        gallery_banner_url=_clean_account_asset_value(payload.gallery_banner_url),
        gallery_display_name=payload.gallery_display_name or None,
        allow_search_indexing=bool(payload.allow_search_indexing),
        status=_normalise_account_status(payload.status),
        subscription_status=payload.subscription_status or "inactive",
        monthly_fee=float(payload.monthly_fee or 0),
        commission_rate=commission_rate,
        platform_commission_rate_percent=commission_percent,
        platform_commission_source=commission_source,
        monthly_package_enabled=bool(payload.monthly_package_enabled),
        monthly_package_name=payload.monthly_package_name or None,
        created_at=now,
    )

    await db.creators.insert_one(iso_dates(creator.model_dump()))

    if payload.user_id:
        await db.users.update_one({"id": payload.user_id}, {"$set": {"role": "creator", "updated_at": now.isoformat()}})
        membership = BandUserMembership(
            band_id=creator.id,
            user_id=payload.user_id,
            role="owner",
            permissions=["manage_products", "view_orders", "manage_settings", "manage_members"],
            status="active",
        )
        member_doc = iso_dates(membership.model_dump())
        await db.band_user_memberships.update_one(
            {"band_id": creator.id, "user_id": payload.user_id},
            {"$set": member_doc},
            upsert=True,
        )
        await db.band_members.update_one(
            {"band_id": creator.id, "user_id": payload.user_id},
            {"$set": member_doc},
            upsert=True,
        )

    return creator


@admin_router.patch("/creators/{creator_id}", response_model=Creator)
async def admin_update_creator_account(
    creator_id: str,
    payload: AdminCreatorUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_bands")
    db = request.app.state.db

    existing = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Creator not found")

    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if "name" in updates:
        updates["name"] = updates["name"].strip()
        if not updates["name"]:
            raise HTTPException(status_code=400, detail="Creator name is required")

    if "slug" in updates:
        slug = slugify(updates.get("slug") or updates.get("name") or existing.get("name"))
        duplicate = await db.creators.find_one({"slug": slug, "id": {"$ne": creator_id}}, {"_id": 0})
        if duplicate:
            raise HTTPException(status_code=400, detail="Creator slug already exists")
        updates["slug"] = slug

    if "status" in updates:
        updates["status"] = _normalise_account_status(updates["status"], existing.get("status") or "active")

    if "visibility" in updates:
        updates["visibility"] = normalize_creator_visibility(updates["visibility"])

    if "user_id" in updates:
        await _ensure_user_exists(db, updates.get("user_id"))
        updates["user_id"] = updates.get("user_id") or ""

    for key in ["logo_url", "banner_url", "profile_image_url", "gallery_logo_url", "gallery_banner_url"]:
        if key in updates:
            updates[key] = _clean_account_asset_value(updates[key])

    if "socials" in updates:
        updates["socials"] = _clean_socials(updates["socials"])

    if "platform_commission_rate_percent" in updates:
        percent = updates.get("platform_commission_rate_percent")
        rate = _commission_percent_to_rate(percent)
        if rate is None:
            updates["platform_commission_rate_percent"] = None
            updates["platform_commission_source"] = "default"
            updates["commission_rate"] = DEFAULT_PLATFORM_COMMISSION_RATE
        else:
            updates["platform_commission_rate_percent"] = percent
            updates["platform_commission_source"] = _normalize_platform_commission_source(
                updates.get("platform_commission_source"),
                has_custom_rate=True,
            )
            updates["commission_rate"] = rate
    elif "commission_rate" in updates:
        updates["commission_rate"] = _coerce_commission_rate(updates.get("commission_rate"), DEFAULT_PLATFORM_COMMISSION_RATE)

    if "monthly_package_name" in updates and not updates.get("monthly_package_name"):
        updates["monthly_package_name"] = None

    await db.creators.update_one({"id": creator_id}, {"$set": iso_dates(updates)})
    doc = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    return Creator(**doc)


@admin_router.delete("/creators/{creator_id}")
async def admin_delete_creator_account(
    creator_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_bands")
    db = request.app.state.db

    existing = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Creator not found")

    product_count = await db.products.count_documents({"band_id": creator_id})
    order_count = await db.orders.count_documents({"items.band_id": creator_id})

    if product_count or order_count:
        await db.creators.update_one({"id": creator_id}, {"$set": {"status": "archived"}})
        return {"status": "archived", "reason": "Creator has products or orders"}

    await db.creators.delete_one({"id": creator_id})
    await db.band_user_memberships.delete_many({"band_id": creator_id})
    await db.band_members.delete_many({"band_id": creator_id})
    return {"status": "deleted"}


@admin_router.post("/creators/{creator_id}/link-user", response_model=Creator)
async def admin_link_creator_user(
    creator_id: str,
    payload: AdminAccountUserLink,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_band_users")
    db = request.app.state.db

    creator = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")

    linked_user = await _ensure_user_exists(db, payload.user_id)
    now = utcnow()

    permissions = payload.permissions or ["manage_products", "view_orders", "manage_settings", "manage_members"]
    membership = BandUserMembership(
        band_id=creator_id,
        user_id=payload.user_id,
        role=payload.role or "owner",
        permissions=permissions,
        status=payload.status or "active",
    )
    member_doc = iso_dates(membership.model_dump())

    await db.creators.update_one({"id": creator_id}, {"$set": {"user_id": payload.user_id}})
    await db.users.update_one({"id": payload.user_id}, {"$set": {"role": "creator", "updated_at": now.isoformat()}})
    await db.band_user_memberships.update_one(
        {"band_id": creator_id, "user_id": payload.user_id},
        {"$set": member_doc},
        upsert=True,
    )
    await db.band_members.update_one(
        {"band_id": creator_id, "user_id": payload.user_id},
        {"$set": member_doc},
        upsert=True,
    )

    doc = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    return Creator(**doc)


@admin_router.post("/printers", response_model=Printer)
async def admin_create_printer_account(
    payload: AdminPrinterCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printers")
    db = request.app.state.db

    company_name = payload.company_name.strip()
    if not company_name:
        raise HTTPException(status_code=400, detail="Printer company name is required")

    linked_user = await _ensure_user_exists(db, payload.user_id)
    now = utcnow()
    capability_data = _normalise_printer_capability_fields(payload.model_dump())

    printer = Printer(
        company_name=company_name,
        trading_name=payload.trading_name or "",
        contact_person=payload.contact_person or "",
        contact_email=payload.contact_email,
        phone=payload.phone or payload.business_phone or "",
        business_phone=payload.business_phone or payload.phone or "",
        whatsapp=payload.whatsapp or "",
        location=payload.location or " / ".join([part for part in [payload.city, payload.province] if part]) or "",
        city=payload.city or "",
        province=payload.province or "",
        capabilities=capability_data["capabilities"],
        print_methods=capability_data["print_methods"],
        area_tags=capability_data["area_tags"],
        capability_matrix=capability_data["capability_matrix"],
        logo_url=_clean_account_asset_value(payload.logo_url),
        banner_url=_clean_account_asset_value(payload.banner_url),
        profile_image_url=_clean_account_asset_value(payload.profile_image_url),
        website_url=payload.website_url or "",
        production_notes=payload.production_notes or "",
        user_id=payload.user_id or "",
        status=_normalise_account_status(payload.status),
        created_at=now,
    )

    await db.printers.insert_one(iso_dates(printer.model_dump()))

    if payload.user_id:
        await db.users.update_one({"id": payload.user_id}, {"$set": {"role": "printer", "updated_at": now.isoformat()}})
        membership = PrinterUserMembership(
            printer_id=printer.id,
            user_id=payload.user_id,
            role="owner",
            permissions=["manage_pricing", "view_orders", "manage_settings", "manage_members"],
            status="active",
        )
        await db.printer_user_memberships.update_one(
            {"printer_id": printer.id, "user_id": payload.user_id},
            {"$set": iso_dates(membership.model_dump())},
            upsert=True,
        )

    return printer


@admin_router.patch("/printers/{printer_id}", response_model=Printer)
async def admin_update_printer_account(
    printer_id: str,
    payload: AdminPrinterUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printers")
    db = request.app.state.db

    existing = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Printer not found")

    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if "company_name" in updates:
        updates["company_name"] = updates["company_name"].strip()
        if not updates["company_name"]:
            raise HTTPException(status_code=400, detail="Printer company name is required")

    if "status" in updates:
        updates["status"] = _normalise_account_status(updates["status"], existing.get("status") or "active")

    if "user_id" in updates:
        await _ensure_user_exists(db, updates.get("user_id"))
        updates["user_id"] = updates.get("user_id") or ""

    if any(key in updates for key in ["capabilities", "print_methods", "area_tags", "capability_matrix"]):
        merged_capability_data = _normalise_printer_capability_fields({
            **existing,
            **updates,
        })
        updates["capabilities"] = merged_capability_data["capabilities"]
        updates["print_methods"] = merged_capability_data["print_methods"]
        updates["area_tags"] = merged_capability_data["area_tags"]
        updates["capability_matrix"] = merged_capability_data["capability_matrix"]

    if "business_phone" in updates and not updates.get("phone"):
        updates["phone"] = updates.get("business_phone") or existing.get("phone") or ""

    if any(key in updates for key in ["location", "city", "province"]):
        city = updates.get("city", existing.get("city", ""))
        province = updates.get("province", existing.get("province", ""))
        if not updates.get("location"):
            updates["location"] = " / ".join([part for part in [city, province] if part]) or existing.get("location", "")

    for key in ["logo_url", "banner_url", "profile_image_url"]:
        if key in updates:
            updates[key] = _clean_account_asset_value(updates[key])

    await db.printers.update_one({"id": printer_id}, {"$set": iso_dates(updates)})
    doc = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    return Printer(**doc)


@admin_router.delete("/printers/{printer_id}")
async def admin_delete_printer_account(
    printer_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printers")
    db = request.app.state.db

    existing = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Printer not found")

    order_count = await db.orders.count_documents({"items.printer_id": printer_id})
    price_count = await db.printer_template_prices.count_documents({"printer_id": printer_id})

    if order_count or price_count:
        await db.printers.update_one({"id": printer_id}, {"$set": {"status": "archived"}})
        return {"status": "archived", "reason": "Printer has orders or pricing"}

    await db.printers.delete_one({"id": printer_id})
    await db.printer_user_memberships.delete_many({"printer_id": printer_id})
    return {"status": "deleted"}


@admin_router.post("/printers/{printer_id}/link-user", response_model=Printer)
async def admin_link_printer_user(
    printer_id: str,
    payload: AdminAccountUserLink,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_users")
    db = request.app.state.db

    printer = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")

    linked_user = await _ensure_user_exists(db, payload.user_id)
    now = utcnow()

    permissions = payload.permissions or ["manage_pricing", "view_orders", "manage_settings", "manage_members"]
    membership = PrinterUserMembership(
        printer_id=printer_id,
        user_id=payload.user_id,
        role=payload.role or "owner",
        permissions=permissions,
        status=payload.status or "active",
    )

    await db.printers.update_one({"id": printer_id}, {"$set": {"user_id": payload.user_id}})
    await db.users.update_one({"id": payload.user_id}, {"$set": {"role": "printer", "updated_at": now.isoformat()}})
    await db.printer_user_memberships.update_one(
        {"printer_id": printer_id, "user_id": payload.user_id},
        {"$set": iso_dates(membership.model_dump())},
        upsert=True,
    )

    doc = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    return Printer(**doc)



@admin_router.get("/creators", response_model=List[Creator])
async def admin_bands(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_bands")
    db = request.app.state.db
    docs = await db.creators.find({}, {"_id": 0}).to_list(500)
    return [Creator(**d) for d in docs]


@admin_router.patch("/creators/{band_id}/status")
async def admin_set_band_status(
    band_id: str,
    status: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_bands")
    validate_user_status(status)
    db = request.app.state.db
    await db.creators.update_one({"id": band_id}, {"$set": {"status": status}})
    return {"ok": True}


@admin_router.patch("/creators/{band_id}/commission")
async def admin_set_band_commission(
    band_id: str,
    rate: float,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    normalized_rate = _coerce_commission_rate(rate, DEFAULT_PLATFORM_COMMISSION_RATE)
    await db.creators.update_one({"id": band_id}, {"$set": {
        "commission_rate": normalized_rate,
        "platform_commission_rate_percent": round(normalized_rate * 100, 4),
        "platform_commission_source": "creator_override",
    }})
    return {"ok": True}


@admin_router.get("/printers", response_model=List[Printer])
async def admin_list_printer_accounts(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printers")
    db = request.app.state.db
    docs = await db.printers.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return [Printer(**d) for d in docs]


@admin_router.patch("/printers/{printer_id}/status")
async def admin_set_printer_status(
    printer_id: str,
    status: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printers")
    validate_user_status(status)
    db = request.app.state.db
    await db.printers.update_one({"id": printer_id}, {"$set": {"status": status}})
    return {"ok": True}


class InternalStockOrderedUpdate(BaseModel):
    stock_ordered: bool


@admin_router.patch("/orders/{order_id}/stock-ordered")
async def admin_update_stock_ordered(
    order_id: str,
    payload: InternalStockOrderedUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    """Internal procurement marker only: no order-status or customer email event."""
    _require_manager_permission(user, "manage_orders")
    db = request.app.state.db
    now = datetime.now(timezone.utc).isoformat()
    updates = {
        "stock_ordered": payload.stock_ordered,
        "stock_ordered_at": now if payload.stock_ordered else None,
        "stock_ordered_by": user.id if payload.stock_ordered else None,
    }
    result = await db.orders.update_one(
        {"id": order_id, "archived": {"$ne": True}}, {"$set": updates},
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=404, detail="Order not found")
    return {"order_id": order_id, **updates}


@admin_router.get("/orders", response_model=List[Order])
async def admin_orders(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_orders")
    db = request.app.state.db
    docs = await db.orders.find({"archived": {"$ne": True}}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return [Order(**d) for d in docs]


@admin_router.post("/orders", response_model=Order)
async def admin_create_order(
    payload: AdminOrderCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_orders")
    db = request.app.state.db
    manual_payload = ManualOrderCreate(
        items=[ManualOrderCreateItem(**item.model_dump()) for item in payload.items],
        shipping_address=payload.shipping_address,
        mark_paid=payload.mark_paid,
    )
    return await _create_manual_order_document(
        db=db,
        payload=manual_payload,
        user_id=user.id,
        allowed_band_id=None,
    )


@admin_router.get("/products", response_model=List[Product])
async def admin_products(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_products")
    db = request.app.state.db
    docs = await db.products.find({}, {"_id": 0}).to_list(500)
    return [Product(**_decorate_product_effective_pricing(d, expose_manual_overrides=True)) for d in docs]


async def _admin_create_product_core(
    payload: AdminProductCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_products")
    db = request.app.state.db

    creator = await db.creators.find_one({"id": payload.band_id}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=400, detail="Creator not found")

    data = payload.model_dump()
    band_id = data.pop("band_id")
    assigned_printer_id = data.pop("assigned_printer_id", None)

    data = await normalize_template_product_payload(
        db=db,
        data=data,
        creator=creator,
        user=user,
        allow_admin_publish=True,
    )

    # Startup normalization wrappers can reintroduce ownership and audit fields.
    # The create route supplies these explicitly and remains authoritative.
    data = strip_server_owned_product_fields(data)

    if not assigned_printer_id:
        default_printer = await db.printers.find_one({"status": "active"}, {"_id": 0})
        assigned_printer_id = default_printer["id"] if default_printer else None

    if not data.get("variations"):
        if data.get("template_id"):
            template = await db.product_templates.find_one({"id": data.get("template_id")}, {"_id": 0}) or {}
            data["variations"] = [_standard_template_product_variation(template, [])]
        else:
            data["variations"] = [
                ProductVariation(size="M", color="Black").model_dump(),
                ProductVariation(size="L", color="Black").model_dump(),
            ]

    now = utcnow()
    product = Product(
        **data,
        band_id=band_id,
        slug=slugify(data["title"]) + "-" + uid()[:4],
        assigned_printer_id=assigned_printer_id,
        created_by_user_id=user.id,
        created_by_role=user.role,
        created_at=now,
        updated_at=now,
    )

    await db.products.insert_one(iso_dates(product.model_dump()))
    return product


@admin_router.post("/products", response_model=Product)
async def admin_create_product(
    payload: AdminProductCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    try:
        return await _admin_create_product_core(payload=payload, request=request, user=user)
    except HTTPException:
        raise
    except Exception as exc:
        raise product_save_http_exception(payload, exc) from exc




@admin_router.get("/products/{product_id}", response_model=Product)
async def admin_get_product(
    product_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_products")
    db = request.app.state.db
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})

    if not doc:
        raise HTTPException(status_code=404, detail="Product not found")

    template = None
    if doc.get("template_id"):
        template = await db.product_templates.find_one({"id": doc.get("template_id")}, {"_id": 0})
    return Product(**_decorate_product_effective_pricing(doc, template=template, expose_manual_overrides=True))


@admin_router.patch("/products/{product_id}/pricing-override", response_model=Product)
async def admin_update_product_pricing_override(
    product_id: str,
    payload: AdminProductPricingOverrideUpdate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Pricing override reason is required")

    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    now = utcnow().isoformat()
    updates = {
        "pricing_override_approved": bool(payload.approved),
        "pricing_override_reason": reason,
        "pricing_override_by": user.id,
        "pricing_override_at": now,
        "pricing_override_role": user.role,
        "updated_at": now,
    }

    await db.products.update_one({"id": product_id}, {"$set": updates})
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})

    event = OrderEvent(
        product_id=doc.get("id"),
        product_title=doc.get("title"),
        band_id=doc.get("band_id"),
        actor_user_id=user.id,
        actor_role=user.role,
        audience=["admin"],
        kind="system",
        title="Pricing override approved" if payload.approved else "Pricing override removed",
        message=reason,
        metadata={
            "pricing_override_approved": bool(payload.approved),
            "reason": reason,
        },
    )
    await db.order_events.insert_one(order_event_doc(event))

    return Product(**doc)


@admin_router.get("/products/{product_id}/pricing-control")
async def admin_get_product_pricing_control(
    product_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return await _product_pricing_control_response(db, product)


@admin_router.patch("/products/{product_id}/pricing-control")
async def admin_update_product_pricing_control(
    product_id: str,
    payload: AdminProductPricingControlUpdate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    variations = product.get("variations") or []
    valid_keys = {"default"}
    for variation in variations:
        valid_keys.add(_manual_pricing_key(variation))
        if variation.get("template_variation_id"):
            valid_keys.add(str(variation.get("template_variation_id")))
        if variation.get("sku"):
            valid_keys.add(str(variation.get("sku")))

    overrides = _manual_pricing_overrides(product).copy()
    now = utcnow().isoformat()
    changed = False

    for row in payload.overrides:
        variation_key = (row.variation_key or "default").strip() or "default"
        if variation_key not in valid_keys:
            raise HTTPException(status_code=400, detail=f"Unknown variation key: {variation_key}")

        reason = (row.reason or "").strip()
        if not reason:
            raise HTTPException(status_code=400, detail=f"Reason is required for {variation_key}")

        if row.enabled:
            overrides[variation_key] = {
                "enabled": True,
                "base_product_cost": _safe_non_negative_number(row.base_product_cost, "base_product_cost"),
                "print_cost": _safe_non_negative_number(row.print_cost, "print_cost"),
                "selling_price": _safe_non_negative_number(row.selling_price, "selling_price", allow_none=False),
                "creator_amount": _safe_non_negative_number(row.creator_amount, "creator_amount"),
                "reason": reason,
                "updated_by": user.id,
                "updated_by_role": user.role,
                "updated_at": now,
            }
        else:
            overrides[variation_key] = {
                **(overrides.get(variation_key) or {}),
                "enabled": False,
                "reason": reason,
                "updated_by": user.id,
                "updated_by_role": user.role,
                "updated_at": now,
            }
        changed = True

    if not changed:
        raise HTTPException(status_code=400, detail="No pricing overrides supplied")

    await db.products.update_one(
        {"id": product_id},
        {"$set": {"manual_pricing_overrides": overrides, "updated_at": now}},
    )
    updated = await db.products.find_one({"id": product_id}, {"_id": 0})

    event = OrderEvent(
        product_id=updated.get("id"),
        product_title=updated.get("title"),
        band_id=updated.get("band_id"),
        actor_user_id=user.id,
        actor_role=user.role,
        audience=["admin"],
        kind="system",
        title="Manual pricing override updated",
        message="Admin Pricing Control manual pricing override updated.",
        metadata={"variation_keys": [row.variation_key for row in payload.overrides]},
    )
    await db.order_events.insert_one(order_event_doc(event))

    return await _product_pricing_control_response(db, updated)


@admin_router.api_route("/products/{product_id}", methods=["PATCH", "PUT"], response_model=Product)
async def admin_update_product(
    product_id: str,
    payload: ProductUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_products")
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    creator = await db.creators.find_one({"id": product["band_id"]}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=400, detail="Creator not found")

    updates = payload.model_dump(exclude_none=True)

    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    merged = {**product, **updates}
    normalized = await normalize_template_product_payload(
        db=db,
        data=merged,
        creator=creator,
        user=user,
        allow_admin_publish=True,
    )

    update_doc = {k: v for k, v in normalized.items() if k not in ("id", "band_id", "slug", "created_at", "created_by_user_id", "created_by_role")}
    update_doc["updated_at"] = utcnow().isoformat()

    await db.products.update_one({"id": product_id}, {"$set": update_doc})
    doc = await db.products.find_one({"id": product_id}, {"_id": 0})
    return Product(**doc)


@admin_router.delete("/products/{product_id}")
async def admin_delete_product(
    product_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_products")
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    await db.products.delete_one({"id": product_id})
    await db.artworks.delete_many({"product_id": product_id})

    return {"status": "deleted"}




@admin_router.get("/artwork-review")
async def admin_artwork_review_queue(
    request: Request,
    status: str = "pending_review",
    product_id: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_artwork_review")
    db = request.app.state.db
    if status not in ("all", "pending_review", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="Invalid status filter")

    rows = await _build_artwork_review_rows(db, status=status, product_id=product_id)
    return {
        "items": rows,
        "counts": {
            "total": len(rows),
            "pending_review": sum(1 for row in rows if row.get("artwork_status") == "pending_review"),
            "approved": sum(1 for row in rows if row.get("artwork_status") == "approved"),
            "rejected": sum(1 for row in rows if row.get("artwork_status") == "rejected"),
        },
    }


@admin_router.patch("/artwork-review/{product_id}/{group_id}/{artwork_id}", response_model=Product)
async def admin_update_artwork_review_status(
    product_id: str,
    group_id: str,
    artwork_id: str,
    payload: ArtworkReviewUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_artwork_review")
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    updated = _update_product_artwork_slot_status(
        product=product,
        group_id=group_id,
        artwork_id=artwork_id,
        reviewer=user,
        status=payload.status,
        notes=payload.notes,
        print_cost_override=payload.print_cost_override,
        print_cost_override_reason=payload.print_cost_override_reason,
    )

    await db.products.update_one({"id": product_id}, {"$set": {
        "artwork_groups": updated.get("artwork_groups") or [],
        "artworks": updated.get("artworks") or [],
        "artwork": updated.get("artwork"),
        "artwork_review_status": updated.get("artwork_review_status"),
        "artwork_review_notes": updated.get("artwork_review_notes"),
        "published": updated.get("published", False),
        "publish_on_approval": updated.get("publish_on_approval", False),
        "requires_creator_pricing_approval": updated.get("requires_creator_pricing_approval", False),
        "creator_pricing_approval_status": updated.get("creator_pricing_approval_status", "not_required"),
        "print_cost_override": updated.get("print_cost_override"),
        "print_cost_override_reason": updated.get("print_cost_override_reason"),
        "print_cost_overridden_by": updated.get("print_cost_overridden_by"),
        "print_cost_overridden_at": updated.get("print_cost_overridden_at"),
        "print_cost": updated.get("print_cost", 0),
        "creator_print_price": updated.get("creator_print_price", 0),
        "estimated_print_cost": updated.get("estimated_print_cost", 0),
        "estimated_total_cost": updated.get("estimated_total_cost", 0),
        "creator_product_cost": updated.get("creator_product_cost", 0),
        "updated_at": updated.get("updated_at"),
    }})

    doc = await db.products.find_one({"id": product_id}, {"_id": 0})

    review_title = "Artwork approved" if payload.status == "approved" else "Artwork rejected" if payload.status == "rejected" else "Artwork returned to review"
    review_message = f"{doc.get('title', 'Product')} artwork status changed to {payload.status}."
    if payload.notes:
        review_message += f" Note: {payload.notes}"
    event = OrderEvent(
        product_id=doc.get("id"),
        product_title=doc.get("title"),
        band_id=doc.get("band_id"),
        actor_user_id=user.id,
        actor_role=user.role,
        audience=["admin", "creator"],
        kind="artwork_reviewed",
        title=review_title,
        message=review_message,
        metadata={"link_kind": "artwork_review", "artwork_status": payload.status},
    )
    await db.order_events.insert_one(order_event_doc(event))
    await create_notifications_for_event(db, event)

    return Product(**doc)


@admin_router.patch("/artwork-review/{product_id}/approve-all", response_model=Product)
async def admin_approve_all_product_artwork(
    product_id: str,
    request: Request,
    notes: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_artwork_review")
    db = request.app.state.db
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    groups = product.get("artwork_groups") or []
    now = utcnow().isoformat()
    changed = 0
    for group in groups:
        for slot in group.get("artworks") or []:
            if not _artwork_slot_has_file(slot):
                continue
            slot["status"] = "approved"
            slot["reviewed_by_user_id"] = user.id
            slot["reviewed_at"] = now
            slot["review_note"] = notes or "Approved"
            slot["rejection_reason"] = None
            changed += 1

    flat = product.get("artworks") or []
    by_id = {slot.get("id"): slot for group in groups for slot in (group.get("artworks") or []) if slot.get("id")}
    for index, slot in enumerate(flat):
        if slot.get("id") in by_id:
            flat[index] = {**slot, **by_id[slot.get("id")]}

    product["artwork_groups"] = groups
    product["artworks"] = flat
    product["artwork_review_status"] = _derive_artwork_review_status(product)
    product["artwork_review_notes"] = notes or product.get("artwork_review_notes")
    product["updated_at"] = now
    _apply_auto_publish_after_artwork_review(product)

    if changed == 0:
        raise HTTPException(status_code=400, detail="No uploaded artwork found to approve")

    await db.products.update_one({"id": product_id}, {"$set": {
        "artwork_groups": groups,
        "artworks": flat,
        "artwork_review_status": product["artwork_review_status"],
        "artwork_review_notes": product.get("artwork_review_notes"),
        "published": product.get("published", False),
        "requires_creator_pricing_approval": product.get("requires_creator_pricing_approval", False),
        "creator_pricing_approval_status": product.get("creator_pricing_approval_status", "not_required"),
        "updated_at": now,
    }})

    doc = await db.products.find_one({"id": product_id}, {"_id": 0})

    event = OrderEvent(
        product_id=doc.get("id"),
        product_title=doc.get("title"),
        band_id=doc.get("band_id"),
        actor_user_id=user.id,
        actor_role=user.role,
        audience=["admin", "creator"],
        kind="artwork_reviewed",
        title="All artwork approved",
        message=f"All uploaded artwork for {doc.get('title', 'Product')} has been approved.",
        metadata={"link_kind": "artwork_review", "artwork_status": "approved"},
    )
    await db.order_events.insert_one(order_event_doc(event))
    await create_notifications_for_event(db, event)

    return Product(**doc)


@admin_router.get("/commissions")
async def admin_commissions(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    docs = await db.commissions.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return docs


@admin_router.get("/payouts")
async def admin_payouts(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    docs = await db.payouts.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return docs


@admin_router.patch("/payouts/{payout_id}/paid")
async def mark_payout_paid(
    payout_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    await db.payouts.update_one({"id": payout_id}, {"$set": {"status": "paid"}})
    return {"ok": True}




# =============================================================================
# ADMIN WALLET / PAYSTACK PAYOUTS
# =============================================================================

@admin_router.get("/wallet-ledger")
async def admin_wallet_ledger(
    request: Request,
    owner_type: Optional[str] = None,
    owner_id: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    query: Dict[str, Any] = {}
    if owner_type:
        query["owner_type"] = owner_type
    if owner_id:
        query["owner_id"] = owner_id
    if status:
        query["status"] = status

    docs = await db.wallet_transactions.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    enriched_docs = [await _enrich_owner_fields(db, row) for row in docs]
    summary: Dict[str, float] = {}
    for row in docs:
        key = f"{row.get('owner_type')}:{row.get('status')}"
        summary[key] = round(summary.get(key, 0) + float(row.get("amount") or 0), 2)
    return {"items": enriched_docs, "summary": summary}


@admin_router.post("/wallet-ledger/rebuild")
async def admin_rebuild_wallet_ledger(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    created = await rebuild_wallet_ledger_from_paid_orders(db)
    return {"ok": True, "created": created}


@admin_router.get("/payout-profiles")
async def admin_payout_profiles(
    request: Request,
    owner_type: Optional[str] = None,
    owner_id: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    query: Dict[str, Any] = {}
    if owner_type:
        query["owner_type"] = owner_type
    if owner_id:
        query["owner_id"] = owner_id
    docs = await db.payout_profiles.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return [await _enrich_owner_fields(db, row) for row in docs]


@admin_router.post("/payout-profiles", response_model=PayoutProfile)
async def admin_create_payout_profile(
    payload: PayoutProfileCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    now = datetime.now(timezone.utc).isoformat()

    if payload.is_default:
        await db.payout_profiles.update_many(
            {"owner_type": payload.owner_type, "owner_id": payload.owner_id},
            {"$set": {"is_default": False, "updated_at": now}},
        )

    profile = PayoutProfile(**payload.model_dump())
    doc = iso_dates(profile.model_dump())
    await db.payout_profiles.insert_one(doc)
    return PayoutProfile(**doc)


@admin_router.patch("/payout-profiles/{profile_id}", response_model=PayoutProfile)
async def admin_update_payout_profile(
    profile_id: str,
    payload: PayoutProfileUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    doc = await db.payout_profiles.find_one({"id": profile_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Payout profile not found")

    patch = {k: v for k, v in payload.model_dump(exclude_unset=True).items()}
    patch["updated_at"] = datetime.now(timezone.utc).isoformat()

    if patch.get("is_default") is True:
        await db.payout_profiles.update_many(
            {"owner_type": doc["owner_type"], "owner_id": doc["owner_id"], "id": {"$ne": profile_id}},
            {"$set": {"is_default": False, "updated_at": patch["updated_at"]}},
        )

    await db.payout_profiles.update_one({"id": profile_id}, {"$set": patch})
    out = await db.payout_profiles.find_one({"id": profile_id}, {"_id": 0})
    return PayoutProfile(**out)


@admin_router.post("/payout-profiles/{profile_id}/paystack-recipient", response_model=PayoutProfile)
async def admin_create_paystack_recipient(
    profile_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    profile = await db.payout_profiles.find_one({"id": profile_id}, {"_id": 0})
    if not profile:
        raise HTTPException(status_code=404, detail="Payout profile not found")
    if profile.get("paystack_recipient_code"):
        return PayoutProfile(**profile)
    if not profile.get("account_number") or not profile.get("bank_code") or not profile.get("account_name"):
        raise HTTPException(status_code=400, detail="Account name, account number and bank code are required")

    payload = {
        "type": "basa",
        "name": profile["account_name"],
        "account_number": profile["account_number"],
        "bank_code": profile["bank_code"],
        "currency": "ZAR",
        "metadata": {
            "owner_type": profile.get("owner_type"),
            "owner_id": profile.get("owner_id"),
            "payout_profile_id": profile_id,
        },
    }
    res = await _paystack_request(db, "POST", "/transferrecipient", payload)
    data = res.get("data") or {}
    recipient_code = data.get("recipient_code")
    if not recipient_code:
        raise HTTPException(status_code=400, detail="Paystack did not return a recipient code")

    patch = {
        "paystack_recipient_code": recipient_code,
        "provider": "paystack",
        "verification_status": "verified",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.payout_profiles.update_one({"id": profile_id}, {"$set": patch})
    out = await db.payout_profiles.find_one({"id": profile_id}, {"_id": 0})
    return PayoutProfile(**out)


@admin_router.get("/paystack/banks")
async def admin_paystack_banks(
    request: Request,
    currency: str = "ZAR",
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    path = f"/bank?currency={currency}"
    return await _paystack_request(db, "GET", path)


@admin_router.get("/payout-batches")
async def admin_payout_batches(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    docs = await db.payout_batches.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    for batch in docs:
        enriched_items = []
        for item in batch.get("items", []) or []:
            enriched_items.append(await _enrich_owner_fields(db, item))
        batch["items"] = enriched_items
    return docs


@admin_router.post("/payout-batches", response_model=PayoutBatch)
async def admin_create_payout_batch(
    payload: PayoutBatchCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    await rebuild_wallet_ledger_from_paid_orders(db)

    query: Dict[str, Any] = {"status": "available", "owner_type": {"$in": ["creator", "printer"]}}
    if payload.owner_type:
        query["owner_type"] = payload.owner_type

    ledger = await db.wallet_transactions.find(query, {"_id": 0}).to_list(10000)
    grouped: Dict[str, dict] = {}
    for row in ledger:
        amount = float(row.get("amount") or 0)
        if amount <= 0:
            continue
        key = f"{row.get('owner_type')}::{row.get('owner_id')}"
        bucket = grouped.setdefault(key, {
            "owner_type": row.get("owner_type"),
            "owner_id": row.get("owner_id"),
            "amount": 0.0,
            "wallet_transaction_ids": [],
        })
        bucket["amount"] += amount
        bucket["wallet_transaction_ids"].append(row["id"])

    items: List[PayoutBatchItem] = []
    for bucket in grouped.values():
        amount = round(bucket["amount"], 2)
        if amount < payload.min_amount:
            continue
        profile = await _profile_for_owner(db, bucket["owner_type"], bucket["owner_id"])
        provider = payload.provider
        if profile and profile.get("provider"):
            provider = profile["provider"]
        owner_name = await _owner_display_name(db, bucket["owner_type"], bucket["owner_id"])
        items.append(PayoutBatchItem(
            owner_type=bucket["owner_type"],
            owner_id=bucket["owner_id"],
            payout_profile_id=profile.get("id") if profile else None,
            provider=provider,
            amount=amount,
            wallet_transaction_ids=bucket["wallet_transaction_ids"],
            metadata={
                "owner_label": _public_owner_label(bucket["owner_type"], bucket["owner_id"]),
                "owner_name": owner_name,
            },
        ))

    title = payload.title or f"Weekly payout batch {datetime.now(timezone.utc).date().isoformat()}"
    batch = PayoutBatch(
        title=title,
        provider=payload.provider,
        items=items,
        total_amount=round(sum(i.amount for i in items), 2),
        created_by_user_id=user.id,
    )
    doc = iso_dates(batch.model_dump())
    await db.payout_batches.insert_one(doc)

    for item in items:
        await db.wallet_transactions.update_many(
            {"id": {"$in": item.wallet_transaction_ids}},
            {"$set": {"status": "in_batch", "payout_batch_id": batch.id, "payout_batch_item_id": item.id}},
        )

    return PayoutBatch(**doc)


@admin_router.post("/payout-batches/{batch_id}/approve", response_model=PayoutBatch)
async def admin_approve_payout_batch(
    batch_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    patch = {
        "status": "approved",
        "approved_by_user_id": user.id,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.payout_batches.update_one({"id": batch_id}, {"$set": patch})
    doc = await db.payout_batches.find_one({"id": batch_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Payout batch not found")
    return PayoutBatch(**doc)


@admin_router.post("/payout-batches/{batch_id}/mark-paid", response_model=PayoutBatch)
async def admin_mark_payout_batch_paid(
    batch_id: str,
    payload: PayoutBatchMarkPaid,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    batch = await db.payout_batches.find_one({"id": batch_id}, {"_id": 0})
    if not batch:
        raise HTTPException(status_code=404, detail="Payout batch not found")

    now = datetime.now(timezone.utc).isoformat()
    items = batch.get("items") or []
    for item in items:
        item["status"] = "paid"
        item["provider_reference"] = payload.payment_reference or item.get("provider_reference")
        await db.wallet_transactions.update_many(
            {"id": {"$in": item.get("wallet_transaction_ids") or []}},
            {"$set": {"status": "paid", "paid_at": now}},
        )

    patch = {"items": items, "status": "paid", "paid_at": now, "updated_at": now, "notes": payload.notes or batch.get("notes", "")}
    await db.payout_batches.update_one({"id": batch_id}, {"$set": patch})
    doc = await db.payout_batches.find_one({"id": batch_id}, {"_id": 0})
    return PayoutBatch(**doc)


@admin_router.post("/payout-batches/{batch_id}/send-paystack", response_model=PayoutBatch)
async def admin_send_payout_batch_paystack(
    batch_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_payouts")
    db = request.app.state.db
    batch = await db.payout_batches.find_one({"id": batch_id}, {"_id": 0})
    if not batch:
        raise HTTPException(status_code=404, detail="Payout batch not found")
    if batch.get("status") not in ["approved", "processing", "partial", "draft"]:
        raise HTTPException(status_code=400, detail="Batch must be approved before Paystack transfer")

    now = datetime.now(timezone.utc).isoformat()
    items = batch.get("items") or []
    any_failed = False
    any_paid = False

    for item in items:
        if item.get("status") == "paid":
            any_paid = True
            continue
        profile = await db.payout_profiles.find_one({"id": item.get("payout_profile_id")}, {"_id": 0})
        if not profile:
            item["status"] = "failed"
            item["failure_reason"] = "Missing payout profile"
            any_failed = True
            continue

        recipient = profile.get("paystack_recipient_code")
        if not recipient:
            item["status"] = "failed"
            item["failure_reason"] = "Missing Paystack recipient code"
            any_failed = True
            continue

        amount_kobo = int(round(float(item.get("amount") or 0) * 100))
        reference = item.get("provider_reference") or f"MF-PAYOUT-{item['id'][:10].upper()}"
        payload = {
            "source": "balance",
            "amount": amount_kobo,
            "recipient": recipient,
            "reason": f"FandomForge payout {batch.get('title')}",
            "reference": reference,
        }
        try:
            res = await _paystack_request(db, "POST", "/transfer", payload)
            data = res.get("data") or {}
            item["status"] = "processing" if data.get("status") not in ["success", "successful"] else "paid"
            item["provider_reference"] = reference
            item["provider_transfer_code"] = data.get("transfer_code")
            item["metadata"] = {**(item.get("metadata") or {}), "paystack_response": data}
            if item["status"] == "paid":
                any_paid = True
                await db.wallet_transactions.update_many(
                    {"id": {"$in": item.get("wallet_transaction_ids") or []}},
                    {"$set": {"status": "paid", "paid_at": now}},
                )
        except HTTPException as e:
            item["status"] = "failed"
            item["failure_reason"] = str(e.detail)
            any_failed = True

    batch_status = "processing"
    if any_failed and any_paid:
        batch_status = "partial"
    elif any_failed and not any_paid:
        batch_status = "failed"

    patch = {"items": items, "status": batch_status, "updated_at": now}
    await db.payout_batches.update_one({"id": batch_id}, {"$set": patch})
    doc = await db.payout_batches.find_one({"id": batch_id}, {"_id": 0})
    return PayoutBatch(**doc)





# =============================================================================
# ADMIN SHIPPING SETTINGS / CHECKOUT SHIPPING QUOTES
# =============================================================================


@admin_router.get("/shipping-method-adapters", response_model=List[ShippingMethodAdapterDefinition])
async def admin_shipping_method_adapters(
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_shipping")
    adapters = registered_shipping_method_adapters()
    return [ShippingMethodAdapterDefinition(**adapter.definition()) for adapter in adapters.values()]


@admin_router.get("/shipping-methods", response_model=List[ShippingMethodConfig])
async def admin_shipping_methods(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_shipping")
    db = request.app.state.db
    await _require_module(db, "shipping_enabled", "Shipping")
    methods = await _get_shipping_methods(db)
    rows = [_mask_shipping_method_for_admin(m) for m in sorted(methods.values(), key=lambda x: int(x.get("sort_order") or 100))]
    return [ShippingMethodConfig(**m) for m in rows]


@admin_router.patch("/shipping-methods/{method_key}", response_model=ShippingMethodConfig)
async def admin_update_shipping_method(
    method_key: str,
    payload: ShippingMethodUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_shipping")
    db = request.app.state.db
    methods = await _get_shipping_methods(db)
    if method_key not in methods:
        raise HTTPException(status_code=404, detail="Shipping method not found")

    current = dict(methods[method_key])
    if payload.adapter_key is not None:
        try:
            get_shipping_method_adapter(payload.adapter_key)
        except KeyError:
            raise HTTPException(status_code=400, detail="Unknown shipping adapter")
        current["adapter_key"] = payload.adapter_key

    for field in ["enabled", "display_name", "description", "method_type", "sort_order", "rate", "free_shipping_threshold", "zones", "public_config"]:
        value = getattr(payload, field, None)
        if value is not None:
            if field == "rate":
                current[field] = float(value)
            elif field == "free_shipping_threshold":
                current[field] = None if value in (None, "") else float(value)
            elif field == "sort_order":
                current[field] = int(value)
            elif field == "public_config":
                current[field] = {**(current.get(field) or {}), **value}
            else:
                current[field] = value

    if payload.settings is not None:
        adapter = _shipping_adapter_for_config(current)
        password_keys = {field.get("key") for field in (adapter.settings_schema or []) if field.get("type") == "password"}
        settings = dict(current.get("settings") or {})
        for key, value in payload.settings.items():
            if key in password_keys and str(value).strip() in ["********", "••••••••", ""]:
                continue
            settings[key] = value
        current["settings"] = settings

    adapter = _shipping_adapter_for_config(current)
    current = adapter.validate_config(current)
    methods[method_key] = current
    await db.settings.update_one({"id": "platform"}, {"$set": {"shipping_methods": methods}}, upsert=True)
    return ShippingMethodConfig(**_mask_shipping_method_for_admin(current))


@orders_router.post("/shipping-methods/checkout", response_model=List[CheckoutShippingMethod])
async def checkout_shipping_methods(payload: CheckoutShippingQuoteRequest, request: Request):
    db = request.app.state.db
    await _require_module(db, "shipping_enabled", "Shipping")
    subtotal = float(payload.subtotal or 0)
    if payload.items:
        try:
            _, subtotal = await _build_order_items(db, payload.items)
        except Exception:
            subtotal = float(payload.subtotal or 0)
    address = payload.shipping_address.model_dump() if payload.shipping_address else None
    quotes = await _shipping_quotes(db, subtotal=subtotal, shipping_address=address, items=[item.model_dump() if hasattr(item, "model_dump") else dict(item) for item in (payload.items or [])])
    return [CheckoutShippingMethod(**q) for q in quotes]




# =============================================================================
# SUPER ADMIN QUICK PRODUCTS
# =============================================================================

class QuickProductCreate(BaseModel):
    creator_id: str
    name: str
    price: float
    description: str = ""
    image_url: str
    sizes: str = "XS,S,M,L,XL,2XL,3XL"
    colour: str = ""
    category: str = "Quick Products"
    published: bool = True

    # Simple/manual product costing.
    platform_cost: float = 0
    creator_cost: float = 0
    stock_status: str = "made_to_order"
    stock_quantity: int = 999


def _quick_product_slugify(value: str) -> str:
    import re
    value = str(value or "").strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = re.sub(r"-+", "-", value).strip("-")
    return value or f"product-{uid()[:8]}"


def _quick_product_sizes(value: str) -> List[str]:
    rows = [row.strip() for row in str(value or "").split(",") if row.strip()]
    return rows or ["One Size"]


async def _quick_product_unique_slug(db, base_slug: str) -> str:
    slug = base_slug
    counter = 2
    while await db.products.find_one({"slug": slug}, {"_id": 1}):
        slug = f"{base_slug}-{counter}"
        counter += 1
    return slug


@admin_router.post("/quick-products", response_model=Product)
async def admin_create_quick_product(
    payload: QuickProductCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    import traceback
    try:
        return await _admin_create_quick_product_impl(payload, request, user)
    except HTTPException:
        raise
    except Exception as exc:
        print("QUICK_PRODUCT_500_DEBUG:", repr(exc))
        traceback.print_exc()
        raise


async def _admin_create_quick_product_impl(
    payload: QuickProductCreate,
    request: Request,
    user: User,
):
    if getattr(user, "role", "") != "super_admin":
        raise HTTPException(status_code=403, detail="Only super admins can create quick products")

    db = request.app.state.db

    creator_id = str(payload.creator_id or "").strip()
    creator = await db.creators.find_one({"id": creator_id}, {"_id": 0})
    if not creator:
        raise HTTPException(status_code=404, detail="Creator/store not found")

    name = str(payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Product name is required")

    image_url = str(payload.image_url or "").strip()
    if not image_url:
        raise HTTPException(status_code=400, detail="Product image URL is required")

    price = round(float(payload.price or 0), 2)
    if price <= 0:
        raise HTTPException(status_code=400, detail="Price must be greater than zero")

    platform_cost = round(float(payload.platform_cost or 0), 2)
    creator_cost = round(float(payload.creator_cost or platform_cost or 0), 2)
    stock_status = str(payload.stock_status or "made_to_order").strip() or "made_to_order"
    stock_quantity = max(int(payload.stock_quantity or 0), 0) or 999

    commission_rate = _creator_platform_commission_rate(creator, await _default_platform_commission_rate(db))
    commission_amount = _money_round(
        production_fee_amount(creator_cost, commission_rate)
    )
    creator_product_cost = _money_round(
        total_cost_to_produce(creator_cost, commission_rate)
    )
    platform_blank_profit = round(creator_cost - platform_cost, 2)
    creator_profit = _money_round(price - creator_product_cost)
    platform_profit = round(platform_blank_profit + commission_amount, 2)

    sizes = _quick_product_sizes(payload.sizes)
    colour = str(payload.colour or "").strip()
    product_id = uid()
    slug = await _quick_product_unique_slug(db, _quick_product_slugify(name))
    creator_name = creator.get("name") or creator.get("store_name") or creator.get("title") or "Creator"
    sku_prefix = _quick_product_slugify(name).replace("-", "").upper()[:10] or uid()[:8].upper()

    variations = []
    for size in sizes:
        variation_id = uid()
        label_parts = [f"Size: {size}"]
        if colour:
            label_parts.append(f"Colour: {colour}")
        label = " / ".join(label_parts)

        variations.append({
            "id": variation_id,
            "sku": f"{sku_prefix}-{_quick_product_slugify(size).upper()}",
            "stock_status": stock_status,
            "price_override": None,
            "attribute_values": {
                "Size": size,
                **({"Colour": colour} if colour else {}),
            },
            "attributes": {
                "Size": size,
                **({"Colour": colour} if colour else {}),
            },
            "label": label,
            "size": size,
            "color": colour,
            "colour": colour,
            "price": price,
            "unit_price": price,
            "base_price": price,
            "stock": stock_quantity,
            "enabled": True,
            "status": "active",
            "image_url": image_url,
            "mockup_url": image_url,
            "mockup_image_url": image_url,
        })

    doc = {
        "id": product_id,
        "title": name,
        "name": name,
        "slug": slug,
        "description": payload.description or "",
        "short_description": (payload.description or "")[:180],
        "category": payload.category or "Quick Products",

        "band_id": creator_id,
        "creator_id": creator_id,
        "store_id": creator_id,
        "band_name": creator_name,
        "creator_name": creator_name,
        "creator_collection": "creators",

        "price": price,
        "base_price": price,
        "unit_price": price,
        "selling_price": price,
        "print_cost": 0,
        "sale_price": None,
        "currency": "ZAR",

        "image_url": image_url,
        "product_image_url": image_url,
        "mockup_url": image_url,
        "mockup_image_url": image_url,
        "primary_mockup_image_url": image_url,
        "thumbnail_url": image_url,
        "images": [image_url],
        "mockup_images": [image_url],

        "status": "published" if payload.published else "draft",
        "published": bool(payload.published),
        "is_active": bool(payload.published),
        "active": bool(payload.published),
        "visibility": "public",

        "type": "simple_quick_product",
        "product_type": "simple_quick_product",
        "product_mode": "simple_manual",
        "quick_product": True,
        "template_required": False,
        "template_id": None,
        "product_template_id": None,

        "has_variations": True,
        "variation_type": "size",
        "variations": variations,
        "sizes": sizes,
        "available_sizes": sizes,
        "colors": [colour] if colour else [],
        "colours": [colour] if colour else [],
        "attribute_ids": [],
        "spec_attributes": {"Size": sizes},
        "customization_enabled": False,

        "production_mode": "manual_no_template",
        "requires_manual_production_review": True,
        "production_notes": "Quick product created without template/artwork studio. Fulfil manually from product image and order details.",
        "artwork_review_status": "not_required",
        "artworks": [],
        "artwork_groups": [],
        "print_areas": [],
        "production_template_id": None,

        "estimated_blank_cost": creator_cost,
        "estimated_print_cost": 0,
        "estimated_total_cost": creator_product_cost,

        "platform_blank_cost": platform_cost,
        "creator_blank_price": creator_cost,
        "platform_print_cost": 0,
        "creator_print_price": 0,
        "creator_product_cost": creator_product_cost,
        "customer_selling_price": price,
        "platform_blank_profit": platform_blank_profit,
        "platform_print_profit": 0,
        "estimated_platform_profit": platform_profit,

        "commission_rate": commission_rate,
        "estimated_commission": commission_amount,
        "estimated_creator_profit": creator_profit,
        "costing_breakdown": {
            "platform_blank_cost": platform_cost,
            "creator_blank_price": creator_cost,
            "platform_print_cost": 0,
            "creator_print_price": 0,
            "production_subtotal_unit": creator_cost,
            "creator_product_cost": creator_product_cost,
            "platform_blank_profit": platform_blank_profit,
            "platform_print_profit": 0,
            "estimated_platform_profit": platform_profit,
            "commission_unit": commission_amount,
            "creator_profit_unit": creator_profit,
            "production_unit_cost": creator_product_cost,
            "minimum_selling_price": creator_product_cost,
            "platform_fee_basis": "blank_plus_printing",
            "platform_commission_rate_percent": round(commission_rate * 100, 4),
            "platform_commission_source": _creator_platform_commission_source(creator, await _default_platform_commission_rate(db)),
            "costing_model": "simple_manual_v1",
        },

        "selected_template_variation_ids": [],
        "tags": ["quick-product"],
        "featured": False,

        "created_by_user_id": user.id,
        "created_by_role": user.role,
        "created_at": utcnow(),
        "updated_at": utcnow(),
    }

    product = Product(**doc)
    await db.products.insert_one(iso_dates(product.model_dump()))
    return product


@admin_router.get("/quick-product-creators")
async def admin_quick_product_creators(
    request: Request,
    user: User = Depends(get_current_user),
):
    if getattr(user, "role", "") != "super_admin":
        raise HTTPException(status_code=403, detail="Only super admins can view quick product creators")

    db = request.app.state.db
    docs = await db.creators.find(
        {},
        {"_id": 0, "id": 1, "name": 1, "slug": 1}
    ).sort("name", 1).to_list(500)

    return [
        {
            "id": row.get("id"),
            "name": row.get("name") or row.get("slug") or row.get("id"),
            "slug": row.get("slug") or "",
        }
        for row in docs
    ]


# =============================================================================
# ADMIN PAYMENT GATEWAY SETTINGS
# =============================================================================


@admin_router.get("/payment-gateway-adapters")
async def admin_payment_gateway_adapters(user: User = Depends(get_current_user)):
    _require_manager_permission(user, "manage_shop_payment_gateways")
    return adapter_definitions()


@admin_router.get("/payment-gateways", response_model=List[PaymentGatewayConfig])
async def admin_payment_gateways(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_shop_payment_gateways")
    db = request.app.state.db
    gateways = await _get_payment_gateways(db, mask=True)
    return [PaymentGatewayConfig(**g) for g in sorted(gateways.values(), key=lambda x: int(x.get("sort_order") or 100))]


@admin_router.patch("/payment-gateways/{gateway_key}", response_model=PaymentGatewayConfig)
async def admin_update_payment_gateway(
    gateway_key: str,
    payload: PaymentGatewayUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_shop_payment_gateways")
    db = request.app.state.db
    gateways = await _get_payment_gateways(db, mask=False)
    if gateway_key not in gateways:
        raise HTTPException(status_code=404, detail="Payment gateway not found")

    current = gateways[gateway_key]
    if payload.enabled is not None:
        current["enabled"] = bool(payload.enabled)
    if payload.display_name is not None:
        current["display_name"] = payload.display_name.strip() or current.get("display_name") or gateway_key
    if payload.description is not None:
        current["description"] = payload.description
    if payload.mode is not None:
        current["mode"] = payload.mode
    if payload.sort_order is not None:
        current["sort_order"] = int(payload.sort_order)
    if payload.public_config is not None:
        current["public_config"] = {**(current.get("public_config") or {}), **payload.public_config}
    if payload.settings is not None:
        settings = dict(current.get("settings") or {})
        for key, value in payload.settings.items():
            if key in SECRET_SETTING_KEYS and str(value).strip() in ["********", "••••••••", ""]:
                continue
            settings[key] = value
        for key in payload.clear_secret_fields or []:
            if key in settings:
                settings[key] = ""
        current["settings"] = settings

    try:
        adapter = get_payment_gateway_adapter(gateway_key)
        adapter.validate_config(current)
    except KeyError:
        pass
    except PaymentGatewayError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    gateways[gateway_key] = current
    await db.settings.update_one({"id": "platform"}, {"$set": {"payment_gateways": gateways}}, upsert=True)
    return PaymentGatewayConfig(**_mask_gateway_config(current))


@orders_router.get("/payment-gateways/checkout")
async def checkout_payment_gateways(request: Request):
    db = request.app.state.db
    settings = await _get_platform_settings_doc(db)
    gateways = await _get_payment_gateways(db, mask=True)
    public = []
    for g in gateways.values():
        if not g.get("enabled"):
            continue
        if g.get("key") == "manual_eft" and not _module_enabled(settings, "manual_eft_enabled"):
            continue
        if g.get("key") == "paystack" and not _module_enabled(settings, "paystack_checkout_enabled"):
            continue
        public.append(_public_gateway_config(g))
    public.sort(key=lambda x: int(x.get("sort_order") or 100))
    return public


@admin_router.get("/settings", response_model=PlatformSettings)
async def get_settings(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_adminish_user(user)
    db = request.app.state.db
    doc = await db.settings.find_one({"id": "platform"}, {"_id": 0})

    if not doc:
        s = PlatformSettings()
        await db.settings.insert_one(s.model_dump())
        return PlatformSettings(**_mask_platform_settings(s.model_dump()))

    return PlatformSettings(**_mask_platform_settings(doc))


@admin_router.patch("/settings", response_model=PlatformSettings)
async def update_settings(
    request: Request,
    default_commission_rate: Optional[float] = None,
    default_monthly_band_fee: Optional[float] = None,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    updates = {}

    if default_commission_rate is not None:
        updates["default_commission_rate"] = default_commission_rate

    if default_monthly_band_fee is not None:
        updates["default_monthly_band_fee"] = default_monthly_band_fee

    if updates:
        await db.settings.update_one({"id": "platform"}, {"$set": updates}, upsert=True)

    doc = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    return PlatformSettings(**_mask_platform_settings(doc))




# =============================================================================
# SPRINT 14 - SUBSCRIPTION PLAN / MANUAL BILLING MANAGER
# =============================================================================

SUBSCRIPTION_ACTIVE_STATUSES = {"trial", "active", "free", "manual"}
SUBSCRIPTION_RESTRICTED_STATUSES = {"past_due", "suspended", "cancelled"}


def _clean_subscription_features(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [v.strip() for v in value.split("\n") if v.strip()]
    return []


def _subscription_access_from_status(status: str, owner_type: str = "creator") -> Dict[str, bool]:
    if status in {"billing_setup_required", "requires_payment"}:
        return {
            "can_publish_products": False,
            "can_receive_jobs": False if owner_type == "printer" else True,
            "storefront_visible": False if owner_type in {"creator", "creator"} else True,
            "checkout_enabled": False,
        }
    if status in {"suspended", "cancelled"}:
        return {
            "can_publish_products": False,
            "can_receive_jobs": False,
            "storefront_visible": False if owner_type in {"creator", "creator"} else True,
            "checkout_enabled": False if owner_type in {"creator", "creator"} else True,
        }
    if status == "past_due":
        return {
            "can_publish_products": False,
            "can_receive_jobs": True,
            "storefront_visible": True,
            "checkout_enabled": False if owner_type in {"creator", "creator"} else True,
        }
    return {
        "can_publish_products": True,
        "can_receive_jobs": True,
        "storefront_visible": True,
        "checkout_enabled": True,
    }


def _apply_plan_defaults_to_subscription(payload: Dict[str, Any], plan: Optional[dict]) -> Dict[str, Any]:
    if not plan:
        return payload
    merged = dict(payload)
    merged.setdefault("monthly_fee", float(plan.get("monthly_price") or 0))
    merged.setdefault("billing_cycle", plan.get("billing_cycle") or "monthly")
    limits = plan.get("limits") or {}
    if merged.get("owner_type") in {"creator", "creator"}:
        if merged.get("max_products") is None and limits.get("max_products") not in [None, ""]:
            try:
                merged["max_products"] = int(limits.get("max_products"))
            except (TypeError, ValueError):
                pass
    if merged.get("owner_type") == "printer":
        if merged.get("max_jobs_per_month") is None and limits.get("max_jobs_per_month") not in [None, ""]:
            try:
                merged["max_jobs_per_month"] = int(limits.get("max_jobs_per_month"))
            except (TypeError, ValueError):
                pass
    for key in ["allow_product_publishing", "allow_job_assignment", "storefront_visible", "checkout_enabled"]:
        if key in plan:
            if key == "allow_product_publishing":
                merged.setdefault("can_publish_products", bool(plan.get(key)))
            elif key == "allow_job_assignment":
                merged.setdefault("can_receive_jobs", bool(plan.get(key)))
            else:
                merged.setdefault(key, bool(plan.get(key)))
    return merged


async def _get_subscription_owner(db, owner_type: str, owner_id: str) -> Optional[dict]:
    if owner_type in {"creator", "creator"}:
        return await db.creators.find_one({"id": owner_id}, {"_id": 0})
    if owner_type == "printer":
        return await db.printers.find_one({"id": owner_id}, {"_id": 0})
    return None


def _subscription_owner_name(owner_type: str, owner: Optional[dict]) -> str:
    if not owner:
        return ""
    if owner_type in {"creator", "creator"}:
        return owner.get("name") or owner.get("slug") or ""
    return owner.get("company_name") or owner.get("contact_email") or ""


def _subscription_owner_email(owner_type: str, owner: Optional[dict]) -> str:
    if not owner:
        return ""
    if owner_type in {"creator", "creator"}:
        return owner.get("contact_email") or owner.get("email") or ""
    return owner.get("contact_email") or ""


def _normalise_subscription_owner_type(owner_type: str) -> str:
    return "creator" if owner_type == "creator" else owner_type


async def _hydrate_subscription(db, doc: dict) -> dict:
    if not doc:
        return doc
    row = dict(doc)
    owner_type = _normalise_subscription_owner_type(row.get("owner_type") or "creator")
    owner = await _get_subscription_owner(db, owner_type, row.get("owner_id"))
    plan = None
    if row.get("plan_id"):
        plan = await db.subscription_plans.find_one({"id": row.get("plan_id")}, {"_id": 0})
    row["owner_type"] = owner_type
    row["owner_name"] = _subscription_owner_name(owner_type, owner)
    row["owner_email"] = _subscription_owner_email(owner_type, owner)
    row["plan_name"] = (plan or {}).get("name") or "Manual / Custom"
    row["plan_description"] = (plan or {}).get("description") or ""
    row["plan_currency"] = row.get("currency") or (plan or {}).get("currency") or "ZAR"
    row["paystack_plan_code"] = row.get("paystack_plan_code") or (plan or {}).get("paystack_plan_code")
    row["paystack_plan_name"] = row.get("paystack_plan_name") or (plan or {}).get("name") or row.get("plan_name")
    return row


async def _sync_owner_subscription_status(db, sub: dict) -> None:
    owner_type = _normalise_subscription_owner_type(sub.get("owner_type") or "creator")
    status = sub.get("status") or "manual"
    if owner_type in {"creator", "creator"}:
        mapped = "active" if status in SUBSCRIPTION_ACTIVE_STATUSES else ("past_due" if status == "past_due" else "inactive")
        await db.creators.update_one(
            {"id": sub.get("owner_id")},
            {"$set": {
                "subscription_status": mapped,
                "monthly_fee": float(sub.get("monthly_fee") or 0),
            }},
        )
    elif owner_type == "printer":
        if status in {"suspended", "cancelled"}:
            await db.printers.update_one({"id": sub.get("owner_id")}, {"$set": {"status": "suspended"}})
        elif status in SUBSCRIPTION_ACTIVE_STATUSES:
            await db.printers.update_one({"id": sub.get("owner_id"), "status": {"$in": ["pending", "suspended"]}}, {"$set": {"status": "active"}})


# =============================================================================
# SPRINT 15 - PAYSTACK RECURRING BILLING HELPERS
# =============================================================================

PAYSTACK_INTERVAL_MAP = {
    "monthly": "monthly",
    "quarterly": "quarterly",
    "annual": "annually",
    "manual": "monthly",
}


def _paystack_amount(value: Any) -> int:
    return int(round(float(value or 0) * 100))


def _subscription_period_end_from_cycle(cycle: str, start: Optional[datetime] = None) -> datetime:
    current = start or utcnow()
    days = 30
    if cycle == "quarterly":
        days = 90
    elif cycle == "annual":
        days = 365
    return current + timedelta(days=days)


def _paystack_subscription_callback_url(request: Request, subscription_id: str) -> str:
    base = str(request.base_url).rstrip("/")
    return f"{base}/admin?tab=settings&settingsTab=subscriptions&subscription_id={subscription_id}"


def _verify_paystack_signature(secret: str, raw_body: bytes, signature: Optional[str]) -> bool:
    if not secret or not signature:
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(digest, signature)


async def _ensure_subscription_plan_synced_with_paystack(db, plan: dict) -> dict:
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")
    if float(plan.get("monthly_price") or 0) <= 0:
        raise HTTPException(status_code=400, detail="Paystack recurring plans require a price greater than zero.")

    existing_code = (plan.get("paystack_plan_code") or "").strip()
    if existing_code:
        return plan

    interval = PAYSTACK_INTERVAL_MAP.get(plan.get("billing_cycle") or "monthly", "monthly")
    payload = {
        "name": plan.get("name") or "Subscription Plan",
        "description": plan.get("description") or plan.get("name") or "Subscription Plan",
        "amount": _paystack_amount(plan.get("monthly_price") or 0),
        "interval": interval,
        "currency": "ZAR",
    }
    res = await _paystack_subscription_request(db, "POST", "/plan", payload)
    data = res.get("data") or {}
    plan_code = data.get("plan_code")
    if not plan_code:
        raise HTTPException(status_code=400, detail="Paystack did not return a plan code.")

    updates = {
        "paystack_plan_code": plan_code,
        "paystack_plan_synced_at": utcnow(),
        "paystack_plan_sync_status": "synced",
        "paystack_plan_sync_message": res.get("message") or "Synced with Paystack",
        "updated_at": utcnow(),
    }
    await db.subscription_plans.update_one({"id": plan["id"]}, {"$set": iso_dates(updates)})
    updated = await db.subscription_plans.find_one({"id": plan["id"]}, {"_id": 0})
    return updated or {**plan, **updates}


def _paystack_plan_code_from_payload(data: dict, fallback: Optional[str] = None) -> Optional[str]:
    plan = data.get("plan")
    if isinstance(plan, dict):
        return plan.get("plan_code") or plan.get("code") or fallback
    if isinstance(plan, str):
        return plan or fallback
    return data.get("plan_code") or fallback


def _paystack_subscription_code_from_payload(data: dict, fallback: Optional[str] = None) -> Optional[str]:
    subscription = data.get("subscription")
    if isinstance(subscription, dict):
        return subscription.get("subscription_code") or subscription.get("code") or fallback
    if isinstance(subscription, str):
        return subscription or fallback
    return data.get("subscription_code") or data.get("subscription_id") or fallback


def _paystack_email_token_from_payload(data: dict, fallback: Optional[str] = None) -> Optional[str]:
    subscription = data.get("subscription")
    if isinstance(subscription, dict):
        return subscription.get("email_token") or fallback
    return data.get("email_token") or fallback


async def _mark_subscription_paid_from_paystack(db, subscription: dict, data: dict, event: str = "charge.success") -> dict:
    now = utcnow()
    cycle = subscription.get("billing_cycle") or "monthly"
    next_billing = _subscription_period_end_from_cycle(cycle, now)
    authorization = data.get("authorization") or {}
    customer = data.get("customer") or {}
    plan = data.get("plan") or {}
    updates = {
        "status": "active",
        "payment_method": "paystack",
        "last_payment_status": "paid",
        "last_payment_at": now,
        "current_period_start": now,
        "next_billing_date": next_billing,
        "paystack_customer_code": customer.get("customer_code") or subscription.get("paystack_customer_code"),
        "paystack_authorization_code": authorization.get("authorization_code") or subscription.get("paystack_authorization_code"),
        "paystack_plan_code": _paystack_plan_code_from_payload(data, subscription.get("paystack_plan_code")),
        "paystack_subscription_code": _paystack_subscription_code_from_payload(data, subscription.get("paystack_subscription_code")),
        "paystack_email_token": _paystack_email_token_from_payload(data, subscription.get("paystack_email_token")),
        "paystack_last_event": event,
        "paystack_synced_at": now,
        "updated_at": now,
    }
    access = _subscription_access_from_status("active", subscription.get("owner_type") or "creator")
    updates.update(access)
    await db.account_subscriptions.update_one({"id": subscription["id"]}, {"$set": iso_dates(updates)})
    doc = await db.account_subscriptions.find_one({"id": subscription["id"]}, {"_id": 0})
    await _sync_owner_subscription_status(db, doc)
    return doc


async def _mark_subscription_failed_from_paystack(db, subscription: dict, event: str, payload: dict) -> dict:
    updates = {
        "status": "past_due",
        "last_payment_status": "failed",
        "paystack_last_event": event,
        "paystack_synced_at": utcnow(),
        "updated_at": utcnow(),
    }
    access = _subscription_access_from_status("past_due", subscription.get("owner_type") or "creator")
    updates.update(access)
    await db.account_subscriptions.update_one({"id": subscription["id"]}, {"$set": iso_dates(updates)})
    doc = await db.account_subscriptions.find_one({"id": subscription["id"]}, {"_id": 0})
    await _sync_owner_subscription_status(db, doc)
    return doc


class PaystackSubscriptionCheckoutRequest(BaseModel):
    callback_url: Optional[str] = None


async def _subscription_billing_payload(db, request: Request) -> dict:
    settings = await _get_subscription_billing_settings(db, masked=True)
    plan_count = await db.subscription_plans.count_documents({"status": {"$ne": "archived"}})
    synced_plan_count = await db.subscription_plans.count_documents({"status": {"$ne": "archived"}, "paystack_plan_code": {"$nin": [None, ""]}})
    active_recurring_count = await db.account_subscriptions.count_documents({"payment_method": "paystack", "status": {"$in": ["trial", "active"]}})
    past_due_count = await db.account_subscriptions.count_documents({"payment_method": "paystack", "status": "past_due"})
    return {
        **settings,
        "webhook_url": "/api/platform-billing/webhooks/paystack",
        "absolute_webhook_url": f"{str(request.base_url).rstrip('/')}/api/platform-billing/webhooks/paystack",
        "legacy_webhook_url": "/api/payments/webhooks/paystack",
        "plan_count": plan_count,
        "synced_plan_count": synced_plan_count,
        "active_recurring_count": active_recurring_count,
        "past_due_count": past_due_count,
    }


@admin_router.get("/subscription-billing/settings")
async def admin_subscription_billing_settings(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    return await _subscription_billing_payload(request.app.state.db, request)


@admin_router.patch("/subscription-billing/settings")
async def admin_update_subscription_billing_settings(
    payload: SubscriptionBillingSettingsUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    current = await _get_subscription_billing_settings(db, masked=False)
    updates: Dict[str, Any] = {}
    if payload.enabled is not None:
        updates["enabled"] = bool(payload.enabled)
    if payload.mode is not None:
        if payload.mode not in {"test", "live"}:
            raise HTTPException(status_code=400, detail="Paystack mode must be test or live")
        updates["mode"] = payload.mode
    if payload.public_key is not None:
        updates["public_key"] = payload.public_key.strip()
    if payload.currency is not None:
        updates["currency"] = (payload.currency or "ZAR").strip().upper()
    if payload.statement_descriptor is not None:
        updates["statement_descriptor"] = payload.statement_descriptor.strip()
    if payload.clear_secret_key:
        updates["secret_key"] = ""
    elif payload.secret_key is not None and payload.secret_key.strip() and payload.secret_key.strip() not in SECRET_PLACEHOLDERS:
        updates["secret_key"] = payload.secret_key.strip()
    updates["updated_at"] = utcnow()
    if not current.get("created_at"):
        updates["created_at"] = utcnow()
    await db.settings.update_one({"id": "subscription_billing"}, {"$set": iso_dates(updates)}, upsert=True)
    return await _subscription_billing_payload(db, request)


@admin_router.get("/paystack/subscription-billing")
async def admin_paystack_subscription_billing_status_legacy(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    return await _subscription_billing_payload(request.app.state.db, request)


@admin_router.post("/subscription-plans/{plan_id}/paystack-sync", response_model=SubscriptionPlan)
async def admin_sync_subscription_plan_to_paystack(
    plan_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    plan = await db.subscription_plans.find_one({"id": plan_id}, {"_id": 0})
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")
    synced = await _ensure_subscription_plan_synced_with_paystack(db, plan)
    return SubscriptionPlan(**synced)


@admin_router.post("/subscriptions/{subscription_id}/paystack-checkout")
async def admin_initialize_subscription_paystack_checkout(
    subscription_id: str,
    payload: PaystackSubscriptionCheckoutRequest,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    sub = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if not sub.get("plan_id"):
        raise HTTPException(status_code=400, detail="Assign a reusable plan before creating a Paystack recurring checkout.")

    plan = await db.subscription_plans.find_one({"id": sub.get("plan_id")}, {"_id": 0})
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")
    plan = await _ensure_subscription_plan_synced_with_paystack(db, plan)

    owner_type = _normalise_subscription_owner_type(sub.get("owner_type") or "creator")
    owner = await _get_subscription_owner(db, owner_type, sub.get("owner_id"))
    email = _subscription_owner_email(owner_type, owner)
    if not email:
        raise HTTPException(status_code=400, detail="Subscription owner needs an email address before Paystack billing can start.")

    reference = f"SUB-{new_reference()}"
    amount = _paystack_amount(sub.get("monthly_fee") if sub.get("monthly_fee") is not None else plan.get("monthly_price"))
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Paystack recurring checkout requires a fee greater than zero.")

    callback_url = payload.callback_url or _paystack_subscription_callback_url(request, subscription_id)
    init_payload = {
        "email": email,
        "amount": amount,
        "currency": "ZAR",
        "reference": reference,
        "plan": plan.get("paystack_plan_code"),
        "callback_url": callback_url,
        "metadata": {
            "kind": "subscription",
            "subscription_id": subscription_id,
            "owner_type": owner_type,
            "owner_id": sub.get("owner_id"),
            "plan_id": plan.get("id"),
        },
    }
    res = await _paystack_subscription_request(db, "POST", "/transaction/initialize", init_payload)
    data = res.get("data") or {}
    authorization_url = data.get("authorization_url")
    if not authorization_url:
        raise HTTPException(status_code=400, detail="Paystack did not return a checkout URL.")

    payment = Payment(
        subscription_id=subscription_id,
        user_id=user.id,
        amount=float(amount) / 100,
        provider="paystack",
        provider_reference=reference,
        status="requires_action",
        kind="subscription",
    )
    await db.payments.insert_one(iso_dates(payment.model_dump()))

    updates = {
        "payment_method": "paystack",
        "last_payment_status": "pending_authorization",
        "paystack_plan_code": plan.get("paystack_plan_code"),
        "paystack_plan_name": plan.get("name"),
        "paystack_checkout_url": authorization_url,
        "paystack_reference": reference,
        "paystack_synced_at": utcnow(),
        "updated_at": utcnow(),
    }
    await db.account_subscriptions.update_one({"id": subscription_id}, {"$set": iso_dates(updates)})
    doc = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    return {
        "ok": True,
        "authorization_url": authorization_url,
        "reference": reference,
        "subscription": await _hydrate_subscription(db, doc),
    }


@admin_router.post("/subscriptions/{subscription_id}/paystack-disable", response_model=SubscriptionWithOwner)
async def admin_disable_paystack_subscription(
    subscription_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    sub = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    code = sub.get("paystack_subscription_code")
    token = sub.get("paystack_email_token")
    if code and token:
        await _paystack_subscription_request(db, "POST", "/subscription/disable", {"code": code, "token": token})
    updates = {
        "status": "cancelled",
        "cancelled_at": utcnow(),
        "last_payment_status": "cancelled",
        "paystack_last_event": "admin.disable",
        "paystack_synced_at": utcnow(),
        "updated_at": utcnow(),
    }
    updates.update(_subscription_access_from_status("cancelled", sub.get("owner_type") or "creator"))
    await db.account_subscriptions.update_one({"id": subscription_id}, {"$set": iso_dates(updates)})
    doc = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    await _sync_owner_subscription_status(db, doc)
    return SubscriptionWithOwner(**(await _hydrate_subscription(db, doc)))


@admin_router.get("/subscription-plans", response_model=List[SubscriptionPlan])
async def admin_subscription_plans(
    request: Request,
    audience: Optional[str] = None,
    include_archived: bool = False,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    q: Dict[str, Any] = {}
    if audience in {"creator", "printer", "both"}:
        q["audience"] = {"$in": [audience, "both"]} if audience != "both" else "both"
    if not include_archived:
        q["status"] = {"$ne": "archived"}
    docs = await db.subscription_plans.find(q, {"_id": 0}).sort("sort_order", 1).to_list(500)
    return [SubscriptionPlan(**d) for d in docs]


@admin_router.post("/subscription-plans", response_model=SubscriptionPlan)
async def admin_create_subscription_plan(
    payload: SubscriptionPlanCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    data = payload.model_dump()
    data["features"] = _clean_subscription_features(data.get("features"))
    plan = SubscriptionPlan(**data)
    await db.subscription_plans.insert_one(iso_dates(plan.model_dump()))
    return plan


@admin_router.patch("/subscription-plans/{plan_id}", response_model=SubscriptionPlan)
async def admin_update_subscription_plan(
    plan_id: str,
    payload: SubscriptionPlanUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    existing = await db.subscription_plans.find_one({"id": plan_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Subscription plan not found")
    updates = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "features" in updates:
        updates["features"] = _clean_subscription_features(updates.get("features"))
    updates["updated_at"] = utcnow()
    await db.subscription_plans.update_one({"id": plan_id}, {"$set": iso_dates(updates)})
    doc = await db.subscription_plans.find_one({"id": plan_id}, {"_id": 0})
    return SubscriptionPlan(**doc)


@admin_router.delete("/subscription-plans/{plan_id}")
async def admin_archive_subscription_plan(
    plan_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    await db.subscription_plans.update_one({"id": plan_id}, {"$set": {"status": "archived", "updated_at": utcnow()}})
    return {"ok": True}


@admin_router.get("/subscriptions", response_model=List[SubscriptionWithOwner])
async def admin_account_subscriptions(
    request: Request,
    owner_type: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    q: Dict[str, Any] = {}
    if owner_type in {"creator", "creator", "printer"}:
        q["owner_type"] = _normalise_subscription_owner_type(owner_type)
    if status:
        q["status"] = status
    docs = await db.account_subscriptions.find(q, {"_id": 0}).sort("updated_at", -1).to_list(1000)
    hydrated = [await _hydrate_subscription(db, d) for d in docs]
    return [SubscriptionWithOwner(**d) for d in hydrated]


@admin_router.post("/subscriptions/assign", response_model=SubscriptionWithOwner)
async def admin_assign_subscription(
    payload: AccountSubscriptionAssign,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    owner_type = _normalise_subscription_owner_type(payload.owner_type)
    owner = await _get_subscription_owner(db, owner_type, payload.owner_id)
    if not owner:
        raise HTTPException(status_code=404, detail="Subscription owner not found")
    if owner_type == "creator":
        await _require_module(db, "creator_subscriptions_enabled", "Creator subscriptions")
    if owner_type == "printer":
        await _require_module(db, "printer_subscriptions_enabled", "Printer subscriptions")

    data = payload.model_dump()
    data["owner_type"] = owner_type
    plan = None
    if data.get("plan_id"):
        plan = await db.subscription_plans.find_one({"id": data.get("plan_id")}, {"_id": 0})
        if not plan:
            raise HTTPException(status_code=404, detail="Subscription plan not found")
    data = _apply_plan_defaults_to_subscription({k: v for k, v in data.items() if v is not None}, plan)
    access = _subscription_access_from_status(data.get("status") or "manual", owner_type)
    for key, value in access.items():
        data.setdefault(key, value)
    data.setdefault("current_period_start", utcnow())
    data["updated_at"] = utcnow()

    existing = await db.account_subscriptions.find_one({"owner_type": owner_type, "owner_id": payload.owner_id}, {"_id": 0})
    if existing:
        await db.account_subscriptions.update_one({"id": existing["id"]}, {"$set": iso_dates(data)})
        doc = await db.account_subscriptions.find_one({"id": existing["id"]}, {"_id": 0})
    else:
        sub = AccountSubscription(**data)
        await db.account_subscriptions.insert_one(iso_dates(sub.model_dump()))
        doc = sub.model_dump()
    await _sync_owner_subscription_status(db, doc)
    return SubscriptionWithOwner(**(await _hydrate_subscription(db, doc)))


@admin_router.patch("/subscriptions/{subscription_id}", response_model=SubscriptionWithOwner)
async def admin_update_subscription(
    subscription_id: str,
    payload: AccountSubscriptionUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_subscriptions")
    db = request.app.state.db
    existing = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Subscription not found")
    updates = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    plan = None
    if updates.get("plan_id"):
        plan = await db.subscription_plans.find_one({"id": updates.get("plan_id")}, {"_id": 0})
        if not plan:
            raise HTTPException(status_code=404, detail="Subscription plan not found")
        updates = _apply_plan_defaults_to_subscription(updates, plan)
    if "status" in updates:
        access = _subscription_access_from_status(updates.get("status"), existing.get("owner_type") or "creator")
        for key, value in access.items():
            updates.setdefault(key, value)
        if updates.get("status") == "cancelled":
            updates.setdefault("cancelled_at", utcnow())
        if updates.get("status") == "suspended":
            updates.setdefault("suspended_at", utcnow())
    updates["updated_at"] = utcnow()
    await db.account_subscriptions.update_one({"id": subscription_id}, {"$set": iso_dates(updates)})
    doc = await db.account_subscriptions.find_one({"id": subscription_id}, {"_id": 0})
    await _sync_owner_subscription_status(db, doc)
    return SubscriptionWithOwner(**(await _hydrate_subscription(db, doc)))


@bands_router.get("/me/subscription", response_model=SubscriptionWithOwner)
async def get_my_creator_subscription(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user)
    doc = await db.account_subscriptions.find_one({"owner_type": "creator", "owner_id": creator["id"]}, {"_id": 0})
    if not doc:
        data = {
            "owner_type": "creator",
            "owner_id": creator["id"],
            "status": "manual",
            "payment_method": "manual",
            "monthly_fee": float(creator.get("monthly_fee") or 0),
            **_subscription_access_from_status("manual", "creator"),
        }
        sub = AccountSubscription(**data)
        await db.account_subscriptions.insert_one(iso_dates(sub.model_dump()))
        doc = sub.model_dump()
    return SubscriptionWithOwner(**(await _hydrate_subscription(db, doc)))


@printers_router.get("/me/subscription", response_model=SubscriptionWithOwner)
async def get_my_printer_subscription(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})
    if not pr:
        raise HTTPException(status_code=404, detail="Printer profile not found")
    doc = await db.account_subscriptions.find_one({"owner_type": "printer", "owner_id": pr["id"]}, {"_id": 0})
    if not doc:
        data = {
            "owner_type": "printer",
            "owner_id": pr["id"],
            "status": "manual",
            "payment_method": "manual",
            "monthly_fee": 0,
            **_subscription_access_from_status("manual", "printer"),
        }
        sub = AccountSubscription(**data)
        await db.account_subscriptions.insert_one(iso_dates(sub.model_dump()))
        doc = sub.model_dump()
    return SubscriptionWithOwner(**(await _hydrate_subscription(db, doc)))



@admin_router.get("/feature-packages", response_model=List[FeaturePackageDefinition])
async def admin_feature_packages(
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    return [FeaturePackageDefinition(**pkg) for pkg in package_definitions()]


@admin_router.patch("/settings/package", response_model=PlatformSettings)
async def update_platform_package_settings(
    payload: PlatformPackageUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    current = await _get_platform_settings_doc(db)
    updates: Dict[str, Any] = {}

    for field in ["platform_name", "support_email", "support_phone", "country", "timezone", "primary_color", "default_printer_id"]:
        value = getattr(payload, field, None)
        if value is not None:
            updates[field] = value

    if payload.package_key is not None:
        try:
            pkg = get_package(payload.package_key)
        except KeyError:
            raise HTTPException(status_code=400, detail="Unknown platform package")
        updates["package_key"] = payload.package_key
        updates["modules"] = normalize_modules(pkg.get("toggles"))

    if payload.modules is not None:
        incoming = payload.modules.model_dump()
        base = updates.get("modules") or current.get("modules") or default_modules()
        updates["modules"] = normalize_modules({**base, **incoming})

    if updates:
        await db.settings.update_one({"id": "platform"}, {"$set": updates}, upsert=True)

    doc = await _get_platform_settings_doc(db)
    return PlatformSettings(**_mask_platform_settings(doc))


@admin_router.get("/platform-config", response_model=PublicPlatformConfig)
async def admin_platform_config(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_adminish_user(user)
    doc = await _get_platform_settings_doc(request.app.state.db)
    return PublicPlatformConfig(**doc)


@orders_router.get("/platform-config", response_model=PublicPlatformConfig)
async def public_platform_config(request: Request):
    doc = await _get_platform_settings_doc(request.app.state.db)
    return PublicPlatformConfig(**doc)


@admin_router.patch("/settings/paystack", response_model=PlatformSettings)
async def update_paystack_settings(
    payload: PaystackSettingsUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_owner_user(user)
    db = request.app.state.db
    updates: Dict[str, Any] = {}

    if payload.paystack_enabled is not None:
        updates["paystack_enabled"] = bool(payload.paystack_enabled)

    if payload.paystack_mode is not None:
        if payload.paystack_mode not in ["test", "live"]:
            raise HTTPException(status_code=400, detail="Paystack mode must be test or live")
        updates["paystack_mode"] = payload.paystack_mode

    if payload.paystack_public_key is not None:
        updates["paystack_public_key"] = payload.paystack_public_key.strip()

    if payload.clear_secret_key:
        updates["paystack_secret_key"] = None
    elif payload.paystack_secret_key is not None:
        secret = payload.paystack_secret_key.strip()
        if secret and secret not in ["********", "••••••••"]:
            updates["paystack_secret_key"] = secret

    if updates:
        await db.settings.update_one({"id": "platform"}, {"$set": updates}, upsert=True)

    doc = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    return PlatformSettings(**_mask_platform_settings(doc))


# =============================================================================
# CREATOR DASHBOARD
# =============================================================================

band_dash_router = APIRouter(prefix="/creator-dash")


@band_dash_router.get("/stats")
async def band_stats(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    creator = await get_creator_account_for_user(db, user)

    orders = await db.orders.find(
        {"items.band_id": creator["id"], "payment_status": "paid"},
        {"_id": 0},
    ).to_list(10000)

    total_sales = 0.0
    total_earnings = 0.0
    total_commission = 0.0
    order_count = 0

    for o in orders:
        for item in o["items"]:
            if item["band_id"] == creator["id"]:
                total_sales += item["unit_price"] * item["quantity"]
                total_earnings += item["band_earnings"]
                total_commission += item["commission_amount"]
        order_count += 1

    product_count = await db.products.count_documents({"band_id": creator["id"]})

    return {
        "total_sales": round(total_sales, 2),
        "total_earnings": round(total_earnings, 2),
        "total_commission": round(total_commission, 2),
        "order_count": order_count,
        "product_count": product_count,
        "subscription_status": creator.get("subscription_status"),
    }


# =============================================================================
# PRINTER DASHBOARD
# =============================================================================

printer_dash_router = APIRouter(prefix="/printer-dash")


@printer_dash_router.get("/stats")
async def printer_stats(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer")

    payouts = await db.payouts.find({"printer_id": pr["id"]}, {"_id": 0}).to_list(10000)
    due = sum(p["amount"] for p in payouts if p["status"] == "due")
    paid = sum(p["amount"] for p in payouts if p["status"] == "paid")

    active_orders = await db.orders.count_documents({
        "items.printer_id": pr["id"],
        "status": {"$in": ["sent_to_printer", "in_production", "ready_for_dispatch"]},
    })

    return {
        "payouts_due": round(due, 2),
        "payouts_paid": round(paid, 2),
        "active_orders": active_orders,
    }


@printer_dash_router.get("/payouts")
async def printer_payouts(
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer")

    docs = await db.payouts.find({"printer_id": pr["id"]}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return docs


@printer_dash_router.get("/orders", response_model=List[Order])
async def printer_production_orders(
    request: Request,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer")

    q: Dict[str, Any] = {"items.printer_id": pr["id"]}
    if status:
        q["items.production_status"] = status

    docs = await db.orders.find(q, {"_id": 0}).sort("created_at", -1).to_list(500)
    return [Order(**d) for d in docs]


@printer_dash_router.get("/orders/{order_id}", response_model=Order)
async def printer_production_order_detail(
    order_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer")

    doc = await db.orders.find_one({"id": order_id, "items.printer_id": pr["id"]}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Order not assigned to this printer")

    doc = await _attach_order_payment_summary(db, doc)
    return Order(**doc)


@admin_router.get("/production-jobs")
async def admin_production_jobs(
    request: Request,
    status: Optional[str] = None,
    printer_id: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_orders")
    db = request.app.state.db
    orders = await db.orders.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    creators = await db.creators.find({}, {"_id": 0}).to_list(1000)
    printers = await db.printers.find({}, {"_id": 0}).to_list(1000)
    band_map = {b["id"]: b for b in creators}
    printer_map = {p["id"]: p for p in printers}

    jobs = []
    for order in orders:
        for item in order.get("items", []):
            if status and item.get("production_status") != status:
                continue
            if printer_id and item.get("printer_id") != printer_id:
                continue
            creator = band_map.get(item.get("band_id"), {})
            printer = printer_map.get(item.get("printer_id"), {})
            snapshot = item.get("production_snapshot") or {}
            jobs.append({
                "order_id": order.get("id"),
                "order_number": order.get("order_number"),
                "order_status": order.get("status"),
                "payment_status": order.get("payment_status"),
                "created_at": order.get("created_at"),
                "buyer_email": order.get("buyer_email"),
                "item_id": item.get("id"),
                "product_id": item.get("product_id"),
                "product_title": item.get("product_title"),
                "quantity": item.get("quantity"),
                "variation": snapshot.get("variation") or {"label": f"{item.get('size', '')} / {item.get('color', '')}"},
                "print_area": snapshot.get("print_area") or {},
                "print_option": snapshot.get("print_option") or {},
                "artwork": snapshot.get("artwork") or {},
                "mockup_image_url": snapshot.get("mockup_image_url") or item.get("artwork_file_url"),
                "production_status": item.get("production_status"),
                "tracking_number": item.get("tracking_number") or order.get("tracking_number"),
                "courier_name": item.get("courier_name") or order.get("courier_name"),
                "tracking_url": item.get("tracking_url") or order.get("tracking_url"),
                "waybill_number": item.get("waybill_number") or order.get("waybill_number"),
                "shipping_method_name": order.get("shipping_method_name"),
                "shipping_total": order.get("shipping_total", 0),
                "printer_id": item.get("printer_id"),
                "printer_name": printer.get("company_name"),
                "band_id": item.get("band_id"),
                "band_name": creator.get("name"),
                "printer_payout": item.get("printer_payout"),
                "band_earnings": item.get("band_earnings"),
                "commission_amount": item.get("commission_amount"),
            })

    return jobs




# =============================================================================
# PRINTER TEMPLATE PRICING / AUTO ASSIGNMENT
# =============================================================================

def _normalize_printer_template_price_payload(data: dict, printer_id: str) -> dict:
    data = dict(data)
    data["printer_id"] = printer_id
    data["blank_price"] = float(data.get("blank_price") or 0)
    data["print_price"] = float(data.get("print_price") or 0)
    data["total_price"] = data["blank_price"] + data["print_price"]
    data["updated_at"] = utcnow().isoformat()
    return data


async def _template_blank_payout_with_markup(db, product_template_id: str) -> float:
    """
    Return the creator-facing blank price for printer/template pricing.

    Backwards compatible:
    - Prefer template.creator_blank_price.
    - Fallback through _resolve_blank_costing().
    - Old behaviour becomes the resolver fallback of platform cost + 10%.
    """
    template = await db.product_templates.find_one({"id": product_template_id}, {"_id": 0})
    if not template:
        raise HTTPException(status_code=400, detail="Product template not found")

    costing = _resolve_blank_costing({}, template)
    return _money_round(costing["creator_blank_price"])


async def _apply_template_blank_markup(db, data: dict) -> dict:
    data = dict(data)
    data["blank_price"] = await _template_blank_payout_with_markup(db, data.get("product_template_id"))
    data["total_price"] = round(float(data.get("blank_price") or 0) + float(data.get("print_price") or 0), 2)
    data["updated_at"] = utcnow()
    return data


async def _validate_printer_template_price(db, data: dict) -> None:
    template = await db.product_templates.find_one({"id": data.get("product_template_id")}, {"_id": 0})
    if not template:
        raise HTTPException(status_code=400, detail="Product template not found")

    print_option = await db.print_options.find_one({"id": data.get("print_option_id")}, {"_id": 0})
    if not print_option:
        # Some older templates have embedded print options. Permit those if present on the selected template.
        embedded = _find_by_id(template.get("print_options") or [], data.get("print_option_id"))
        if not embedded:
            raise HTTPException(status_code=400, detail="Print option not found")
        print_option = embedded

    max_price = float(print_option.get("print_cost_max") or 0)
    if max_price and float(data.get("print_price") or 0) > max_price:
        raise HTTPException(
            status_code=400,
            detail=f"Print price exceeds platform max of R {max_price:.2f} for this method/size",
        )

    print_area_id = data.get("print_area_id")
    if print_area_id:
        area = _find_by_id(template.get("print_areas") or [], print_area_id)
        if not area:
            raise HTTPException(status_code=400, detail="Print area does not exist on this template")

        allowed = area.get("allowed_print_option_ids") or []
        if allowed and data.get("print_option_id") not in allowed:
            raise HTTPException(status_code=400, detail="Print option is not allowed for this print area")


@printer_dash_router.get("/template-prices", response_model=List[PrinterTemplatePrice])
async def printer_template_prices(
    request: Request,
    product_template_id: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer profile")

    q: Dict[str, Any] = {"printer_id": pr["id"]}
    if product_template_id:
        q["product_template_id"] = product_template_id
    if status:
        q["status"] = status

    docs = await db.printer_template_prices.find(q, {"_id": 0}).sort("updated_at", -1).to_list(1000)
    return [PrinterTemplatePrice(**d) for d in docs]


@printer_dash_router.post("/template-prices", response_model=PrinterTemplatePrice)
async def create_printer_template_price(
    payload: PrinterTemplatePriceCreate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer profile")

    data = _normalize_printer_template_price_payload(payload.model_dump(), pr["id"])
    await _validate_printer_template_price(db, data)
    data = await _apply_template_blank_markup(db, data)

    existing = await db.printer_template_prices.find_one({
        "printer_id": pr["id"],
        "product_template_id": data["product_template_id"],
        "print_option_id": data["print_option_id"],
        "print_area_id": data.get("print_area_id"),
    }, {"_id": 0})

    if existing:
        raise HTTPException(status_code=400, detail="You already have a price for this template/area/method")

    price = PrinterTemplatePrice(**data, created_at=data.get("created_at") or utcnow())
    await db.printer_template_prices.insert_one(iso_dates(price.model_dump()))
    return price


@printer_dash_router.patch("/template-prices/{price_id}", response_model=PrinterTemplatePrice)
async def update_printer_template_price(
    price_id: str,
    payload: PrinterTemplatePriceUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer profile")

    existing = await db.printer_template_prices.find_one({"id": price_id, "printer_id": pr["id"]}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Printer price not found")

    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    merged = {**existing, **updates}
    data = _normalize_printer_template_price_payload(merged, pr["id"])
    await _validate_printer_template_price(db, data)
    data = await _apply_template_blank_markup(db, data)

    await db.printer_template_prices.update_one({"id": price_id}, {"$set": iso_dates(data)})
    doc = await db.printer_template_prices.find_one({"id": price_id}, {"_id": 0})
    return PrinterTemplatePrice(**doc)


@printer_dash_router.delete("/template-prices/{price_id}")
async def delete_printer_template_price(
    price_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    pr = await db.printers.find_one({"user_id": user.id}, {"_id": 0})

    if not pr:
        raise HTTPException(status_code=404, detail="No printer profile")

    result = await db.printer_template_prices.delete_one({"id": price_id, "printer_id": pr["id"]})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Printer price not found")

    return {"status": "deleted"}


@admin_router.get("/printer-prices")
async def admin_printer_prices(
    request: Request,
    printer_id: Optional[str] = None,
    product_template_id: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_pricing")
    db = request.app.state.db
    q: Dict[str, Any] = {}
    if printer_id:
        q["printer_id"] = printer_id
    if product_template_id:
        q["product_template_id"] = product_template_id
    if status:
        q["status"] = status

    prices = await db.printer_template_prices.find(q, {"_id": 0}).sort("updated_at", -1).to_list(1000)
    printers = await db.printers.find({}, {"_id": 0}).to_list(1000)
    templates = await db.product_templates.find({}, {"_id": 0}).to_list(1000)
    options = await db.print_options.find({}, {"_id": 0}).to_list(1000)

    printer_map = {p["id"]: p for p in printers}
    template_map = {t["id"]: t for t in templates}
    option_map = {o["id"]: o for o in options}

    return [{
        **price,
        "printer_name": (printer_map.get(price.get("printer_id")) or {}).get("company_name"),
        "template_name": (template_map.get(price.get("product_template_id")) or {}).get("name"),
        "print_method": (option_map.get(price.get("print_option_id")) or {}).get("print_method"),
        "print_size": (option_map.get(price.get("print_option_id")) or {}).get("print_size"),
    } for price in prices]


@admin_router.post("/printer-prices", response_model=PrinterTemplatePrice)
async def admin_create_printer_price(
    payload: PrinterTemplatePriceCreate,
    request: Request,
    printer_id: str,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_pricing")
    db = request.app.state.db

    printer = await db.printers.find_one({"id": printer_id}, {"_id": 0})
    if not printer:
        raise HTTPException(status_code=400, detail="Printer not found")

    data = _normalize_printer_template_price_payload(payload.model_dump(), printer_id)
    await _validate_printer_template_price(db, data)
    data = await _apply_template_blank_markup(db, data)

    existing = await db.printer_template_prices.find_one({
        "printer_id": printer_id,
        "product_template_id": data["product_template_id"],
        "print_option_id": data["print_option_id"],
        "print_area_id": data.get("print_area_id"),
    }, {"_id": 0})

    if existing:
        raise HTTPException(status_code=400, detail="This printer already has a price for this template/area/method")

    price = PrinterTemplatePrice(**data, created_at=data.get("created_at") or utcnow())
    await db.printer_template_prices.insert_one(iso_dates(price.model_dump()))
    return price


@admin_router.patch("/printer-prices/{price_id}", response_model=PrinterTemplatePrice)
async def admin_update_printer_price(
    price_id: str,
    payload: PrinterTemplatePriceUpdate,
    request: Request,
    printer_id: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_pricing")
    db = request.app.state.db

    existing = await db.printer_template_prices.find_one({"id": price_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Printer price not found")

    final_printer_id = printer_id or existing.get("printer_id")
    printer = await db.printers.find_one({"id": final_printer_id}, {"_id": 0})
    if not printer:
        raise HTTPException(status_code=400, detail="Printer not found")

    updates = payload.model_dump(exclude_none=True)
    if not updates and final_printer_id == existing.get("printer_id"):
        raise HTTPException(status_code=400, detail="Nothing to update")

    merged = {**existing, **updates}
    data = _normalize_printer_template_price_payload(merged, final_printer_id)
    await _validate_printer_template_price(db, data)
    data = await _apply_template_blank_markup(db, data)

    duplicate = await db.printer_template_prices.find_one({
        "id": {"$ne": price_id},
        "printer_id": final_printer_id,
        "product_template_id": data["product_template_id"],
        "print_option_id": data["print_option_id"],
        "print_area_id": data.get("print_area_id"),
    }, {"_id": 0})

    if duplicate:
        raise HTTPException(status_code=400, detail="This printer already has a price for this template/area/method")

    await db.printer_template_prices.update_one({"id": price_id}, {"$set": iso_dates(data)})
    doc = await db.printer_template_prices.find_one({"id": price_id}, {"_id": 0})
    return PrinterTemplatePrice(**doc)


@admin_router.delete("/printer-prices/{price_id}")
async def admin_delete_printer_price(
    price_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_printer_pricing")
    db = request.app.state.db

    result = await db.printer_template_prices.delete_one({"id": price_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Printer price not found")

    return {"status": "deleted"}


@admin_router.post("/orders/{order_id}/auto-assign-printers", response_model=Order)
async def admin_auto_assign_order_printers(
    order_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_orders")
    db = request.app.state.db
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})

    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    items = order.get("items", [])
    changed = False

    for index, item in enumerate(items):
        product = await db.products.find_one({"id": item.get("product_id")}, {"_id": 0})
        if not product:
            continue

        template = None
        if product.get("template_id"):
            template = await db.product_templates.find_one({"id": product.get("template_id")}, {"_id": 0})

        price = await _best_printer_price_for_product(db, product, template)
        if not price:
            continue

        qty = max(int(item.get("quantity") or 1), 1)
        unit_payout = float(price.get("total_price") or (float(price.get("blank_price") or 0) + float(price.get("print_price") or 0)))
        items[index]["printer_id"] = price.get("printer_id")
        items[index]["print_cost_unit"] = float(price.get("print_price") or 0)
        items[index]["printer_payout"] = unit_payout * qty

        snapshot = items[index].get("production_snapshot") or {}
        snapshot = _merge_printer_price_into_snapshot(snapshot, price, qty)
        items[index]["production_snapshot"] = snapshot
        changed = True

    if changed:
        await db.orders.update_one(
            {"id": order_id},
            {"$set": {"items": items, "updated_at": utcnow().isoformat()}},
        )

    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**doc)


# =============================================================================
# PRINT OPTIONS
# =============================================================================

print_options_router = APIRouter(prefix="/print-options")


def normalize_print_option_payload(data: dict) -> dict:
    data = dict(data)

    calculation_type = (data.get("calculation_type") or "fixed").strip() or "fixed"
    allowed_calculation_types = {"fixed", "area_from_sheet", "area_fixed_rate", "sheet"}
    if calculation_type not in allowed_calculation_types:
        calculation_type = "fixed"
    data["calculation_type"] = calculation_type

    rule_name = (data.get("rule_name") or data.get("print_method") or "").strip()
    if not rule_name:
        raise HTTPException(status_code=400, detail="Rule name / print method is required")

    method_key = (data.get("method_key") or "").strip()
    if not method_key:
        method_key = slugify(rule_name).replace("-", "_")

    print_method = (data.get("print_method") or rule_name).strip()
    if not print_method:
        print_method = rule_name

    print_size = (data.get("print_size") or "").strip()
    if not print_size:
        if calculation_type == "area_from_sheet":
            print_size = "Dynamic area from sheet"
        elif calculation_type == "area_fixed_rate":
            print_size = "Dynamic area cm²"
        elif calculation_type == "sheet":
            print_size = "Full sheet"
        else:
            print_size = "Fixed price"

    standard_key = (data.get("standard_print_size_key") or "").strip()
    if not standard_key:
        if calculation_type == "area_from_sheet":
            standard_key = "dynamic_area_from_sheet"
        elif calculation_type == "area_fixed_rate":
            standard_key = "dynamic_area_cm2"
        elif calculation_type == "sheet":
            standard_key = "full_sheet"
        else:
            standard_key = "fixed_price"

    data["rule_name"] = rule_name
    data["method_key"] = method_key
    data["print_method"] = print_method
    data["print_size"] = print_size
    data["standard_print_size_key"] = standard_key

    data["print_positions"] = [
        str(position).strip()
        for position in data.get("print_positions", [])
        if str(position).strip()
    ]

    for numeric_key in (
        "print_cost_max",
        "width_mm",
        "height_mm",
        "sheet_width_mm",
        "sheet_height_mm",
        "sheet_cost",
        "cost_per_cm2",
        "minimum_print_cost",
        "waste_percentage",
        "markup_percentage",
    ):
        if numeric_key in data:
            data[numeric_key] = float(data.get(numeric_key) or 0)

    data["dpi"] = int(data.get("dpi") or 300)
    data["fit_mode"] = (data.get("fit_mode") or "contain").strip() or "contain"

    if data["calculation_type"] == "area_from_sheet":
        sheet_area_cm2 = (float(data.get("sheet_width_mm") or 0) / 10) * (float(data.get("sheet_height_mm") or 0) / 10)
        if sheet_area_cm2 > 0 and float(data.get("sheet_cost") or 0) > 0:
            data["cost_per_cm2"] = round(float(data.get("sheet_cost") or 0) / sheet_area_cm2, 6)

    data["pricing_notes"] = (data.get("pricing_notes") or "").strip()
    data["production_notes"] = (data.get("production_notes") or "").strip()

    if not data.get("slug"):
        data["slug"] = slugify(rule_name)

    return data


@print_options_router.get("", response_model=List[PrintOption])
async def list_print_options(
    request: Request,
    status: Optional[str] = None,
):
    db = request.app.state.db
    q: Dict = {}

    # Default buyer/template/product-builder behaviour: only active pricing rules.
    # Admin screens can request status=all when they need to see archived/draft rows.
    if status and status != "all":
        q["status"] = status
    elif not status:
        q["status"] = "active"

    docs = await db.print_options.find(q, {"_id": 0}).sort("print_method", 1).to_list(500)
    return [PrintOption(**d) for d in docs]


@print_options_router.post("", response_model=PrintOption)
async def create_print_option(
    payload: PrintOptionCreate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    data = normalize_print_option_payload(payload.model_dump())
    now = utcnow()

    existing = await db.print_options.find_one({"slug": data["slug"]}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="Print option already exists")

    option = PrintOption(**data, created_at=now, updated_at=now)
    await db.print_options.insert_one(iso_dates(option.model_dump()))
    return option


@print_options_router.patch("/{option_id}", response_model=PrintOption)
async def update_print_option(
    option_id: str,
    payload: PrintOptionUpdate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    existing = await db.print_options.find_one({"id": option_id}, {"_id": 0})

    if not existing:
        raise HTTPException(status_code=404, detail="Print option not found")

    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")

    merged = {**existing, **updates}
    normalized = normalize_print_option_payload(merged)
    normalized["updated_at"] = utcnow().isoformat()

    slug_owner = await db.print_options.find_one(
        {"slug": normalized["slug"], "id": {"$ne": option_id}},
        {"_id": 0},
    )
    if slug_owner:
        raise HTTPException(status_code=400, detail="Another print option already uses this method/size")

    await db.print_options.update_one({"id": option_id}, {"$set": normalized})
    doc = await db.print_options.find_one({"id": option_id}, {"_id": 0})
    return PrintOption(**doc)


@print_options_router.delete("/{option_id}")
async def delete_print_option(
    option_id: str,
    request: Request,
    force: bool = False,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    linked_templates = await db.product_templates.count_documents({"print_option_ids": option_id})

    if linked_templates and not force:
        await db.print_options.update_one(
            {"id": option_id},
            {"$set": {"status": "archived", "updated_at": utcnow().isoformat()}},
        )
        return {"status": "archived", "linked_templates": linked_templates}

    await db.print_options.delete_one({"id": option_id})
    return {"status": "deleted", "linked_templates": linked_templates}




# =============================================================================
# ACTIVITY / TIMELINE FEEDS
# =============================================================================

@admin_router.get("/activity-log", response_model=List[OrderEvent])
async def admin_activity_log(
    request: Request,
    limit: int = 100,
    kind: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_manager_permission(user, "manage_reports")
    db = request.app.state.db
    q: Dict = {}
    if kind:
        q["kind"] = kind
    docs = await db.order_events.find(q, {"_id": 0}).sort("created_at", -1).to_list(min(max(limit, 1), 500))
    return [OrderEvent(**doc) for doc in docs]


@band_dash_router.get("/activity", response_model=List[OrderEvent])
async def band_activity(
    request: Request,
    limit: int = 100,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    q = await order_event_query_for_user(db, user)
    docs = await db.order_events.find(q, {"_id": 0}).sort("created_at", -1).to_list(min(max(limit, 1), 300))
    return [OrderEvent(**doc) for doc in docs]


@printer_dash_router.get("/activity", response_model=List[OrderEvent])
async def printer_activity(
    request: Request,
    limit: int = 100,
    user: User = Depends(get_current_user),
):
    db = request.app.state.db
    q = await order_event_query_for_user(db, user)
    docs = await db.order_events.find(q, {"_id": 0}).sort("created_at", -1).to_list(min(max(limit, 1), 300))
    return [OrderEvent(**doc) for doc in docs]



# =============================================================================
# NOTIFICATIONS
# =============================================================================

async def notification_query_for_user(db, user: User) -> Dict:
    if user.role in ("admin", "super_admin"):
        return {"recipient_user_id": user.id}
    return {"recipient_user_id": user.id}


async def list_notifications_for_user(db, user: User, unread: bool = False, limit: int = 100) -> dict:
    q = await notification_query_for_user(db, user)
    if unread:
        q["read"] = False
    notifications = await db.notifications.find(q, {"_id": 0}).sort("created_at", -1).to_list(min(max(limit, 1), 300))
    unread_count = await db.notifications.count_documents({"recipient_user_id": user.id, "read": False})
    return {"items": [Notification(**row) for row in notifications], "unread_count": unread_count}


async def mark_notification_for_user(db, user: User, notification_id: str, read: bool = True) -> Notification:
    existing = await db.notifications.find_one({"id": notification_id, "recipient_user_id": user.id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Notification not found")
    updates = {"read": read, "read_at": utcnow().isoformat() if read else None}
    await db.notifications.update_one({"id": notification_id, "recipient_user_id": user.id}, {"$set": updates})
    doc = await db.notifications.find_one({"id": notification_id, "recipient_user_id": user.id}, {"_id": 0})
    return Notification(**doc)


async def mark_all_notifications_for_user(db, user: User) -> dict:
    now = utcnow().isoformat()
    result = await db.notifications.update_many(
        {"recipient_user_id": user.id, "read": False},
        {"$set": {"read": True, "read_at": now}},
    )
    return {"updated": result.modified_count}


@admin_router.get("/notifications")
async def admin_notifications(
    request: Request,
    unread: bool = False,
    limit: int = 100,
    user: User = Depends(get_current_user),
):
    _require_adminish_user(user)
    return await list_notifications_for_user(request.app.state.db, user, unread=unread, limit=limit)


@admin_router.patch("/notifications/{notification_id}", response_model=Notification)
async def admin_update_notification(
    notification_id: str,
    payload: NotificationUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_adminish_user(user)
    return await mark_notification_for_user(request.app.state.db, user, notification_id, read=True if payload.read is None else payload.read)


@admin_router.post("/notifications/read-all")
async def admin_mark_all_notifications_read(
    request: Request,
    user: User = Depends(get_current_user),
):
    _require_adminish_user(user)
    return await mark_all_notifications_for_user(request.app.state.db, user)


@band_dash_router.get("/notifications")
async def band_notifications(
    request: Request,
    unread: bool = False,
    limit: int = 100,
    user: User = Depends(get_current_user),
):
    await get_creator_account_for_user(request.app.state.db, user)
    return await list_notifications_for_user(request.app.state.db, user, unread=unread, limit=limit)


@band_dash_router.patch("/notifications/{notification_id}", response_model=Notification)
async def band_update_notification(
    notification_id: str,
    payload: NotificationUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    await get_creator_account_for_user(request.app.state.db, user)
    return await mark_notification_for_user(request.app.state.db, user, notification_id, read=True if payload.read is None else payload.read)


@band_dash_router.post("/notifications/read-all")
async def band_mark_all_notifications_read(
    request: Request,
    user: User = Depends(get_current_user),
):
    await get_creator_account_for_user(request.app.state.db, user)
    return await mark_all_notifications_for_user(request.app.state.db, user)


@printer_dash_router.get("/notifications")
async def printer_notifications(
    request: Request,
    unread: bool = False,
    limit: int = 100,
    user: User = Depends(get_current_user),
):
    printer = await request.app.state.db.printers.find_one({"user_id": user.id}, {"_id": 0})
    if not printer:
        raise HTTPException(status_code=404, detail="No printer profile")
    return await list_notifications_for_user(request.app.state.db, user, unread=unread, limit=limit)


@printer_dash_router.patch("/notifications/{notification_id}", response_model=Notification)
async def printer_update_notification(
    notification_id: str,
    payload: NotificationUpdate,
    request: Request,
    user: User = Depends(get_current_user),
):
    return await mark_notification_for_user(request.app.state.db, user, notification_id, read=True if payload.read is None else payload.read)


@printer_dash_router.post("/notifications/read-all")
async def printer_mark_all_notifications_read(
    request: Request,
    user: User = Depends(get_current_user),
):
    return await mark_all_notifications_for_user(request.app.state.db, user)


@admin_router.get("/notification-emails")
async def admin_notification_emails(
    request: Request,
    limit: int = 100,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    _require_adminish_user(user)
    q: Dict = {}
    if status:
        q["status"] = status
    docs = await request.app.state.db.notification_emails.find(q, {"_id": 0}).sort("created_at", -1).to_list(min(max(limit, 1), 300))
    return docs


# =============================================================================
# CATEGORIES
# =============================================================================

categories_router = APIRouter(prefix="/categories")


@categories_router.get("", response_model=List[Category])
async def list_categories(request: Request):
    db = request.app.state.db
    docs = await db.categories.find({}, {"_id": 0}).to_list(100)
    return [Category(**d) for d in docs]


@categories_router.post("", response_model=Category)
async def create_category(
    payload: CategoryCreate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    slug = slugify(payload.name)

    if await db.categories.find_one({"slug": slug}, {"_id": 0}):
        raise HTTPException(status_code=400, detail="Category exists")

    cat = Category(name=payload.name, slug=slug)
    await db.categories.insert_one(cat.model_dump())

    return cat


@categories_router.patch("/{cat_id}", response_model=Category)
async def update_category(
    cat_id: str,
    payload: CategoryUpdate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    updates = payload.model_dump(exclude_none=True)

    if "name" in updates:
        updates["slug"] = slugify(updates["name"])

    await db.categories.update_one({"id": cat_id}, {"$set": updates})

    doc = await db.categories.find_one({"id": cat_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Not found")

    return Category(**doc)


@categories_router.delete("/{cat_id}")
async def delete_category(
    cat_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    await db.categories.delete_one({"id": cat_id})
    return {"status": "deleted"}


# =============================================================================
# ATTRIBUTES
# =============================================================================

attributes_router = APIRouter(prefix="/attributes")


@attributes_router.get("", response_model=List[Attribute])
async def list_attributes(request: Request):
    db = request.app.state.db
    docs = await db.attributes.find({}, {"_id": 0}).to_list(200)
    return [Attribute(**d) for d in docs]


@attributes_router.post("", response_model=Attribute)
async def create_attribute(
    payload: AttributeCreate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    slug = slugify(payload.name)

    if await db.attributes.find_one({"slug": slug}, {"_id": 0}):
        raise HTTPException(status_code=400, detail="Attribute exists")

    attr = Attribute(
        name=payload.name,
        slug=slug,
        values=payload.values,
        used_for_variation=payload.used_for_variation,
    )

    doc = attr.model_dump()
    doc["created_at"] = doc["created_at"].isoformat()

    await db.attributes.insert_one(doc)
    return attr


@attributes_router.patch("/{attr_id}", response_model=Attribute)
async def update_attribute(
    attr_id: str,
    payload: AttributeUpdate,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    updates = payload.model_dump(exclude_none=True)

    if "name" in updates:
        updates["slug"] = slugify(updates["name"])

    await db.attributes.update_one({"id": attr_id}, {"$set": updates})

    doc = await db.attributes.find_one({"id": attr_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Not found")

    return Attribute(**doc)


@attributes_router.delete("/{attr_id}")
async def delete_attribute(
    attr_id: str,
    request: Request,
    user: User = Depends(require_role("super_admin")),
):
    db = request.app.state.db
    await db.attributes.delete_one({"id": attr_id})
    return {"status": "deleted"}
