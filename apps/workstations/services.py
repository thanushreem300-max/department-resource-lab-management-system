from collections import defaultdict
from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.users.permissions import user_can_manage_laboratory
from apps.workstations.models import (
    SoftwareRequirement,
    SoftwareVerificationItem,
    Workstation,
    WorkstationVerification,
    _validate_desktop_resource_parity,
    normalize_software_key,
    normalize_software_name,
    normalize_whitespace,
)

_UNSET = object()


class ComplianceState(models.TextChoices):
    NOT_CONFIGURED = 'NOT_CONFIGURED', 'Requirements Not Configured'
    NOT_YET_VERIFIED = 'NOT_YET_VERIFIED', 'Not Yet Verified'
    COMPLIANT = 'COMPLIANT', 'Compliant'
    NON_COMPLIANT = 'NON_COMPLIANT', 'Non-compliant'


class ComplianceReason(models.TextChoices):
    NO_REQUIREMENTS = 'NO_REQUIREMENTS', 'No applicable mandatory requirements configured'
    OS_NOT_RECORDED = 'OS_NOT_RECORDED', 'Workstation operating system not recorded'
    NO_VERIFICATION = 'NO_VERIFICATION', 'No verification inspection recorded yet'
    REQUIREMENTS_UNSATISFIED = (
        'REQUIREMENTS_UNSATISFIED',
        'One or more mandatory requirements unsatisfied',
    )
    ALL_REQUIREMENTS_SATISFIED = (
        'ALL_REQUIREMENTS_SATISFIED',
        'All applicable mandatory requirements satisfied',
    )


@dataclass(frozen=True)
class ComplianceResult:
    """Structured result describing workstation compliance classification and rationale."""

    state: str
    reason_code: str
    latest_verification: WorkstationVerification | None = None
    unsatisfied_requirements: tuple[str, ...] = ()


def _authorize_laboratory_actor(
    actor,
    laboratory: Laboratory,
    *,
    error_message: str = "You are not authorized to manage software requirements in this laboratory.",
):
    """Ensure actor is authenticated, active, and permitted to manage the given laboratory."""
    if (
        actor is None
        or not getattr(actor, 'is_authenticated', False)
        or not getattr(actor, 'is_active', False)
        or laboratory is None
        or not user_can_manage_laboratory(actor, laboratory)
    ):
        raise PermissionDenied(error_message)
    return actor


def _authorize_workstation_actor(actor, workstation: Workstation):
    """Ensure actor is authenticated, active, and permitted to manage workstation's laboratory."""
    return _authorize_laboratory_actor(
        actor,
        workstation.laboratory,
        error_message="You are not authorized to manage or verify this workstation.",
    )


def get_verifier_display_name(user) -> str:
    """Return a safe verifier display name (full name, username fallback, or 'account removed')."""
    if user is None:
        return 'account removed'
    get_full_name = getattr(user, 'get_full_name', None)
    if callable(get_full_name):
        full_name = (get_full_name() or '').strip()
        if full_name:
            return full_name
    username = (getattr(user, 'username', '') or '').strip()
    if username:
        return username
    return 'account removed'


def _validate_confirmed_os(os_family: str | None) -> str:
    """Reject UNSPECIFIED or unknown OS values during confirmation and checklist generation."""
    if os_family not in WorkstationVerification.VALID_SNAPSHOT_OS_FAMILIES:
        raise ValidationError({
            'os_family': "An explicit confirmed OS family (WINDOWS, LINUX, or DUAL_BOOT) is required."
        })
    return os_family


def is_requirement_applicable(
    requirement: SoftwareRequirement,
    workstation: Workstation,
    *,
    os_family: str | None = None,
) -> bool:
    """Return True when an active SoftwareRequirement applies to the workstation's lab, resource, and OS."""
    if not requirement.is_active:
        return False
    if requirement.laboratory_id != workstation.laboratory_id:
        return False
    if (
        requirement.applicable_resource_id is not None
        and requirement.applicable_resource_id != workstation.resource_id
    ):
        return False

    target_os = workstation.os_family if os_family is None else os_family
    applicable_os = requirement.applicable_os_family

    if applicable_os == SoftwareRequirement.ApplicableOS.ANY:
        return True
    if target_os == Workstation.OSFamily.UNSPECIFIED:
        return False
    if applicable_os == SoftwareRequirement.ApplicableOS.WINDOWS:
        return target_os in {Workstation.OSFamily.WINDOWS, Workstation.OSFamily.DUAL_BOOT}
    if applicable_os == SoftwareRequirement.ApplicableOS.LINUX:
        return target_os in {Workstation.OSFamily.LINUX, Workstation.OSFamily.DUAL_BOOT}
    return False


