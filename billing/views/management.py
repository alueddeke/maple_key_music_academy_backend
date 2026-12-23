from django.shortcuts import render
from django.http import HttpResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from ..models import Invoice, Lesson, BillableContact, MonthlyInvoiceBatch, BatchLessonItem, BatchRejectionSnapshot, StudentInvoice, RecurringLessonsSchedule, SchoolMonthlyExpenses, PreBillingInvoice, SchoolExpenseItem
from ..serializers import (
    UserSerializer, InvoiceSerializer,
    BillableContactSerializer, StudentCreateSerializer,
    MonthlyInvoiceBatchSerializer, BatchLessonItemSerializer, RecurringScheduleSerializer,
    BatchRejectionSnapshotSerializer, TeacherDetailSerializer, TeacherUpdateSerializer,
    TrialLessonCreateSerializer, ManagementLessonLengthSerializer,
    ManagementOneOffLessonSerializer,
)
from ..services.bulk_lesson_items import bulk_update_lesson_items
from ..services.lesson_rows import (
    SCHOOL_TZ, LessonToggleError, add_one_off_lesson, change_lesson_length,
    follow_schedule_duration, follow_schedule_type, land_moved_lessons,
    lock_student_drafts, reads_rows, release_lock_on_edit, store_draft_amounts,
)
from ..services.rates import resolve_rates
from ..services.teacher_pay import approved_teacher_pay
from custom_auth.authentication import release_email, revoke_user_tokens
from teacher_profiles.instruments import instrument_names
from custom_auth.decorators import (
    role_required, teacher_required, management_required,
    teacher_or_management_required
)
from .pre_billing import STUDENT_BILLING_OFF_ERROR
import logging
import calendar
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.core.exceptions import ValidationError
from django.core.validators import DecimalValidator

logger = logging.getLogger(__name__)

User = get_user_model()


# HELPER FUNCTIONS

def validate_batch_billable_contacts(batch):
    """
    Validate that all students in the batch have complete billable contact information.

    Returns:
        List of error dicts if validation fails, None if all valid.
        Each error dict: {
            'student_id': int,
            'student_name': str,
            'missing_fields': list of str
        }
    """
    errors = []

    # Get unique students from batch lesson items
    students = set(item.student for item in batch.lesson_items.all())

    required_fields = [
        'first_name', 'last_name', 'email', 'phone',
        'street_address', 'city', 'province', 'postal_code'
    ]

    for student in students:
        # Get primary billable contact
        try:
            primary_contact = student.billable_contacts.get(is_primary=True)
        except BillableContact.DoesNotExist:
            errors.append({
                'student_id': student.id,
                'student_name': student.get_full_name(),
                'missing_fields': ['primary_billable_contact'],
                'message': f'{student.get_full_name()} has no primary billable contact'
            })
            continue

        # Check for missing/empty required fields
        missing_fields = []
        for field in required_fields:
            value = getattr(primary_contact, field, None)
            if not value or (isinstance(value, str) and not value.strip()):
                missing_fields.append(field)

        if missing_fields:
            errors.append({
                'student_id': student.id,
                'student_name': student.get_full_name(),
                'missing_fields': missing_fields,
                'message': f'{student.get_full_name()} is missing: {", ".join(missing_fields)}'
            })

    return errors if errors else None


# MANAGEMENT ENDPOINTS FOR USER APPROVAL SYSTEM

