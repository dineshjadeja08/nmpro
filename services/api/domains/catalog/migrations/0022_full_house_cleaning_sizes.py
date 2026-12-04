"""Add bookable home-size options to the six existing deep-cleaning services."""

from django.db import migrations


APARTMENT_SIZES = ("1 BHK", "2 BHK", "3 BHK", "4 BHK", "5 BHK")
BUNGALOW_SIZES = (
    "Under 1200 sq ft", "1200–2000 sq ft", "2000–3000 sq ft",
    "3000–4000 sq ft", "4000–5000 sq ft", "5000–6000 sq ft",
    "6000–7000 sq ft",
)

# Prices are in rupees, in the same order as the size labels above.
CLEANING_OPTIONS = (
    ("unfurnished-apartment-home-deep-cleaning", "Unfurnished Apartment - Full Home Cleaning",
     APARTMENT_SIZES, (2999, 4999, 5999, 7999, 8999)),
    ("furnished-apartment-home-deep-cleaning", "Furnished Apartment - Full Home Cleaning",
     APARTMENT_SIZES, (3999, 5999, 6999, 8999, 9999)),
    ("new-apartment-home-deep-cleaning", "New Apartment - Full Home Cleaning",
     APARTMENT_SIZES, (3899, 5199, 6199, 7199, 8699)),
    ("new-bungalow-duplex-home-deep-cleaning", "New Bungalow/Duplex - Full Home Cleaning",
     BUNGALOW_SIZES, (6999, 8499, 13999, 17199, 21499, 26499, 31499)),
    ("unfurnished-bungalow-duplex-home-deep-cleaning", "Unfurnished Bungalow/Duplex - Full Home Cleaning",
     BUNGALOW_SIZES, (5849, 7549, 13049, 16749, 19849, 24949, 27549)),
    ("furnished-bungalow-duplex-home-deep-cleaning", "Furnished Bungalow/Duplex - Full Home Cleaning",
     BUNGALOW_SIZES, (6849, 10750, 15049, 18049, 23349, 27549, 32749)),
)


def add_cleaning_sizes(apps, schema_editor):
    Service = apps.get_model("catalog", "Service")
    ServicePackage = apps.get_model("catalog", "ServicePackage")
    PricingRule = apps.get_model("catalog", "PricingRule")
    Zone = apps.get_model("locations", "Zone")
    ServiceCoverage = apps.get_model("locations", "ServiceCoverage")

    zones = list(Zone.objects.filter(is_active=True, city__is_active=True))
    base = Service.objects.filter(slug="full-house-cleaning").first()
    base_package = ServicePackage.objects.filter(service=base, is_active=True).first() if base else None
    base_prices = {
        rule.zone_id: rule for rule in PricingRule.objects.filter(package=base_package, is_active=True)
    } if base_package else {}

    for slug, name, sizes, prices in CLEANING_OPTIONS:
        service = Service.objects.filter(slug=slug, category__slug="full-house-cleaning").first()
        if service is None:
            continue  # This catalogue is managed separately on fresh installations.
        service.name = name
        service.starting_price_paise = min(prices) * 100
        service.save(update_fields=["name", "starting_price_paise", "updated_at"])

        for zone in zones:
            ServiceCoverage.objects.get_or_create(
                service=service, zone=zone, defaults={"is_active": True},
            )

        for size, rupees in zip(sizes, prices):
            package, _ = ServicePackage.objects.get_or_create(
                service=service, name=size,
                defaults={
                    "description": f"Full home cleaning for a {size} {('apartment' if sizes == APARTMENT_SIZES else 'bungalow or duplex')}.",
                    "pricing_model": "FIXED_PRICE", "duration_minutes": 0,
                    "skill_code": "FULL_HOUSE_CLEANING_SPECIALIST", "is_active": True,
                },
            )
            for zone in zones:
                existing_policy = base_prices.get(zone.id)
                PricingRule.objects.get_or_create(
                    package=package, zone=zone, version=1,
                    defaults={
                        "base_paise": rupees * 100,
                        "payment_policy": existing_policy.payment_policy if existing_policy else "PAY_AT_VISIT",
                        "advance_type": existing_policy.advance_type if existing_policy else "NONE",
                        "advance_percentage": existing_policy.advance_percentage if existing_policy else 0,
                        "advance_amount_paise": existing_policy.advance_amount_paise if existing_policy else 0,
                        "is_active": True,
                    },
                )


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0021_app_download_banner"),
        ("locations", "0005_zone_country_zone_locality_aliases_and_more"),
    ]

    operations = [migrations.RunPython(add_cleaning_sizes, migrations.RunPython.noop)]