def generate_verification_checklist(
    workstation: Workstation,
    *,
    confirmed_os_family: str,
) -> list[SoftwareRequirement]:
    """Generate the authoritative server-side checklist of mandatory and optional requirements."""
    _validate_confirmed_os(confirmed_os_family)

    candidates = (
        SoftwareRequirement.objects.filter(
            laboratory_id=workstation.laboratory_id,
            is_active=True,
        )
        .filter(
            Q(applicable_resource_id__isnull=True)
            | Q(applicable_resource_id=workstation.resource_id)
        )
        .order_by('-is_mandatory', 'software_name', 'id')
    )
    return [
        req
        for req in candidates
        if is_requirement_applicable(req, workstation, os_family=confirmed_os_family)
    ]


def _apply_confirmed_os(
    *,
    locked_ws: Workstation,
    actor,
    confirmed_os_family: str,
    request=None,
) -> Workstation:
    """Authorize actor and update OS on an already row-locked Workstation, auditing only changes."""
    _validate_confirmed_os(confirmed_os_family)
    _authorize_workstation_actor(actor, locked_ws)

    if locked_ws.status == Workstation.OperationalStatus.DECOMMISSIONED:
        raise ValidationError({
            'status': "Cannot confirm or update OS on a decommissioned workstation."
        })

    if locked_ws.os_family != confirmed_os_family:
        previous_os = locked_ws.os_family
        locked_ws.os_family = confirmed_os_family
        locked_ws.save(update_fields=['os_family', 'updated_at'])
        log_audit_event(
            actor=actor,
            action=AuditLog.AuditAction.UPDATE,
            target=locked_ws,
            request=request,
            changes={
                'workstation_code': locked_ws.code,
                'previous_os': previous_os,
                'new_os': confirmed_os_family,
            },
        )

    return locked_ws


@transaction.atomic
def confirm_workstation_os(
    *,
    workstation: Workstation,
    actor,
    confirmed_os_family: str,
    request=None,
) -> Workstation:
    """Atomically confirm or update a workstation's OS family and record an AuditLog on change."""
    _validate_confirmed_os(confirmed_os_family)

    locked_ws = (
        Workstation.objects.select_for_update(of=('self',))
        .select_related('laboratory')
        .get(pk=workstation.pk)
    )
    locked_ws = _apply_confirmed_os(
        locked_ws=locked_ws,
        actor=actor,
        confirmed_os_family=confirmed_os_family,
        request=request,
    )
    workstation.os_family = locked_ws.os_family
    workstation.updated_at = locked_ws.updated_at
    return locked_ws


def _item_value(item, attr_name: str):
    if isinstance(item, dict):
        return item.get(attr_name)
    return getattr(item, attr_name)


def evaluate_historical_compliance(
    *,
    os_family_snapshot: str,
    items,
    has_os_scoped_mandatory: bool = False,
) -> tuple[str, str]:
    """
    Evaluate an inspection's historical compliance `(state, reason_code)` from snapshot items.

    Distinguishes an empty mandatory checklist (`NO_REQUIREMENTS`) or unresolved OS
    (`OS_NOT_RECORDED`) from missing verification inspections; callers are expected
    to pass items from a concrete verification event without mutating snapshots.
    """
    if os_family_snapshot == Workstation.OSFamily.UNSPECIFIED and has_os_scoped_mandatory:
        return (ComplianceState.NOT_CONFIGURED, ComplianceReason.OS_NOT_RECORDED)

    item_list = list(items)
    mandatory_items = [
        item for item in item_list if bool(_item_value(item, 'is_mandatory_snapshot'))
    ]
    if not mandatory_items:
        return (ComplianceState.NOT_CONFIGURED, ComplianceReason.NO_REQUIREMENTS)

    for item in mandatory_items:
        if _item_value(item, 'result') != SoftwareVerificationItem.CheckResult.INSTALLED:
            return (ComplianceState.NON_COMPLIANT, ComplianceReason.REQUIREMENTS_UNSATISFIED)

    return (ComplianceState.COMPLIANT, ComplianceReason.ALL_REQUIREMENTS_SATISFIED)


