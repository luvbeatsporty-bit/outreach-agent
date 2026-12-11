from __future__ import annotations

from typing import Callable

from .importer import load_research

from .models import CampaignConfig


InputFn = Callable[[str], str]


def _ask(input_fn: InputFn, label: str, default: str = "", *, required: bool = False) -> str:
    prompt = f"{label}{f' [{default}]' if default else ''}: "
    while True:
        answer = input_fn(prompt).strip()
        value = answer or default
        if value or not required:
            return value
        print(f"{label} is required.")


def _list(input_fn: InputFn, label: str, default: str = "") -> list[str]:
    value = _ask(input_fn, f"{label} (comma-separated)", default)
    return [part.strip() for part in value.split(",") if part.strip()]


def create_campaign_wizard(*, input_fn: InputFn = input, schema_suggester=None) -> CampaignConfig:
    """Interactive, side-effect-free campaign configuration wizard.

    It only builds CampaignConfig. The caller is responsible for persistence and
    never sends email; Production remains a separate, manually confirmed Local Production Pilot flow in the Web App.
    """
    print("\n1/7 Target Customer")
    name = _ask(input_fn, "Campaign name", required=True)
    customer_type = _ask(input_fn, "Customer Type", required=True)
    icp = _ask(input_fn, "ICP description", required=True)
    include = _list(input_fn, "Include conditions")
    exclude = _list(input_fn, "Exclude conditions")
    target_notes = _ask(input_fn, "Additional target notes")

    print("\n2/7 Geography")
    country = _ask(input_fn, "Country", required=True)
    scope = _ask(input_fn, "Geography scope", "selected_regions")
    regions = _list(input_fn, "States / Provinces / Regions")
    admin_level_2 = _list(input_fn, "Counties / districts (optional)")
    cities = _list(input_fn, "Cities / localities")

    print("\n3/7 Get Leads")
    research_mode = _ask(input_fn, "Research mode", "upload_existing_research")
    base = CampaignConfig(name=name, customer_type=customer_type, icp_description=icp, country=country,
                          include_conditions=include, exclude_conditions=exclude,
                          additional_target_notes=target_notes, geography_scope=scope,
                          admin_level_1=regions, admin_level_2=admin_level_2, cities=cities, research_mode=research_mode)
    suggested: list[str] = []
    if schema_suggester:
        try:
            suggestions = schema_suggester(base.to_dict())
            suggested = [item["name"] if isinstance(item, dict) else str(item) for item in suggestions]
            if suggested:
                print("Recommended research fields: " + ", ".join(suggested))
        except Exception as exc:  # Wizard must remain usable when an optional provider is unavailable.
            print(f"Research-field suggestions unavailable: {exc}")
    research_fields = _list(input_fn, "Research fields", ", ".join(suggested))
    custom_fields = _list(input_fn, "Custom research fields")
    research_notes = _ask(input_fn, "Research notes")
    research_import_path = ""
    research_import_mapping: dict[str, str] = {}
    if research_mode.lower().replace("-", "_") in {"upload_existing_research", "upload", "upload_only", "upload_and_ai_enrich", "upload_and_enrich"}:
        research_import_path = _ask(input_fn, "Existing research CSV/XLSX file path", required=True)
        _, proposal = load_research(research_import_path)
        print("Automatic column mapping proposal: " + str(proposal))
        override = _ask(input_fn, "Mapping JSON override (blank accepts proposal)")
        if override:
            import json
            research_import_mapping = json.loads(override)
        else:
            research_import_mapping = proposal

    print("\n4/7 Outreach Strategy")
    email_mode = _ask(input_fn, "Email mode", "ai_generate")
    role = _ask(input_fn, "Target recipient role")
    product = _ask(input_fn, "Product / service")
    value = _ask(input_fn, "Value proposition")
    goal = _ask(input_fn, "Email goal", "start a conversation")
    language = _ask(input_fn, "Language", "English")
    tone = _ask(input_fn, "Tone", "professional")
    cta = _ask(input_fn, "CTA", "Would you be open to a short conversation?")
    email_notes = _ask(input_fn, "Email avoid / additional notes")

    print("\n5/7 Website")
    website = _ask(input_fn, "Destination website URL")
    tracking = _ask(input_fn, "Enable local tracking links (yes/no)", "yes").lower() not in {"no", "n", "false", "0"}

    print("\n6/7 Execution (DEMO / TEST setup; Production uses the separate manual Pilot in the Web App)")
    sender = _ask(input_fn, "Sender account ID")
    test_email = _ask(input_fn, "Test email")
    test_channel = _ask(input_fn, "Test notification channel ID")
    routing_note = _ask(input_fn, "Production routing notes")
    no_go_ids = _list(input_fn, "No-go list IDs")
    followups = _ask(input_fn, "Follow-up rules notes", "disabled")
    limits = _ask(input_fn, "Sending limits notes", "per_run=50; per_day=100")

    print("\n7/7 Review/Create")
    print(f"Campaign: {name}\nCustomer Type: {customer_type}\nCountry: {country}\nRegions: {', '.join(regions) or '(all)'}")
    confirm = _ask(input_fn, "Create this campaign configuration? (yes/no)", "yes").lower()
    if confirm not in {"yes", "y"}:
        raise ValueError("Campaign creation cancelled; no campaign was created")
    return CampaignConfig(
        name=name, customer_type=customer_type, icp_description=icp,
        include_conditions=include, exclude_conditions=exclude, additional_target_notes=target_notes,
        country=country, geography_scope=scope, admin_level_1=regions, admin_level_2=admin_level_2, cities=cities,
        research_mode=research_mode, research_fields=research_fields, custom_research_fields=custom_fields,
        research_notes=research_notes, research_import_path=research_import_path, research_import_mapping=research_import_mapping,
        email_mode=email_mode, target_recipient_role=role,
        product_or_service=product, value_proposition=value, email_goal=goal, language=language,
        tone=tone, cta=cta, email_notes=email_notes, website_url=website, tracking_enabled=tracking,
        sender_account_id=sender or None, test_email=test_email, test_notification_channel_id=test_channel or None,
        production_routing={"notes": routing_note} if routing_note else {}, no_go_list_ids=no_go_ids,
        follow_up_rules={"enabled": False, "notes": followups},
        sending_limits={"per_run": 50, "per_day": 100, "notes": limits},
    )
