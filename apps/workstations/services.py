from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models import Q

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.users.permissions import user_can_manage_laboratory
from apps.workstations.models import (
    SoftwareRequirement,
    SoftwareVerificationItem,
    Workstation,
    WorkstationVerification,
    normalize_software_key,
    normalize_whitespace,
)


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


def _authorize_workstation_actor(actor, workstation: Workstation):
    """Ensure actor is authenticated, active, and permitted to manage workstation's laboratory."""
    if (
        actor is None
        or not getattr(actor, 'is_authenticated', False)
        or not getattr(actor, 'is_active', False)
        or not user_can_manage_laboratory(actor, workstation.laboratory)
    ):
        raise PermissionDenied("You are not authorized to manage or verify this workstation.")
    return actor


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


def compute_workstation_compliance(workstation: Workstation) -> ComplianceResult:
    """Compute current compliance `(state, reason_code)` by comparing latest verification against active policy."""
    current_ws = Workstation.objects.get(pk=workstation.pk)
    scope_reqs = list(
        SoftwareRequirement.objects.filter(
            laboratory_id=current_ws.laboratory_id,
            is_active=True,
        )
        .filter(
            Q(applicable_resource_id__isnull=True)
            | Q(applicable_resource_id=current_ws.resource_id)
        )
        .order_by('-is_mandatory', 'software_name', 'id')
    )
    mandatory_in_scope = [req for req in scope_reqs if req.is_mandatory]
    if not mandatory_in_scope:
        return ComplianceResult(
            state=ComplianceState.NOT_CONFIGURED,
            reason_code=ComplianceReason.NO_REQUIREMENTS,
        )

    if current_ws.os_family == Workstation.OSFamily.UNSPECIFIED and any(
        req.applicable_os_family != SoftwareRequirement.ApplicableOS.ANY
        for req in mandatory_in_scope
    ):
        return ComplianceResult(
            state=ComplianceState.NOT_CONFIGURED,
            reason_code=ComplianceReason.OS_NOT_RECORDED,
        )

    applicable_mandatory = [
        req for req in mandatory_in_scope if is_requirement_applicable(req, current_ws)
    ]
    if not applicable_mandatory:
        return ComplianceResult(
            state=ComplianceState.NOT_CONFIGURED,
            reason_code=ComplianceReason.NO_REQUIREMENTS,
        )

    latest_verif = (
        current_ws.verifications.prefetch_related('items')
        .order_by('-verified_at', '-created_at')
        .first()
    )
    if latest_verif is None:
        return ComplianceResult(
            state=ComplianceState.NOT_YET_VERIFIED,
            reason_code=ComplianceReason.NO_VERIFICATION,
        )

    if latest_verif.os_family_snapshot != current_ws.os_family:
        return ComplianceResult(
            state=ComplianceState.NON_COMPLIANT,
            reason_code=ComplianceReason.REQUIREMENTS_UNSATISFIED,
            latest_verification=latest_verif,
            unsatisfied_requirements=tuple(req.software_name for req in applicable_mandatory),
        )

    items_by_key = {
        normalize_software_key(item.software_name_snapshot): item
        for item in latest_verif.items.all()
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
    locked_ws = confirm_workstation_os(
        workstation=locked_ws,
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

    workstation.os_family = locked_ws.os_family
    workstation.updated_at = locked_ws.updated_at
    return verification