def _resolve_applicable_mandatory(
    workstation: Workstation,
    lab_mandatory_reqs: list[SoftwareRequirement],
) -> tuple[list[SoftwareRequirement], ComplianceResult | None]:
    """Filter active mandatory requirements for a workstation, returning any early terminal result."""
    mandatory_in_scope = [
        req
        for req in lab_mandatory_reqs
        if req.applicable_resource_id is None
        or req.applicable_resource_id == workstation.resource_id
    ]
    if not mandatory_in_scope:
        return [], ComplianceResult(
            state=ComplianceState.NOT_CONFIGURED,
            reason_code=ComplianceReason.NO_REQUIREMENTS,
        )

    if workstation.os_family == Workstation.OSFamily.UNSPECIFIED and any(
        req.applicable_os_family != SoftwareRequirement.ApplicableOS.ANY
        for req in mandatory_in_scope
    ):
        return [], ComplianceResult(
            state=ComplianceState.NOT_CONFIGURED,
            reason_code=ComplianceReason.OS_NOT_RECORDED,
        )

    applicable_mandatory = [
        req
        for req in mandatory_in_scope
        if is_requirement_applicable(req, workstation)
    ]
    if not applicable_mandatory:
        return [], ComplianceResult(
            state=ComplianceState.NOT_CONFIGURED,
            reason_code=ComplianceReason.NO_REQUIREMENTS,
        )

    return applicable_mandatory, None


def _evaluate_applicable_compliance(
    *,
    workstation: Workstation,
    applicable_mandatory: list[SoftwareRequirement],
    latest_verif: WorkstationVerification | None,
    verif_items: list[SoftwareVerificationItem],
) -> ComplianceResult:
    """Evaluate compliance for a workstation with known applicable mandatory requirements."""
    if latest_verif is None:
        return ComplianceResult(
            state=ComplianceState.NOT_YET_VERIFIED,
            reason_code=ComplianceReason.NO_VERIFICATION,
        )

    if latest_verif.os_family_snapshot != workstation.os_family:
        return ComplianceResult(
            state=ComplianceState.NON_COMPLIANT,
            reason_code=ComplianceReason.REQUIREMENTS_UNSATISFIED,
            latest_verification=latest_verif,
            unsatisfied_requirements=tuple(req.software_name for req in applicable_mandatory),
        )

    items_by_key = {
        normalize_software_key(item.software_name_snapshot): item
        for item in verif_items
    }
    unsatisfied: list[str] = []

    for req in applicable_mandatory:
        matched_item = items_by_key.get(normalize_software_key(req.software_name))
        if matched_item is None:
            unsatisfied.append(req.software_name)
            continue
        if matched_item.result != SoftwareVerificationItem.CheckResult.INSTALLED:
            unsatisfied.append(req.software_name)
            continue
        expected_ver = normalize_whitespace(req.expected_version)
        snapshot_ver = normalize_whitespace(matched_item.expected_version_snapshot)
        if expected_ver and snapshot_ver != expected_ver:
            unsatisfied.append(req.software_name)

    if unsatisfied:
        return ComplianceResult(
            state=ComplianceState.NON_COMPLIANT,
            reason_code=ComplianceReason.REQUIREMENTS_UNSATISFIED,
            latest_verification=latest_verif,
            unsatisfied_requirements=tuple(unsatisfied),
        )

    return ComplianceResult(
        state=ComplianceState.COMPLIANT,
        reason_code=ComplianceReason.ALL_REQUIREMENTS_SATISFIED,
        latest_verification=latest_verif,
    )


def compute_workstation_compliance(workstation: Workstation) -> ComplianceResult:
    """Compute current compliance `(state, reason_code)` by comparing latest verification against active policy."""
    current_ws = Workstation.objects.get(pk=workstation.pk)
    mandatory_in_scope = list(
        SoftwareRequirement.objects.filter(
            laboratory_id=current_ws.laboratory_id,
            is_active=True,
            is_mandatory=True,
        )
        .filter(
            Q(applicable_resource_id__isnull=True)
            | Q(applicable_resource_id=current_ws.resource_id)
        )
        .order_by('software_name', 'id')
    )
    applicable_mandatory, early_result = _resolve_applicable_mandatory(
        current_ws,
        mandatory_in_scope,
    )
    if early_result is not None:
        return early_result

    latest_verif = (
        current_ws.verifications.prefetch_related('items')
        .order_by('-verified_at', '-created_at', '-pk')
        .first()
    )
    verif_items = list(latest_verif.items.all()) if latest_verif is not None else []
    return _evaluate_applicable_compliance(
        workstation=current_ws,
        applicable_mandatory=applicable_mandatory,
        latest_verif=latest_verif,
        verif_items=verif_items,
    )


