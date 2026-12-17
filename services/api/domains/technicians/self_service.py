"""Partner self-service in the Partner app's Profile: ask to add services and work areas; the team approves them.

A requested service is a TechnicianSkill with is_verified=False, and a requested area is an id in
TechnicianProfile.requested_zone_ids. Neither receives jobs until approved (broadcast matches only verified skills and
assigned zones), so partners can ask for more without bypassing checks.

Partner:  POST   technicians/me/skills/           {"code": "AC_SPECIALIST"}  -> ask to add a service
          DELETE technicians/me/skills/<code>/                              -> withdraw a service still in review
          (areas: PATCH technicians/me/ requested_zone_ids, as before)
Admin:    GET    technicians/admin/partner-requests/                         -> partners waiting for approval
          POST   technicians/admin/partner-requests/<profile_id>/ {"kind": "skill"|"zone", "id": ..., "action": "approve"|"decline"}
"""
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from domains.audit.models import AuditLog
from domains.catalog.models import ServicePackage
from domains.locations.models import Zone

from .models import TechnicianProfile, TechnicianServiceZone, TechnicianSkill
from .services import JobConflict, profile_for, require_admin

MAX_SKILLS = 30


def _partner(user):
    profile = profile_for(user)
    if profile.verification_status in ("REJECTED", "SUSPENDED"):
        raise JobConflict("Your account cannot change services right now. Please contact customer care.")
    return profile


class SkillRequestInput(serializers.Serializer):
    code = serializers.CharField(max_length=60)


class PartnerSkillsView(APIView):
    """Ask to add a service. It shows as "in review" and gets jobs only after the team verifies it."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .views import profile_data

        data = SkillRequestInput(data=request.data)
        data.is_valid(raise_exception=True)
        code = data.validated_data["code"].strip().upper()
        if not ServicePackage.objects.filter(is_active=True, skill_code=code).exists():
            raise serializers.ValidationError({"code": "This service is not offered right now."})
        with transaction.atomic():
            profile = _partner(request.user)
            if profile.skills.count() >= MAX_SKILLS and not profile.skills.filter(code=code).exists():
                raise serializers.ValidationError({"code": "You have reached the maximum number of services."})
            skill, created = TechnicianSkill.objects.get_or_create(technician=profile, code=code,
                                                                   defaults={"is_verified": False})
            if created:
                AuditLog.objects.create(actor=request.user, action="TECHNICIAN_SKILL_REQUESTED",
                                        resource_type="TechnicianSkill", resource_id=str(skill.id),
                                        metadata={"code": code})
        profile.refresh_from_db()
        return Response(profile_data(profile), status=201 if created else 200)


class PartnerSkillView(APIView):
    """Withdraw a service request that is still in review. Verified services are changed by customer care."""
    permission_classes = [IsAuthenticated]

    def delete(self, request, code):
        from .views import profile_data

        profile = _partner(request.user)
        skill = get_object_or_404(TechnicianSkill, technician=profile, code=code.upper())
        if skill.is_verified:
            raise JobConflict("This service is already verified. Contact customer care to stop offering it.")
        skill.delete()
        AuditLog.objects.create(actor=request.user, action="TECHNICIAN_SKILL_REQUEST_WITHDRAWN",
                                resource_type="TechnicianProfile", resource_id=str(profile.id), metadata={"code": code.upper()})
        profile.refresh_from_db()
        return Response(profile_data(profile))


def _pending(profile):
    assigned = {str(z) for z in profile.zones.values_list("zone_id", flat=True)}
    zone_ids = [z for z in (profile.requested_zone_ids or []) if z not in assigned]
    zones = {str(z.id): z for z in Zone.objects.filter(id__in=zone_ids).select_related("city")}
    return {
        "skills": [{"id": str(s.id), "code": s.code, "requested_at": s.created_at}
                   for s in profile.skills.filter(is_verified=False).order_by("created_at")],
        "zones": [{"id": z, "name": zones[z].name, "postal_code": zones[z].postal_code, "city": zones[z].city.name}
                  for z in zone_ids if z in zones],
    }


class AdminPartnerRequestsView(APIView):
    """Active partners who asked for new services or work areas, oldest first."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        require_admin(request.user, "TECH_REVIEWER", "TECH_ADMIN")
        profiles = (TechnicianProfile.objects.filter(verification_status="VERIFIED").select_related("user")
                    .prefetch_related("skills", "zones").order_by("updated_at"))
        rows = []
        for p in profiles:
            pending = _pending(p)
            if pending["skills"] or pending["zones"]:
                rows.append({"id": str(p.id), "display_name": p.display_name, "partner_code": p.employee_code or "",
                             "phone_e164": p.user.phone_e164, "city": p.city, **pending})
            if len(rows) >= 100:
                break
        return Response({"requests": rows})


class DecisionInput(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["skill", "zone"])
    id = serializers.UUIDField()
    action = serializers.ChoiceField(choices=["approve", "decline"])


class AdminPartnerRequestDecisionView(APIView):
    """Approve (verify the service / assign the area) or decline a partner's request."""
    permission_classes = [IsAuthenticated]

    def post(self, request, profile_id):
        require_admin(request.user, "TECH_REVIEWER", "TECH_ADMIN")
        data = DecisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        kind, target, action = data.validated_data["kind"], str(data.validated_data["id"]), data.validated_data["action"]
        with transaction.atomic():
            profile = get_object_or_404(TechnicianProfile.objects.select_for_update(), id=profile_id)
            if kind == "skill":
                skill = get_object_or_404(TechnicianSkill, id=target, technician=profile, is_verified=False)
                if action == "approve":
                    skill.is_verified = True
                    skill.verified_by = request.user
                    skill.save(update_fields=["is_verified", "verified_by", "updated_at"])
                else:
                    skill.delete()
            else:
                if target not in (profile.requested_zone_ids or []):
                    raise serializers.ValidationError({"id": "This area was not requested."})
                if action == "approve":
                    zone = get_object_or_404(Zone, id=target, is_active=True)
                    TechnicianServiceZone.objects.get_or_create(technician=profile, zone=zone,
                                                                defaults={"assigned_by": request.user})
                profile.requested_zone_ids = [z for z in profile.requested_zone_ids if z != target]
                profile.save(update_fields=["requested_zone_ids", "updated_at"])
            AuditLog.objects.create(actor=request.user, action=f"TECHNICIAN_{kind.upper()}_REQUEST_{action.upper()}D",
                                    resource_type="TechnicianProfile", resource_id=str(profile.id), metadata={"id": target})
        profile.refresh_from_db()
        return Response({"id": str(profile.id), **_pending(profile)})
