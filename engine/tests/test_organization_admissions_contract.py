from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api import organization_admission_evidence, organization_admissions as api
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.records.capacity_order import CapacityEvidence, CapacityRecipient
from app.records.organization_admission import OrganizationAdmissionRecord
from app.records.organization_plan import OrganizationBillingCycle, OrganizationPlanId
from app.records.user import UserRecord
from app.schemas.capacity import CapacityRecipientOut
from app.schemas.organization_admission import (
    OrganizationAdmissionDecisionRequest,
    OrganizationAdmissionQuote,
    OrganizationAdmissionQuoteRequest,
    OrganizationAdmissionQuoteTerms,
)
from app.services import organization_admissions
from app.services.capacity_evidence import MAX_EVIDENCE_BYTES
from app.services.organization_admission_credentials import seal, unseal
from app.services.organization_admission_quote_token import mint_quote_token
from app.services.organization_admissions import OrganizationAdmissionView
from app.services.organization_plans import plan_for
from upload_body_fixtures import assert_multipart_ceiling_refuses

PHONE = "+84912345678"
CATALOG = {
    "plans": [
        {
            "id": "pro",
            "name": "Pro",
            "currency": "USD",
            "monthly_price_usd": 79,
            "annual_price_usd": 790,
            "included_accounts": 5,
            "additional_account_monthly_usd": 5,
            "max_agents_per_account": 2,
            "included_agents": 2,
            "additional_agent_monthly_usd": 35,
            "storage_limit_bytes": 2147483648,
            "max_file_size_bytes": 26214400,
            "daily_messages_per_agent": 100,
            "guest_memory_bytes": 2147483648,
            "guest_millicpus": 1500,
            "guest_cpu_shares": 1024,
            "guest_pids_limit": 512,
            "workspace_disk_bytes": 3221225472,
            "ocr_max_pages": 2,
            "storage_addon_bytes": 10737418240,
            "storage_addon_monthly_usd": 5,
            "workspace_disk_addon_bytes": 5368709120,
            "workspace_disk_addon_monthly_usd": 3,
        },
        {
            "id": "max",
            "name": "Max",
            "currency": "USD",
            "monthly_price_usd": 249,
            "annual_price_usd": 2490,
            "included_accounts": 15,
            "additional_account_monthly_usd": 4,
            "max_agents_per_account": 3,
            "included_agents": 5,
            "additional_agent_monthly_usd": 49,
            "storage_limit_bytes": 5368709120,
            "max_file_size_bytes": 52428800,
            "daily_messages_per_agent": 200,
            "guest_memory_bytes": 3221225472,
            "guest_millicpus": 2000,
            "guest_cpu_shares": 1536,
            "guest_pids_limit": 768,
            "workspace_disk_bytes": 5368709120,
            "ocr_max_pages": 3,
            "storage_addon_bytes": 10737418240,
            "storage_addon_monthly_usd": 5,
            "workspace_disk_addon_bytes": 5368709120,
            "workspace_disk_addon_monthly_usd": 3,
        },
        {
            "id": "ultra",
            "name": "Ultra",
            "currency": "USD",
            "monthly_price_usd": 699,
            "annual_price_usd": 6990,
            "included_accounts": 40,
            "additional_account_monthly_usd": 3,
            "max_agents_per_account": 5,
            "included_agents": 10,
            "additional_agent_monthly_usd": 79,
            "storage_limit_bytes": 10737418240,
            "max_file_size_bytes": 104857600,
            "daily_messages_per_agent": 500,
            "guest_memory_bytes": 5368709120,
            "guest_millicpus": 3000,
            "guest_cpu_shares": 2048,
            "guest_pids_limit": 1024,
            "workspace_disk_bytes": 8589934592,
            "ocr_max_pages": 5,
            "storage_addon_bytes": 10737418240,
            "storage_addon_monthly_usd": 5,
            "workspace_disk_addon_bytes": 5368709120,
            "workspace_disk_addon_monthly_usd": 3,
        },
    ]
}