def compute_workstations_compliance_map(workstations) -> dict:
    """
    Compute current compliance results for an iterable of fresh Workstation instances.

    Materializes the input iterable exactly once, runs 0 queries on empty input, and uses
    at most 3 PostgreSQL queries for any non-empty list across multiple laboratories:
      1. Active mandatory SoftwareRequirement rows across involved laboratories.
      2. Latest WorkstationVerification per eligible workstation via DISTINCT ON.
      3. SoftwareVerificationItem rows for those latest verifications.

    Because re-fetching Workstation rows would exceed the 3-query budget, callers must
    pass up-to-date Workstation instances with populated pk, laboratory_id, resource_id,
    and os_family fields.
    """
    ws_list = list(workstations)
    if not ws_list:
        return {}

    lab_ids = {ws.laboratory_id for ws in ws_list}
    reqs_by_lab: dict = defaultdict(list)
    for req in SoftwareRequirement.objects.filter(
        laboratory_id__in=lab_ids,
        is_active=True,
        is_mandatory=True,
    ).order_by('laboratory_id', 'software_name', 'id'):
        reqs_by_lab[req.laboratory_id].append(req)

    results: dict = {}
    pending_by_ws: dict = {}
    for ws in ws_list:
        applicable_mandatory, early_result = _resolve_applicable_mandatory(
            ws,
            reqs_by_lab.get(ws.laboratory_id, []),
        )
        if early_result is not None:
            results[ws.pk] = early_result
        else:
            pending_by_ws[ws.pk] = (ws, applicable_mandatory)

    if pending_by_ws:
        latest_verifs = list(
            WorkstationVerification.objects.filter(
                workstation_id__in=list(pending_by_ws.keys()),
            )
            .order_by('workstation_id', '-verified_at', '-created_at', '-pk')
            .distinct('workstation_id')
        )
        latest_by_ws_id = {verif.workstation_id: verif for verif in latest_verifs}

        items_by_verif_id: dict = defaultdict(list)
        if latest_verifs:
            for item in SoftwareVerificationItem.objects.filter(
                verification_id__in=[verif.pk for verif in latest_verifs],
            ):
                items_by_verif_id[item.verification_id].append(item)

        for ws_id, (ws, applicable_mandatory) in pending_by_ws.items():
            latest_verif = latest_by_ws_id.get(ws_id)
            verif_items = (
                items_by_verif_id.get(latest_verif.pk, [])
                if latest_verif is not None
                else []
            )
            results[ws_id] = _evaluate_applicable_compliance(
                workstation=ws,
                applicable_mandatory=applicable_mandatory,
                latest_verif=latest_verif,
                verif_items=verif_items,
            )

    return results


def summarize_workstation_compliance(workstations, *, compliance_map=None) -> dict:
    """
    Summarize workstation statuses and active compliance counts from a single pass over input.

    DECOMMISSIONED workstations are counted in status_counts and decommissioned_excluded_count
    only; they are excluded from active compliance state counts, reason counts, and
    total_active_workstations. Does not compute a headline compliance percentage that could
    obscure unverified, unconfigured, or unavailable workstations.
    """
    ws_list = list(workstations)
    status_counts = {value: 0 for value in Workstation.OperationalStatus.values}
    compliance_counts = {value: 0 for value in ComplianceState.values}
    reason_counts = {value: 0 for value in ComplianceReason.values}

    active_workstations: list[Workstation] = []
    decommissioned_excluded_count = 0

    for ws in ws_list:
        status_counts[ws.status] = status_counts.get(ws.status, 0) + 1
        if ws.status == Workstation.OperationalStatus.DECOMMISSIONED:
            decommissioned_excluded_count += 1
        else:
            active_workstations.append(ws)

    if compliance_map is None:
        resolved_map = compute_workstations_compliance_map(active_workstations)
    else:
        resolved_map = compliance_map

    for ws in active_workstations:
        if ws.pk not in resolved_map:
            raise ValueError(
                f"Provided compliance_map is missing an entry for workstation {ws.pk}."
            )
        result = resolved_map[ws.pk]
        compliance_counts[result.state] = compliance_counts.get(result.state, 0) + 1
        reason_counts[result.reason_code] = reason_counts.get(result.reason_code, 0) + 1

    verified_active_count = (
        compliance_counts[ComplianceState.COMPLIANT]
        + compliance_counts[ComplianceState.NON_COMPLIANT]
    )

    return {
        'total_input_count': len(ws_list),
        'total_active_workstations': len(active_workstations),
        'decommissioned_excluded_count': decommissioned_excluded_count,
        'verified_active_count': verified_active_count,
        'status_counts': status_counts,
        'compliance_counts': compliance_counts,
        'reason_counts': reason_counts,
    }


