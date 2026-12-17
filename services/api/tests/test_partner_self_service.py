"""Partners ask for new services and work areas from the app; the team approves them before jobs come."""
from rest_framework.test import APIClient

from domains.catalog.models import Service, ServicePackage
from domains.locations.models import Zone
from domains.technicians.models import TechnicianProfile, TechnicianServiceZone, TechnicianSkill
from tests.test_partner_app import setup, working_tech  # noqa: F401  (pytest fixtures)


def _plumbing(setup):  # noqa: F811
    svc = Service.objects.create(category=setup["service"].category, slug="plumbing", name="Plumbing", is_active=True)
    return ServicePackage.objects.create(service=svc, name="Tap fix", pricing_model="FIXED_PRICE", duration_minutes=60,
                                         skill_code="PLUMBER_SPECIALIST", is_active=True)


def test_partner_requests_service_which_stays_in_review_until_approved(working_tech, setup):  # noqa: F811
    _plumbing(setup)
    client, tech = working_tech["client"], working_tech["tech"]
    added = client.post("/api/v1/technicians/me/skills/", {"code": "plumber_specialist"}, format="json")
    assert added.status_code == 201, added.content
    skill = TechnicianSkill.objects.get(technician=tech, code="PLUMBER_SPECIALIST")
    assert skill.is_verified is False
    assert {"code": "PLUMBER_SPECIALIST", "is_verified": False}.items() <= next(
        s for s in added.json()["skills"] if s["code"] == "PLUMBER_SPECIALIST").items()
    # Asking twice is harmless.
    assert client.post("/api/v1/technicians/me/skills/", {"code": "PLUMBER_SPECIALIST"}, format="json").status_code == 200
    # Unknown or inactive services are refused.
    assert client.post("/api/v1/technicians/me/skills/", {"code": "ROCKET_SPECIALIST"}, format="json").status_code == 400

    # The admin sees it and approves it.
    pending = setup["admin"].get("/api/v1/technicians/admin/partner-requests/").json()["requests"]
    mine = next(r for r in pending if r["id"] == str(tech.id))
    assert [s["code"] for s in mine["skills"]] == ["PLUMBER_SPECIALIST"]
    ok = setup["admin"].post(f"/api/v1/technicians/admin/partner-requests/{tech.id}/",
                             {"kind": "skill", "id": str(skill.id), "action": "approve"}, format="json")
    assert ok.status_code == 200 and ok.json()["skills"] == []
    skill.refresh_from_db()
    assert skill.is_verified
    # A verified service cannot be withdrawn from the app.
    assert client.delete("/api/v1/technicians/me/skills/PLUMBER_SPECIALIST/").status_code == 409


def test_partner_withdraws_request_and_admin_declines_another(working_tech, setup):  # noqa: F811
    _plumbing(setup)
    client, tech = working_tech["client"], working_tech["tech"]
    client.post("/api/v1/technicians/me/skills/", {"code": "PLUMBER_SPECIALIST"}, format="json")
    gone = client.delete("/api/v1/technicians/me/skills/PLUMBER_SPECIALIST/")
    assert gone.status_code == 200
    assert not TechnicianSkill.objects.filter(technician=tech, code="PLUMBER_SPECIALIST").exists()

    client.post("/api/v1/technicians/me/skills/", {"code": "PLUMBER_SPECIALIST"}, format="json")
    skill = TechnicianSkill.objects.get(technician=tech, code="PLUMBER_SPECIALIST")
    no = setup["admin"].post(f"/api/v1/technicians/admin/partner-requests/{tech.id}/",
                             {"kind": "skill", "id": str(skill.id), "action": "decline"}, format="json")
    assert no.status_code == 200
    assert not TechnicianSkill.objects.filter(pk=skill.pk).exists()


def test_area_requests_are_approved_or_declined_by_admin(working_tech, setup):  # noqa: F811
    client, tech = working_tech["client"], working_tech["tech"]
    near = Zone.objects.create(city=setup["zone"].city, name="Besant Nagar", postal_code="600090", is_active=True)
    far = Zone.objects.create(city=setup["zone"].city, name="Tambaram", postal_code="600045", is_active=True)
    asked = client.patch("/api/v1/technicians/me/", {"requested_zone_ids": [str(near.id), str(far.id)]}, format="json")
    assert asked.status_code == 200, asked.content

    mine = next(r for r in setup["admin"].get("/api/v1/technicians/admin/partner-requests/").json()["requests"]
                if r["id"] == str(tech.id))
    assert {z["name"] for z in mine["zones"]} == {"Besant Nagar", "Tambaram"}

    url = f"/api/v1/technicians/admin/partner-requests/{tech.id}/"
    assert setup["admin"].post(url, {"kind": "zone", "id": str(near.id), "action": "approve"}, format="json").status_code == 200
    assert setup["admin"].post(url, {"kind": "zone", "id": str(far.id), "action": "decline"}, format="json").status_code == 200
    assert TechnicianServiceZone.objects.filter(technician=tech, zone=near).exists()
    assert not TechnicianServiceZone.objects.filter(technician=tech, zone=far).exists()
    tech.refresh_from_db()
    assert tech.requested_zone_ids == []
    # Deciding on an area that was not requested is refused.
    assert setup["admin"].post(url, {"kind": "zone", "id": str(far.id), "action": "approve"}, format="json").status_code == 400


def test_pending_service_gets_no_jobs_and_non_admins_cannot_decide(working_tech, setup):  # noqa: F811
    package = _plumbing(setup)
    client, tech = working_tech["client"], working_tech["tech"]
    client.post("/api/v1/technicians/me/skills/", {"code": "PLUMBER_SPECIALIST"}, format="json")
    # Same skill filter as broadcast.candidates() and services.eligible(): only verified skills get jobs.
    matches = TechnicianProfile.objects.filter(skills__code=package.skill_code, skills__is_verified=True)
    assert not matches.filter(pk=tech.pk).exists()

    assert client.get("/api/v1/technicians/admin/partner-requests/").status_code == 403
    skill = TechnicianSkill.objects.get(technician=tech, code="PLUMBER_SPECIALIST")
    assert client.post(f"/api/v1/technicians/admin/partner-requests/{tech.id}/",
                       {"kind": "skill", "id": str(skill.id), "action": "approve"}, format="json").status_code == 403


def test_suspended_partner_cannot_request_services(working_tech, setup):  # noqa: F811
    _plumbing(setup)
    TechnicianProfile.objects.filter(pk=working_tech["tech"].pk).update(verification_status="SUSPENDED")
    assert working_tech["client"].post("/api/v1/technicians/me/skills/", {"code": "PLUMBER_SPECIALIST"},
                                       format="json").status_code == 409
    assert APIClient().post("/api/v1/technicians/me/skills/", {"code": "PLUMBER_SPECIALIST"},
                            format="json").status_code in (401, 403)
