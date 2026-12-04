"""The reference cleaning prices must produce bookable size choices in every zone."""

from importlib import import_module

import pytest
from django.apps import apps

from domains.catalog.models import Category, PricingRule, Service, ServicePackage
from domains.catalog.views import serialize_service
from domains.locations.models import City, ServiceCoverage, Zone


@pytest.mark.django_db
def test_full_house_cleaning_sizes_are_priced_and_serviceable():
    migration = import_module("domains.catalog.migrations.0022_full_house_cleaning_sizes")
    category = Category.objects.create(slug="full-house-cleaning", name="Full House Cleaning")
    city = City.objects.create(slug="chennai", name="Chennai", is_active=True)
    zones = [
        Zone.objects.create(city=city, name="Adyar", postal_code="600020", is_active=True),
        Zone.objects.create(city=city, name="Anna Nagar", postal_code="600040", is_active=True),
    ]
    base = Service.objects.create(category=category, slug="full-house-cleaning", name="Full House Cleaning", summary="Cleaning")
    base_package = ServicePackage.objects.create(
        service=base, name="Full House Cleaning", pricing_model="FIXED_PRICE",
        duration_minutes=60, skill_code="FULL_HOUSE_CLEANING_SPECIALIST", is_active=True,
    )
    PricingRule.objects.create(
        package=base_package, zone=zones[0], base_paise=29900, version=1,
        payment_policy="ADVANCE", advance_type="FIXED", advance_amount_paise=4900, is_active=True,
    )
    original_ids = {}
    for slug, _, _, _ in migration.CLEANING_OPTIONS:
        original_ids[slug] = Service.objects.create(
            category=category, slug=slug, name="Existing staff label", summary="Existing details",
        ).id

    migration.add_cleaning_sizes(apps, None)
    migration.add_cleaning_sizes(apps, None)

    for slug, name, sizes, prices in migration.CLEANING_OPTIONS:
        service = Service.objects.get(slug=slug)
        assert service.id == original_ids[slug]
        assert service.name == name
        assert service.summary == "Existing details"
        assert service.starting_price_paise == min(prices) * 100
        assert ServiceCoverage.objects.filter(service=service, is_active=True).count() == len(zones)
        assert ServicePackage.objects.filter(service=service, is_active=True).count() == len(sizes)
        assert [row["name"] for row in serialize_service(service)["packages"]] == list(sizes)
        for size, rupees in zip(sizes, prices):
            package = ServicePackage.objects.get(service=service, name=size)
            assert package.skill_code == "FULL_HOUSE_CLEANING_SPECIALIST"
            assert set(PricingRule.objects.filter(package=package, is_active=True).values_list("zone_id", "base_paise")) == {
                (zone.id, rupees * 100) for zone in zones
            }
            adyar_price = PricingRule.objects.get(package=package, zone=zones[0])
            assert (adyar_price.payment_policy, adyar_price.advance_amount_paise) == ("ADVANCE", 4900)