@transaction.atomic
def record_workstation_verification(
    *,
    workstation: Workstation,
    actor,
    confirmed_os_family: str,
    submitted_items,
    remarks: str = '',
    request=None,
) -> WorkstationVerification:
    """
    Atomically confirm workstation OS, validate against server checklist, and store immutable snapshots.

    All updates (OS confirmation, AuditLog, verification header, and snapshot items) commit together
    or roll back entirely on any authorization or validation error.
    """
    _validate_confirmed_os(confirmed_os_family)

    locked_ws = (
        Workstation.objects.select_for_update(of=('self',))
        .select_related('laboratory')
        .get(pk=workstation.pk)
    )
    locked_ws = _apply_confirmed_os(
        locked_ws=locked_ws,
        actor=actor,
        confirmed_os_family=confirmed_os_family,
        request=request,
    )

    checklist = generate_verification_checklist(
        locked_ws,
        confirmed_os_family=confirmed_os_family,
    )
    expected_by_key = {
        normalize_software_key(req.software_name): req for req in checklist
    }

    if submitted_items is None:
        raise ValidationError({'items': "Submitted verification checklist cannot be None."})

    parsed_by_key: dict[str, dict] = {}
    for raw_entry in submitted_items:
        if not isinstance(raw_entry, dict):
            raise ValidationError({'items': "Each verification item must be a dictionary payload."})
        raw_name = raw_entry.get('software_name', '')
        key = normalize_software_key(raw_name)
        if not key:
            raise ValidationError({'items': "Each submitted verification item requires a software_name."})
        if key in parsed_by_key:
            raise ValidationError({
                'items': f"Duplicate submitted verification item for '{raw_name}'."
            })
        if key not in expected_by_key:
            raise ValidationError({
                'items': f"Unexpected or inapplicable software item '{raw_name}' for this checklist."
            })

        result = raw_entry.get('result')
        if result not in SoftwareVerificationItem.CheckResult.values:
            raise ValidationError({
                'items': f"Invalid verification result '{result}' for '{raw_name}'."
            })

        parsed_by_key[key] = raw_entry

    missing_names = [
        req.software_name for key, req in expected_by_key.items() if key not in parsed_by_key
    ]
    if missing_names:
        raise ValidationError({
            'items': f"Missing required checklist item(s): {', '.join(missing_names)}."
        })

    snapshot_eval_payload = [
        {
            'is_mandatory_snapshot': req.is_mandatory,
            'result': parsed_by_key[normalize_software_key(req.software_name)]['result'],
        }
        for req in checklist
    ]
    overall_result, _ = evaluate_historical_compliance(
        os_family_snapshot=confirmed_os_family,
        items=snapshot_eval_payload,
        has_os_scoped_mandatory=False,
    )

    verification = WorkstationVerification.objects.create(
        workstation=locked_ws,
        verified_by=actor,
        os_family_snapshot=confirmed_os_family,
        overall_result=overall_result,
        remarks=(remarks or '').strip(),
    )

    for req in checklist:
        entry = parsed_by_key[normalize_software_key(req.software_name)]
        SoftwareVerificationItem.objects.create(
            verification=verification,
            requirement=req,
            software_name_snapshot=req.software_name,
            expected_version_snapshot=req.expected_version,
            is_mandatory_snapshot=req.is_mandatory,
            installed_version=entry.get('installed_version') or '',
            result=entry['result'],
            remarks=(entry.get('remarks') or '').strip(),
        )

    log_audit_event(
        actor=actor,
        action=AuditLog.AuditAction.CREATE,
        target=verification,
        request=request,
        changes={
            'event': 'workstation_verification_recorded',
            'workstation_code': locked_ws.code,
            'laboratory': locked_ws.laboratory.code,
            'confirmed_os': confirmed_os_family,
            'overall_result': overall_result,
            'item_count': len(checklist),
        },
    )

    workstation.os_family = locked_ws.os_family
    workstation.updated_at = locked_ws.updated_at
    return verification


