import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, undefer

from app.core.database import get_db
from app.core.files import decode_data_url, delete_replaced_file, save_bytes
from app.core.deps import FILTER_OPTION_READERS, require_any_permission, require_entitlement, require_permission, require_unlocked_org
from app.schemas.options import IdNameOption
from app.models import Brand, Category, SubcategoryVariant, User
from app.models.category import SUBCATEGORY_NAME_INDEX, TOP_LEVEL_NAME_INDEX
from app.models.subcategory_variant import name_key
from app.schemas.brand import BrandOut
from app.schemas.catalog_hierarchy import CategoryBrandsReplace
from app.services import catalog_hierarchy_service
from app.schemas.category import (
    BulkDelete,
    BulkDeleteResult,
    CategoryCreate,
    CategoryOut,
    CategoryUpdate,
)
from app.schemas.subcategory_variant import (
    SubcategoryVariantCreate,
    SubcategoryVariantOut,
    SubcategoryVariantUpdate,
)

_log = logging.getLogger("crm.categories")

router = APIRouter(
    prefix="/categories",
    tags=["categories"],
    dependencies=[Depends(require_entitlement("erp.categories"))],
)

# Categories are part of product management — gated by the `products` module.
_view = require_permission("categories", "view")
_create = require_permission("categories", "create")
_edit = require_permission("categories", "edit")
_delete = require_permission("categories", "delete")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _owned(db: Session, category_id: str, org_id: str) -> Category:
    cat = db.get(Category, category_id)
    if cat is None or cat.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    return cat


def _validate_parent(db: Session, org_id: str, parent_id: str | None, category: Category | None = None) -> None:
    """Category -> Sub Category is one level deep: a parent must be a top-level category of
    this firm, never the category itself, and a category that already has sub categories
    cannot become one."""
    if parent_id is None:
        return
    parent = db.get(Category, parent_id)
    if parent is None or parent.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="parent_id is not a category in your firm")
    if category is not None and parent.id == category.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A category cannot be its own parent")
    if parent.parent_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="parent_id must be a top-level category; a sub category cannot have sub categories",
        )
    if category is not None and db.query(Category.id).filter(Category.parent_id == category.id).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This category has sub categories, so it cannot become a sub category itself",
        )


DUPLICATE_TOP_LEVEL = "A category with this name already exists"
DUPLICATE_SUBCATEGORY = "This parent already has a subcategory with this name"


def _normalized(name: str) -> str:
    return name.strip().lower()


def _sibling_query(db: Session, org_id: str, parent_id: str | None, name: str):
    """Categories the name must not repeat among: the firm's top-level categories, or the
    sub categories of one parent. Compared trimmed and case-insensitively -- the same
    expression the two unique indexes are built on."""
    query = db.query(Category.id).filter(
        Category.organization_id == org_id,
        func.lower(func.trim(Category.name)) == _normalized(name),
    )
    if parent_id is None:
        return query.filter(Category.parent_id.is_(None))
    return query.filter(Category.parent_id == parent_id)


def _duplicate_detail(parent_id: str | None) -> str:
    return DUPLICATE_TOP_LEVEL if parent_id is None else DUPLICATE_SUBCATEGORY


def _reject_duplicate_name(
    db: Session, org_id: str, parent_id: str | None, name: str, exclude_id: str | None = None
) -> None:
    query = _sibling_query(db, org_id, parent_id, name)
    if exclude_id is not None:
        query = query.filter(Category.id != exclude_id)
    if query.first() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_duplicate_detail(parent_id))


def _is_name_index_violation(exc: IntegrityError) -> bool:
    """Only a violation of one of the two category-name indexes is a duplicate name; any
    other integrity error (a foreign key, a NOT NULL) is not, and is re-raised as is."""
    message = str(getattr(exc, "orig", exc))
    return TOP_LEVEL_NAME_INDEX in message or SUBCATEGORY_NAME_INDEX in message