RECIPIENT = CapacityRecipient("Vietcombank", "0011 0022 3344", "Sai Gon")
REFERENCE = "MOABCDEFGH"


def _record(tier: OrganizationPlanId = OrganizationPlanId.PRO) -> OrganizationAdmissionRecord:
    return OrganizationAdmissionRecord(
        id=uuid4(),
        email="buyer@example.com",
        phone=PHONE,
        tier=tier,
        plan=plan_for(tier),
        billing=OrganizationBillingCycle.ANNUAL,
        amount_usd=int(plan_for(tier).annual_price_usd),
        usd_vnd_rate=25000,
        amount_vnd=int(plan_for(tier).annual_price_usd) * 25000,
        recipient=RECIPIENT,
        payment_reference=REFERENCE,
        evidence=CapacityEvidence(
            storage_key="_organization_admissions/x/y.pdf",
            content_type="application/pdf",
            filename="proof.pdf",
            size_bytes=72,
            sha256="a" * 64,
        ),
        created_at=datetime.now(UTC),
        organization_name="Acme Robotics",
    )


def _quote() -> OrganizationAdmissionQuote:
    return OrganizationAdmissionQuote(
        organization_name="Ops  Co.",
        email="ops@example.com",
        phone=PHONE,
        tier=OrganizationPlanId.ULTRA,
        billing=OrganizationBillingCycle.MONTHLY,
        plan=plan_for(OrganizationPlanId.ULTRA),
        amount_usd=699,
        usd_vnd_rate=25000,
        amount_vnd=17_475_000,
        recipient=CapacityRecipientOut(
            bank_name=RECIPIENT.bank_name, account_number=RECIPIENT.account_number, branch_name=RECIPIENT.branch_name
        ),
        reference=REFERENCE,
        expires_at=datetime(2030, 1, 8, tzinfo=UTC),
        quote_token="token",
    )


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.include_router(organization_admission_evidence.router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://organization.test") as http:
        yield http, app


@pytest.mark.parametrize("declared_length", [True, False], ids=["declared", "chunked"])
async def test_admission_ceiling_refuses_before_parsing_or_checking_the_quote(
    monkeypatch: pytest.MonkeyPatch, declared_length: bool
) -> None:
    await assert_multipart_ceiling_refuses(
        monkeypatch,
        "/api/organization-admissions",
        MAX_EVIDENCE_BYTES,
        organization_admission_evidence,
        "verify_submission_token",
        declared_length,
    )


async def test_anonymous_in_limit_evidence_reaches_submission_with_its_verified_quote(
    client: tuple[AsyncClient, FastAPI], monkeypatch: pytest.MonkeyPatch
) -> None:
    http, _ = client
    quote = _quote()
    terms = OrganizationAdmissionQuoteTerms.model_validate(
        {**quote.model_dump(exclude={"plan", "quote_token"}), "expires_at": datetime.now(UTC) + timedelta(hours=1)}
    )
    submit = AsyncMock(return_value=REFERENCE)
    monkeypatch.setattr(organization_admission_evidence, "submit_request", submit)
    proof = b"%PDF-1.7\nproof"

    response = await http.post(
        "/api/organization-admissions",
        data={"quote_token": mint_quote_token(terms)},
        files={"file": ("proof.pdf", proof, "application/pdf")},
    )

    assert response.status_code == 202
    assert response.json() == {"status": "pending", "reference": REFERENCE}
    submit.assert_awaited_once_with(terms, data=proof, filename="proof.pdf", client_ip="127.0.0.1")


async def test_catalog_is_public_and_exact(client: tuple[AsyncClient, FastAPI]):
    http, _ = client
    response = await http.get("/api/organization-plans")
    assert (response.status_code, response.json()) == (200, CATALOG)


async def test_quote_passes_the_normalized_request_to_the_service_and_returns_its_quote(
    client: tuple[AsyncClient, FastAPI], monkeypatch: pytest.MonkeyPatch
):
    http, _ = client
    quote = AsyncMock(return_value=_quote())
    monkeypatch.setattr(api, "quote_request", quote)
    response = await http.post(
        "/api/organization-admissions/quote",
        json={
            "organization_name": "  Ops  Co. ",
            "email": "  Ops@Example.COM ",
            "phone": " +84 912 345 678 ",
            "tier": "ultra",
            "billing": "monthly",
        },
    )
    assert response.status_code == 200
    assert response.json() == _quote().model_dump(mode="json")
    quote.assert_awaited_once_with(
        OrganizationAdmissionQuoteRequest(
            organization_name="Ops  Co.",
            email="ops@example.com",
            phone=PHONE,
            tier=OrganizationPlanId.ULTRA,
            billing=OrganizationBillingCycle.MONTHLY,
        )
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"organization_name": "Acme", "email": "not-an-email", "phone": PHONE, "tier": "pro", "billing": "monthly"},
        {"organization_name": "Acme", "email": "", "phone": PHONE, "tier": "pro", "billing": "monthly"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": PHONE, "tier": "Pro", "billing": "monthly"},
        {
            "organization_name": "Acme",
            "email": "a@example.com",
            "phone": PHONE,
            "tier": "enterprise",
            "billing": "monthly",
        },
        {"organization_name": "Acme", "email": "a@example.com", "phone": PHONE, "billing": "monthly"},
        {
            "organization_name": "Acme",
            "email": "a@example.com",
            "phone": PHONE,
            "tier": "pro",
            "billing": "monthly",
            "status": "approved",
        },
        {"organization_name": "Acme", "email": "a@example.com", "phone": PHONE, "tier": "pro"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": "weekly"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": "Annual"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": None},
        {"email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": "monthly"},
        {"organization_name": "", "email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": "monthly"},
        {"organization_name": "   ", "email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": "monthly"},
        {"organization_name": "x" * 201, "email": "a@example.com", "phone": PHONE, "tier": "pro", "billing": "monthly"},
        {
            "organization_name": "Acme\nBcc: x@example.com",
            "email": "a@example.com",
            "phone": PHONE,
            "tier": "pro",
            "billing": "monthly",
        },
        {"organization_name": "Acme", "email": "a@example.com", "tier": "pro", "billing": "monthly"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": None, "tier": "pro", "billing": "monthly"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": "", "tier": "pro", "billing": "monthly"},
        {"organization_name": "Acme", "email": "a@example.com", "phone": "+84123", "tier": "pro", "billing": "monthly"},
        {
            "organization_name": "Acme",
            "email": "a@example.com",
            "phone": "0912345678",
            "tier": "pro",
            "billing": "monthly",
        },
    ],
)
async def test_invalid_quote_request_is_rejected_before_the_service(
    client: tuple[AsyncClient, FastAPI], monkeypatch: pytest.MonkeyPatch, payload: dict[str, str]
):
    http, _ = client
    quote = AsyncMock()
    monkeypatch.setattr(api, "quote_request", quote)
    assert (await http.post("/api/organization-admissions/quote", json=payload)).status_code == 422
    quote.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "path"), [("get", ""), ("post", f"/{uuid4()}/decision"), ("post", f"/{uuid4()}/retry-email")]
)
async def test_review_routes_require_authentication(client: tuple[AsyncClient, FastAPI], method: str, path: str):
    http, _ = client
    response = await http.request(method, f"/api/admin/organization-admissions{path}", json={"decision": "approve"})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "params", [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "withdrawn"}, {"status": "unknown"}]
)
async def test_review_query_contract_is_typed(client: tuple[AsyncClient, FastAPI], params: dict[str, str | int]):
    http, app = client
    app.dependency_overrides[get_current_user] = lambda: UserRecord(id=uuid4(), role=UserRole.PLATFORM_ADMIN)
    try:
        response = await http.get("/api/admin/organization-admissions", params=params)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 422