def _lock_requirement(requirement: SoftwareRequirement) -> SoftwareRequirement:
    """Lock a saved SoftwareRequirement row and load its laboratory and resource scope."""
    if requirement is None or not getattr(requirement, 'pk', None):
        raise ValidationError("A saved software requirement is required.")
    return (
        SoftwareRequirement.objects.select_for_update(of=('self',))
        .select_related('laboratory', 'applicable_resource')
        .get(pk=requirement.pk)
    )


def _validate_requirement_policy_fields(
    *,
    laboratory: Laboratory,
    software_name,
    expected_version='',
    applicable_resource=None,
    applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
    is_mandatory=True,
    notes='',
) -> dict:
    """Normalize and validate all SoftwareRequirement policy attributes."""
    clean_name = normalize_software_name(software_name)
    if not clean_name:
        raise ValidationError({'software_name': "Software name cannot be blank."})

    clean_version = normalize_whitespace(expected_version)
    clean_notes = (notes or '').strip()

    if applicable_os_family not in SoftwareRequirement.ApplicableOS.values:
        raise ValidationError({
            'applicable_os_family': "Select a valid applicable OS family (ANY, WINDOWS, or LINUX)."
        })

    if not isinstance(is_mandatory, bool):
        raise ValidationError({'is_mandatory': "Mandatory flag must be a boolean value."})

    resolved_resource = None
    if applicable_resource is not None:
        resource_pk = getattr(applicable_resource, 'pk', None)
        if not resource_pk:
            raise ValidationError({
                'applicable_resource': "Selected desktop resource must be a saved inventory record."
            })
        resolved_resource = (
            Resource.objects.select_related('category')
            .filter(pk=resource_pk)
            .first()
        )
        if resolved_resource is None:
            raise ValidationError({
                'applicable_resource': "Selected desktop resource does not exist."
            })
        _validate_desktop_resource_parity(
            resolved_resource,
            laboratory.id,
            field_name='applicable_resource',
        )

    return {
        'software_name': clean_name,
        'expected_version': clean_version,
        'applicable_resource': resolved_resource,
        'applicable_os_family': applicable_os_family,
        'is_mandatory': is_mandatory,
        'notes': clean_notes,
    }


def _check_duplicate_active_requirement(*, laboratory_id, software_name: str, exclude_pk=None):
    """Reject another active requirement with the same normalized name in the same laboratory."""
    dup_qs = SoftwareRequirement.objects.filter(
        laboratory_id=laboratory_id,
        is_active=True,
        software_name__iexact=software_name,
    )
    if exclude_pk is not None:
        dup_qs = dup_qs.exclude(pk=exclude_pk)
    if dup_qs.exists():
        raise ValidationError({
            'software_name': (
                f"An active software requirement for '{software_name}' "
                f"already exists in this laboratory."
            )
        })


def _convert_requirement_integrity_error(exc: IntegrityError, software_name: str) -> ValidationError:
    """Convert known PostgreSQL SoftwareRequirement constraint violations to clear ValidationErrors."""
    error_text = str(exc)
    if 'unique_active_sw_req_lab_ci' in error_text:
        return ValidationError({
            'software_name': (
                f"An active software requirement for '{software_name}' "
                f"already exists in this laboratory."
            )
        })
    if 'chk_swreq_name_nonempty' in error_text:
        return ValidationError({'software_name': "Software name cannot be blank."})
    return ValidationError(
        "Unable to save software requirement due to a database constraint conflict."
    )


def _requirement_audit_snapshot(req: SoftwareRequirement) -> dict:
    """Build a safe, privacy-preserving policy snapshot for AuditLog entries."""
    return {
        'software_name': req.software_name,
        'expected_version': req.expected_version,
        'applicable_os_family': req.applicable_os_family,
        'applicable_resource_asset_tag': (
            req.applicable_resource.asset_tag if req.applicable_resource_id else None
        ),
        'is_mandatory': req.is_mandatory,
    }


