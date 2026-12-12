import os
import re
import tempfile
from pathlib import Path
from decimal import Decimal

os.environ.setdefault("SESSION_SECRET", "test-session-secret-that-is-long-enough")
TEST_DIR = tempfile.TemporaryDirectory(prefix="hsa-tracker-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(TEST_DIR.name) / 'test.db'}"
os.environ["RECEIPTS_DIR"] = str(Path(TEST_DIR.name) / "receipts")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select

from app.database import Base, SessionLocal, _chmod_if_owned, engine, initialize_schema
from app.main import app
from app.models import FamilyMember

client = TestClient(app)


def setup_function():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    receipts_dir = Path(os.environ["RECEIPTS_DIR"])
    receipts_dir.mkdir(parents=True, exist_ok=True)
    for file in receipts_dir.iterdir():
        if file.is_file():
            file.unlink()


def csrf(response):
    return re.search(
        r'name="csrf_token" value="([^"]+)"', response.text
    ).group(1)


def create_account(email="owner@example.com"):
    page = client.get("/register")
    response = client.post(
        "/register",
        data={
            "csrf_token": csrf(page),
            "email": email,
            "password": "a-very-long-test-password",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = client.get("/login")
    response = client.post(
        "/login",
        data={
            "csrf_token": csrf(page),
            "email": email,
            "password": "a-very-long-test-password",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def add_expense(
    amount="125.50",
    reimbursed="25.50",
    date_of_service="2023-02-10",
    provider="North Clinic",
    family_member_id="",
):
    page = client.get("/expenses/new")
    return client.post(
        "/expenses/new",
        data={
            "csrf_token": csrf(page),
            "date_of_service": date_of_service,
            "date_paid": "2023-02-12",
            "provider": provider,
            "description": "Annual checkup",
            "category": "medical",
            "amount": amount,
            "reimbursed_amount": reimbursed,
            "date_reimbursed": "2024-01-03" if Decimal(reimbursed) > 0 else "",
            "family_member_id": str(family_member_id),
        },
        follow_redirects=False,
    )


def test_registration_login_and_yearly_summary():
    landing = client.get("/login")
    assert "Your HSA records, in one place." in landing.text
    assert "Keep documents nearby" in landing.text
    assert "Organize for family" in landing.text
    assert '<form method="post" action="/login"' in landing.text

    create_account()
    response = add_expense()
    assert response.status_code == 303
    dashboard = client.get("/?year=2023")
    assert "$125.50" in dashboard.text
    assert "$25.50" in dashboard.text
    assert "$100.00" in dashboard.text


def test_expense_list_filters_by_service_year():
    create_account()
    add_expense(date_of_service="2023-02-10", provider="Old Clinic")
    add_expense(date_of_service="2024-06-05", provider="New Clinic")

    older_year = client.get("/expenses?year=2023")
    newer_year = client.get("/expenses?year=2024")
    all_years = client.get("/expenses?year=")
    filtered = client.get("/expenses?year=2023&category=medical&q=Old")
    assert all_years.status_code == 200
    assert "Old Clinic" in all_years.text
    assert "New Clinic" in all_years.text
    assert "Old Clinic" in older_year.text
    assert "New Clinic" not in older_year.text
    assert "New Clinic" in newer_year.text
    assert "Old Clinic" not in newer_year.text
    assert "Old Clinic" in filtered.text
    assert "New Clinic" not in filtered.text
    assert "Clear filters" in filtered.text
    assert "Old Clinic" in client.get("/expenses").text
    assert "New Clinic" in client.get("/expenses").text
    bulk_details = re.search(
        r'<details class="bulk-disclosure"([^>]*)>', filtered.text
    )
    assert bulk_details and "open" not in bulk_details.group(1)


def test_bulk_update_and_delete_only_selected_expenses():
    create_account()
    account = client.get("/account")
    client.post(
        "/account/family-members",
        data={
            "csrf_token": csrf(account),
            "full_name": "Trenton Lalor",
            "relationship_type": "son",
        },
        follow_redirects=False,
    )
    with SessionLocal() as db:
        son_id = db.scalar(
            select(FamilyMember.id).where(FamilyMember.full_name == "Trenton Lalor")
        )

    selected_ids = []
    for service_date, provider in (
        ("2023-01-05", "Selected Clinic One"),
        ("2023-02-05", "Selected Clinic Two"),
    ):
        response = add_expense(
            amount="40.00",
            reimbursed="0",
            date_of_service=service_date,
            provider=provider,
        )
        selected_ids.append(int(response.headers["location"].rsplit("/", 1)[1]))
    unselected_response = add_expense(
        amount="40.00",
        reimbursed="0",
        date_of_service="2023-03-05",
        provider="Leave Alone Clinic",
    )
    unselected_id = int(unselected_response.headers["location"].rsplit("/", 1)[1])

    filtered_page = client.get("/expenses?year=2023")
    updated = client.post(
        "/expenses/bulk",
        data={
            "csrf_token": csrf(filtered_page),
            "year": "2023",
            "category": "",
            "q": "",
            "action": "update",
            "expense_ids": [str(selected_ids[0]), str(selected_ids[1])],
            "update_family_member": "1",
            "family_member_id": str(son_id),
            "update_date_paid": "1",
            "date_paid": "2024-02-01",
            "update_date_of_service": "1",
            "date_of_service": "2023-08-01",
            "update_category": "1",
            "bulk_category": "dental",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303
    assert "year=2023" in updated.headers["location"]
    assert "Updated 2 expense(s)." in client.get(updated.headers["location"]).text
    for expense_id in selected_ids:
        detail = client.get(f"/expenses/{expense_id}")
        assert "2024-02-01" in detail.text
        assert "2023-08-01" in detail.text
        assert "Trenton Lalor (Son)" in detail.text
        assert "Dental" in detail.text
    untouched = client.get(f"/expenses/{unselected_id}")
    assert "Leave Alone Clinic" in untouched.text
    assert "2023-03-05" in untouched.text
    assert "Trenton Lalor (Son)" not in untouched.text

    receipt_page = client.get(f"/expenses/{selected_ids[0]}")
    uploaded = client.post(
        f"/expenses/{selected_ids[0]}/receipts",
        data={
            "csrf_token": csrf(receipt_page),
            "document_type": "itemized_receipt",
        },
        files={"upload": ("bulk-delete.pdf", b"%PDF-1.7 bulk", "application/pdf")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303
    assert len(list(Path(os.environ["RECEIPTS_DIR"]).iterdir())) == 1

    filtered_page = client.get("/expenses?year=2023")
    deleted = client.post(
        "/expenses/bulk",
        data={
            "csrf_token": csrf(filtered_page),
            "year": "2023",
            "category": "",
            "q": "",
            "action": "delete",
            "expense_ids": [str(selected_ids[0]), str(selected_ids[1])],
        },
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert "Deleted 2 expense(s)." in client.get(deleted.headers["location"]).text
    remaining = client.get("/expenses?year=2023")
    assert "Leave Alone Clinic" in remaining.text
    assert "Selected Clinic One" not in remaining.text
    assert "Selected Clinic Two" not in remaining.text
    assert list(Path(os.environ["RECEIPTS_DIR"]).iterdir()) == []


def test_bulk_delete_rejects_another_users_expense():
    create_account()
    other = TestClient(app)
    page = other.get("/register")
    other.post(
        "/register",
        data={
            "csrf_token": csrf(page),
            "email": "other@example.com",
            "password": "another-long-test-password",
        },
        follow_redirects=False,
    )
    page = other.get("/login")
    other.post(
        "/login",
        data={
            "csrf_token": csrf(page),
            "email": "other@example.com",
            "password": "another-long-test-password",
        },
        follow_redirects=False,
    )
    foreign_response = other.get("/expenses/new")
    foreign_page = other.post(
        "/expenses/new",
        data={
            "csrf_token": csrf(foreign_response),
            "date_of_service": "2023-02-10",
            "date_paid": "2023-02-12",
            "provider": "Private Clinic",
            "description": "Other user's expense",
            "category": "medical",
            "amount": "40.00",
            "reimbursed_amount": "0",
        },
        follow_redirects=False,
    )
    foreign_id = int(foreign_page.headers["location"].rsplit("/", 1)[1])

    owner_page = client.get("/expenses")
    rejected = client.post(
        "/expenses/bulk",
        data={
            "csrf_token": csrf(owner_page),
            "action": "delete",
            "expense_ids": [str(foreign_id)],
        },
        follow_redirects=False,
    )
    assert rejected.status_code == 303
    assert "unavailable" in rejected.headers["location"]
    assert other.get(f"/expenses/{foreign_id}").status_code == 200


def test_bulk_actions_require_selection_and_an_update_field():
    create_account()
    response = add_expense(amount="40.00", reimbursed="0")
    expense_id = int(response.headers["location"].rsplit("/", 1)[1])
    page = client.get("/expenses")

    no_selection = client.post(
        "/expenses/bulk",
        data={"csrf_token": csrf(page), "action": "delete"},
        follow_redirects=False,
    )
    assert no_selection.status_code == 303
    assert "Select+at+least+one+expense" in no_selection.headers["location"]

    no_fields = client.post(
        "/expenses/bulk",
        data={
            "csrf_token": csrf(page),
            "action": "update",
            "expense_ids": [str(expense_id)],
        },
        follow_redirects=False,
    )
    assert no_fields.status_code == 303
    assert "Select+at+least+one+field" in no_fields.headers["location"]
    assert client.get(f"/expenses/{expense_id}").status_code == 200


def test_record_detail_navigation_preserves_filtered_list_order():
    create_account()
    old_response = add_expense(
        amount="40.00",
        reimbursed="0",
        date_of_service="2023-01-05",
        provider="Old Clinic",
    )
    middle_response = add_expense(
        amount="40.00",
        reimbursed="0",
        date_of_service="2023-06-05",
        provider="Middle Clinic",
    )
    new_response = add_expense(
        amount="40.00",
        reimbursed="0",
        date_of_service="2023-06-05",
        provider="New Clinic",
    )
    add_expense(
        amount="40.00",
        reimbursed="0",
        date_of_service="2024-01-05",
        provider="Other Year Clinic",
    )
    old_id = int(old_response.headers["location"].rsplit("/", 1)[1])
    middle_id = int(middle_response.headers["location"].rsplit("/", 1)[1])
    new_id = int(new_response.headers["location"].rsplit("/", 1)[1])

    middle_detail = client.get(f"/expenses/{middle_id}?year=2023")
    assert f'href="/expenses/{new_id}?year=2023"' in middle_detail.text
    assert f'href="/expenses/{old_id}?year=2023"' in middle_detail.text
    assert "Other Year Clinic" not in middle_detail.text

    newest_detail = client.get(f"/expenses/{new_id}?year=2023")
    oldest_detail = client.get(f"/expenses/{old_id}?year=2023")
    assert "Newest matching record" in newest_detail.text
    assert "Oldest matching record" in oldest_detail.text
    assert f'href="/expenses/{middle_id}?year=2023"' in newest_detail.text
    assert f'href="/expenses/{middle_id}?year=2023"' in oldest_detail.text


def test_app_startup_initializes_private_receipt_storage():
    with TestClient(app) as startup_client:
        assert startup_client.get("/login").status_code == 200
    assert Path(os.environ["RECEIPTS_DIR"]).is_dir()
    assert Path(os.environ["RECEIPTS_DIR"]).stat().st_mode & 0o777 == 0o700


def test_static_asset_urls_are_root_relative():
    response = client.get("/login")

    assert response.status_code == 200
    assert 'src="/static/theme.js"' in response.text
    assert 'href="/static/style.css"' in response.text


def test_chmod_if_owned_skips_paths_owned_by_another_user(tmp_path, monkeypatch):
    original_mode = tmp_path.stat().st_mode & 0o777
    owner_uid = tmp_path.stat().st_uid
    monkeypatch.setattr("app.database.os.geteuid", lambda: owner_uid + 1)

    _chmod_if_owned(tmp_path, 0o700)

    assert tmp_path.stat().st_mode & 0o777 == original_mode


def test_hsa_establishment_date_flags_earlier_service_dates():
    create_account()
    page = client.get("/account")
    response = client.post(
        "/account/profile",
        data={
            "csrf_token": csrf(page),
            "full_name": "Avery Owner",
            "nickname": "",
            "hsa_established_date": "2023-03-01",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    response = add_expense(amount="40.00", reimbursed="0")
    expense_id = int(response.headers["location"].rsplit("/", 1)[1])
    assert "before the HSA establishment date" in client.get(
        f"/expenses/{expense_id}"
    ).text


def test_profile_and_password_can_be_updated():
    create_account()
    page = client.get("/account")
    response = client.post(
        "/account/profile",
        data={
            "csrf_token": csrf(page),
            "full_name": "Jordan Lalor",
            "nickname": "Jordy",
            "hsa_established_date": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    account = client.get("/account")
    assert "Jordan Lalor" in account.text
    assert "Jordy" in account.text
    password_details = re.search(
        r'<details class="[^"]*password-disclosure"([^>]*)>', account.text
    )
    assert password_details and "open" not in password_details.group(1)

    response = client.post(
        "/account/password",
        data={
            "csrf_token": csrf(account),
            "current_password": "a-very-long-test-password",
            "new_password": "a-new-long-test-password",
            "confirm_password": "a-different-long-password",
        },
    )
    assert response.status_code == 400
    assert "confirmation does not match" in response.text
    password_details = re.search(
        r'<details class="[^"]*password-disclosure"([^>]*)>', response.text
    )
    assert password_details and "open" in password_details.group(1)

    account = client.get("/account")
    response = client.post(
        "/account/password",
        data={
            "csrf_token": csrf(account),
            "current_password": "a-very-long-test-password",
            "new_password": "a-new-long-test-password",
            "confirm_password": "a-new-long-test-password",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    page = client.get("/account")
    client.post("/logout", data={"csrf_token": csrf(page)}, follow_redirects=False)
    page = client.get("/login")
    old_password = client.post(
        "/login",
        data={
            "csrf_token": csrf(page),
            "email": "owner@example.com",
            "password": "a-very-long-test-password",
        },
        follow_redirects=False,
    )
    assert old_password.status_code == 400
    page = client.get("/login")
    new_password = client.post(
        "/login",
        data={
            "csrf_token": csrf(page),
            "email": "owner@example.com",
            "password": "a-new-long-test-password",
        },
        follow_redirects=False,
    )
    assert new_password.status_code == 303


def test_expenses_can_be_assigned_to_owned_family_members():
    create_account()
    page = client.get("/account")
    for name, relationship in (
        ("Trenton Lalor", "son"),
        ("Penelope Lalor", "daughter"),
        ("Erica Lalor", "spouse"),
    ):
        response = client.post(
            "/account/family-members",
            data={
                "csrf_token": csrf(page),
                "full_name": name,
                "relationship_type": relationship,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        page = client.get("/account")
    assert all(name in page.text for name in ("Trenton Lalor", "Penelope Lalor", "Erica Lalor"))

    with SessionLocal() as db:
        son_id = db.scalar(
            select(FamilyMember.id).where(FamilyMember.full_name == "Trenton Lalor")
        )

    response = add_expense(
        amount="40.00",
        reimbursed="0",
        family_member_id=son_id,
    )
    expense_id = int(response.headers["location"].rsplit("/", 1)[1])
    detail = client.get(f"/expenses/{expense_id}")
    assert "Trenton Lalor (Son)" in detail.text
    assert "Trenton Lalor (Son)" in client.get("/expenses").text
    assert f'value="{son_id}" selected' in client.get(
        f"/expenses/{expense_id}/edit"
    ).text

    other = TestClient(app)
    other_page = other.get("/register")
    other.post(
        "/register",
        data={
            "csrf_token": csrf(other_page),
            "email": "other@example.com",
            "password": "another-long-test-password",
        },
        follow_redirects=False,
    )
    other_page = other.get("/login")
    other.post(
        "/login",
        data={
            "csrf_token": csrf(other_page),
            "email": "other@example.com",
            "password": "another-long-test-password",
        },
        follow_redirects=False,
    )
    other_page = other.get("/account")
    other.post(
        "/account/family-members",
        data={
            "csrf_token": csrf(other_page),
            "full_name": "Other Account Member",
            "relationship_type": "child",
        },
        follow_redirects=False,
    )
    with SessionLocal() as db:
        foreign_member_id = db.scalar(
            select(FamilyMember.id).where(
                FamilyMember.full_name == "Other Account Member"
            )
        )
    invalid_expense = add_expense(
        amount="20.00",
        reimbursed="0",
        family_member_id=foreign_member_id,
    )
    assert invalid_expense.status_code == 400
    assert "from your account" in invalid_expense.text


def test_startup_adds_new_profile_columns_without_losing_existing_data():
    legacy_engine = create_engine("sqlite://")
    with legacy_engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR(254), "
            "password_hash VARCHAR(255), created_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE expenses (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "date_of_service DATE, date_paid DATE, provider VARCHAR(160), "
            "description VARCHAR(500), category VARCHAR(32), amount NUMERIC(10, 2), "
            "reimbursed_amount NUMERIC(10, 2), date_reimbursed DATE, created_at DATETIME)"
        )
        connection.exec_driver_sql(
            "INSERT INTO users (id, email, password_hash) VALUES (1, 'kept@example.com', 'hash')"
        )
        connection.exec_driver_sql(
            "INSERT INTO expenses (id, user_id, date_of_service, date_paid, provider, "
            "description, category, amount, reimbursed_amount) "
            "VALUES (1, 1, '2022-01-02', '2022-01-03', 'Saved Clinic', "
            "'Existing expense', 'medical', 12.50, 0)"
        )

    initialize_schema(legacy_engine)
    user_columns = {column["name"] for column in inspect(legacy_engine).get_columns("users")}
    expense_columns = {
        column["name"] for column in inspect(legacy_engine).get_columns("expenses")
    }
    with legacy_engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT email FROM users WHERE id = 1"
        ).scalar_one() == "kept@example.com"
        assert connection.exec_driver_sql(
            "SELECT provider FROM expenses WHERE id = 1"
        ).scalar_one() == "Saved Clinic"
    assert {"full_name", "nickname", "hsa_established_date"} <= user_columns
    assert "family_member_id" in expense_columns
    legacy_engine.dispose()


def test_expense_validation_and_csrf():
    create_account()
    response = add_expense(amount="10.999", reimbursed="0")
    assert response.status_code == 400
    response = client.post(
        "/expenses/new",
        data={
            "csrf_token": "invalid",
            "date_of_service": "2023-02-10",
            "date_paid": "2023-02-12",
            "provider": "North Clinic",
            "description": "Annual checkup",
            "category": "medical",
            "amount": "40.00",
            "reimbursed_amount": "0",
            "date_reimbursed": "",
        },
    )
    assert response.status_code == 403


def test_expense_and_receipts_are_private():
    create_account()
    response = add_expense(amount="40.00", reimbursed="0")
    expense_id = int(response.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/expenses/{expense_id}")
    client.post(
        f"/expenses/{expense_id}/receipts",
        data={"csrf_token": csrf(page), "document_type": "itemized_receipt"},
        files={"upload": ("receipt.pdf", b"%PDF-1.7 private", "application/pdf")},
        follow_redirects=False,
    )
    detail = client.get(f"/expenses/{expense_id}")
    receipt_id = int(re.search(r'href="/receipts/(\d+)"', detail.text).group(1))

    other = TestClient(app)
    page = other.get("/register")
    other.post(
        "/register",
        data={
            "csrf_token": csrf(page),
            "email": "other@example.com",
            "password": "another-long-test-password",
        },
        follow_redirects=False,
    )
    page = other.get("/login")
    other.post(
        "/login",
        data={
            "csrf_token": csrf(page),
            "email": "other@example.com",
            "password": "another-long-test-password",
        },
        follow_redirects=False,
    )
    assert other.get(f"/expenses/{expense_id}").status_code == 404
    assert other.get(f"/receipts/{receipt_id}").status_code == 404
    assert other.get(f"/receipts/{receipt_id}/view").status_code == 404


def test_upload_requires_allowed_matching_file_and_owner():
    create_account()
    response = add_expense(amount="40.00", reimbursed="0")
    expense_id = int(response.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/expenses/{expense_id}")
    assert 'capture="environment"' in page.text
    assert "take a photo or choose an existing file" in page.text
    token = csrf(page)
    bad = client.post(
        f"/expenses/{expense_id}/receipts",
        data={"csrf_token": token, "document_type": "itemized_receipt"},
        files={"upload": ("receipt.pdf", b"not a pdf", "application/pdf")},
        follow_redirects=False,
    )
    assert bad.status_code == 400

    good = client.post(
        f"/expenses/{expense_id}/receipts",
        data={"csrf_token": token, "document_type": "itemized_receipt"},
        files={"upload": ("receipt.pdf", b"%PDF-1.7 test", "application/pdf")},
        follow_redirects=False,
    )
    assert good.status_code == 303
    detail = client.get(f"/expenses/{expense_id}")
    assert "receipt.pdf" in detail.text
    receipt_id = int(re.search(r'href="/receipts/(\d+)"', detail.text).group(1))
    assert f"/receipts/{receipt_id}/view" in detail.text
    assert f"/receipts/{receipt_id}/view" in client.get("/expenses").text
    assert f"/receipts/{receipt_id}/view" in client.get("/").text
    preview = client.get(f"/receipts/{receipt_id}/view")
    assert preview.status_code == 200
    assert preview.content.startswith(b"%PDF-")
    assert preview.headers["content-type"] == "application/pdf"
    assert "inline" in preview.headers["content-disposition"]
    assert preview.headers["cache-control"] == "private, no-store"
    download = client.get(f"/receipts/{receipt_id}")
    assert download.status_code == 200
    assert download.content.startswith(b"%PDF-")
    assert "attachment" in download.headers["content-disposition"]
    stored_receipt = next(Path(os.environ["RECEIPTS_DIR"]).iterdir())
    assert stored_receipt.stat().st_mode & 0o777 == 0o600