def _store_inline_image(db: Session, org_id: str, user_id: str, value: str | None) -> str | None:
    """A base64 `data:image/...` value is saved as a stored file and replaced by its
    /files/{id} link, so GET /categories stays small. The file goes to R2 when R2 is
    configured, otherwise into the stored_files table (app.core.files._persist).

    Never fails the category save: a value that is not a base64 image, or one that cannot
    be stored (R2 error, storage quota, bad data), is kept exactly as it was sent, and the
    reason is logged. Such a value can still be converted later with
    `python -m app.scripts.convert_inline_uploads --only Category`."""
    if not isinstance(value, str) or not value.lstrip().lower().startswith("data:image/"):
        return value
    decoded = decode_data_url(value.strip())
    if decoded is None:
        _log.warning("Category image kept inline: not a readable data URL (org=%s)", org_id)
        return value
    content, content_type = decoded
    ext = content_type.split("/", 1)[1].split("+", 1)[0] or "img"
    try:
        with db.begin_nested():  # a failure rolls back only this file, never the category
            return save_bytes(db, org_id, content, f"category-image.{ext}", content_type,
                              uploaded_by_user_id=user_id)
    except Exception as exc:  # noqa: BLE001 -- by design: the save must still succeed
        _log.warning("Category image kept inline: could not store it (org=%s): %s", org_id, exc)
        return value


def _commit_category(db: Session, cat: Category) -> None:
    """Commit. Two requests saving the same name at once both pass the pre-check; the
    unique index stops the second, which then gets the same 409 the pre-check gives."""
    parent_id = cat.parent_id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if _is_name_index_violation(exc):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_duplicate_detail(parent_id)) from None
        raise