def create_software_requirement(
    *,
    laboratory: Laboratory,
    actor,
    software_name: str,
    expected_version: str = '',
    applicable_resource: Resource | None = None,
    applicable_os_family: str = SoftwareRequirement.ApplicableOS.ANY,
    is_mandatory: bool = True,
    notes: str = '',
    request=None,
) -> SoftwareRequirement:
    """Atomically create an active SoftwareRequirement and record a CREATE audit event."""
    if laboratory is None or not getattr(laboratory, 'pk', None):
        if (
            actor is None
            or not getattr(actor, 'is_authenticated', False)
            or not getattr(actor, 'is_active', False)
        ):
            raise PermissionDenied("You are not authorized to manage software requirements.")
        raise ValidationError({'laboratory': "A saved laboratory is required."})

    normalized_for_err = normalize_software_name(software_name)
    try:
        with transaction.atomic():
            fresh_lab = Laboratory.objects.get(pk=laboratory.pk)
            _authorize_laboratory_actor(actor, fresh_lab)

            validated = _validate_requirement_policy_fields(
                laboratory=fresh_lab,
                software_name=software_name,
                expected_version=expected_version,
                applicable_resource=applicable_resource,
                applicable_os_family=applicable_os_family,
                is_mandatory=is_mandatory,
                notes=notes,
            )
            normalized_for_err = validated['software_name']
            _check_duplicate_active_requirement(
                laboratory_id=fresh_lab.pk,
                software_name=validated['software_name'],
            )

            requirement = SoftwareRequirement(
                laboratory=fresh_lab,
                is_active=True,
                **validated,
            )
            requirement.full_clean()
            requirement.save()

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.CREATE,
                target=requirement,
                request=request,
                changes={
                    'event': 'software_requirement_created',
                    'laboratory': fresh_lab.code,
                    **_requirement_audit_snapshot(requirement),
                },
            )
    except IntegrityError as exc:
        raise _convert_requirement_integrity_error(exc, normalized_for_err) from exc

    return requirement


@transaction.atomic
def update_software_requirement_notes(
    *,
    requirement: SoftwareRequirement,
    actor,
    notes: str,
    request=None,
) -> SoftwareRequirement:
    """Update a SoftwareRequirement's notes in place, skipping DB write and audit on no-op."""
    locked_req = _lock_requirement(requirement)
    _authorize_laboratory_actor(actor, locked_req.laboratory)

    new_notes = (notes or '').strip()
    if locked_req.notes == new_notes:
        return locked_req

    previous_notes = locked_req.notes
    locked_req.notes = new_notes
    locked_req.save(update_fields=['notes', 'updated_at'])

    log_audit_event(
        actor=actor,
        action=AuditLog.AuditAction.UPDATE,
        target=locked_req,
        request=request,
        changes={
            'event': 'software_requirement_notes_updated',
            'laboratory': locked_req.laboratory.code,
            'software_name': locked_req.software_name,
            'previous_notes': previous_notes,
            'new_notes': new_notes,
        },
    )
    requirement.notes = locked_req.notes
    requirement.updated_at = locked_req.updated_at
    return locked_req


@transaction.atomic
def retire_software_requirement(
    *,
    requirement: SoftwareRequirement,
    actor,
    reason: str = '',
    request=None,
) -> SoftwareRequirement:
    """Retire an active SoftwareRequirement without altering verification history; skip audit on no-op."""
    locked_req = _lock_requirement(requirement)
    _authorize_laboratory_actor(actor, locked_req.laboratory)

    if not locked_req.is_active:
        return locked_req

    locked_req.is_active = False
    locked_req.save(update_fields=['is_active', 'updated_at'])

    changes = {
        'event': 'software_requirement_retired',
        'laboratory': locked_req.laboratory.code,
        **_requirement_audit_snapshot(locked_req),
    }
    clean_reason = (reason or '').strip()
    if clean_reason:
        changes['reason'] = clean_reason

    log_audit_event(
        actor=actor,
        action=AuditLog.AuditAction.UPDATE,
        target=locked_req,
        request=request,
        changes=changes,
    )
    requirement.is_active = locked_req.is_active
    requirement.updated_at = locked_req.updated_at
    return locked_req


def reactivate_software_requirement(
    *,
    requirement: SoftwareRequirement,
    actor,
    reason: str = '',
    request=None,
) -> SoftwareRequirement:
    """Reactivate a retired SoftwareRequirement if no duplicate active requirement exists."""
    normalized_for_err = normalize_software_name(getattr(requirement, 'software_name', ''))
    try:
        with transaction.atomic():
            locked_req = _lock_requirement(requirement)
            _authorize_laboratory_actor(actor, locked_req.laboratory)
            normalized_for_err = locked_req.software_name

            if locked_req.is_active:
                return locked_req

            _check_duplicate_active_requirement(
                laboratory_id=locked_req.laboratory_id,
                software_name=locked_req.software_name,
                exclude_pk=locked_req.pk,
            )

            locked_req.is_active = True
            locked_req.save(update_fields=['is_active', 'updated_at'])

            changes = {
                'event': 'software_requirement_reactivated',
                'laboratory': locked_req.laboratory.code,
                **_requirement_audit_snapshot(locked_req),
            }
            clean_reason = (reason or '').strip()
            if clean_reason:
                changes['reason'] = clean_reason

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.UPDATE,
                target=locked_req,
                request=request,
                changes=changes,
            )
    except IntegrityError as exc:
        raise _convert_requirement_integrity_error(exc, normalized_for_err) from exc

    requirement.is_active = locked_req.is_active
    requirement.updated_at = locked_req.updated_at
    return locked_req