@api_view(['GET', 'POST'])
@management_required
def approved_email_list(request):
    """Management can view and add pre-approved emails"""
    from ..models import ApprovedEmail
    from ..serializers import ApprovedEmailSerializer
    from ..invitation_utils import create_and_send_invitation

    if request.method == 'GET':
        approved_emails = ApprovedEmail.objects.filter(approved_by__school=request.user.school)
        serializer = ApprovedEmailSerializer(approved_emails, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        data['approved_by'] = request.user.id
        serializer = ApprovedEmailSerializer(data=data)
        if serializer.is_valid():
            approved_email = serializer.save()

            # Create and send invitation
            success, message, invitation = create_and_send_invitation(approved_email)

            response_data = serializer.data
            response_data['invitation_sent'] = success
            response_data['invitation_message'] = message

            return Response(response_data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
@management_required
def approved_email_delete(request, pk):
    """Management can delete pre-approved emails"""
    from ..models import ApprovedEmail

    try:
        approved_email = ApprovedEmail.objects.get(pk=pk, approved_by__school=request.user.school)
        approved_email.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    except ApprovedEmail.DoesNotExist:
        return Response({'error': 'Approved email not found'}, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@management_required
def registration_request_list(request):
    """Management can view all registration requests scoped to their school"""
    from ..models import UserRegistrationRequest
    from ..serializers import UserRegistrationRequestSerializer

    requests = UserRegistrationRequest.objects.filter(school=request.user.school)
    status_filter = request.GET.get('status')
    if status_filter:
        requests = requests.filter(status=status_filter)

    serializer = UserRegistrationRequestSerializer(requests, many=True)
    return Response(serializer.data)


@api_view(['POST'])
@management_required
def approve_registration_request(request, pk):
    """Management approves a registration request and sends invitation email"""
    from ..models import UserRegistrationRequest, ApprovedEmail, InvitationToken
    from ..invitation_utils import generate_invitation_token, send_invitation_email

    try:
        reg_request = UserRegistrationRequest.objects.get(pk=pk, school=request.user.school)

        if reg_request.status != 'pending':
            return Response({
                'error': 'Only pending requests can be approved'
            }, status=status.HTTP_400_BAD_REQUEST)

        # Mark as approved
        reg_request.status = 'approved'
        reg_request.reviewed_by = request.user
        reg_request.reviewed_at = timezone.now()

        # Store management notes
        management_notes = request.data.get('notes', '')
        if management_notes:
            reg_request.notes = management_notes

        reg_request.save()

        # Create ApprovedEmail entry
        approved_email, created = ApprovedEmail.objects.get_or_create(
            email=reg_request.email,
            defaults={
                'user_type': reg_request.user_type,
                'approved_by': request.user,
                'notes': f'Approved from registration request'
            }
        )

        # Generate invitation token and send email
        token = generate_invitation_token(approved_email)
        success, message = send_invitation_email(token)

        if not success:
            logger.warning('Failed to send invitation email to %s: %s', reg_request.email, message)

        return Response({
            'message': 'Registration approved and invitation email sent',
            'email': reg_request.email,
            'user_type': reg_request.user_type
        })

    except UserRegistrationRequest.DoesNotExist:
        return Response({'error': 'Registration request not found'}, status=status.HTTP_404_NOT_FOUND)


@api_view(['POST'])
@management_required
def reject_registration_request(request, pk):
    """Management rejects a registration request"""
    from ..models import UserRegistrationRequest

    try:
        reg_request = UserRegistrationRequest.objects.get(pk=pk, school=request.user.school)

        if reg_request.status != 'pending':
            return Response({
                'error': 'Only pending requests can be rejected'
            }, status=status.HTTP_400_BAD_REQUEST)

        # Mark as rejected
        reg_request.status = 'rejected'
        reg_request.reviewed_by = request.user
        reg_request.reviewed_at = timezone.now()
        reg_request.notes = request.data.get('notes', '')
        reg_request.save()

        return Response({
            'message': 'Registration request rejected',
            'email': reg_request.email
        })

    except UserRegistrationRequest.DoesNotExist:
        return Response({'error': 'Registration request not found'}, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@management_required
def management_all_users(request):
    """Management can view all users with detailed information"""
    from ..serializers import DetailedUserSerializer

    # Filter by user_type if provided
    user_type = request.GET.get('user_type')
    approval_status = request.GET.get('is_approved')

    users = User.objects.filter(school=request.user.school)

    if user_type:
        users = users.filter(user_type=user_type)
    if approval_status is not None:
        users = users.filter(is_approved=approval_status.lower() == 'true')

    serializer = DetailedUserSerializer(users, many=True)
    return Response(serializer.data)


@api_view(['DELETE'])
@management_required
def management_delete_user(request, pk):
    """Management can delete any user (except themselves)"""
    try:
        user = User.objects.get(pk=pk, school=request.user.school)

        # Prevent self-deletion
        if user.id == request.user.id:
            return Response({
                'error': 'Cannot delete your own account'
            }, status=status.HTTP_400_BAD_REQUEST)

        user_email = user.email
        user.delete()

        return Response({
            'message': f'Successfully deleted user {user_email}'
        }, status=status.HTTP_200_OK)

    except User.DoesNotExist:
        return Response({
            'error': 'User not found'
        }, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET', 'PUT'])
@management_required
def waive_policy_settings(request):
    """School waived-cancellation policy (MAP-101). Management-only."""
    from ..models import SchoolSettings
    from ..serializers import WaivePolicySerializer

    settings = SchoolSettings.get_settings_for_school(request.user.school)

    if request.method == 'GET':
        return Response(WaivePolicySerializer(settings).data)

    serializer = WaivePolicySerializer(settings, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save(updated_by=request.user)
        return Response(serializer.data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@management_required
def list_invoice_recipients(request):
    """List all invoice recipient emails (management only)"""
    from ..models import InvoiceRecipientEmail
    from ..serializers import InvoiceRecipientEmailSerializer

    recipients = InvoiceRecipientEmail.objects.filter(school=request.user.school)
    serializer = InvoiceRecipientEmailSerializer(recipients, many=True)
    return Response(serializer.data)


@api_view(['POST'])
@management_required
def add_invoice_recipient(request):
    """Add a new invoice recipient email (management only)"""
    from ..models import InvoiceRecipientEmail
    from ..serializers import InvoiceRecipientEmailSerializer

    serializer = InvoiceRecipientEmailSerializer(data=request.data)

    if serializer.is_valid():
        # Check if email already exists for this school
        email = serializer.validated_data['email']
        if InvoiceRecipientEmail.objects.filter(email=email, school=request.user.school).exists():
            return Response(
                {'error': 'This email is already in the recipient list'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Set created_by to current user and scope to school
        serializer.save(created_by=request.user, school=request.user.school)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
@management_required
def delete_invoice_recipient(request, pk):
    """Delete an invoice recipient email (management only)"""
    from ..models import InvoiceRecipientEmail

    try:
        recipient = InvoiceRecipientEmail.objects.get(pk=pk, school=request.user.school)
        recipient.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    except InvoiceRecipientEmail.DoesNotExist:
        return Response(
            {'error': 'Recipient not found'},
            status=status.HTTP_404_NOT_FOUND
        )


# Step 2: Dual-Rate System API Endpoints

@api_view(['GET', 'PATCH'])
@management_required
def school_settings(request):
    """
    Get or update school settings for the user's school.
    Management only.
    """
    from ..models import SchoolSettings
    from ..serializers import SchoolSettingsSerializer

    # Get or create the school settings for user's school
    settings = SchoolSettings.get_settings_for_school(request.user.school)

    if request.method == 'GET':
        serializer = SchoolSettingsSerializer(settings)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        serializer = SchoolSettingsSerializer(settings, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save(updated_by=request.user)
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@management_required
def teacher_list_with_stats(request):
    """
    List all teachers with computed stats.
    Management only.
    """
    from ..serializers import TeacherListSerializer

    # Removed teachers (soft-deleted, MAP-220) stay out of the list — the
    # assign-teacher picker is built from it and the backend rejects inactive ids.
    teachers = User.objects.filter(
        user_type='teacher',
        is_approved=True,
        is_active=True,
        school=request.user.school
    ).order_by('last_name', 'first_name').select_related(
        'teacher_profile'
    ).prefetch_related('teacher_profile__instruments')
    serializer = TeacherListSerializer(teachers, many=True)
    return Response(serializer.data)


def _parse_rate(raw, field_name, label):
    """
    Parse a teacher rate from a request body: a finite Decimal >= 0 that fits
    the User model field (its max_digits / decimal_places). Returns
    (value, None) or (None, error message).
    """
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None, f'Invalid {label} format'
    if not value.is_finite():
        return None, f'Invalid {label} format'
    if value < 0:
        return None, f'{label.capitalize()} must be positive'
    field = User._meta.get_field(field_name)
    try:
        DecimalValidator(field.max_digits, field.decimal_places)(value)
    except ValidationError:
        largest = Decimal(10) ** (field.max_digits - field.decimal_places) - Decimal(1).scaleb(-field.decimal_places)
        return None, (
            f'{label.capitalize()} must be at most {largest} '
            f'with no more than {field.decimal_places} decimal places'
        )
    return value, None


def _set_open_rows_teacher_rate(teacher, lesson_type, rate):
    """
    Give the teacher's rows of this lesson type in open (draft/submitted)
    Monthly Invoices the rate. The months are locked first and only their rows
    are written (MAP-439): a month that is approved while this waits is no
    longer in the list, so its rows keep the rate its lessons were recorded
    with, and an approval that starts now waits and reads the new rate.
    """
    with transaction.atomic():
        open_months = list(
            MonthlyInvoiceBatch.objects.select_for_update()
            .filter(teacher=teacher, status__in=['draft', 'submitted'])
            .order_by('pk')
        )
        BatchLessonItem.objects.filter(
            batch__in=open_months, lesson_type=lesson_type,
        ).update(teacher_rate=rate)


@api_view(['GET', 'PATCH'])
@management_required
def teacher_detail(request, pk):
    """
    Get teacher details with stats, or update the teacher's rates:
    hourly_rate (in-person) and/or online_hourly_rate (null = school default).
    Management only.
    """
    from ..serializers import TeacherDetailSerializer
    from ..services.rates import resolve_rates

    try:
        teacher = User.objects.get(pk=pk, user_type='teacher', school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Teacher not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        serializer = TeacherDetailSerializer(teacher)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        # Only the two rate fields can be updated (MAP-163)
        sends_hourly = 'hourly_rate' in request.data
        sends_online = 'online_hourly_rate' in request.data
        if not sends_hourly and not sends_online:
            return Response(
                {'error': 'Only hourly_rate or online_hourly_rate can be updated'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate every field before writing anything
        if sends_hourly:
            new_rate, error = _parse_rate(request.data['hourly_rate'], 'hourly_rate', 'hourly rate')
            if error:
                return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

        if sends_online:
            # null clears the override: the teacher returns to the school online rate
            new_online_rate = None
            if request.data['online_hourly_rate'] is not None:
                new_online_rate, error = _parse_rate(
                    request.data['online_hourly_rate'], 'online_hourly_rate', 'online hourly rate'
                )
                if error:
                    return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

        if sends_hourly:
            teacher.hourly_rate = new_rate
        if sends_online:
            teacher.online_hourly_rate = new_online_rate
        teacher.save()

        schedules_updated = 0
        if request.data.get('apply_to_schedules'):
            if sends_hourly:
                # Update active in-person recurring schedules
                schedules_updated += RecurringLessonsSchedule.objects.filter(
                    teacher=teacher,
                    is_active=True,
                    lesson_type='in_person'
                ).update(teacher_rate=new_rate)

                # Update lesson items in open (draft/submitted) batches
                _set_open_rows_teacher_rate(teacher, 'in_person', new_rate)

            if sends_online:
                online_rate, _ = resolve_rates(teacher.school, teacher, 'online')
                schedules_updated += RecurringLessonsSchedule.objects.filter(
                    teacher=teacher,
                    is_active=True,
                    lesson_type='online'
                ).update(teacher_rate=online_rate)

                _set_open_rows_teacher_rate(teacher, 'online', online_rate)

        serializer = TeacherDetailSerializer(teacher)
        response_data = serializer.data
        response_data['schedules_updated'] = schedules_updated
        return Response(response_data)

# ============================================================================
# STUDENT MANAGEMENT ENDPOINTS
# ============================================================================

@api_view(['GET', 'POST'])
@management_required
def management_students(request):
    """List all students or create new student with billing contact"""
    if request.method == 'GET':
        # Get all active students
        include_inactive = request.GET.get('include_inactive', 'false').lower() == 'true'

        if include_inactive:
            students = User.objects.filter(user_type='student', school=request.user.school)
        else:
            students = User.objects.filter(user_type='student', is_active=True, school=request.user.school)

        serializer = UserSerializer(UserSerializer.list_queryset(students), many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        # Create student with billing contact
        serializer = StudentCreateSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            student = serializer.save()
            return Response(
                UserSerializer(student).data,
                status=status.HTTP_201_CREATED
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PUT', 'DELETE'])
@management_required
def management_student_detail(request, pk):
    """Get, update, or soft-delete a student"""
    try:
        student = User.objects.get(pk=pk, user_type='student', school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        serializer = UserSerializer(student)
        return Response(serializer.data)

    elif request.method == 'PUT':
        # Update student information
        serializer = UserSerializer(student, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        # Soft delete - check for lessons/invoices first
        has_lessons = Lesson.objects.filter(student=student).exists()
        has_invoices = Invoice.objects.filter(student=student).exists()

        warning_message = None
        if has_lessons or has_invoices:
            lesson_count = Lesson.objects.filter(student=student).count()
            invoice_count = Invoice.objects.filter(student=student).count()
            warning_message = (
                f"Warning: This student has {lesson_count} lessons "
                f"and {invoice_count} invoices. "
                "Historical data will be preserved."
            )

        # Perform soft delete, release the address (MAP-220), then revoke
        # the student's tokens (MAP-141)
        student.is_active = False
        release_email(student)
        student.save()
        revoke_user_tokens(student)

        return Response({
            'message': 'Student deleted successfully',
            'warning': warning_message
        }, status=status.HTTP_200_OK)


# ============================================================================
# BILLABLE CONTACT ENDPOINTS
# ============================================================================

@api_view(['POST'])
@management_required
def add_billable_contact(request, student_id):
    """Add a new billing contact for a student"""
    try:
        student = User.objects.get(pk=student_id, user_type='student', is_active=True, school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

    data = request.data.copy()
    data['student'] = student.id
    data['school'] = student.school.id  # Set school from student

    serializer = BillableContactSerializer(data=data)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PUT', 'DELETE'])
@management_required
def manage_billable_contact(request, pk):
    """Get, update, or delete a billing contact"""
    try:
        contact = BillableContact.objects.get(pk=pk, school=request.user.school)
    except BillableContact.DoesNotExist:
        return Response({'error': 'Billing contact not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        # Get contact details for editing
        serializer = BillableContactSerializer(contact)
        return Response(serializer.data)

    elif request.method == 'PUT':
        serializer = BillableContactSerializer(contact, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        # Check if this is the last contact
        student = contact.student
        contact_count = BillableContact.objects.filter(student=student).count()

        if contact_count == 1:
            return Response({
                'error': 'Cannot delete the last billing contact for a student'
            }, status=status.HTTP_400_BAD_REQUEST)

        # If deleting primary, make another contact primary
        if contact.is_primary:
            other_contact = BillableContact.objects.filter(
                student=student
            ).exclude(pk=contact.pk).first()

            if other_contact:
                other_contact.is_primary = True
                other_contact.save()

        contact.delete()
        return Response({
            'message': 'Billing contact deleted successfully'
        }, status=status.HTTP_200_OK)


# ============================================================================
# RECURRING LESSON SCHEDULE ENDPOINTS
# ============================================================================

@api_view(['GET', 'POST'])
@management_required
def student_recurring_schedules(request, student_id):
    """List or create recurring schedules for a student"""
    try:
        student = User.objects.get(pk=student_id, user_type='student', is_active=True, school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        # List all recurring schedules for this student
        schedules = RecurringLessonsSchedule.objects.filter(
            student=student,
            school=request.user.school
        ).order_by('day_of_week', 'start_time')

        serializer = RecurringScheduleSerializer(schedules, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        # Create new recurring schedule
        data = request.data.copy()
        data['student'] = student.id
        data['school'] = request.user.school.id

        # Validate teacher is assigned to student
        teacher_id = data.get('teacher')
        if teacher_id:
            if not student.assigned_teachers.filter(id=teacher_id).exists():
                return Response({
                    'error': 'Teacher must be assigned to student before creating schedule'
                }, status=status.HTTP_400_BAD_REQUEST)

        serializer = RecurringScheduleSerializer(data=data)
        if serializer.is_valid():
            serializer.save(created_by=request.user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


def _rates_after_edit(schedule, changes):
    """
    The rates a schedule edit sets (MAP-426). A new lesson type gets the
    current rates for that type and teacher. A new teacher alone gets that
    teacher's pay rate; the student price stays (owner ruling 2026-12-22).
    Any other edit leaves the schedule's rates alone.
    """
    lesson_type = changes.get('lesson_type', schedule.lesson_type)
    teacher = changes.get('teacher', schedule.teacher)
    if lesson_type != schedule.lesson_type:
        teacher_rate, student_rate = resolve_rates(schedule.school, teacher, lesson_type)
        return {'teacher_rate': teacher_rate, 'student_rate': student_rate}
    if teacher.pk != schedule.teacher_id:
        teacher_rate, _ = resolve_rates(schedule.school, teacher, lesson_type)
        return {'teacher_rate': teacher_rate}
    return {}


@api_view(['GET', 'PUT', 'DELETE'])
@management_required
def recurring_schedule_detail(request, student_id, schedule_id):
    """Get, update, or delete a specific recurring schedule"""
    try:
        student = User.objects.get(pk=student_id, user_type='student', is_active=True, school=request.user.school)
        schedule = RecurringLessonsSchedule.objects.get(
            pk=schedule_id,
            student=student,
            school=request.user.school
        )
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)
    except RecurringLessonsSchedule.DoesNotExist:
        return Response({'error': 'Schedule not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        serializer = RecurringScheduleSerializer(schedule)
        return Response(serializer.data)

    elif request.method == 'PUT':
        # Validate teacher is still assigned if changing teacher
        teacher_id = request.data.get('teacher')
        if teacher_id and teacher_id != schedule.teacher.id:
            if not student.assigned_teachers.filter(id=teacher_id).exists():
                return Response({
                    'error': 'Teacher must be assigned to student'
                }, status=status.HTTP_400_BAD_REQUEST)

        # One transaction (MAP-426): the schedule and its future lessons change
        # together or not at all. Lock order: the schedule, the student's draft
        # family invoices, the Monthly Invoices, then rows. Skip, Restore and
        # Send take the invoice first too.
        with transaction.atomic():
            schedule = RecurringLessonsSchedule.objects.select_for_update().get(pk=schedule.pk)
            drafts = lock_student_drafts(student, request.user.school)
            old_duration, old_type = schedule.duration, schedule.lesson_type
            old_rates = (schedule.teacher_rate, schedule.student_rate)
            old_teacher_id = schedule.teacher_id
            serializer = RecurringScheduleSerializer(schedule, data=request.data, partial=True)
            if not serializer.is_valid():
                return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            serializer.save(**_rates_after_edit(schedule, serializer.validated_data))
            # Open months lose what the schedule no longer projects (inactive,
            # another teacher, day, time, interval_weeks) and gain what it now
            # does. This locks the months, so the follows below run on months
            # that cannot be approved before the commit.
            removed = reconcile_open_batches_for_student(student, request.user.school)
            follow_schedule_type(schedule, old_type, *old_rates)
            follow_schedule_duration(schedule, old_duration)
            if schedule.teacher_id != old_teacher_id and schedule.is_active:
                land_moved_lessons(
                    schedule,
                    [item for item in removed if item.recurring_schedule_id == schedule.pk],
                )
            store_draft_amounts(drafts)
        return Response(serializer.data)

    elif request.method == 'DELETE':
        # BatchLessonItem.recurring_schedule is SET_NULL: deleting the schedule
        # would leave its projected items in open batches as schedule-less rows,
        # the shape the trial route reads as an explicit trial (MAP-284). Remove
        # the future-dated ones with the same boundaries as
        # reconcile_open_batches_for_student (open batch, scheduled_date > today,
        # schedule-sourced); past-dated items stay — they happened and are
        # billable. reconcile itself is not usable here: the schedule is still
        # active while it runs, so it would delete nothing. A lesson moved out
        # of a slot that has already passed stays too, like the past lesson it
        # stands for (MAP-263).
        #
        # One transaction (MAP-439), in the order of the PUT above: the
        # schedule, the Monthly Invoices, then rows. The open months that hold
        # these items are locked and only their items are removed: a month
        # that is approved while this waits is no longer in the list and keeps
        # every lesson it was approved with.
        today = timezone.localdate(timezone=SCHOOL_TZ)
        with transaction.atomic():
            try:
                schedule = (
                    RecurringLessonsSchedule.objects.select_for_update(no_key=True)
                    .get(pk=schedule.pk)
                )
            except RecurringLessonsSchedule.DoesNotExist:
                return Response({'error': 'Schedule not found'}, status=status.HTTP_404_NOT_FOUND)
            future_items = BatchLessonItem.objects.filter(
                recurring_schedule=schedule,
                scheduled_date__gt=today,
            ).exclude(original_scheduled_date__lte=today)
            open_months = list(
                MonthlyInvoiceBatch.objects.select_for_update()
                .filter(status__in=['draft', 'submitted'], pk__in=future_items.values('batch_id'))
                .order_by('pk')
            )
            future_items.filter(batch__in=open_months).delete()
            schedule.delete()
        return Response({
            'message': 'Recurring schedule deleted successfully'
        }, status=status.HTTP_200_OK)


# ============================================================================
# STUDENT PAUSE/RESUME ENDPOINTS
# ============================================================================

def _slot_key(item):
    """The schedule slot an item stands for: where it came from if moved (MAP-263)."""
    return (
        item.original_scheduled_date or item.scheduled_date,
        item.original_start_time or item.start_time,
    )


def reconcile_open_batches_for_student(student, school):
    """
    Re-sync FUTURE-dated, schedule-sourced lesson items for ``student`` in this
    school's still-open (``draft``/``submitted``) teacher batches to match the
    live, pause-aware projection (``get_scheduled_lessons_data``). Returns the
    removed items.

    Called after a schedule edit, a pause and a resume, so teachers submit
    accurate invoices and the family's draft shows the same lessons:
    - Future items the schedules no longer project (schedule inactive, moved to
      another teacher, another day or time, inside a pause window) are DELETED.
    - Future items the schedules project and that are missing are ADDED.

    The student's open batches (MAP-426) are those of every teacher with an
    active schedule for the student, and every one that still holds a future
    schedule-sourced item of the student. The second part cleans a teacher who
    has no active schedule left: the student's only schedule was set to
    inactive, or it moved to another teacher.

    Boundaries (billing integrity):
    - Only ``draft`` and ``submitted`` batches are touched. ``approved`` batches
      are locked (Lesson records / invoices already exist) and never change
      (T-26-10). Each batch row is locked before it is written and its status
      is read under that lock, so a batch approved in the meantime is left
      alone.
    - Only items with ``scheduled_date > today`` are touched, today being the
      school's date. Lessons that have already happened are billable and are
      never removed or resurrected.
    - Only schedule-sourced items (``recurring_schedule`` set) are deleted;
      manual one-offs are left alone.
    - All removals run before any addition, in every batch.

    Moved items (MAP-263): an item a teacher rescheduled is matched by the
    slot it came from, ``(original_scheduled_date or scheduled_date,
    original_start_time or start_time)``, in both the delete check and the
    "already present" check. A moved item whose original slot is still in the
    future is deleted when a pause or schedule edit removes that slot. A
    moved item whose original slot is today or earlier is never deleted: it
    stands for a lesson slot that has already passed, and those are never
    removed (owner ruling 2026-11-10). Its original slot is never re-added.
    """
    today = timezone.localdate(timezone=SCHOOL_TZ)
    teachers_with_schedule = RecurringLessonsSchedule.objects.filter(
        student=student, school=school, is_active=True,
    ).values('teacher_id')
    batches_with_lessons = BatchLessonItem.objects.filter(
        student=student, scheduled_date__gt=today, recurring_schedule__isnull=False,
    ).values('batch_id')

    removed = []
    with transaction.atomic():
        batches = list(
            MonthlyInvoiceBatch.objects.select_for_update()
            .filter(school=school, status__in=['draft', 'submitted'])
            .filter(Q(teacher_id__in=teachers_with_schedule) | Q(pk__in=batches_with_lessons))
            .order_by('pk')
        )
        projected_by_batch = {}
        for batch in batches:
            projected = [
                d for d in batch.get_scheduled_lessons_data()
                if d['student'].id == student.id and d['scheduled_date'] > today
            ]
            projected_by_batch[batch.pk] = projected
            projected_keys = {(d['scheduled_date'], d['start_time']) for d in projected}

            # DELETE future, schedule-sourced items the live projection no
            # longer includes.
            future_items = BatchLessonItem.objects.filter(
                batch=batch,
                student=student,
                scheduled_date__gt=today,
                recurring_schedule__isnull=False,
            )
            for item in future_items:
                # Moved out of a slot that has already passed (MAP-263): kept,
                # like the past lesson it stands for.
                if item.original_scheduled_date is not None and item.original_scheduled_date <= today:
                    continue
                if _slot_key(item) not in projected_keys:
                    item.delete()
                    item.batch = batch
                    removed.append(item)

        for batch in batches:
            # ADD future projected items missing from the batch.
            present_keys = {
                _slot_key(i)
                for i in BatchLessonItem.objects.filter(batch=batch, student=student)
            }
            for d in projected_by_batch[batch.pk]:
                if (d['scheduled_date'], d['start_time']) not in present_keys:
                    BatchLessonItem.objects.create(
                        batch=batch,
                        student=student,
                        scheduled_date=d['scheduled_date'],
                        start_time=d['start_time'],
                        duration=d['duration'],
                        lesson_type=d['lesson_type'],
                        teacher_rate=d['teacher_rate'],
                        student_rate=d['student_rate'],
                        status=d['status'],
                        recurring_schedule=d['recurring_schedule'],
                        is_one_off=False,
                    )
    return removed


@api_view(['POST'])
@management_required
def student_pause_lessons(request, student_id):
    """
    Apply or clear a pause window across ALL of a student's recurring schedules.

    POST body:
      { "pause_start": "YYYY-MM-DD",  -- required for pause; null to clear
        "pause_end":   "YYYY-MM-DD" | null }

    Behaviour:
    - Both fields non-null  -> bounded pause (pause_end >= pause_start).
    - pause_start non-null, pause_end null -> open-ended pause.
    - Both null -> clear the window (Resume).

    School-scoped lookup: cross-school student_id returns 404 (IDOR-safe, T-26-02).
    Only management may call (T-26-01).
    """
    from datetime import datetime as _dt

    # Scope student lookup to the caller's school (IDOR guard T-26-02)
    try:
        student = User.objects.get(
            pk=student_id,
            user_type='student',
            is_active=True,
            school=request.user.school,
        )
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

    body = request.data
    pause_start_raw = body.get('pause_start', '__missing__')
    pause_end_raw = body.get('pause_end', None)

    # pause_start is required in the body (key must be present)
    if pause_start_raw == '__missing__':
        return Response(
            {'error': 'pause_start is required (use null to clear the window)'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Parse dates (T-26-03)
    pause_start = None
    pause_end = None

    if pause_start_raw is not None:
        try:
            pause_start = _dt.strptime(str(pause_start_raw), '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return Response(
                {'error': 'pause_start must be a valid date (YYYY-MM-DD) or null'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    if pause_end_raw is not None:
        try:
            pause_end = _dt.strptime(str(pause_end_raw), '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return Response(
                {'error': 'pause_end must be a valid date (YYYY-MM-DD) or null'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    # Ordering validation: when both set, pause_end must be >= pause_start (T-26-03)
    if pause_start is not None and pause_end is not None and pause_end < pause_start:
        return Response(
            {'error': 'pause_end must be on or after pause_start'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Apply to all of the student's schedules in this school (D-02)
    RecurringLessonsSchedule.objects.filter(
        student=student,
        school=request.user.school,
    ).update(pause_start=pause_start, pause_end=pause_end)

    # Reflect the change on open teacher batches so teachers submit accurate
    # invoices: remove now-paused future lessons (and restore them on resume).
    reconcile_open_batches_for_student(student, request.user.school)

    # Return updated schedules serialized
    schedules = RecurringLessonsSchedule.objects.filter(
        student=student,
        school=request.user.school,
    )
    serializer = RecurringScheduleSerializer(schedules, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)


# ============================================================================
# STUDENT TRIAL LESSON ENDPOINT (MAP-284)
# ============================================================================

def _trial_item_payload(item):
    # Batch-item keys plus the batch and its teacher: the item row carries no
    # teacher of its own (the batch does), and the student card shows both.
    data = BatchLessonItemSerializer(item).data
    data['batch_id'] = item.batch_id
    data['batch_status'] = item.batch.status
    data['teacher'] = item.batch.teacher_id
    data['teacher_name'] = item.batch.teacher.get_full_name()
    # False only for a management-entered trial (schedule-less, not a teacher
    # one-off); True for the auto-detected fallback the card must not treat as
    # final (D6: recording an explicit trial demotes it).
    data['auto_detected'] = item.recurring_schedule_id is not None or item.is_one_off
    return data


@api_view(['GET', 'POST', 'DELETE'])
@management_required
def management_student_trial_lesson(request, student_id):
    """
    Trial lessons entered by management independently of any recurring
    schedule (MAP-284, decisions D1-D6). One trial per (student, teacher)
    (MAP-299, overrides D4): a student may trial with several teachers.

    GET    -> list of the student's trial items (plus batch_id/batch_status),
              oldest first; [] when there is none.
    POST   -> create BatchLessonItem(status='trial', recurring_schedule=None) in the
              teacher's draft batch for the date's month (batch created when
              missing); demote any auto-detected trial item with that teacher
              still in an open batch to 'confirmed' (D6). 201 with the item.
    DELETE -> remove one trial item while its batch is still draft; 409 after.
              ?item=<id> names the row; omitted, the student's only trial item
              is used, and 400 when there are several.

    School-scoped student lookup: cross-school id -> 404.
    """
    from django.db import transaction
    from billing.services.rates import resolve_rates

    try:
        student = User.objects.get(
            pk=student_id,
            user_type='student',
            is_active=True,
            school=request.user.school,
        )
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

    trial_items = (
        BatchLessonItem.objects.select_related('batch', 'batch__teacher')
        .filter(student=student, status='trial', batch__school=request.user.school)
        .order_by('created_at', 'id')
    )

    if request.method == 'GET':
        return Response([_trial_item_payload(item) for item in trial_items])

    if request.method == 'DELETE':
        item_id = request.query_params.get('item')
        if item_id is not None:
            if not item_id.isdigit():
                return Response({'error': 'item must be an id'}, status=status.HTTP_400_BAD_REQUEST)
            item = trial_items.filter(pk=int(item_id)).first()
        else:
            # Pre-MAP-299 clients send no id: unambiguous only with one row.
            rows = list(trial_items[:2])
            if len(rows) > 1:
                return Response({'error': 'item is required'}, status=status.HTTP_400_BAD_REQUEST)
            item = rows[0] if rows else None
        if item is None:
            return Response({'error': 'Trial lesson not found'}, status=status.HTTP_404_NOT_FOUND)
        # Only the explicit trial (schedule-less, not a teacher one-off) in a
        # draft batch is removable here; teacher one-offs belong to the teacher.
        if (
            item.recurring_schedule_id is not None
            or item.is_one_off
            or item.batch.status != 'draft'
        ):
            return Response(
                {'error': 'trial lesson can no longer be removed'},
                status=status.HTTP_409_CONFLICT,
            )
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # POST
    def validate():
        """(validated data, None), or (None, the 400 for this body) as things stand now."""
        serializer = TrialLessonCreateSerializer(
            data=request.data, context={'request': request, 'student': student}
        )
        if serializer.is_valid():
            return serializer.validated_data, None
        errors = serializer.errors
        if 'error' in errors and 'fields' not in errors:
            # validate() raised {'error': msg}; DRF list-wraps it. Flatten to the
            # fixed wire body.
            errors = {'error': str(errors['error'][0])}
        return None, Response(errors, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        # Serialise concurrent POSTs for the same student: lock the student row
        # (SELECT ... FOR NO KEY UPDATE on custom_auth_user). Locking the student's
        # existing trial items would lock nothing on a first POST, so two
        # concurrent first POSTs would both create. The second request blocks
        # here until the first commits, then fails the per-teacher check in
        # validate() (MAP-299).
        # NO KEY (MAP-439): this request goes on to wait for Monthly Invoices,
        # and whoever holds one (an approval, a month being opened) writes
        # rows that point at this student. A full row lock here would stop
        # their commit while this waits for them.
        student = User.objects.select_for_update(no_key=True).get(pk=student.pk)
        data, refused = validate()
        if refused:
            return refused
        teacher = data['teacher']
        lesson_date = data['date']

        # Same creation path as teacher_monthly_batches POST (billing/views/teacher.py).
        batch, _ = MonthlyInvoiceBatch.objects.get_or_create(
            teacher=teacher,
            school=request.user.school,
            month=lesson_date.month,
            year=lesson_date.year,
            defaults={'status': 'draft'},
        )

        # MAP-439: the trial's month and this teacher's open months are locked
        # before a row of them is written, and the body is validated again
        # under the locks. A month approved while this waited is not in
        # open_months, so its rows are left alone, and the request gets the
        # answer it would get for that approved month.
        locked_months = list(
            MonthlyInvoiceBatch.objects.select_for_update()
            .filter(Q(pk=batch.pk) | Q(teacher=teacher, status__in=['draft', 'submitted']))
            .order_by('pk')
        )
        open_months = [month for month in locked_months if month.status in ('draft', 'submitted')]
        data, refused = validate()
        if refused:
            # Nothing of this request is kept, a month created above included.
            transaction.set_rollback(True)
            return refused

        teacher_rate, student_rate = resolve_rates(
            request.user.school, teacher, data['lesson_type']
        )

        # D6, per teacher (MAP-299): the explicit trial is this teacher's only
        # trial. Auto-detected trial items (schedule-sourced or teacher one-off)
        # with this teacher still in open batches become ordinary confirmed
        # lessons. Explicit trials and other teachers' items are untouched.
        BatchLessonItem.objects.filter(
            student=student,
            status='trial',
            batch__in=open_months,
        ).exclude(recurring_schedule__isnull=True, is_one_off=False).update(status='confirmed')

        # BatchLessonItem.save() auto-trial rule (zero history -> 'trial') agrees with
        # the explicit status here; with history it leaves status alone.
        item = BatchLessonItem.objects.create(
            batch=batch,
            student=student,
            scheduled_date=lesson_date,
            start_time=data['start_time'],
            duration=data['duration'],
            lesson_type=data['lesson_type'],
            teacher_rate=teacher_rate,
            student_rate=student_rate,
            status='trial',
            recurring_schedule=None,
            is_one_off=False,
        )
        # A SchoolSettings row created on first use (get_or_create) still carries
        # its Python-literal column defaults in memory; reload so the payload is
        # built from DB-typed Decimals exactly like a later GET.
        item.refresh_from_db()

    return Response(_trial_item_payload(item), status=status.HTTP_201_CREATED)


# ============================================================================
# FAMILY PAGE: ADD LESSON AND CHANGE LENGTH (MAP-401)
# ============================================================================

NOT_A_DRAFT_ERROR = 'Lessons can only be added to a draft invoice. Recall the invoice first.'
NO_DRAFT_ERROR = 'No draft invoice for this student and month. Generate drafts first.'


def _first_error(errors):
    """Serializer errors as the one sentence of a {"error": ...} body."""
    if 'fields' in errors:  # StrictFieldsMixin: keys the body may not carry
        unknown = errors['fields']
        return f"Unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)}"
    field, messages = next(iter(errors.items()))
    message = str(messages[0])
    return message if field == 'error' else f'{field}: {message}'


def _lock_drafts_for_edit(student, school, year, month):
    """
    Lock the student's draft family invoices and return them. Call inside
    transaction.atomic(), before a Monthly Invoice or a row is locked.

    The family page edits the lessons of a draft only: the student's invoice
    for the month must be a draft that is read from the lesson rows. Anything
    else is refused with a sentence for management.
    """
    if not student.student_billing_enabled:
        raise LessonToggleError(STUDENT_BILLING_OFF_ERROR)
    drafts = lock_student_drafts(student, school)
    period_start = date(year, month, 1)
    draft = next((d for d in drafts if d.period_start == period_start), None)
    if draft is None:
        issued = PreBillingInvoice.objects.filter(
            student=student, school=school, period_start=period_start,
        ).exists()
        raise LessonToggleError(NOT_A_DRAFT_ERROR if issued else NO_DRAFT_ERROR)
    if not reads_rows(draft):
        # A draft made from Lesson records before MAP-400.
        raise LessonToggleError(STUDENT_BILLING_OFF_ERROR)
    return drafts


@api_view(['POST'])
@management_required
def management_batch_item_one_off(request):
    """
    POST /api/billing/management/batch-items/one-off/

    Add lesson on the family page: one lesson outside any schedule, on the
    teacher's Monthly Invoice for the month of the date (created when there
    is none) and so a line on the student's draft.

    Body: student, teacher, scheduled_date, start_time, duration, lesson_type,
    and optionally price_override (2dp, >= 0, or null) or no_charge. Neither =
    the standard price, worked out here. no_charge = a price of 0.00. Teacher
    pay is teacher rate × length whatever the price.

    201 → the lesson row. 400 {"error": <sentence>} when the body is wrong,
    the teacher is not the student's, the student's invoice for that month is
    not a draft, the lesson exists already, or the teacher's month is
    approved. 404 when the student or the teacher is not in this school.

    One transaction, locks in the order invoice, Monthly Invoice, row; the
    draft's stored amount follows the new line.
    """
    serializer = ManagementOneOffLessonSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(
            {'error': _first_error(serializer.errors)}, status=status.HTTP_400_BAD_REQUEST,
        )
    data = serializer.validated_data
    school = request.user.school
    student = User.objects.filter(
        pk=data['student'], user_type='student', is_active=True, school=school,
    ).first()
    if student is None:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)
    teacher = User.objects.filter(pk=data['teacher'], user_type='teacher', school=school).first()
    if teacher is None:
        return Response({'error': 'Teacher not found'}, status=status.HTTP_404_NOT_FOUND)
    if not student.assigned_teachers.filter(pk=teacher.pk, is_active=True).exists():
        return Response(
            {'error': 'teacher is not assigned to this student'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    lesson_date = data['scheduled_date']
    price = Decimal('0.00') if data['no_charge'] else data['price_override']
    try:
        with transaction.atomic():
            drafts = _lock_drafts_for_edit(student, school, lesson_date.year, lesson_date.month)
            item = add_one_off_lesson(
                student, teacher, school,
                scheduled_date=lesson_date,
                start_time=data['start_time'],
                duration=data['duration'],
                lesson_type=data['lesson_type'],
                price_override=price,
            )
            store_draft_amounts(drafts)
    except LessonToggleError as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    logger.info(
        'Lesson row %s added by user=%s: student=%s teacher=%s %s price_override=%s',
        item.pk, request.user.id, student.pk, teacher.pk, lesson_date, price,
    )
    # Rates as the DB stores them, so the body equals a later read.
    item.refresh_from_db()
    return Response(BatchLessonItemSerializer(item).data, status=status.HTTP_201_CREATED)


@api_view(['PATCH'])
@management_required
def management_batch_item_length(request, item_id):
    """
    PATCH /api/billing/management/batch-items/<item_id>/

    Change length on the family page. Body: exactly {duration}. Changes that
    lesson row only, never its schedule; a price_override stays as it is.
    Offered on a line of a draft only, and refused for anything else.

    200 → the lesson row. 400 {"error": <sentence>}; 404 when the row is not
    in this school. Same transaction and lock order as Add lesson.
    """
    serializer = ManagementLessonLengthSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(
            {'error': _first_error(serializer.errors)}, status=status.HTTP_400_BAD_REQUEST,
        )
    school = request.user.school
    row = (
        BatchLessonItem.objects.select_related('batch', 'student')
        .filter(pk=item_id, batch__school=school).first()
    )
    if row is None:
        return Response({'error': 'Lesson not found'}, status=status.HTTP_404_NOT_FOUND)

    try:
        with transaction.atomic():
            drafts = _lock_drafts_for_edit(row.student, school, row.batch.year, row.batch.month)
            item = change_lesson_length(row, serializer.validated_data['duration'])
            store_draft_amounts(drafts)
    except LessonToggleError as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    logger.info(
        'Lesson row %s: length %s -> %s by user=%s',
        item.pk, row.duration, item.duration, request.user.id,
    )
    return Response(BatchLessonItemSerializer(item).data)


# ============================================================================
# TEACHER-STUDENT ASSIGNMENT ENDPOINTS
# ============================================================================

@api_view(['POST'])
@management_required
def assign_teachers_to_student(request, student_id):
    """Assign one or more teachers to a student"""
    try:
        student = User.objects.get(pk=student_id, user_type='student', is_active=True, school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

    teacher_ids = request.data.get('teacher_ids', [])

    if not teacher_ids:
        return Response({'error': 'No teacher IDs provided'}, status=status.HTTP_400_BAD_REQUEST)

    # Validate teachers exist and are active
    teachers = User.objects.filter(
        id__in=teacher_ids,
        user_type='teacher',
        is_active=True
    )

    if teachers.count() != len(teacher_ids):
        return Response({
            'error': 'One or more teacher IDs are invalid or inactive'
        }, status=status.HTTP_400_BAD_REQUEST)

    # Add teachers (keeps existing assignments)
    student.assigned_teachers.add(*teachers)

    return Response({
        'message': f'Assigned {teachers.count()} teacher(s) to {student.get_full_name()}',
        'assigned_teachers': [
            {'id': t.id, 'name': t.get_full_name()}
            for t in student.assigned_teachers.filter(is_active=True)
        ]
    })


@api_view(['DELETE'])
@management_required
def unassign_teacher_from_student(request, student_id, teacher_id):
    """Remove a teacher assignment from a student"""
    try:
        student = User.objects.get(pk=student_id, user_type='student', school=request.user.school)
        teacher = User.objects.get(pk=teacher_id, user_type='teacher', school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Student or teacher not found'}, status=status.HTTP_404_NOT_FOUND)

    student.assigned_teachers.remove(teacher)

    return Response({
        'message': f'Removed {teacher.get_full_name()} from {student.get_full_name()}'
    })


@api_view(['GET'])
@management_required
def teacher_students(request, teacher_id):
    """Get all students assigned to a teacher"""
    try:
        teacher = User.objects.get(pk=teacher_id, user_type='teacher', school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Teacher not found'}, status=status.HTTP_404_NOT_FOUND)

    # Every non-removed assigned student is listed; the tally counts only the
    # billable ones (MAP-302, owner ruling Q1 b).
    students = teacher.assigned_students.filter(is_active=True)
    serializer = UserSerializer(UserSerializer.list_queryset(students), many=True)

    return Response({
        'teacher': {
            'id': teacher.id,
            'first_name': teacher.first_name,
            'last_name': teacher.last_name,
            'email': teacher.email,
            'instruments': instrument_names(teacher),
            'bio': teacher.bio
        },
        'students': serializer.data,
        'total_students': teacher.assigned_students.billable_students(teacher.school).count()
    })


# ============================================================================
# TEACHER MANAGEMENT ENDPOINTS (UPDATE/DELETE ONLY, NO CREATE)
# ============================================================================

@api_view(['PUT'])
@management_required
def management_update_teacher(request, pk):
    """Update teacher information"""
    try:
        teacher = User.objects.get(pk=pk, user_type='teacher', school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Teacher not found'}, status=status.HTTP_404_NOT_FOUND)

    apply_to_schedules = request.data.get('apply_to_schedules', False)
    old_rate = teacher.hourly_rate

    serializer = TeacherUpdateSerializer(teacher, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()

        schedules_updated = 0
        rate_changed = 'hourly_rate' in request.data and teacher.hourly_rate != old_rate
        if apply_to_schedules and rate_changed:
            schedules_updated = RecurringLessonsSchedule.objects.filter(
                teacher=teacher,
                is_active=True,
                lesson_type='in_person'
            ).update(teacher_rate=teacher.hourly_rate)

            _set_open_rows_teacher_rate(teacher, 'in_person', teacher.hourly_rate)

        # Same record shape as the teacher detail read (MAP-251)
        response_data = TeacherDetailSerializer(teacher).data
        response_data['schedules_updated'] = schedules_updated
        return Response(response_data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
@management_required
def management_delete_teacher(request, pk):
    """Soft delete a teacher"""
    try:
        teacher = User.objects.get(pk=pk, user_type='teacher', school=request.user.school)
    except User.DoesNotExist:
        return Response({'error': 'Teacher not found'}, status=status.HTTP_404_NOT_FOUND)

    # An open payroll batch would be orphaned mid-cycle (MAP-220).
    open_batches = (
        MonthlyInvoiceBatch.objects
        .filter(teacher=teacher, status__in=['draft', 'submitted'])
        .order_by('year', 'month')
        .values_list('year', 'month')
    )
    if open_batches:
        months = ', '.join(f'{year}-{month:02d}' for year, month in open_batches)
        return Response(
            {'error': f'Teacher has open payroll batches: {months}'},
            status=status.HTTP_409_CONFLICT,
        )

    # Check for lessons/invoices
    has_lessons = Lesson.objects.filter(teacher=teacher).exists()
    has_invoices = Invoice.objects.filter(teacher=teacher).exists()

    warning_message = None
    if has_lessons or has_invoices:
        lesson_count = Lesson.objects.filter(teacher=teacher).count()
        invoice_count = Invoice.objects.filter(teacher=teacher).count()
        warning_message = (
            f"Warning: This teacher has {lesson_count} lessons "
            f"and {invoice_count} invoices. "
            "Historical data will be preserved."
        )

    # Perform soft delete, release the address (MAP-220), then revoke the
    # teacher's tokens (MAP-141)
    teacher.is_active = False
    release_email(teacher)
    teacher.save()
    revoke_user_tokens(teacher)

    return Response({
        'message': 'Teacher deleted successfully',
        'warning': warning_message
    }, status=status.HTTP_200_OK)

# ============================================================================
# SCHOOL MANAGEMENT ENDPOINTS
# ============================================================================

@api_view(['GET'])
@management_required
def get_current_school(request):
    """Get current school details with stats (management only)"""
    from ..serializers import SchoolDetailSerializer

    school = request.user.school
    if not school:
        return Response({
            'error': 'No school assigned to user'
        }, status=status.HTTP_400_BAD_REQUEST)

    serializer = SchoolDetailSerializer(school)
    return Response(serializer.data)


@api_view(['PUT', 'PATCH'])
@management_required
def update_school(request):
    """Update current school information (management only)"""
    from ..serializers import SchoolSerializer

    school = request.user.school
    if not school:
        return Response({
            'error': 'No school assigned to user'
        }, status=status.HTTP_400_BAD_REQUEST)

    # Partial update allowed
    serializer = SchoolSerializer(school, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

# ============================================================================
# MANAGEMENT APPROVAL WORKFLOW (Phase 4)
# ============================================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_pending_batches(request):
    """List all submitted batches waiting for approval"""
    batches = MonthlyInvoiceBatch.objects.filter(
        status='submitted',
        school=request.user.school
    ).order_by('submitted_at')

    serializer = MonthlyInvoiceBatchSerializer(batches, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_approved_batches(request):
    """List all approved batches"""
    batches = MonthlyInvoiceBatch.objects.filter(
        status='approved',
        school=request.user.school,
        archived_at__isnull=True,
    ).order_by('-reviewed_at')

    serializer = MonthlyInvoiceBatchSerializer(batches, many=True)
    return Response(serializer.data)


# Phase 22: Month-End Adjustments
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_month_end_queue(request):
    """
    ADJ-09: Approved batches without a teacher Invoice yet — the month-end work queue.
    Returns batches where status='approved' AND invoice FK is NULL, school-scoped.
    """
    batches = MonthlyInvoiceBatch.objects.filter(
        status='approved',
        invoice__isnull=True,
        school=request.user.school,
        archived_at__isnull=True,
    ).order_by('-reviewed_at')

    serializer = MonthlyInvoiceBatchSerializer(batches, many=True)
    return Response(serializer.data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_generate_teacher_invoice(request, batch_id):
    """
    ADJ-05/06: Generate the teacher payment Invoice for an approved batch.

    Teacher pay covers every lesson the teacher actually delivered — see
    BatchLessonItem.calculate_teacher_payment() for the canonical per-lesson rule:
      - completed / confirmed: paid (past lessons display as "Completed" but keep DB
        status 'confirmed'; a normal submitted batch is entirely 'confirmed').
      - trial: paid at the teacher's normal rate. Trials are a business expense to
        win new clients — the teacher is paid, the student is charged $0.
      - forfeited: paid. Student no-show — the student is still charged, the teacher
        is still paid.
      - promo: paid at the teacher's normal rate, like trial (MAP-272).
      - waived / cancelled / teacher_cancelled: $0.

    Atomically:
      1. Creates Invoice(invoice_type='teacher_payment') with total_amount =
         Σ calculate_teacher_payment() over all BatchLessonItems.
      2. Links batch.invoice = invoice (signals batch lock for teacher adjustments, ADJ-07).
      3. Posts ledger waived_rollover (balance +) per waived item whose approval took
         money from the wallet (D-05 — deferred from approval): returns it as next-month
         student credit. The amount is the sum of the item's lesson_charge rows
         (MAP-399). A shortfall row moved no money, so it is not refunded. An item with
         no lesson_charge (empty wallet at approval, waived while the batch was still a
         draft, or approved with Student Billing off) gets no refund row. The student's
         current Student Billing switch is not consulted.
         teacher_cancelled items get the same treatment under their own ledger type,
         teacher_cancel_refund (MAP-271), so reports never mix the two.
      4. Posts ledger forfeited (balance-neutral, source_batch_item=item) per forfeited
         item of a student on Student Billing (MAP-399: none for a hand-billed
         student) — the single no-show record (MAP-186). The student was charged at
         approval via lesson_charge/shortfall; this row only records WHY the charge
         stands. Dedup is keyed on the batch item, so re-running never writes a second
         row for the same item.

    Returns 400 if batch not approved; 409 if the Invoice is already generated
    (the batch row is locked for the whole generation, so a concurrent second
    call waits and then sees the link — MAP-183).
    Returns 404 if batch not in management's school (T-22-03 school isolation).
    """
    from django.db import IntegrityError
    from django.db import transaction as db_transaction
    from ..models import CreditTransaction, StudentCreditAccount
    from ..services import ledger

    try:
        with db_transaction.atomic():
            return _generate_teacher_invoice_locked(request, batch_id, ledger,
                                                    CreditTransaction, StudentCreditAccount)
    except IntegrityError:
        return Response(
            {'error': 'Teacher Invoice already generated for this batch'},
            status=status.HTTP_409_CONFLICT,
        )


def _generate_teacher_invoice_locked(request, batch_id, ledger, CreditTransaction, StudentCreditAccount):
    """Body of management_generate_teacher_invoice; runs inside one atomic block."""
    try:
        batch = MonthlyInvoiceBatch.objects.select_for_update().get(
            id=batch_id,
            school=request.user.school,
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    if batch.status != 'approved':
        return Response(
            {'error': 'Batch must be approved before generating teacher Invoice'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if batch.invoice_id is not None:
        return Response(
            {'error': 'Teacher Invoice already generated for this batch'},
            status=status.HTTP_409_CONFLICT,
        )

    # Teacher pay = Σ calculate_teacher_payment() over every item, so the invoice
    # total can never drift from the canonical per-lesson rule (pays completed,
    # confirmed, trial, promo, forfeited; $0 for waived, cancelled and teacher_cancelled). Summing the model
    # method instead of a hardcoded status filter is what fixes the historical
    # bug where an all-'confirmed' batch generated a $0 teacher invoice.
    all_items = list(batch.lesson_items.all())
    total_amount = sum(
        (item.calculate_teacher_payment() for item in all_items),
        Decimal('0.00'),
    )

    # Payroll invoice is priced here, once; it carries no lessons.
    invoice = Invoice.objects.create(
        invoice_type='teacher_payment',
        teacher=batch.teacher,
        school=batch.school,
        status='pending',
        created_by=request.user,
        payment_balance=total_amount,
        total_amount=total_amount,
    )

    # Link batch to invoice — signals batch lock for teacher adjustment endpoint (ADJ-07)
    batch.invoice = invoice
    batch.save(update_fields=['invoice'])

    # D-05: Write waived_rollover CreditTransactions now (deferred from batch approval).
    # A refund returns only what approval took from the wallet, and the ledger is
    # the one record of that (MAP-399): the sum of the item's lesson_charge rows.
    # A shortfall row moved no money, so it is not counted. No lesson_charge —
    # empty wallet at approval, waived while the batch was a draft, or approved
    # with Student Billing off — means nothing to refund; crediting it anyway
    # would gift the parent a free lesson credit (verified live 2026-08-27). The
    # current switch value is never consulted.
    # MAP-271: a charged lesson the teacher cancelled is refunded the same way,
    # as teacher_cancel_refund.
    taken_by_item = dict(
        CreditTransaction.objects.filter(
            type='lesson_charge', source_batch_item__batch=batch,
        ).values_list('source_batch_item_id').annotate(taken=Sum('amount'))
    )
    refunds = [
        (item, refund_type)
        for item_status, refund_type in (
            ('waived', 'waived_rollover'),
            ('teacher_cancelled', 'teacher_cancel_refund'),
        )
        for item in batch.lesson_items.filter(status=item_status)
    ]
    waived_credits_written = 0
    for item, refund_type in refunds:
        taken = taken_by_item.get(item.id, Decimal('0.00'))
        if taken > Decimal('0.00'):
            # get_or_create then re-acquire with select_for_update (REC-02 pattern)
            StudentCreditAccount.objects.get_or_create(
                student=item.student,
                school=batch.school,
                defaults={'balance': Decimal('0.00')},
            )
            account = StudentCreditAccount.objects.select_for_update().get(
                student=item.student, school=batch.school
            )
            ledger.post(
                account,
                type=refund_type,
                amount=taken,
                source_batch_item=item,
            )
            if refund_type == 'waived_rollover':
                waived_credits_written += 1

    # Forfeited no-show records (MAP-186): balance-neutral ledger rows, one per
    # forfeited item, keyed on the item. The charge itself was posted at
    # approval (lesson_charge/shortfall). MAP-399: a student with Student
    # Billing off is billed by hand and gets no Credits record at all.
    forfeited_credits_written = 0
    for item in batch.lesson_items.filter(
        status='forfeited', student__student_billing_enabled=True,
    ):
        charge = item.calculate_student_charge()
        if charge <= Decimal('0.00'):
            continue
        if CreditTransaction.objects.filter(
            type='forfeited', source_batch_item=item
        ).exists():
            continue
        StudentCreditAccount.objects.get_or_create(
            student=item.student,
            school=batch.school,
            defaults={'balance': Decimal('0.00')},
        )
        account = StudentCreditAccount.objects.select_for_update().get(
            student=item.student, school=batch.school
        )
        ledger.post(
            account,
            type='forfeited',
            amount=charge,
            source_batch_item=item,
        )
        forfeited_credits_written += 1

    return Response({
        'status': 'invoice_generated',
        'invoice_id': invoice.id,
        'invoice_number': invoice.invoice_number,
        # 2dp as stored: Postgres numeric(10,2) rounds half away from zero.
        'total_amount': str(invoice.total_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
        'waived_credits_written': waived_credits_written,
        'forfeited_credits_written': forfeited_credits_written,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_rejected_batches(request):
    """List all rejected batches.

    A rejected batch is a draft that carries a rejection_reason. rejection_reason is
    a TextField (blank=True) that defaults to '' — never NULL — so filtering on
    isnull alone matches every fresh draft. Exclude the empty string so only
    genuinely-rejected batches appear (and stay deletable; the delete guard uses the
    same rule).
    """
    batches = MonthlyInvoiceBatch.objects.filter(
        status='draft',
        school=request.user.school,
        archived_at__isnull=True,
    ).exclude(rejection_reason='').exclude(rejection_reason__isnull=True).order_by('-reviewed_at')

    serializer = MonthlyInvoiceBatchSerializer(batches, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_batch_detail(request, batch_id):
    """
    Get batch detail with validation checks.
    Returns batch data plus validation errors if students have incomplete billable contacts.
    """
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    # Validate billable contacts for all students in this batch
    validation_errors = validate_batch_billable_contacts(batch)

    # Serialize batch data
    serializer = MonthlyInvoiceBatchSerializer(batch)
    response_data = serializer.data

    # Add validation errors if any
    if validation_errors:
        response_data['validation_errors'] = validation_errors
        response_data['can_approve'] = False
    else:
        response_data['can_approve'] = batch.status == 'submitted'

    return Response(response_data)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
@management_required
@transaction.atomic
def management_edit_lesson_notes(request, batch_id, item_id):
    """
    Edit teacher notes for a specific lesson item in a batch.
    Management can fix minor typos before approving.
    Only allowed for batches in 'submitted' status.

    One transaction with the batch locked (MAP-439): the status is read under
    the lock, so the edit lands before an approval reads the item, or waits
    for the approval and is refused.
    """
    try:
        batch = MonthlyInvoiceBatch.objects.select_for_update().get(
            id=batch_id,
            school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    if batch.status != 'submitted':
        return Response(
            {'error': 'Can only edit notes for batches in submitted status'},
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        lesson_item = batch.lesson_items.get(id=item_id)
    except BatchLessonItem.DoesNotExist:
        return Response({'error': 'Lesson item not found'}, status=status.HTTP_404_NOT_FOUND)

    allowed_fields = [
        'teacher_notes', 'cancellation_reason', 'status',
        'scheduled_date', 'start_time', 'duration', 'lesson_type', 'admin_notes',
    ]

    if 'status' in request.data:
        allowed_statuses = [
            'trial', 'completed', 'confirmed', 'cancelled', 'forfeited', 'waived',
            'teacher_cancelled', 'promo',
        ]
        if request.data['status'] not in allowed_statuses:
            return Response(
                {'error': f"Invalid status. Allowed values: {', '.join(allowed_statuses)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

    update_data = release_lock_on_edit(
        lesson_item, {k: v for k, v in request.data.items() if k in allowed_fields}
    )
    serializer = BatchLessonItemSerializer(lesson_item, data=update_data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# Same list as management_edit_lesson_notes (incl. MAP-271/272 statuses).
BULK_ALLOWED_STATUSES = [
    'trial', 'completed', 'confirmed', 'cancelled', 'forfeited', 'waived',
    'teacher_cancelled', 'promo',
]


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
@management_required
@transaction.atomic
def management_batch_lesson_items_bulk(request, batch_id):
    """
    PUT: one status + one note on many items of a submitted batch (MAP-176).
    All-or-nothing; body and responses in billing/services/bulk_lesson_items.py.
    No waive-limit conversion: management edits are the override (MAP-101).
    One transaction with the batch locked, like the single edit (MAP-439).
    """
    try:
        batch = MonthlyInvoiceBatch.objects.select_for_update().get(
            id=batch_id,
            school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    if batch.status != 'submitted':
        return Response(
            {'error': 'Can only edit notes for batches in submitted status'},
            status=status.HTTP_400_BAD_REQUEST
        )

    code, body = bulk_update_lesson_items(
        batch,
        request.data,
        fields=['status', 'cancellation_reason', 'teacher_notes', 'admin_notes'],
        allowed_statuses=BULK_ALLOWED_STATUSES,
        # MAP-400: a status other than cancelled clears the lock on a skipped lesson.
        prepare=lambda update_data, item: (release_lock_on_edit(item, update_data), {}),
    )
    return Response(body, status=code)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_approve_batch(request, batch_id):
    """
    Approve batch and generate Helcim CSV (atomic operation).

    Steps, all in one transaction:
    1. Lock the batch and check again that it is still submitted (MAP-439)
    2. Validate all students have complete billable contact data
    3. Generate StudentInvoice records for each student (completed lessons only)
    4. Mark batch as approved
    5. Generate and return Helcim CSV file

    If any step fails, entire transaction is rolled back.

    The batch lock comes first, before any row is read. Skip and Restore, the
    Invoice Review edits, the trial lesson, the teacher rate apply and a
    schedule edit, delete, pause or resume lock the batch before they write
    its rows: each finishes before the rows are read here, or waits and then
    finds the month approved. Of two approvals at once, the second waits and
    gets the 400 below.
    """
    from django.db import transaction
    from ..models import StudentInvoice, SchoolSettings, StudentCreditAccount, PreBillingInvoice
    from ..services import ledger
    from collections import defaultdict
    import calendar
    from datetime import date as _date

    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    if batch.status != 'submitted':
        return Response(
            {'error': 'Batch must be in submitted status'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # Get school settings for payment terms
    school_settings = SchoolSettings.get_settings_for_school(batch.school)

    try:
        with transaction.atomic():
            from decimal import Decimal

            # MAP-439: the read above took no lock. Lock the batch and check
            # again; everything below uses the locked record.
            try:
                batch = MonthlyInvoiceBatch.objects.select_for_update().get(pk=batch.pk)
            except MonthlyInvoiceBatch.DoesNotExist:
                return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)
            if batch.status != 'submitted':
                return Response(
                    {'error': 'Batch must be in submitted status'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # VALIDATION PHASE: check billable contacts, under the lock so the
            # students checked are those of the rows charged below.
            validation_errors = validate_batch_billable_contacts(batch)
            if validation_errors:
                return Response(
                    {
                        'error': 'Cannot approve batch - incomplete student data',
                        'validation_errors': validation_errors
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Group billable items by student (cancelled items skipped entirely).
            # 'confirmed' and 'completed' are both billable in the pre-billing model —
            # confirmed = scheduled/upcoming, completed = already happened; billing outcome identical.
            completed_items_by_student = defaultdict(list)
            trial_items = []

            for item in batch.lesson_items.filter(status__in=['completed', 'confirmed']):
                completed_items_by_student[item.student].append(item)

            for item in batch.lesson_items.filter(status='trial'):
                trial_items.append(item)

            # Phase 20: forfeited/waived items are also valid batch content;
            # promo (MAP-272) counts like trial. teacher_cancelled, like cancelled, does not.
            forfeited_items_count = batch.lesson_items.filter(status='forfeited').count()
            waived_items_count = batch.lesson_items.filter(status='waived').count()
            promo_items_count = batch.lesson_items.filter(status='promo').count()
            if (
                not completed_items_by_student and not trial_items and not promo_items_count
                and not forfeited_items_count and not waived_items_count
            ):
                raise ValueError('No billable lessons in batch')

            # Create Lesson records for trial items (teacher paid, student not invoiced)
            for item in trial_items:
                Lesson.objects.create(
                    teacher=batch.teacher,
                    student=item.student,
                    school=batch.school,
                    lesson_type=item.lesson_type,
                    is_trial=True,
                    scheduled_date=item.scheduled_date,
                    duration=item.duration,
                    teacher_rate=item.teacher_rate,
                    student_rate=Decimal('0.00'),
                    status='trial',
                    completed_date=None,
                    teacher_notes=item.teacher_notes,
                )

            # Create StudentInvoice + Lesson.confirmed records for each student
            student_invoices = []

            for student, lesson_items in completed_items_by_student.items():
                # Get primary billable contact
                primary_contact = student.billable_contacts.get(is_primary=True)

                # Create Lesson.confirmed for each completed item (used by pre-billing
                # draft generation in Phase 19). Sets created_lesson FK on the item.
                #
                # Two-step create required: Lesson.save() auto-promotes to is_trial=True
                # when the student has no completed lessons — we bypass this by setting
                # _is_trial_explicitly_set before save() fires.
                for item in lesson_items:
                    lesson = Lesson(
                        teacher=batch.teacher,
                        student=item.student,
                        school=batch.school,
                        lesson_type=item.lesson_type,
                        is_trial=False,
                        scheduled_date=item.scheduled_date,
                        duration=item.duration,
                        teacher_rate=item.teacher_rate,
                        student_rate=item.student_rate,
                        status='confirmed',
                        teacher_notes=item.teacher_notes,
                    )
                    lesson._is_trial_explicitly_set = True  # bypass auto-trial detection
                    lesson.save()
                    item.created_lesson = lesson
                    item.save(update_fields=['created_lesson'])

                # Create student invoice
                student_invoice = StudentInvoice(
                    batch=batch,
                    student=student,
                    school=batch.school,
                    amount=0,  # Will be calculated after adding lesson items

                    # Cache billable contact data
                    billing_contact_name=f"{primary_contact.first_name} {primary_contact.last_name}",
                    billing_email=primary_contact.email,
                    billing_phone=primary_contact.phone,
                    billing_street_address=primary_contact.street_address,
                    billing_city=primary_contact.city,
                    billing_province=primary_contact.province,
                    billing_postal_code=primary_contact.postal_code,
                )
                student_invoice.save()  # Save to get ID for M2M relationship

                # Add lesson items to invoice
                student_invoice.lesson_items.set(lesson_items)

                # Calculate total amount
                student_invoice.amount = student_invoice.calculate_amount()
                student_invoice.save()

                student_invoices.append(student_invoice)

            # Phase 20 (D-07): create Lesson records for forfeited/waived items
            # Reuses confirmed-lesson pattern: Lesson(), _is_trial_explicitly_set, .save()
            forfeited_items_by_student = defaultdict(list)
            for item in batch.lesson_items.filter(status='forfeited'):
                lesson = Lesson(
                    teacher=batch.teacher,
                    student=item.student,
                    school=batch.school,
                    lesson_type=item.lesson_type,
                    is_trial=False,
                    scheduled_date=item.scheduled_date,
                    duration=item.duration,
                    teacher_rate=item.teacher_rate,
                    student_rate=item.student_rate,
                    status='forfeited',
                    teacher_notes=item.teacher_notes,
                )
                lesson._is_trial_explicitly_set = True
                lesson.save()
                item.created_lesson = lesson
                item.save(update_fields=['created_lesson'])
                forfeited_items_by_student[item.student].append(item)

            waived_items_by_student = defaultdict(list)
            for item in batch.lesson_items.filter(status='waived'):
                lesson = Lesson(
                    teacher=batch.teacher,
                    student=item.student,
                    school=batch.school,
                    lesson_type=item.lesson_type,
                    is_trial=False,
                    scheduled_date=item.scheduled_date,
                    duration=item.duration,
                    teacher_rate=item.teacher_rate,
                    student_rate=item.student_rate,
                    status='waived',
                    teacher_notes=item.teacher_notes,
                )
                lesson._is_trial_explicitly_set = True
                lesson.save()
                item.created_lesson = lesson
                item.save(update_fields=['created_lesson'])
                waived_items_by_student[item.student].append(item)

            # MAP-271 / MAP-272: record teacher_cancelled and promo items as Lessons so
            # history and analytics see them. Neither joins a StudentInvoice nor touches
            # the wallet: the student is charged $0 for both. Promo keeps the teacher
            # rate (teacher paid, like trial) with student_rate $0.
            for item in batch.lesson_items.filter(status__in=['teacher_cancelled', 'promo']):
                lesson = Lesson(
                    teacher=batch.teacher,
                    student=item.student,
                    school=batch.school,
                    lesson_type=item.lesson_type,
                    is_trial=False,
                    scheduled_date=item.scheduled_date,
                    duration=item.duration,
                    teacher_rate=item.teacher_rate,
                    student_rate=Decimal('0.00') if item.status == 'promo' else item.student_rate,
                    status=item.status,
                    teacher_notes=item.teacher_notes,
                )
                lesson._is_trial_explicitly_set = True
                lesson.save()
                item.created_lesson = lesson
                item.save(update_fields=['created_lesson'])

            # Phase 20 (D-08): forfeited added to StudentInvoice M2M; waived excluded
            # CRITICAL: StudentInvoice.lesson_items M2M target is BatchLessonItem (NOT Lesson).
            # Pass BatchLessonItem instances via *f_items, NOT item.created_lesson.
            for student, f_items in forfeited_items_by_student.items():
                existing_invoice = next(
                    (inv for inv in student_invoices if inv.student == student), None
                )
                if existing_invoice:
                    existing_invoice.lesson_items.add(*f_items)
                    # Recalculate amount to include forfeited charges (Pitfall 5 guard)
                    existing_invoice.amount = existing_invoice.calculate_amount()
                    existing_invoice.save(update_fields=['amount'])
                else:
                    # Forfeited-only student: no completed-lesson invoice was created above.
                    # Create a StudentInvoice now so the subsequent credit deduction (D-09)
                    # has an invoice record — a deduction without an invoice is a financial
                    # inconsistency in the audit ledger.
                    primary_contact = student.billable_contacts.get(is_primary=True)
                    forfeited_invoice = StudentInvoice(
                        batch=batch,
                        student=student,
                        school=batch.school,
                        amount=Decimal('0.00'),
                        billing_contact_name=f"{primary_contact.first_name} {primary_contact.last_name}",
                        billing_email=primary_contact.email,
                        billing_phone=primary_contact.phone,
                        billing_street_address=primary_contact.street_address,
                        billing_city=primary_contact.city,
                        billing_province=primary_contact.province,
                        billing_postal_code=primary_contact.postal_code,
                    )
                    forfeited_invoice.save()
                    forfeited_invoice.lesson_items.add(*f_items)
                    forfeited_invoice.amount = forfeited_invoice.calculate_amount()
                    forfeited_invoice.save()
                    student_invoices.append(forfeited_invoice)

            # Phase 20 (D-09): per-student credit deduction/rollover with select_for_update (REC-02)
            # Phase 22 (D-05): waived_items_by_student excluded — no credit written at approval time;
            # waived rollover is deferred to management_generate_teacher_invoice (ADJ-06).
            all_students = (
                set(completed_items_by_student)
                | set(forfeited_items_by_student)
            )

            for student in all_students:
                # MAP-399: Student Billing off = billed by hand. No wallet row is
                # read, created or posted and the account is never flagged; the
                # Lesson rows, StudentInvoice and teacher pay above are unchanged.
                if not student.student_billing_enabled:
                    continue
                try:
                    account = StudentCreditAccount.objects.select_for_update().get(
                        student=student, school=batch.school
                    )
                except StudentCreditAccount.DoesNotExist:
                    # get_or_create is race-safe under the unique_together constraint.
                    # Two concurrent batch approvals both reaching DoesNotExist would
                    # cause the second .create() to raise IntegrityError; get_or_create
                    # handles that atomically. The created account starts at balance=0
                    # so subsequent balance arithmetic is correct.
                    account, _ = StudentCreditAccount.objects.get_or_create(
                        student=student,
                        school=batch.school,
                        defaults={'balance': Decimal('0.00')},
                    )
                    # Re-acquire the row lock now that the row is guaranteed to exist.
                    account = StudentCreditAccount.objects.select_for_update().get(
                        student=student, school=batch.school
                    )

                # MAP-186: completed and forfeited items are charged alike, per item
                # (students on Student Billing only — MAP-399 skip above).
                # charge = min(balance, amount) posts lesson_charge; any uncovered
                # remainder posts an informational shortfall and flags the account.
                # Never clamps silently. The forfeited no-show record is written at
                # payroll generate, not here.
                charged_items = (
                    completed_items_by_student.get(student, [])
                    + forfeited_items_by_student.get(student, [])
                )
                for item in charged_items:
                    lesson_amount = item.calculate_student_charge()
                    charge = min(account.balance, lesson_amount)
                    if charge > Decimal('0.00'):
                        ledger.post(
                            account,
                            type='lesson_charge',
                            amount=charge,
                            source_batch_item=item,
                        )
                    remainder = lesson_amount - charge
                    if remainder > Decimal('0.00'):
                        ledger.post(
                            account,
                            type='shortfall',
                            amount=remainder,
                            source_batch_item=item,
                        )
                        account.needs_attention = True

                if account.needs_attention:
                    account.save(update_fields=['needs_attention'])

            # Phase 20 (D-10, D-11): populate StudentInvoice credit fields via PreBillingInvoice lookup
            period_start = _date(batch.year, batch.month, 1)
            period_end = _date(
                batch.year, batch.month,
                calendar.monthrange(batch.year, batch.month)[1]
            )

            for student_invoice in student_invoices:
                try:
                    pre_invoice = PreBillingInvoice.objects.get(
                        student=student_invoice.student,
                        school=batch.school,
                        period_start=period_start,
                        period_end=period_end,
                    )
                    credit_applied = max(
                        Decimal('0.00'),
                        student_invoice.amount - pre_invoice.amount
                    )
                    amount_after_credit = pre_invoice.amount
                except PreBillingInvoice.DoesNotExist:
                    # D-11 fallback: no PreBillingInvoice → no credit applied
                    credit_applied = Decimal('0.00')
                    amount_after_credit = student_invoice.amount

                student_invoice.credit_applied = credit_applied
                student_invoice.amount_after_credit = amount_after_credit
                student_invoice.save(update_fields=['credit_applied', 'amount_after_credit'])

            # Mark batch as approved
            batch.status = 'approved'
            batch.reviewed_by = request.user
            batch.reviewed_at = timezone.now()
            batch.save()

            # Return JSON for Phase 20 credit reconciliation (HELM-05)
            return Response({
                'status': 'approved',
                'batch_id': batch.id,
                'invoice_count': len(student_invoices),
            })

    except Exception as e:
        # Transaction will auto-rollback on exception
        logger.error(f'Batch approval failed: {str(e)}')
        return Response(
            {'error': f'Approval failed: {str(e)}'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_reject_batch(request, batch_id):
    """Reject batch with reason"""
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    if batch.status != 'submitted':
        return Response(
            {'error': 'Batch must be in submitted status'},
            status=status.HTTP_400_BAD_REQUEST
        )

    rejection_reason = request.data.get('rejection_reason', '')
    if not rejection_reason:
        return Response(
            {'error': 'rejection_reason is required'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # Freeze what was actually rejected BEFORE the batch goes back to draft —
    # the live batch keeps evolving (teacher edits, schedule re-sync), so this
    # snapshot is the only record of what the teacher submitted (MAP-99).
    # Atomic + row lock: concurrent rejects must not write duplicate snapshots.
    from django.db import transaction
    with transaction.atomic():
        batch = MonthlyInvoiceBatch.objects.select_for_update().get(pk=batch.pk)
        if batch.status != 'submitted':
            return Response(
                {'error': 'Batch must be in submitted status'},
                status=status.HTTP_400_BAD_REQUEST
            )

        items = list(batch.lesson_items.select_related('student').all())
        BatchRejectionSnapshot.objects.create(
            batch=batch,
            school=batch.school,
            rejected_by=request.user,
            rejection_reason=rejection_reason,
            items=BatchLessonItemSerializer(items, many=True).data,
            total_teacher_payment=sum(
                (item.calculate_teacher_payment() for item in items), Decimal('0.00')
            ),
        )

        # Set batch back to draft so teacher can edit and resubmit
        batch.status = 'draft'
        batch.reviewed_by = request.user
        batch.reviewed_at = timezone.now()
        batch.rejection_reason = rejection_reason
        batch.save()

    # TODO: Send email notification to teacher (future phase)

    serializer = MonthlyInvoiceBatchSerializer(batch)
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_batch_rejection_snapshots(request, batch_id):
    """All rejection snapshots for a batch, newest first (MAP-99 record keeping)."""
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    serializer = BatchRejectionSnapshotSerializer(
        batch.rejection_snapshots.select_related('rejected_by'), many=True
    )
    return Response(serializer.data)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
@management_required
def management_delete_rejected_batch(request, batch_id):
    """
    Hard-delete an abandoned rejected batch.

    Only batches that were rejected (status='draft' with a rejection_reason) and
    were never invoiced may be deleted — these hold no financial records (no
    StudentInvoice / teacher Invoice / credits). Cascade removes the draft
    BatchLessonItems; django-simple-history retains the audit trail. Approved or
    invoiced batches can never be deleted through this endpoint.
    """
    try:
        batch = MonthlyInvoiceBatch.objects.get(id=batch_id, school=request.user.school)
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    is_rejected = batch.status == 'draft' and bool(batch.rejection_reason)
    if not is_rejected or batch.invoice_id is not None:
        return Response(
            {'error': 'Only rejected, never-invoiced batches can be deleted'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    batch.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


# ============================================================================
# MAP-103: Monthly batch archive
# ============================================================================

@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_archive_month(request):
    """
    Archive all finished batches (approved, or rejected drafts) for one month.

    POST body: {"month": 7, "year": 2026}

    Archiving only sets archived_at — nothing is deleted. Lesson items,
    BatchRejectionSnapshot records (MAP-99), linked invoices, and history all
    survive; the batches just leave the Payroll working lists. Submitted and
    clean-draft batches are never archived (still in flight).
    """
    try:
        month = int(request.data.get('month'))
        year = int(request.data.get('year'))
        if not 1 <= month <= 12 or year < 2020:
            raise ValueError
    except (TypeError, ValueError):
        return Response(
            {'error': 'month (1-12) and year are required'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    finished = (
        MonthlyInvoiceBatch.objects.filter(
            school=request.user.school,
            month=month,
            year=year,
            archived_at__isnull=True,
        )
        .filter(
            Q(status='approved')
            | (Q(status='draft') & ~Q(rejection_reason=''))
        )
    )
    archived = finished.update(archived_at=timezone.now())
    return Response({'archived': archived, 'month': month, 'year': year})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_archived_batches(request):
    """List archived batches, newest archive first. Optional ?month=&year= filter."""
    batches = MonthlyInvoiceBatch.objects.filter(
        school=request.user.school,
        archived_at__isnull=False,
    ).order_by('-archived_at')
    month = request.query_params.get('month')
    year = request.query_params.get('year')
    if month and year:
        try:
            batches = batches.filter(month=int(month), year=int(year))
        except ValueError:
            return Response(
                {'error': 'month and year must be integers'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    serializer = MonthlyInvoiceBatchSerializer(batches, many=True)
    return Response(serializer.data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_unarchive_batch(request, batch_id):
    """Return a single archived batch to the Payroll working lists."""
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id, school=request.user.school
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)
    if batch.archived_at is None:
        return Response(
            {'error': 'Batch is not archived'}, status=status.HTTP_400_BAD_REQUEST
        )
    batch.archived_at = None
    batch.save(update_fields=['archived_at', 'updated_at'])
    return Response(MonthlyInvoiceBatchSerializer(batch).data)


# ============================================================================
# PHASE 21: BILLING DASHBOARD ENDPOINTS (DASH-01 through DASH-04)
# ============================================================================

FAMILY_INVOICE_STATUSES = ('sent', 'adjusted', 'paid')


def _month_bounds(year, month):
    """First and last day of (year, month)."""
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _period_entry(year, month, batch_id):
    """One month of the period selector; also the `period` of the data body."""
    period_start, period_end = _month_bounds(year, month)
    return {
        'batch_id': batch_id,
        'period_start': period_start.isoformat(),
        'period_end': period_end.isoformat(),
        'label': period_start.strftime('%B %Y'),
        'has_approved_batch': batch_id is not None,
    }


def _money(value):
    return str(Decimal(value).quantize(Decimal('0.01')))


def compute_dashboard_summary(school, year, month):
    """
    Summary card values for one (year, month) of a school.

    Aggregates across ALL approved batches of the month (one per teacher).
    A month with no approved batch sends 0.00 for the income and pay keys;
    the frontend hides the profit cards for it (MAP-397).

    Returns dict with 2dp string values:
      income_pre_expenses   – sum(StudentInvoice.amount) of the approved batches
      expenses_amount       – sum(SchoolExpenseItem.amount) for the month
      income_after_expenses – income_pre_expenses - expenses_amount
      income_after_payroll  – income_after_expenses - teacher_pay_total
      teacher_pay_total     – pay for every approved batch (invoice total when
                              generated, else Σ calculate_teacher_payment()) (MAP-314)
      teacher_pay_pending   – the part of teacher_pay_total with no payroll invoice yet
      invoiced_to_families  – sum(PreBillingInvoice.amount) of the month's
                              sent / adjusted / paid family invoices (MAP-397)
      paid_so_far           – the same sum over the paid ones (MAP-397)
    """
    period_start, period_end = _month_bounds(year, month)

    income_pre_expenses = StudentInvoice.objects.filter(
        school=school,
        batch__status='approved',
        batch__school=school,
        batch__year=year,
        batch__month=month,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    expenses_amount = SchoolExpenseItem.objects.filter(
        school=school,
        period_start=period_start,
        period_end=period_end,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    # Teacher payroll (MAP-314): every approved batch — payroll invoice total
    # when generated, else the per-lesson rule.
    pay = approved_teacher_pay(school, year, month)
    total_teacher_pay = pay['total']

    family = PreBillingInvoice.objects.filter(
        school=school,
        period_start=period_start,
        status__in=FAMILY_INVOICE_STATUSES,
    ).aggregate(
        invoiced=Sum('amount'),
        paid=Sum('amount', filter=Q(status='paid')),
    )

    income_after_expenses = income_pre_expenses - expenses_amount
    income_after_payroll = income_after_expenses - total_teacher_pay

    return {
        'income_pre_expenses': _money(income_pre_expenses),
        'expenses_amount': _money(expenses_amount),
        'income_after_expenses': _money(income_after_expenses),
        'income_after_payroll': _money(income_after_payroll),
        'teacher_pay_total': _money(total_teacher_pay),
        'teacher_pay_pending': _money(pay['pending']),
        'invoiced_to_families': _money(family['invoiced'] or Decimal('0.00')),
        'paid_so_far': _money(family['paid'] or Decimal('0.00')),
    }


def _family_row_amounts(pre_inv):
    """
    Row money fields read from the family invoice itself (owner ruling
    2026-12-15). From the issued snapshot when present; an invoice issued
    before snapshots existed shows its amount with no credit and counts its
    linked lessons (owner, 2026-12-16).
    """
    after_credit = pre_inv.amount
    if pre_inv.issued_items is None:
        return {
            'amount': _money(after_credit),
            'credit_applied': '0.00',
            'amount_after_credit': _money(after_credit),
            'lesson_credits': pre_inv.linked_lesson_count,
        }
    charges = sum(
        (Decimal(item['charge']) for item in pre_inv.issued_items), Decimal('0.00')
    )
    gross = charges + (pre_inv.issued_balance_owing or Decimal('0.00'))
    return {
        'amount': _money(gross),
        'credit_applied': _money(max(Decimal('0.00'), gross - after_credit)),
        'amount_after_credit': _money(after_credit),
        'lesson_credits': len(pre_inv.issued_items),
    }


def build_dashboard_body(school, year, month):
    """
    Full dashboard body for one (year, month): summary cards, student billing
    rows, teacher payroll rows and the period. None when the month has neither
    an approved batch nor a sent / adjusted / paid family invoice.

    Student billing (MAP-397): one row per family invoice, its money from the
    family invoice; invoice_id is the student's lowest StudentInvoice id of the
    month or null. A student with an approval record and no issued family
    invoice keeps one row per StudentInvoice, with the status of a draft
    family invoice when one exists.

    School isolation: every queryset is scoped to `school`.
    """
    period_start, period_end = _month_bounds(year, month)

    # All approved batches for this school + month (one per teacher)
    period_batches = list(
        MonthlyInvoiceBatch.objects.filter(
            status='approved', school=school, year=year, month=month,
        ).select_related('invoice', 'teacher').order_by('id')
    )
    family_invoices = list(
        PreBillingInvoice.objects.filter(
            school=school,
            period_start=period_start,
            status__in=FAMILY_INVOICE_STATUSES,
        ).select_related('student')
        .annotate(linked_lesson_count=Count('lessons'))
        .order_by('student__last_name', 'student__first_name', 'id')
    )
    if not period_batches and not family_invoices:
        return None

    # Teacher payroll rows (Invoice has no batch_id FK — read it from the batch)
    teacher_payroll = []
    for pb in period_batches:
        if pb.invoice:
            inv = pb.invoice
            teacher_payroll.append({
                'invoice_id': inv.id,
                'batch_id': pb.id,
                'teacher_id': pb.teacher_id,
                'teacher_name': pb.teacher.get_full_name() or pb.teacher.email,
                'teacher_email': pb.teacher.email,
                'gross': str(inv.total_amount),
                'teacher_pay': str(inv.total_amount),  # A1: gross == teacher_pay in Phase 21
                'paid_status': inv.status,
                'date_paid': inv.date_paid.isoformat() if inv.date_paid else None,
                'reference_number': inv.reference_number,
            })

    student_invoices = list(
        StudentInvoice.objects.filter(batch__in=period_batches, school=school)
        .select_related('student')
        .annotate(lesson_item_count=Count('lesson_items'))
        .order_by('id')
    )
    first_approval_id = {}
    for si in student_invoices:
        first_approval_id.setdefault(si.student_id, si.id)

    student_billing = []
    family_students = set()
    for pre_inv in family_invoices:
        family_students.add(pre_inv.student_id)
        student_billing.append({
            'invoice_id': first_approval_id.get(pre_inv.student_id),
            'pre_billing_invoice_id': pre_inv.id,
            'student_name': pre_inv.student.get_full_name(),
            'period_start': period_start.isoformat(),
            'period_end': period_end.isoformat(),
            **_family_row_amounts(pre_inv),
            'pre_billing_status': pre_inv.status,
        })

    # Students on an approved batch whose family invoice is not issued (draft,
    # sending) or who have none (off Student Billing, older months).
    unissued = {
        pre.student_id: pre
        for pre in PreBillingInvoice.objects.filter(
            school=school,
            period_start=period_start,
            student_id__in={si.student_id for si in student_invoices} - family_students,
        )
    }
    for si in student_invoices:
        if si.student_id in family_students:
            continue
        pre_inv = unissued.get(si.student_id)
        student_billing.append({
            'invoice_id': si.id,
            'pre_billing_invoice_id': pre_inv.id if pre_inv else None,
            'student_name': si.student.get_full_name(),
            'period_start': period_start.isoformat(),
            'period_end': period_end.isoformat(),
            'amount': str(si.amount),
            'credit_applied': str(si.credit_applied),
            'amount_after_credit': str(si.amount_after_credit),
            'lesson_credits': si.lesson_item_count,
            'pre_billing_status': pre_inv.status if pre_inv else None,
        })

    return {
        'summary': compute_dashboard_summary(school, year, month),
        'student_billing': student_billing,
        'teacher_payroll': teacher_payroll,
        'period': _period_entry(
            year, month, period_batches[0].id if period_batches else None
        ),
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_dashboard_batches(request):
    """
    List the months of the period selector, newest first, each month once.

    A month is listed when it has an approved batch or a sent / adjusted /
    paid family invoice (MAP-397). batch_id is the month's first approved
    batch, null when it has none.

    School isolation: filter by request.user.school (T-21-05).
    """
    school = request.user.school
    months = {}
    for year, month, batch_id in (
        MonthlyInvoiceBatch.objects.filter(status='approved', school=school)
        .order_by('id').values_list('year', 'month', 'id')
    ):
        months.setdefault((year, month), batch_id)
    for period_start in (
        PreBillingInvoice.objects.filter(
            school=school, status__in=FAMILY_INVOICE_STATUSES,
        ).values_list('period_start', flat=True).distinct()
    ):
        months.setdefault((period_start.year, period_start.month), None)

    return Response([
        _period_entry(year, month, months[(year, month)])
        for year, month in sorted(months, reverse=True)
    ])


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_dashboard_data(request, batch_id):
    """
    Dashboard body for the month of an approved batch. Same body as
    management_dashboard_period. 404 if the batch is not found, belongs to
    another school, or is not approved.
    """
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            status='approved',
            school=request.user.school,
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)
    return Response(build_dashboard_body(request.user.school, batch.year, batch.month))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_dashboard_period(request):
    """
    Dashboard body for ?year=YYYY&month=M (MAP-397). 400 for a missing or
    invalid year or month; 404 for a month with neither an approved batch nor
    a sent / adjusted / paid family invoice.
    """
    try:
        year = int(request.query_params.get('year', ''))
        month = int(request.query_params.get('month', ''))
        date(year, month, 1)
    except (TypeError, ValueError):
        return Response(
            {'error': 'year and month are required: year as YYYY, month as 1-12'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    body = build_dashboard_body(request.user.school, year, month)
    if body is None:
        return Response(
            {'error': 'No approved teacher invoices or family invoices for this month'},
            status=status.HTTP_404_NOT_FOUND,
        )
    return Response(body)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_teacher_invoices(request, teacher_id):
    """
    List a teacher's generated payment invoices for the teacher hub Invoices tab.

    Newest-first, scoped to request.user.school. Each row carries batch_id so the
    frontend can open the frozen billed record (the locked source batch) as the
    dispute record of what was billed.
    """
    invoices = Invoice.objects.filter(
        invoice_type='teacher_payment',
        teacher_id=teacher_id,
        school=request.user.school,
    ).order_by('-created_at')

    # Map invoice_id -> source batch (period label + record link). batch.invoice is one-to-one.
    batch_by_invoice = {
        b.invoice_id: b
        for b in MonthlyInvoiceBatch.objects.filter(invoice__in=invoices)
    }

    result = []
    for inv in invoices:
        b = batch_by_invoice.get(inv.id)
        result.append({
            'invoice_id': inv.id,
            'invoice_number': inv.invoice_number,
            'status': inv.status,
            'total_amount': str(inv.total_amount),
            'date_paid': inv.date_paid.isoformat() if inv.date_paid else None,
            'reference_number': inv.reference_number,
            'batch_id': b.id if b else None,
            'period_label': date(b.year, b.month, 1).strftime('%B %Y') if b else None,
        })
    return Response(result)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
@management_required
def management_patch_invoice(request, pk):
    """
    PATCH date_paid, reference_number, and/or status on an invoice.

    Allowlist: only {'date_paid', 'reference_number', 'status'} are writable.
    Non-allowlisted fields in request.data are silently ignored (T-21-07).
    Empty string for nullable fields coerced to None (T-21-08, Pitfall #5).

    Returns 404 if invoice not found in user's school (T-21-10: no 403 to avoid existence disclosure).
    """
    try:
        invoice = Invoice.objects.get(pk=pk, school=request.user.school)
    except Invoice.DoesNotExist:
        return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

    allowed_fields = {'date_paid', 'reference_number', 'status'}
    fields_to_save = []
    for field in allowed_fields:
        if field in request.data:
            if field == 'status':
                # Validate status against known choices (CR-02)
                valid_statuses = {k for k, _ in Invoice.STATUS_CHOICES}
                if request.data[field] not in valid_statuses:
                    return Response(
                        {'error': f"Invalid status: {request.data[field]!r}. Valid values: {sorted(valid_statuses)}"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                # Do NOT apply `or None` coercion — status is a non-null CharField (WR-01)
                setattr(invoice, field, request.data[field])
            else:
                # Empty string → None for nullable fields: date_paid, reference_number (Pitfall #5)
                setattr(invoice, field, request.data[field] or None)
            fields_to_save.append(field)

    if fields_to_save:
        # Status-only change: monetary fields untouched, history row written (MAP-183 A4).
        invoice.save(update_fields=fields_to_save)
    return Response({'status': 'updated'})


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
@management_required
def management_upsert_expenses(request, batch_id):
    """
    Upsert SchoolMonthlyExpenses for the period derived from the given approved batch.

    Validates: amount must be numeric and >= 0 (T-21-09).
    Returns 404 if batch not found / wrong school / not approved.
    Uses update_or_create on (school, period_start, period_end) unique_together.
    """
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            status='approved',
            school=request.user.school,
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    period_start = date(batch.year, batch.month, 1)
    period_end = date(
        batch.year, batch.month,
        calendar.monthrange(batch.year, batch.month)[1]
    )

    amount_raw = request.data.get('amount', '0.00')
    try:
        amount = Decimal(str(amount_raw))
    except Exception:
        return Response({'error': 'Invalid amount'}, status=status.HTTP_400_BAD_REQUEST)

    if amount < Decimal('0.00'):
        return Response(
            {'error': 'Amount must be >= 0'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    obj, _ = SchoolMonthlyExpenses.objects.update_or_create(
        school=request.user.school,
        period_start=period_start,
        period_end=period_end,
        defaults={
            'amount': amount,
            'notes': request.data.get('notes', ''),
        },
    )
    return Response({'amount': str(obj.amount), 'notes': obj.notes})


def _get_batch_period(batch_id, school):
    """Return (batch, period_start, period_end) or raise 404-style exception."""
    try:
        batch = MonthlyInvoiceBatch.objects.get(
            id=batch_id,
            status='approved',
            school=school,
        )
    except MonthlyInvoiceBatch.DoesNotExist:
        return None, None, None
    period_start = date(batch.year, batch.month, 1)
    period_end = date(batch.year, batch.month, calendar.monthrange(batch.year, batch.month)[1])
    return batch, period_start, period_end


def _serialize_expense_item(item):
    return {
        'id': item.id,
        'title': item.title,
        'amount': str(item.amount),
        'notes': item.notes,
        'is_recurring': item.is_recurring,
    }


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_expense_items(request, batch_id):
    """
    GET  – list expense items for the period; seeds recurring items from the
           most-recent previous period if this period has none yet.
    POST – create a new expense item for the period.
    """
    school = request.user.school
    batch, period_start, period_end = _get_batch_period(batch_id, school)
    if batch is None:
        return Response({'error': 'Batch not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        items = SchoolExpenseItem.objects.filter(
            school=school, period_start=period_start, period_end=period_end
        )
        if not items.exists():
            # Seed recurring items from most recent prior period
            prev_items = SchoolExpenseItem.objects.filter(
                school=school,
                period_end__lt=period_start,
                is_recurring=True,
            ).order_by('-period_end')
            if prev_items.exists():
                most_recent_end = prev_items.first().period_end
                to_seed = prev_items.filter(period_end=most_recent_end)
                SchoolExpenseItem.objects.bulk_create([
                    SchoolExpenseItem(
                        school=school,
                        period_start=period_start,
                        period_end=period_end,
                        title=item.title,
                        amount=item.amount,
                        notes=item.notes,
                        is_recurring=True,
                    )
                    for item in to_seed
                ])
                items = SchoolExpenseItem.objects.filter(
                    school=school, period_start=period_start, period_end=period_end
                )
        return Response([_serialize_expense_item(i) for i in items])

    # POST
    title = request.data.get('title', '').strip()
    if not title:
        return Response({'error': 'Title is required'}, status=status.HTTP_400_BAD_REQUEST)

    amount_raw = request.data.get('amount', '0.00')
    try:
        amount = Decimal(str(amount_raw))
    except Exception:
        return Response({'error': 'Invalid amount'}, status=status.HTTP_400_BAD_REQUEST)

    if amount < Decimal('0.00'):
        return Response({'error': 'Amount must be >= 0'}, status=status.HTTP_400_BAD_REQUEST)

    item = SchoolExpenseItem.objects.create(
        school=school,
        period_start=period_start,
        period_end=period_end,
        title=title,
        amount=amount,
        notes=request.data.get('notes', ''),
        is_recurring=bool(request.data.get('is_recurring', False)),
    )
    return Response(_serialize_expense_item(item), status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
@management_required
def management_expense_item_delete(request, item_id):
    """Delete a single expense line item owned by the caller's school."""
    try:
        item = SchoolExpenseItem.objects.get(id=item_id, school=request.user.school)
    except SchoolExpenseItem.DoesNotExist:
        return Response({'error': 'Not found'}, status=status.HTTP_404_NOT_FOUND)
    item.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)