@router.post("", response_model=CategoryOut, status_code=status.HTTP_201_CREATED)
def create_category(
    payload: CategoryCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Category:
    org_id = _org_id(user)
    _validate_parent(db, org_id, payload.parent_id)
    _reject_duplicate_name(db, org_id, payload.parent_id, payload.name)
    data = payload.model_dump()
    data["image"] = _store_inline_image(db, org_id, user.id, data.get("image"))
    cat = Category(organization_id=org_id, **data)
    db.add(cat)
    _commit_category(db, cat)
    db.refresh(cat)
    return cat


@router.post("/bulk-delete", response_model=BulkDeleteResult)
@router.delete("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_categories(

    payload: BulkDelete,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    org_id = _org_id(user)
    deleted = (
        db.query(Category)
        .filter(Category.organization_id == org_id, Category.id.in_(payload.ids))
        .delete(synchronize_session=False)
    )
    db.commit()
    return BulkDeleteResult(deleted=deleted)


@router.get("", response_model=list[CategoryOut])
def list_categories(
    user: User = Depends(_view),
    search: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    parent_id: str | None = Query(default=None, description="Only the sub categories of this category"),
    top_level: bool | None = Query(
        default=None, description="true: only top-level categories; false: only sub categories"
    ),
    name: str | None = Query(
        default=None,
        description="Exact name, trimmed and case-insensitive. A sub category name can exist under "
                    "several parents: pass parent_id to resolve one, otherwise every match is "
                    "returned (each with parent_id / parent_name) and none is picked for you.",
    ),
    db: Session = Depends(get_db),
) -> list[Category]:
    org_id = _org_id(user)
    # Category.parent is joined eagerly, so parent_name costs no extra query per row.
    # image is deferred on the model (it is never needed through a product); the list
    # returns it, so it is read here in the same query, not one query per row.
    query = db.query(Category).options(undefer(Category.image)).filter(Category.organization_id == org_id)
    if parent_id:
        query = query.filter(Category.parent_id == parent_id)
    if top_level is True:
        query = query.filter(Category.parent_id.is_(None))
    elif top_level is False:
        query = query.filter(Category.parent_id.is_not(None))
    if name is not None and name.strip():
        query = query.filter(func.lower(func.trim(Category.name)) == _normalized(name))
    if search:
        like = f"%{search}%"
        query = query.filter(or_(Category.name.ilike(like), Category.description.ilike(like)))
    if is_active is not None:
        query = query.filter(Category.is_active == is_active)
    return query.order_by(Category.name).all()


@router.get("/options", response_model=list[IdNameOption])
def category_options(
    user: User = Depends(require_any_permission(*FILTER_OPTION_READERS)),
    parent_id: str | None = Query(default=None, description="Only the sub categories of this category"),
    top_level: bool | None = Query(default=None, description="true: only top-level; false: only sub categories"),
    db: Session = Depends(get_db),
) -> list[Category]:
    """Category picker for report / GST / invoice filters: id and name only. Readable with
    Products, Reports, GST or Invoices > View."""
    query = db.query(Category).filter(Category.organization_id == _org_id(user))
    if parent_id:
        query = query.filter(Category.parent_id == parent_id)
    if top_level is True:
        query = query.filter(Category.parent_id.is_(None))
    elif top_level is False:
        query = query.filter(Category.parent_id.is_not(None))
    return query.order_by(Category.name, Category.id).all()


@router.get("/{category_id}", response_model=CategoryOut)
def get_category(category_id: str, user: User = Depends(_view), db: Session = Depends(get_db)) -> Category:
    return _owned(db, category_id, _org_id(user))


@router.patch("/{category_id}", response_model=CategoryOut)
def update_category(
    category_id: str,
    payload: CategoryUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Category:
    org_id = _org_id(user)
    cat = _owned(db, category_id, org_id)
    data = payload.model_dump(exclude_unset=True)
    if "parent_id" in data:
        _validate_parent(db, org_id, data["parent_id"], cat)
    if "name" in data and data["name"] is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="name cannot be null")
    # A rename, a move to another parent, or both: check the name among its new siblings.
    if "name" in data or "parent_id" in data:
        new_name = data.get("name", cat.name)
        new_parent = data.get("parent_id", cat.parent_id)
        _reject_duplicate_name(db, org_id, new_parent, new_name, exclude_id=cat.id)
    old_image = cat.image if "image" in data else None
    if "image" in data:
        data["image"] = _store_inline_image(db, org_id, user.id, data["image"])
    for field, value in data.items():
        setattr(cat, field, value)
    _commit_category(db, cat)
    if old_image and old_image != cat.image:
        # The replaced image file, only if it is this firm's and nothing else uses it.
        delete_replaced_file(db, old_image, org_id)
    db.refresh(cat)
    return cat


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(
    category_id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    cat = _owned(db, category_id, _org_id(user))
    db.delete(cat)  # products in this category get category_id set to NULL (FK ON DELETE SET NULL)
    db.commit()


# ------------------------------ Category Brands ------------------------------
# Which brands apply to a top-level category -- the same brand_categories mapping that
# /brands/{brand_id}/categories manages from the brand side.


def _top_level(db: Session, category_id: str, org_id: str) -> Category:
    cat = _owned(db, category_id, org_id)
    if cat.parent_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=catalog_hierarchy_service.SUBCATEGORY_MAPPING_DETAIL,
        )
    return cat


@router.get("/{category_id}/brands", response_model=list[BrandOut])
def list_category_brands(
    category_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[Brand]:
    """The active brands a product in this category can be given, by name: the mapped
    ones, or every active brand of the firm while the category has no mappings."""
    org_id = _org_id(user)
    cat = _top_level(db, category_id, org_id)
    return catalog_hierarchy_service.selectable_brands(db, org_id, cat.id)


@router.put("/{category_id}/brands", response_model=list[BrandOut])
def replace_category_brands(
    category_id: str,
    payload: CategoryBrandsReplace,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> list[Brand]:
    """Replace the category's complete brand mapping set. Repeated ids count once; an empty
    list removes every mapping, so the category offers every active brand again. Returns
    the mapped brands by name, inactive ones included. Products are never changed."""
    org_id = _org_id(user)
    cat = _top_level(db, category_id, org_id)
    try:
        brands = catalog_hierarchy_service.replace_category_brands(db, org_id, cat, payload.brand_ids)
        db.commit()
    except IntegrityError:  # a concurrent request mapped the same brand first
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The category's brands were changed by another request; retry",
        )
    return brands


# ------------------------- Sub category Product Types -------------------------
# The options a sub category offers as a product's Product Type (Casual Footwear ->
# Shoe / Cheppal / Sandal). Not ProductVariant: these are category master data.


def _subcategory(db: Session, subcategory_id: str, org_id: str) -> Category:
    """The firm's own sub category -- a category whose parent is one of its top-level ones."""
    sub = _owned(db, subcategory_id, org_id)
    parent = db.get(Category, sub.parent_id) if sub.parent_id else None
    if parent is None or parent.organization_id != org_id or parent.parent_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Product Types can only be configured on a sub category",
        )
    return sub


def _owned_variant(db: Session, sub: Category, variant_id: str) -> SubcategoryVariant:
    variant = db.get(SubcategoryVariant, variant_id)
    if variant is None or variant.subcategory_id != sub.id or variant.organization_id != sub.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product Type not found in this sub category")
    return variant


_DUPLICATE = "A Product Type with this name already exists in this sub category"


def _reject_duplicate(db: Session, sub: Category, name: str, exclude_id: str | None = None) -> None:
    query = db.query(SubcategoryVariant.id).filter(
        SubcategoryVariant.organization_id == sub.organization_id,
        SubcategoryVariant.subcategory_id == sub.id,
        SubcategoryVariant.name_key == name_key(name),
    )
    if exclude_id is not None:
        query = query.filter(SubcategoryVariant.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_DUPLICATE)


def _commit_variant(db: Session, variant: SubcategoryVariant) -> SubcategoryVariant:
    try:
        db.commit()
    except IntegrityError:  # a concurrent request saved the same name first
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_DUPLICATE)
    db.refresh(variant)
    return variant


@router.get("/{subcategory_id}/variants", response_model=list[SubcategoryVariantOut])
def list_subcategory_variants(
    subcategory_id: str,
    include_inactive: bool = Query(default=False, description="Also list deactivated Product Types"),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[SubcategoryVariant]:
    """The sub category's Product Types, in display order -- an empty list when none are set up."""
    sub = _subcategory(db, subcategory_id, _org_id(user))
    query = db.query(SubcategoryVariant).filter(
        SubcategoryVariant.organization_id == sub.organization_id, SubcategoryVariant.subcategory_id == sub.id
    )
    if not include_inactive:
        query = query.filter(SubcategoryVariant.is_active.is_(True))
    return query.order_by(SubcategoryVariant.sort_order, SubcategoryVariant.name).all()


@router.post("/{subcategory_id}/variants", response_model=SubcategoryVariantOut, status_code=status.HTTP_201_CREATED)
def create_subcategory_variant(
    subcategory_id: str,
    payload: SubcategoryVariantCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> SubcategoryVariant:
    """Add a Product Type to a sub category. Names are unique within the sub category,
    ignoring case (409 otherwise); another sub category may reuse one."""
    sub = _subcategory(db, subcategory_id, _org_id(user))
    _reject_duplicate(db, sub, payload.name)
    variant = SubcategoryVariant(
        organization_id=sub.organization_id, subcategory_id=sub.id, name=payload.name,
        name_key=name_key(payload.name), sort_order=payload.sort_order,
    )
    db.add(variant)
    return _commit_variant(db, variant)


@router.patch("/{subcategory_id}/variants/{variant_id}", response_model=SubcategoryVariantOut)
def update_subcategory_variant(
    subcategory_id: str,
    variant_id: str,
    payload: SubcategoryVariantUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> SubcategoryVariant:
    """Rename, reorder, or deactivate (`is_active: false`) a Product Type. A deactivated
    one can no longer be chosen for a product; products that already use it keep it."""
    sub = _subcategory(db, subcategory_id, _org_id(user))
    variant = _owned_variant(db, sub, variant_id)
    data = payload.model_dump(exclude_unset=True)
    if data.get("name") is not None:
        _reject_duplicate(db, sub, data["name"], exclude_id=variant.id)
        variant.name, variant.name_key = data["name"], name_key(data["name"])
    if data.get("is_active") is not None:
        variant.is_active = data["is_active"]
    if data.get("sort_order") is not None:
        variant.sort_order = data["sort_order"]
    return _commit_variant(db, variant)