def replace_software_requirement(
    *,
    requirement: SoftwareRequirement,
    actor,
    software_name=None,
    expected_version=None,
    applicable_resource=_UNSET,
    applicable_os_family=None,
    is_mandatory=None,
    notes=None,
    reason: str = '',
    request=None,
) -> SoftwareRequirement:
    """
    Atomically retire an active SoftwareRequirement and create its replacement policy.

    Identical replacements (all policy fields and notes unchanged) are a no-op with no audit.
    Notes-only changes are rejected so callers use update_software_requirement_notes() instead.
    """
    normalized_for_err = normalize_software_name(
        getattr(requirement, 'software_name', '') if software_name is None else software_name
    )
    try:
        with transaction.atomic():
            locked_req = _lock_requirement(requirement)
            _authorize_laboratory_actor(actor, locked_req.laboratory)

            if not locked_req.is_active:
                raise ValidationError({
                    'is_active': (
                        "Cannot replace a retired software requirement. "
                        "Reactivate it or create a new requirement instead."
                    )
                })

            target_name = locked_req.software_name if software_name is None else software_name
            target_version = locked_req.expected_version if expected_version is None else expected_version
            target_resource = (
                locked_req.applicable_resource
                if applicable_resource is _UNSET
                else applicable_resource
            )
            target_os = (
                locked_req.applicable_os_family
                if applicable_os_family is None
                else applicable_os_family
            )
            target_mandatory = (
                locked_req.is_mandatory if is_mandatory is None else is_mandatory
            )
            target_notes = locked_req.notes if notes is None else notes

            validated = _validate_requirement_policy_fields(
                laboratory=locked_req.laboratory,
                software_name=target_name,
                expected_version=target_version,
                applicable_resource=target_resource,
                applicable_os_family=target_os,
                is_mandatory=target_mandatory,
                notes=target_notes,
            )
            normalized_for_err = validated['software_name']

            policy_changed = (
                validated['software_name'] != locked_req.software_name
                or validated['expected_version'] != locked_req.expected_version
                or validated['applicable_os_family'] != locked_req.applicable_os_family
                or (
                    validated['applicable_resource'].pk
                    if validated['applicable_resource'] is not None
                    else None
                ) != locked_req.applicable_resource_id
                or validated['is_mandatory'] != locked_req.is_mandatory
            )
            notes_changed = validated['notes'] != locked_req.notes

            if not policy_changed and not notes_changed:
                return locked_req

            if not policy_changed and notes_changed:
                raise ValidationError({
                    'notes': (
                        "Only notes changed. Use update_software_requirement_notes() "
                        "to update notes in place."
                    )
                })

            _check_duplicate_active_requirement(
                laboratory_id=locked_req.laboratory_id,
                software_name=validated['software_name'],
                exclude_pk=locked_req.pk,
            )

            previous_snapshot = _requirement_audit_snapshot(locked_req)

            locked_req.is_active = False
            locked_req.save(update_fields=['is_active', 'updated_at'])

            replacement = SoftwareRequirement(
                laboratory=locked_req.laboratory,
                is_active=True,
                **validated,
            )
            replacement.full_clean()
            replacement.save()

            changes = {
                'event': 'software_requirement_replaced',
                'laboratory': locked_req.laboratory.code,
                'retired_requirement_id': str(locked_req.pk),
                'replacement_requirement_id': str(replacement.pk),
                'previous': previous_snapshot,
                'new': _requirement_audit_snapshot(replacement),
            }
            clean_reason = (reason or '').strip()
            if clean_reason:
                changes['reason'] = clean_reason

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.UPDATE,
                target=replacement,
                request=request,
                changes=changes,
            )
    except IntegrityError as exc:
        raise _convert_requirement_integrity_error(exc, normalized_for_err) from exc

    requirement.is_active = locked_req.is_active
    requirement.updated_at = locked_req.updated_at
    return replacement