@pytest.mark.parametrize("decision", ["approved", "withdrawn", "", None])
def test_decision_command_is_approve_or_reject_only(decision: str | None):
    with pytest.raises(ValidationError):
        _ = OrganizationAdmissionDecisionRequest.model_validate({"decision": decision})


def test_decision_note_is_trimmed_bounded_and_blank_is_absent():
    assert (
        OrganizationAdmissionDecisionRequest.model_validate({"decision": "approve", "note": f" {'x' * 1000} "}).note
        == "x" * 1000
    )
    assert OrganizationAdmissionDecisionRequest.model_validate({"decision": "reject", "note": "  "}).note is None
    with pytest.raises(ValidationError):
        _ = OrganizationAdmissionDecisionRequest.model_validate({"decision": "reject", "note": "x" * 1001})


def test_request_email_is_lowercased_and_trimmed():
    assert (
        OrganizationAdmissionQuoteRequest.model_validate(
            {
                "organization_name": "Acme",
                "email": " A.B@Example.Com\n",
                "phone": PHONE,
                "tier": "pro",
                "billing": "annual",
            }
        ).email
        == "a.b@example.com"
    )


def test_credential_payload_is_bound_to_its_request():
    request_id, other = uuid4(), uuid4()
    sealed = seal(request_id, "temporary-secret")
    assert unseal(request_id, sealed) == "temporary-secret"
    with pytest.raises(InvalidTag):
        _ = unseal(other, sealed)
    with pytest.raises(InvalidTag):
        _ = unseal(request_id, sealed[:-1] + bytes([sealed[-1] ^ 1]))


