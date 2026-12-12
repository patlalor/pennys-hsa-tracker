import json
import os
import re
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BeforeValidator
from sqlalchemy import Select, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from app.config import (
    COOKIE_SECURE,
    MAX_RECEIPT_BYTES,
    RECEIPTS_DIR,
    ROOT_DIR,
    SESSION_SECRET,
)
from app.database import (
    SQLITE_DATABASE_PATH,
    _chmod_if_owned,
    engine,
    get_db,
    initialize_schema,
)
from app.models import Expense, FamilyMember, Receipt, User
from app.security import (
    csrf_token,
    hash_password,
    normalize_email,
    valid_email,
    verify_csrf,
    verify_password,
)

CATEGORIES = {
    "medical": "Medical",
    "dental": "Dental",
    "vision": "Vision",
    "prescription": "Prescription",
    "other": "Other",
}
RELATIONSHIP_TYPES = {
    "spouse": "Spouse",
    "son": "Son",
    "daughter": "Daughter",
    "child": "Child",
    "parent": "Parent",
    "other": "Other",
}
DOCUMENT_TYPES = {
    "itemized_receipt": "Itemized receipt",
    "eob": "Explanation of benefits (EOB)",
    "proof_of_payment": "Proof of payment",
    "other": "Other",
}
ALLOWED_RECEIPTS = {
    ".pdf": (b"%PDF-", "application/pdf"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
}
templates = Jinja2Templates(directory=str(ROOT_DIR / "app" / "templates"))


def empty_year_as_none(value: object) -> object:
    return None if value == "" else value


YearFilter = Annotated[int | None, BeforeValidator(empty_year_as_none)]


@asynccontextmanager
async def lifespan(_: FastAPI):
    data_dir = ROOT_DIR / "data"
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _chmod_if_owned(data_dir, 0o700)
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    _chmod_if_owned(RECEIPTS_DIR, 0o700)
    initialize_schema()
    if SQLITE_DATABASE_PATH and SQLITE_DATABASE_PATH.exists():
        _chmod_if_owned(SQLITE_DATABASE_PATH, 0o600)
    yield


app = FastAPI(title="HSA Tracker", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="hsa_session",
    same_site="lax",
    https_only=COOKIE_SECURE,
)
app.mount("/static", StaticFiles(directory=str(ROOT_DIR / "app" / "static")), name="static")


def render(
    request: Request,
    template: str,
    *,
    status_code: int = 200,
    **context,
):
    context["csrf_token"] = csrf_token(request)
    return templates.TemplateResponse(
        request=request,
        name=template,
        context=context,
        status_code=status_code,
    )


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    user_id = request.session.get("user_id")
    if not isinstance(user_id, int):
        return None
    return db.get(User, user_id)


def require_user(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def parse_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid date.") from exc


def parse_money(value: str, label: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{label} must be a valid amount.") from exc
    if not amount.is_finite() or amount < 0 or amount > Decimal("99999999.99"):
        raise ValueError(f"{label} must be between $0.00 and $99,999,999.99.")
    if amount != amount.quantize(Decimal("0.01")):
        raise ValueError(f"{label} can have at most two decimal places.")
    return amount


def parse_expense_form(
    date_of_service: str,
    date_paid: str,
    provider: str,
    description: str,
    category: str,
    amount: str,
    reimbursed_amount: str,
    date_reimbursed: str,
    family_member_id: str,
) -> dict:
    provider = provider.strip()
    description = description.strip()
    if not provider or len(provider) > 160:
        raise ValueError("Provider is required and must be 160 characters or fewer.")
    if not description or len(description) > 500:
        raise ValueError("Description is required and must be 500 characters or fewer.")
    if category not in CATEGORIES:
        raise ValueError("Choose a valid expense category.")

    total = parse_money(amount, "Amount")
    reimbursed = parse_money(reimbursed_amount or "0", "Reimbursed amount")
    if total <= 0:
        raise ValueError("Amount must be greater than $0.00.")
    if reimbursed > total:
        raise ValueError("Reimbursed amount cannot exceed the expense amount.")
    service_date = parse_date(date_of_service, "Date of service")
    paid_date = parse_date(date_paid, "Date paid")
    reimbursed_date = parse_date(date_reimbursed, "Reimbursement date") if date_reimbursed else None
    if reimbursed > 0 and not reimbursed_date:
        raise ValueError("Enter a reimbursement date when any amount has been reimbursed.")
    if reimbursed_date and reimbursed_date < paid_date:
        raise ValueError("Reimbursement date cannot be before the date paid.")
    try:
        member_id = int(family_member_id) if family_member_id else None
    except ValueError as exc:
        raise ValueError("Choose a valid family member.") from exc
    if member_id is not None and member_id <= 0:
        raise ValueError("Choose a valid family member.")

    return {
        "date_of_service": service_date,
        "date_paid": paid_date,
        "provider": provider,
        "description": description,
        "category": category,
        "amount": total,
        "reimbursed_amount": reimbursed,
        "date_reimbursed": reimbursed_date,
        "family_member_id": member_id,
    }


def validate_family_member(db: Session, user_id: int, member_id: int | None) -> None:
    if member_id is not None and not db.scalar(
        select(FamilyMember.id).where(
            FamilyMember.id == member_id,
            FamilyMember.user_id == user_id,
        )
    ):
        raise ValueError("Choose a family member from your account.")


def expense_form_values(expense: Expense | None = None) -> dict:
    if not expense:
        return {
            "date_of_service": "",
            "date_paid": "",
            "provider": "",
            "description": "",
            "category": "",
            "amount": "",
            "reimbursed_amount": "0.00",
            "date_reimbursed": "",
            "family_member_id": "",
        }
    return {
        "date_of_service": expense.date_of_service.isoformat(),
        "date_paid": expense.date_paid.isoformat(),
        "provider": expense.provider,
        "description": expense.description,
        "category": expense.category,
        "amount": f"{expense.amount:.2f}",
        "reimbursed_amount": f"{expense.reimbursed_amount:.2f}",
        "date_reimbursed": expense.date_reimbursed.isoformat()
        if expense.date_reimbursed
        else "",
        "family_member_id": str(expense.family_member_id or ""),
    }


def expense_years(db: Session, user_id: int) -> list[int]:
    years = db.scalars(
        select(func.strftime("%Y", Expense.date_of_service))
        .where(Expense.user_id == user_id)
        .distinct()
    ).all() if engine.dialect.name == "sqlite" else db.scalars(
        select(func.extract("year", Expense.date_of_service))
        .where(Expense.user_id == user_id)
        .distinct()
    ).all()
    return sorted({int(year) for year in years if year is not None}, reverse=True)


def reimbursement_status(expense: Expense) -> str:
    if expense.reimbursed_amount == 0:
        return "Unreimbursed"
    if expense.reimbursed_amount == expense.amount:
        return "Fully reimbursed"
    return "Partially reimbursed"


def user_expense_query(user_id: int):
    return (
        select(Expense)
        .where(Expense.user_id == user_id)
        .options(
            selectinload(Expense.receipts),
            selectinload(Expense.family_member),
        )
        .order_by(Expense.date_of_service.desc(), Expense.id.desc())
    )


def apply_expense_filters(
    query: Select[tuple[Expense]],
    year: int | None,
    category: str | None,
    q: str,
    years: list[int],
) -> Select[tuple[Expense]]:
    if year and year in years:
        query = query.where(
            Expense.date_of_service >= date(year, 1, 1),
            Expense.date_of_service < date(year + 1, 1, 1),
        )
    if category in CATEGORIES:
        query = query.where(Expense.category == category)
    search = q.strip()
    if search:
        escaped = search.replace("%", r"\%").replace("_", r"\_")
        query = query.where(
            or_(
                Expense.provider.ilike(f"%{escaped}%"),
                Expense.description.ilike(f"%{escaped}%"),
            )
        )
    return query


def expense_detail_query(
    year: int | None, category: str | None, q: str
) -> str:
    return urlencode(
        {
            key: value
            for key, value in {
                "year": year,
                "category": category if category in CATEGORIES else None,
                "q": q.strip() or None,
            }.items()
            if value is not None
        }
    )


def expenses_list_url(
    year: int | None,
    category: str | None,
    q: str,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> str:
    query = expense_detail_query(year, category, q)
    if error:
        query = f"{query}&" if query else ""
        query += urlencode({"bulk_error": error})
    if notice:
        query = f"{query}&" if query else ""
        query += urlencode({"bulk_notice": notice})
    return f"/expenses?{query}" if query else "/expenses"


def neighboring_expense(
    db: Session,
    user_id: int,
    expense: Expense,
    year: int | None,
    category: str | None,
    q: str,
    years: list[int],
    *,
    newer: bool,
) -> Expense | None:
    query = apply_expense_filters(
        user_expense_query(user_id), year, category, q, years
    )
    if newer:
        query = query.where(
            or_(
                Expense.date_of_service > expense.date_of_service,
                (
                    Expense.date_of_service == expense.date_of_service
                )
                & (Expense.id > expense.id),
            )
        )
        query = query.order_by(None).order_by(
            Expense.date_of_service.asc(), Expense.id.asc()
        )
    else:
        query = query.where(
            or_(
                Expense.date_of_service < expense.date_of_service,
                (
                    Expense.date_of_service == expense.date_of_service
                )
                & (Expense.id < expense.id),
            )
        )
        query = query.order_by(None).order_by(
            Expense.date_of_service.desc(), Expense.id.desc()
        )
    return db.scalar(query.limit(1))


def get_owned_expense(db: Session, expense_id: int, user_id: int) -> Expense:
    expense = db.scalar(
        user_expense_query(user_id).where(Expense.id == expense_id)
    )
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")
    return expense


def get_owned_receipt(db: Session, receipt_id: int, user_id: int) -> Receipt:
    receipt = db.scalar(
        select(Receipt)
        .join(Expense)
        .where(Receipt.id == receipt_id, Expense.user_id == user_id)
    )
    if not receipt:
        raise HTTPException(status_code=404, detail="Receipt not found")
    return receipt


def receipt_file_response(receipt: Receipt, disposition: str) -> FileResponse:
    path = RECEIPTS_DIR / receipt.storage_key
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Receipt file is missing")
    return FileResponse(
        path,
        media_type=receipt.content_type,
        filename=receipt.original_name,
        content_disposition_type=disposition,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "frame-ancestors 'self'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/")
def dashboard(
    request: Request,
    year: YearFilter = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    years = expense_years(db, user.id)
    selected_year = year if year in years else (years[0] if years else date.today().year)
    selected_start = date(selected_year, 1, 1)
    selected_end = date(selected_year + 1, 1, 1)
    expenses = db.scalars(
        user_expense_query(user.id).where(
            Expense.date_of_service >= selected_start,
            Expense.date_of_service < selected_end,
        )
    ).all()
    summary = {
        "total": sum((expense.amount for expense in expenses), Decimal("0.00")),
        "reimbursed": sum(
            (expense.reimbursed_amount for expense in expenses), Decimal("0.00")
        ),
        "unreimbursed": sum(
            (expense.amount - expense.reimbursed_amount for expense in expenses),
            Decimal("0.00"),
        ),
    }

    all_expenses = db.scalars(user_expense_query(user.id)).all()
    yearly_totals: dict[int, dict[str, Decimal]] = {}
    for expense in all_expenses:
        totals = yearly_totals.setdefault(
            expense.date_of_service.year,
            {"total": Decimal("0.00"), "reimbursed": Decimal("0.00")},
        )
        totals["total"] += expense.amount
        totals["reimbursed"] += expense.reimbursed_amount
    chart_data = {
        "labels": [str(y) for y in sorted(yearly_totals)],
        "total": [float(yearly_totals[y]["total"]) for y in sorted(yearly_totals)],
        "unreimbursed": [
            float(yearly_totals[y]["total"] - yearly_totals[y]["reimbursed"])
            for y in sorted(yearly_totals)
        ],
    }
    return render(
        request,
        "dashboard.html",
        active="dashboard",
        years=years,
        selected_year=selected_year,
        summary=summary,
        expenses=expenses[:8],
        owner_label=user.nickname or user.full_name or user.email,
        detail_query=urlencode({"year": selected_year}),
        chart_json=json.dumps(chart_data),
        has_chart=bool(chart_data["labels"]),
        hsa_start=user.hsa_established_date,
        status_for=reimbursement_status,
    )


@app.get("/register")
def register_page(request: Request):
    return render(request, "auth.html", page="register", error=None)


@app.post("/register")
def register(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf)
    email = normalize_email(email)
    error = None
    if not valid_email(email) or len(email) > 254:
        error = "Enter a valid email address."
    elif len(password) < 12:
        error = "Password must be at least 12 characters."
    elif len(password) > 128:
        error = "Password must be 128 characters or fewer."
    elif db.scalar(select(User.id).where(User.email == email)):
        error = "An account with that email already exists."

    if error:
        return render(
            request, "auth.html", page="register", error=error, email=email, status_code=400
        )
    user = User(email=email, password_hash=hash_password(password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return render(
            request,
            "auth.html",
            page="register",
            error="An account with that email already exists.",
            email=email,
            status_code=400,
        )
    return RedirectResponse("/login?registered=1", status_code=303)


@app.get("/login")
def login_page(request: Request, registered: bool = False):
    return render(request, "auth.html", page="login", error=None, registered=registered)


@app.post("/login")
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf)
    user = db.scalar(select(User).where(User.email == normalize_email(email)))
    if not user or not verify_password(password, user.password_hash):
        return render(
            request,
            "auth.html",
            page="login",
            error="Email or password is incorrect.",
            email=email,
            status_code=400,
        )
    request.session.clear()
    request.session["user_id"] = user.id
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(
    request: Request,
    csrf: str = Form(..., alias="csrf_token"),
):
    verify_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


def family_members_for(db: Session, user_id: int) -> list[FamilyMember]:
    return db.scalars(
        select(FamilyMember)
        .where(FamilyMember.user_id == user_id)
        .order_by(FamilyMember.full_name, FamilyMember.id)
    ).all()


def render_account(
    request: Request,
    db: Session,
    user: User,
    *,
    saved: str | None = None,
    error: str | None = None,
    error_section: str | None = None,
    profile_values: dict | None = None,
    member_values: dict | None = None,
    status_code: int = 200,
):
    profile_values = profile_values or {
        "full_name": user.full_name or "",
        "nickname": user.nickname or "",
        "hsa_established_date": user.hsa_established_date.isoformat()
        if user.hsa_established_date
        else "",
    }
    member_values = member_values or {"full_name": "", "relationship_type": ""}
    saved_messages = {
        "profile": "Profile saved.",
        "password": "Password changed.",
        "member": "Family member added.",
    }
    return render(
        request,
        "account.html",
        active="account",
        user=user,
        family_members=family_members_for(db, user.id),
        relationship_types=RELATIONSHIP_TYPES,
        profile_values=profile_values,
        member_values=member_values,
        saved_message=saved_messages.get(saved),
        error=error,
        error_section=error_section,
        status_code=status_code,
    )


@app.get("/account")
def account_page(
    request: Request,
    saved: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    return render_account(request, db, user, saved=saved)


@app.post("/account/profile")
def update_profile(
    request: Request,
    full_name: str = Form(""),
    nickname: str = Form(""),
    hsa_established_date: str = Form(""),
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    values = {
        "full_name": full_name.strip(),
        "nickname": nickname.strip(),
        "hsa_established_date": hsa_established_date,
    }
    if not values["full_name"] or len(values["full_name"]) > 160:
        return render_account(
            request,
            db,
            user,
            error="Full name is required and must be 160 characters or fewer.",
            error_section="profile",
            profile_values=values,
            status_code=400,
        )
    if len(values["nickname"]) > 80:
        return render_account(
            request,
            db,
            user,
            error="Nickname must be 80 characters or fewer.",
            error_section="profile",
            profile_values=values,
            status_code=400,
        )
    try:
        established_date = (
            parse_date(hsa_established_date, "HSA establishment date")
            if hsa_established_date
            else None
        )
    except ValueError as exc:
        return render_account(
            request,
            db,
            user,
            error=str(exc),
            error_section="profile",
            profile_values=values,
            status_code=400,
        )

    user.full_name = values["full_name"]
    user.nickname = values["nickname"] or None
    user.hsa_established_date = established_date
    db.commit()
    return RedirectResponse("/account?saved=profile", status_code=303)


@app.post("/account/password")
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    error = None
    if not verify_password(current_password, user.password_hash):
        error = "Current password is incorrect."
    elif len(new_password) < 12:
        error = "New password must be at least 12 characters."
    elif len(new_password) > 128:
        error = "New password must be 128 characters or fewer."
    elif new_password != confirm_password:
        error = "New password confirmation does not match."
    if error:
        return render_account(
            request,
            db,
            user,
            error=error,
            error_section="password",
            status_code=400,
        )

    user.password_hash = hash_password(new_password)
    db.commit()
    return RedirectResponse("/account?saved=password", status_code=303)


@app.post("/account/family-members")
def add_family_member(
    request: Request,
    full_name: str = Form(...),
    relationship_type: str = Form(...),
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    full_name = full_name.strip()
    values = {"full_name": full_name, "relationship_type": relationship_type}
    if not full_name or len(full_name) > 160:
        return render_account(
            request,
            db,
            user,
            error="Member name is required and must be 160 characters or fewer.",
            error_section="member",
            member_values=values,
            status_code=400,
        )
    if relationship_type not in RELATIONSHIP_TYPES:
        return render_account(
            request,
            db,
            user,
            error="Choose a valid relationship.",
            error_section="member",
            member_values=values,
            status_code=400,
        )
    db.add(
        FamilyMember(
            user_id=user.id,
            full_name=full_name,
            relationship_type=relationship_type,
        )
    )
    db.commit()
    return RedirectResponse("/account?saved=member", status_code=303)


@app.get("/expenses")
def expenses_page(
    request: Request,
    year: YearFilter = None,
    category: str | None = None,
    q: str = "",
    bulk_error: str | None = None,
    bulk_notice: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    years = expense_years(db, user.id)
    query = user_expense_query(user.id)
    query = apply_expense_filters(query, year, category, q, years)
    records = db.scalars(query).all()
    context = {
        "active": "expenses",
        "expenses": records,
        "years": years,
        "selected_year": year,
        "selected_category": category or "",
        "search": q,
        "categories": CATEGORIES,
        "status_for": reimbursement_status,
        "hsa_start": user.hsa_established_date,
        "detail_query": expense_detail_query(year, category, q),
        "owner_label": user.nickname or user.full_name or user.email,
        "family_members": family_members_for(db, user.id),
        "bulk_error": bulk_error,
        "bulk_notice": bulk_notice,
    }
    if request.headers.get("HX-Request") == "true":
        return render(request, "expenses/_table.html", **context)
    return render(request, "expenses.html", **context)


@app.post("/expenses/bulk")
def bulk_expenses(
    request: Request,
    expense_ids: list[int] = Form(default=[]),
    action: str = Form(...),
    csrf: str = Form(..., alias="csrf_token"),
    year: YearFilter = Form(None),
    category: str = Form(""),
    q: str = Form(""),
    update_family_member: str | None = Form(None),
    family_member_id: str = Form(""),
    update_date_paid: str | None = Form(None),
    date_paid: str = Form(""),
    update_date_of_service: str | None = Form(None),
    date_of_service: str = Form(""),
    update_category: str | None = Form(None),
    bulk_category: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    ids = list(dict.fromkeys(expense_ids))
    if action not in {"update", "delete"}:
        return RedirectResponse(
            expenses_list_url(
                year,
                category,
                q,
                error="Choose a valid bulk action.",
            ),
            status_code=303,
        )
    if not ids:
        return RedirectResponse(
            expenses_list_url(
                year, category, q, error="Select at least one expense."
            ),
            status_code=303,
        )

    years = expense_years(db, user.id)
    query = apply_expense_filters(
        select(Expense).where(Expense.user_id == user.id),
        year,
        category,
        q,
        years,
    )
    expenses = db.scalars(
        query.where(Expense.id.in_(ids)).options(selectinload(Expense.receipts))
    ).all()
    if len(expenses) != len(ids):
        return RedirectResponse(
            expenses_list_url(
                year,
                category,
                q,
                error="One or more selected expenses are unavailable.",
            ),
            status_code=303,
        )

    if action == "delete":
        receipt_paths = [
            RECEIPTS_DIR / receipt.storage_key
            for expense in expenses
            for receipt in expense.receipts
        ]
        for expense in expenses:
            db.delete(expense)
        db.commit()
        for path in receipt_paths:
            path.unlink(missing_ok=True)
        return RedirectResponse(
            expenses_list_url(
                year,
                category,
                q,
                notice=f"Deleted {len(expenses)} expense(s).",
            ),
            status_code=303,
        )

    updates = {}
    try:
        if update_family_member:
            try:
                member_id = int(family_member_id) if family_member_id else None
            except ValueError as exc:
                raise ValueError("Choose a valid family member.") from exc
            if member_id is not None and member_id <= 0:
                raise ValueError("Choose a valid family member.")
            validate_family_member(db, user.id, member_id)
            updates["family_member_id"] = member_id
        if update_date_paid:
            if not date_paid:
                raise ValueError("Choose a paid date.")
            updates["date_paid"] = parse_date(date_paid, "Paid date")
        if update_date_of_service:
            if not date_of_service:
                raise ValueError("Choose a service date.")
            updates["date_of_service"] = parse_date(
                date_of_service, "Date of service"
            )
        if update_category:
            if bulk_category not in CATEGORIES:
                raise ValueError("Choose a valid category.")
            updates["category"] = bulk_category
        if not updates:
            raise ValueError("Select at least one field to update.")
        if "date_paid" in updates and any(
            expense.date_reimbursed
            and expense.date_reimbursed < updates["date_paid"]
            for expense in expenses
        ):
            raise ValueError(
                "Paid date cannot be after a selected expense's reimbursement date."
            )
    except ValueError as exc:
        return RedirectResponse(
            expenses_list_url(year, category, q, error=str(exc)),
            status_code=303,
        )

    for expense in expenses:
        for field, value in updates.items():
            setattr(expense, field, value)
    db.commit()
    return RedirectResponse(
        expenses_list_url(
            year,
            category,
            q,
            notice=f"Updated {len(expenses)} expense(s).",
        ),
        status_code=303,
    )


@app.get("/expenses/new")
def new_expense_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    return render(
        request,
        "expense_form.html",
        active="expenses",
        expense=None,
        values=expense_form_values(),
        error=None,
        categories=CATEGORIES,
        family_members=family_members_for(db, user.id),
        owner_label=user.nickname or user.full_name or user.email,
    )


def expense_form_arguments(
    date_of_service: str = Form(...),
    date_paid: str = Form(...),
    provider: str = Form(...),
    description: str = Form(...),
    category: str = Form(...),
    amount: str = Form(...),
    reimbursed_amount: str = Form("0"),
    date_reimbursed: str = Form(""),
    family_member_id: str = Form(""),
) -> dict:
    return {
        "date_of_service": date_of_service,
        "date_paid": date_paid,
        "provider": provider,
        "description": description,
        "category": category,
        "amount": amount,
        "reimbursed_amount": reimbursed_amount,
        "date_reimbursed": date_reimbursed,
        "family_member_id": family_member_id,
    }


@app.post("/expenses/new")
def create_expense(
    request: Request,
    csrf: str = Form(..., alias="csrf_token"),
    values: dict = Depends(expense_form_arguments),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    members = family_members_for(db, user.id)
    try:
        parsed = parse_expense_form(**values)
        validate_family_member(db, user.id, parsed["family_member_id"])
    except ValueError as exc:
        return render(
            request,
            "expense_form.html",
            active="expenses",
            expense=None,
            values=values,
            error=str(exc),
            categories=CATEGORIES,
            family_members=members,
            owner_label=user.nickname or user.full_name or user.email,
            status_code=400,
        )
    expense = Expense(user_id=user.id, **parsed)
    db.add(expense)
    db.commit()
    return RedirectResponse(f"/expenses/{expense.id}", status_code=303)


@app.get("/expenses/{expense_id}/edit")
def edit_expense_page(
    request: Request,
    expense_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    expense = get_owned_expense(db, expense_id, user.id)
    members = family_members_for(db, user.id)
    return render(
        request,
        "expense_form.html",
        active="expenses",
        expense=expense,
        values=expense_form_values(expense),
        error=None,
        categories=CATEGORIES,
        family_members=members,
        owner_label=user.nickname or user.full_name or user.email,
    )


@app.post("/expenses/{expense_id}/edit")
def update_expense(
    request: Request,
    expense_id: int,
    csrf: str = Form(..., alias="csrf_token"),
    values: dict = Depends(expense_form_arguments),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    expense = get_owned_expense(db, expense_id, user.id)
    members = family_members_for(db, user.id)
    try:
        parsed = parse_expense_form(**values)
        validate_family_member(db, user.id, parsed["family_member_id"])
    except ValueError as exc:
        return render(
            request,
            "expense_form.html",
            active="expenses",
            expense=expense,
            values=values,
            error=str(exc),
            categories=CATEGORIES,
            family_members=members,
            owner_label=user.nickname or user.full_name or user.email,
            status_code=400,
        )
    for field, value in parsed.items():
        setattr(expense, field, value)
    db.commit()
    return RedirectResponse(f"/expenses/{expense.id}", status_code=303)


@app.get("/expenses/{expense_id}")
def expense_detail(
    request: Request,
    expense_id: int,
    year: YearFilter = None,
    category: str | None = None,
    q: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    expense = get_owned_expense(db, expense_id, user.id)
    years = expense_years(db, user.id)
    return render(
        request,
        "expense_detail.html",
        active="expenses",
        expense=expense,
        status_for=reimbursement_status,
        document_types=DOCUMENT_TYPES,
        owner_label=user.nickname or user.full_name or user.email,
        before_hsa_start=bool(
            user.hsa_established_date
            and expense.date_of_service < user.hsa_established_date
        ),
        previous_expense=neighboring_expense(
            db, user.id, expense, year, category, q, years, newer=True
        ),
        next_expense=neighboring_expense(
            db, user.id, expense, year, category, q, years, newer=False
        ),
        detail_query=expense_detail_query(year, category, q),
    )


@app.post("/expenses/{expense_id}/delete")
def delete_expense(
    request: Request,
    expense_id: int,
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    expense = get_owned_expense(db, expense_id, user.id)
    keys = [receipt.storage_key for receipt in expense.receipts]
    db.delete(expense)
    db.commit()
    for key in keys:
        (RECEIPTS_DIR / key).unlink(missing_ok=True)
    return RedirectResponse("/expenses", status_code=303)


@app.post("/expenses/{expense_id}/receipts")
def upload_receipt(
    request: Request,
    expense_id: int,
    upload: UploadFile = File(...),
    document_type: str = Form(...),
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    expense = get_owned_expense(db, expense_id, user.id)
    if document_type not in DOCUMENT_TYPES:
        raise HTTPException(status_code=400, detail="Choose a valid document type.")
    extension = Path(upload.filename or "").suffix.lower()
    signature = ALLOWED_RECEIPTS.get(extension)
    if not signature:
        raise HTTPException(status_code=400, detail="Only PDF, PNG, and JPEG files are accepted.")
    contents = upload.file.read(MAX_RECEIPT_BYTES + 1)
    if len(contents) > MAX_RECEIPT_BYTES:
        raise HTTPException(status_code=413, detail="Receipt exceeds the 10 MB limit.")
    file_signature, content_type = signature
    if not contents.startswith(file_signature):
        raise HTTPException(status_code=400, detail="File content does not match its extension.")

    storage_key = f"{uuid4().hex}{extension}"
    destination = RECEIPTS_DIR / storage_key
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor = os.open(
        destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    with os.fdopen(file_descriptor, "wb") as stored_file:
        stored_file.write(contents)
    original_name = Path(upload.filename or f"receipt{extension}").name
    original_name = re.sub(r"[\x00-\x1f\x7f]", "", original_name)[:255] or f"receipt{extension}"
    receipt = Receipt(
        expense_id=expense.id,
        original_name=original_name,
        storage_key=storage_key,
        content_type=content_type,
        size_bytes=len(contents),
        document_type=document_type,
    )
    db.add(receipt)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        destination.unlink(missing_ok=True)
        raise
    return RedirectResponse(f"/expenses/{expense.id}", status_code=303)


@app.get("/receipts/{receipt_id}")
def download_receipt(
    receipt_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    receipt = get_owned_receipt(db, receipt_id, user.id)
    return receipt_file_response(receipt, "attachment")


@app.get("/receipts/{receipt_id}/view")
def view_receipt(
    receipt_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    receipt = get_owned_receipt(db, receipt_id, user.id)
    return receipt_file_response(receipt, "inline")


@app.post("/receipts/{receipt_id}/delete")
def delete_receipt(
    request: Request,
    receipt_id: int,
    csrf: str = Form(..., alias="csrf_token"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    verify_csrf(request, csrf)
    receipt = get_owned_receipt(db, receipt_id, user.id)
    expense_id = receipt.expense_id
    path = RECEIPTS_DIR / receipt.storage_key
    db.delete(receipt)
    db.commit()
    path.unlink(missing_ok=True)
    return RedirectResponse(f"/expenses/{expense_id}", status_code=303)
