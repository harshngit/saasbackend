from datetime import datetime
from enum import Enum
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from app.core.text_rules import clean_code, clean_name

from app.models.enums import ProductStatus

# Largest value a PostgreSQL INTEGER column holds. Without this cap a bigger number passed
# validation and the insert failed with a 500 (SQLite never checks the range).
PG_INT_MAX = 2_147_483_647
# Highest accepted price (per unit, in the firm's currency). Prices are floats in the
# database, so the limit is about sanity, not storage: 1e18 is accepted by the column
# but is no price, and silently loses precision in totals.
MAX_PRICE = 1_000_000_000


class VariantPricingIn(BaseModel):
    """A variant's own pricing — same fields as the product's `pricing` object.
    `selling_price` is the variant's `price`; anything left out stays unset."""

    purchase_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    selling_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    mrp: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    wholesale_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    dealer_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    discount_percent: float | None = Field(default=None, ge=0, le=100)
    tax_inclusive: bool | None = None
    currency: str | None = Field(default=None, max_length=10)


class VariantPricingOut(BaseModel):
    purchase_price: float | None = None
    selling_price: float = 0.0
    mrp: float | None = None
    wholesale_price: float | None = None
    dealer_price: float | None = None
    discount_percent: float | None = None
    tax_inclusive: bool | None = None
    currency: str | None = None


class VariantIn(BaseModel):
    """`id` is the internal UUID: send it to update that variant, leave it out to
    create one. The business ID (`variant_code`) is issued by the server and is not
    accepted here — a client-sent value is ignored."""

    id: str | None = None
    name: str = Field(min_length=1, max_length=150)
    sku: str | None = Field(default=None, max_length=100)
    barcode: str | None = Field(default=None, max_length=100)
    length: float | None = None
    width: float | None = None
    height: float | None = None
    weight: float | None = None
    # Legacy selling price, kept for existing clients; same value as pricing.selling_price.
    price: float = Field(default=0, ge=0, le=MAX_PRICE)
    pricing: VariantPricingIn | None = None
    inventory: int = Field(default=0, ge=0, le=PG_INT_MAX)
    image_url: str | None = None
    # Per-variant stock levels (optional; columns in alembic/pending/archive/variant_stock_levels.sql).
    minimum_stock_level: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    maximum_stock_level: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    reorder_level: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    reorder_quantity: int | None = Field(default=None, ge=0, le=PG_INT_MAX)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        return clean_name(v, "Variant name")

    @field_validator("sku", "barcode")
    @classmethod
    def _blank_code_to_none(cls, v: str | None) -> str | None:
        return clean_code(v)

    @model_validator(mode="after")
    def _price_matches_selling_price(self) -> "VariantIn":
        selling = self.pricing.selling_price if self.pricing else None
        if selling is not None and "price" in self.model_fields_set and self.price != selling:
            raise ValueError("price and pricing.selling_price disagree; send one, or the same value in both")
        return self


class VariantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    variant_code: str | None = None
    name: str
    sku: str | None
    barcode: str | None
    length: float | None
    width: float | None
    height: float | None
    weight: float | None
    price: float
    pricing: VariantPricingOut | None = None
    inventory: int
    image_url: str | None = None
    minimum_stock_level: int | None = None
    maximum_stock_level: int | None = None
    reorder_level: int | None = None
    reorder_quantity: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _stock_levels(cls, data: object) -> object:
        """From a ProductVariant row: the stock levels are not ORM columns (they are added by
        alembic/pending/archive/variant_stock_levels.sql); read them only when the columns exist."""
        from app.models import ProductVariant
        from app.services import variant_levels
        if not isinstance(data, ProductVariant):
            return data
        from sqlalchemy.orm import object_session
        out = {name: getattr(data, name) for name in cls.model_fields
               if name not in variant_levels.LEVEL_FIELDS and hasattr(data, name)}
        out.update(variant_levels.read(object_session(data), data.id) if data.id else {})
        return out

    @model_validator(mode="after")
    def _default_pricing(self) -> "VariantOut":
        # Built from a plain dict without pricing: selling_price is still `price`.
        if self.pricing is None:
            self.pricing = VariantPricingOut(selling_price=self.price)
        return self

    @field_validator("image_url", mode="after")
    @classmethod
    def _normalize_image_url(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class NamedRef(BaseModel):
    """A related record resolved from its id, so callers never look up a name."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str


class CategoryRef(NamedRef):
    """A category or sub category, with its parent. Sub category names repeat across
    parents (Electronics > Accessories, Footwear > Accessories), so the parent is what tells
    them apart. Both null for a top-level category."""

    parent_id: str | None = None
    parent_name: str | None = None


class ProductAttachment(BaseModel):
    """One file in the product's "other attachments" multi-upload slot."""

    id: str
    name: str
    url: str
    content_type: str | None = None
    size: int | None = None
    uploaded_at: datetime | None = None

    @field_validator("url", mode="after")
    @classmethod
    def _normalize_url(cls, v: str) -> str:
        from app.core.files import normalize_file_url
        return normalize_file_url(v) or v


class ProductFileField(str, Enum):
    """The single-file slots on a product, uploadable via POST /products/{id}/files/{field}."""

    cover_image = "cover_image"
    product_video = "product_video"
    product_catalog_brochure = "product_catalog_brochure"
    product_manual = "product_manual"
    download_file = "download_file"
    product_datasheet = "product_datasheet"
    compliance_certificate = "compliance_certificate"
    warranty_document = "warranty_document"


class ProductPricingIn(BaseModel):
    purchase_price: float = Field(default=0.0, ge=0, le=MAX_PRICE)
    selling_price: float = Field(default=0.0, ge=0, le=MAX_PRICE)
    mrp: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    wholesale_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    dealer_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    discount_percent: float | None = Field(default=None, ge=0, le=100)
    tax_inclusive: bool = False
    currency: str | None = Field(default=None, max_length=10)


class ProductPricingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    purchase_price: float = 0.0
    selling_price: float = 0.0
    mrp: float | None = None
    wholesale_price: float | None = None
    dealer_price: float | None = None
    discount_percent: float | None = None
    tax_inclusive: bool = False
    currency: str | None = None


class ProductPricingUpdate(BaseModel):
    purchase_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    selling_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    mrp: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    wholesale_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    dealer_price: float | None = Field(default=None, ge=0, le=MAX_PRICE)
    discount_percent: float | None = Field(default=None, ge=0, le=100)
    tax_inclusive: bool | None = None
    currency: str | None = Field(default=None, max_length=10)


class ProductProfileIn(BaseModel):
    """The Product Profile block — shared by create and update so both accept
    exactly the same fields. Everything here is optional; toggles default to a
    concrete value rather than null.

    `other_attachments` is deliberately absent: that slot is managed through
    /products/{id}/attachments, not by writing the whole list.
    """

    product_id: str | None = Field(default=None, max_length=50)

    # 1. Basic information
    barcode: str | None = Field(default=None, max_length=100)
    short_name: str | None = Field(default=None, max_length=100)
    sub_category: str | None = Field(default=None, max_length=150)
    sub_category_id: str | None = Field(
        default=None, description="References another Category row (a child of category_id)"
    )
    product_type_id: str | None = Field(
        default=None,
        description="One of the sub category's configured Product Types "
                    "(GET /categories/{sub_category_id}/variants). Optional; the free-text "
                    "`product_type` is kept separately for existing products.",
    )
    brand_id: str | None = Field(default=None, description="References a Brand row")
    manufacturer: str | None = Field(default=None, max_length=150)
    model_number: str | None = Field(default=None, max_length=100)
    status: ProductStatus = Field(
        default=ProductStatus.ACTIVE,
        description="Kept in sync with is_active: only 'active' maps to is_active=True",
    )

    # 2. Images & media — pass a file URL or upload via /files/{field} (inline base64 data URIs are not allowed)
    product_video: str | None = None
    product_catalog_brochure: str | None = None
    product_manual: str | None = None

    # 3. Inventory
    inventory_tracking: bool = True
    uom: str | None = Field(default=None, max_length=50, description='Base unit of measure, e.g. "piece", "kg"')
    opening_stock: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    minimum_stock_level: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    maximum_stock_level: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    reorder_level: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    reorder_quantity: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    bin_shelf_location: str | None = Field(default=None, max_length=100)
    batch_tracking: bool = False
    serial_number_tracking: bool = False
    expiry_tracking: bool = False

    # 4. Tax
    hsn_code: str | None = Field(
        default=None, max_length=20, description="HSN (goods) / SAC (services) code for GST invoices"
    )
    tax_rate: float | None = Field(
        default=None, ge=0, le=100,
        description="Tax %, snapshotted onto order and invoice lines")
    tax_category: str | None = Field(default=None, max_length=100)

    # 5. Purchase
    preferred_supplier_id: str | None = None
    supplier_product_code: str | None = Field(default=None, max_length=100)
    lead_time: str | None = Field(default=None, max_length=50, description='free text, e.g. "7 days"')
    minimum_order_quantity: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    purchase_unit: str | None = Field(default=None, max_length=50)

    # 6. Sales
    sales_unit: str | None = Field(default=None, max_length=50)
    commission_eligible: bool = False
    commission: float | None = Field(default=None, ge=0, le=100, description="percent")
    default_discount: float | None = Field(default=None, ge=0, le=100, description="percent")

    # 7. Physical specifications
    weight: float | None = Field(default=None, ge=0)
    weight_unit: str | None = Field(default=None, max_length=20, description='e.g. "kg", "lb"')
    length: float | None = Field(default=None, ge=0)
    width: float | None = Field(default=None, ge=0)
    height: float | None = Field(default=None, ge=0)
    volume: float | None = Field(default=None, ge=0)
    color: str | None = Field(default=None, max_length=50)
    material: str | None = Field(default=None, max_length=100)
    physical_size: str | None = Field(
        default=None,
        max_length=50,
        description='Physical size band (S/M/L). Not the variant "size" (250ml/1L) — that stays on the variant.',
    )

    # 8. Variants & attributes
    has_variants: bool | None = Field(
        default=None, description="Defaults to whether the product has variants"
    )
    variant_attributes: list[str] | None = Field(
        default=None, description='Attribute types the variants vary by, e.g. ["Color", "Size"]'
    )

    # 9. Digital product
    downloadable_product: bool = False
    download_file: str | None = None
    license_key_required: bool = False
    download_limit: int | None = Field(default=None, ge=0, le=PG_INT_MAX)

    # 10. Additional information
    warranty_period: str | None = Field(default=None, max_length=50)
    warranty_period_unit: str | None = Field(default=None, max_length=20, description='e.g. "years", "months"')
    shelf_life: str | None = Field(default=None, max_length=50)
    shelf_life_unit: str | None = Field(default=None, max_length=20, description='e.g. "months", "days"')
    country_of_origin: str | None = Field(default=None, max_length=100)
    launch_date: datetime | None = None
    end_of_life_date: datetime | None = None
    product_tags: list[str] | None = None
    notes: str | None = None

    # 11. Documents
    product_datasheet: str | None = None
    compliance_certificate: str | None = None
    warranty_document: str | None = None

    @field_validator("preferred_supplier_id", "sub_category_id", "brand_id", "product_type_id", mode="before")
    @classmethod
    def _blank_ref_to_none(cls, v: object) -> object:
        return None if v == "" else v


def _as_list(value: object) -> object:
    """JSON columns added to an already-populated DB come back null — read those as []."""
    return value or []


StringList = Annotated[list[str], BeforeValidator(_as_list)]
AttachmentList = Annotated[list[ProductAttachment], BeforeValidator(_as_list)]


class ProductOut(ProductProfileIn):
    """Full product detail (create/update/get-one responses)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    name: str
    description: str | None
    price: float
    pricing: ProductPricingOut | None = None
    cover_image: str | None
    images: StringList = Field(default_factory=list)
    product_type: str | None
    vendor: str | None
    brand: str | None
    sku: str | None
    category_id: str | None
    total_inventory: int
    total_stock: int
    is_active: bool
    variations: list[VariantOut]
    # Resolved from category_id / sub_category_id / brand_id / preferred_supplier_id /
    # product_type_id (the Product Type keeps its name even once deactivated).
    category: CategoryRef | None = None
    subcategory: CategoryRef | None = None
    brand_ref: NamedRef | None = None
    supplier: NamedRef | None = None
    product_type_ref: NamedRef | None = None
    created_at: datetime
    updated_at: datetime

    # Nullable JSON columns, always surfaced as lists
    variant_attributes: StringList = Field(default_factory=list)
    product_tags: StringList = Field(default_factory=list)
    other_attachments: AttachmentList = Field(default_factory=list)
    has_variants: bool = False

    @field_validator(
        "cover_image",
        "product_video",
        "product_catalog_brochure",
        "product_manual",
        "download_file",
        "product_datasheet",
        "compliance_certificate",
        "warranty_document",
        mode="after",
    )
    @classmethod
    def _normalize_file_urls(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)

    @field_validator("images", mode="after")
    @classmethod
    def _normalize_images(cls, v: list[str]) -> list[str]:
        if not v:
            return v
        from app.core.files import normalize_file_url
        return [normalize_file_url(img) or img for img in v]


class ProductListItem(BaseModel):
    """Lighter product shape for list responses. Omits images and file slot details
    to keep list payload lightweight. Fetch one product to get full detail."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    name: str
    description: str | None
    price: float
    pricing: ProductPricingOut | None = None
    cover_image: str | None
    product_type: str | None
    vendor: str | None
    brand: str | None
    sku: str | None
    category_id: str | None
    total_inventory: int
    total_stock: int
    is_active: bool
    variations: list[VariantOut]
    category: CategoryRef | None = None
    subcategory: CategoryRef | None = None
    brand_ref: NamedRef | None = None
    supplier: NamedRef | None = None
    product_type_id: str | None = None
    product_type_ref: NamedRef | None = None
    created_at: datetime

    # Profile fields that are cheap enough to carry in a list
    product_id: str | None = None
    barcode: str | None = None
    short_name: str | None = None
    sub_category: str | None = None
    sub_category_id: str | None = None
    brand_id: str | None = None
    manufacturer: str | None = None
    model_number: str | None = None
    status: ProductStatus = ProductStatus.ACTIVE
    uom: str | None = None
    inventory_tracking: bool = True
    minimum_stock_level: int | None = None
    reorder_level: int | None = None
    bin_shelf_location: str | None = None
    hsn_code: str | None = None
    tax_rate: float | None = None
    tax_category: str | None = None
    preferred_supplier_id: str | None = None
    sales_unit: str | None = None
    has_variants: bool = False
    physical_size: str | None = None
    country_of_origin: str | None = None
    product_tags: StringList = Field(default_factory=list)

    @field_validator("cover_image", mode="after")
    @classmethod
    def _normalize_cover_image(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class ProductCreate(ProductProfileIn):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    pricing: ProductPricingIn = Field(default_factory=ProductPricingIn, description="Pricing information object")
    cover_image: str | None = None
    images: list[str] = Field(default_factory=list)
    product_type: str | None = Field(default=None, max_length=100)
    vendor: str | None = Field(default=None, max_length=150)
    brand: str | None = Field(default=None, max_length=150)
    sku: str | None = Field(default=None, max_length=100)
    category_id: str | None = None
    total_inventory: int = Field(
        default=0, ge=0, le=PG_INT_MAX,
        description="Ignored: stock is never set from the product. Use opening_stock.")
    variations: list[VariantIn] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        return clean_name(v, "Product name")

    @field_validator("sku", "barcode")
    @classmethod
    def _blank_code_to_none(cls, v: str | None) -> str | None:
        return clean_code(v)

    @field_validator("category_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v

    @field_validator("cover_image")
    @classmethod
    def _validate_cover_image(cls, v: str | None) -> str | None:
        if v is not None and isinstance(v, str) and v.strip().lower().startswith("data:"):
            raise ValueError(
                "cover_image cannot be an inline base64 data URI. Upload file via /files/upload or "
                "/products/{id}/files/cover_image and pass the returned URL."
            )
        return v


class ProductUpdate(ProductProfileIn):
    """Partial update. If `variations` is provided, it fully replaces the variant set."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    pricing: ProductPricingUpdate | None = None
    cover_image: str | None = None
    images: list[str] | None = None
    product_type: str | None = Field(default=None, max_length=100)
    vendor: str | None = Field(default=None, max_length=150)
    brand: str | None = Field(default=None, max_length=150)
    sku: str | None = Field(default=None, max_length=100)
    category_id: str | None = None
    total_inventory: int | None = Field(default=None, ge=0, le=PG_INT_MAX)
    is_active: bool | None = None
    variations: list[VariantIn] | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        if v is None:
            raise ValueError("Product name cannot be blank")
        return clean_name(v, "Product name")

    @field_validator("sku", "barcode")
    @classmethod
    def _blank_code_to_none(cls, v: str | None) -> str | None:
        return clean_code(v)

    @field_validator("category_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v

    @field_validator("cover_image")
    @classmethod
    def _validate_cover_image(cls, v: str | None) -> str | None:
        if v is not None and isinstance(v, str) and v.strip().lower().startswith("data:"):
            raise ValueError(
                "cover_image cannot be an inline base64 data URI. Upload file via /files/upload or "
                "/products/{id}/files/cover_image and pass the returned URL."
            )
        return v