def test_review_item_exposes_the_request_phone():
    assert api._item(OrganizationAdmissionView(_record(), None)).phone == PHONE


def test_review_item_exposes_the_payment_snapshot_and_evidence_metadata_but_not_the_storage_key():
    item = api._item(OrganizationAdmissionView(_record(OrganizationPlanId.MAX), None))
    body = item.model_dump(mode="json")

    assert (body["billing"], body["amount_usd"], body["usd_vnd_rate"], body["amount_vnd"]) == (
        "annual",
        2490,
        25000,
        2490 * 25000,
    )
    assert body["recipient"] == {
        "bank_name": "Vietcombank",
        "account_number": "0011 0022 3344",
        "branch_name": "Sai Gon",
    }
    assert body["payment_reference"] == REFERENCE
    assert body["evidence"] == {"filename": "proof.pdf", "content_type": "application/pdf", "size_bytes": 72}
    assert "storage_key" not in str(body)


@pytest.mark.parametrize("tier", list(OrganizationPlanId))
async def test_approval_creates_the_organization_with_the_tier_and_phone_the_request_chose(
    monkeypatch: pytest.MonkeyPatch, tier: OrganizationPlanId
):
    request = _record(tier)
    identity = SimpleNamespace(id=uuid4(), password_hash="hash")
    provisioned = SimpleNamespace(
        tenant=SimpleNamespace(id=uuid4(), name="Acme Robotics", phone=PHONE),
        org_admin=SimpleNamespace(id=uuid4(), identity=identity),
        admin_email="buyer@example.com",
    )
    create = AsyncMock(return_value=provisioned)
    audit = AsyncMock()
    monkeypatch.setattr(organization_admissions, "create_tenant_with_org_admin", create)
    monkeypatch.setattr(organization_admissions.emails, "enqueue", AsyncMock())
    monkeypatch.setattr(organization_admissions.admissions, "update", AsyncMock(return_value=request))
    monkeypatch.setattr(organization_admissions, "write_admin_audit", audit)
    monkeypatch.setattr(organization_admissions, "seal", lambda _request_id, _password: b"sealed")
    reviewer = UserRecord(id=uuid4(), role=UserRole.PLATFORM_ADMIN)

    _ = await organization_admissions._approve(request, reviewer, None)

    create.assert_awaited_once()
    assert create.await_args is not None
    assert create.await_args.kwargs["tier"] is tier
    assert create.await_args.kwargs["name"] == "Acme Robotics"
    assert create.await_args.kwargs["phone"] == PHONE
    assert audit.await_args is not None
    assert audit.await_args.kwargs["changes"]["phone"] == {"before": None, "after": PHONE}
    assert audit.await_args.kwargs["details"]["payment_reference"] == REFERENCE
