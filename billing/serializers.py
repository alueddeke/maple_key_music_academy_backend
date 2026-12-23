import re
from decimal import Decimal

from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.core.validators import MinValueValidator
from django.db.models import Count, Prefetch, Sum, Q
from custom_auth.authentication import removed_account_message
from teacher_profiles.instruments import instrument_names
from .models import (
    Lesson, Invoice, ApprovedEmail, UserRegistrationRequest,
    InvoiceRecipientEmail, GlobalRateSettings, BillableContact,
    School, SchoolSettings, RecurringLessonsSchedule, MonthlyInvoiceBatch, BatchLessonItem,
    BatchRejectionSnapshot
)

User = get_user_model()


def normalize_postal_code(value):
    """Canadian postal code -> stored form A1A 1A1 (uppercase, one space)."""
    # Remove spaces and convert to uppercase
    cleaned = value.replace(' ', '').upper()
    # Canadian postal code pattern: A1A 1A1 (letter-digit-letter digit-letter-digit)
    if not re.match(r'^[A-Z]\d[A-Z]\d[A-Z]\d$', cleaned):
        raise serializers.ValidationError("Invalid Canadian postal code format (e.g., M5H 2N2)")
    return f"{cleaned[:3]} {cleaned[3:]}"


# MAP-293 Section D: contact fields are stored canonical. The frontend's
# src/schemas/normalize.ts mirrors these rules; this file is the authority.
PHONE_ERROR = 'Enter a 10-digit phone number'
_NAME_WORD_START = re.compile(r"(^|[\s'-])([^\W\d_])")


def phone_digits(value):
    """The 10 digits of a North American number (a leading 1 on 11 digits
    dropped), or None when the input does not hold exactly that."""
    digits = re.sub(r'[^0-9]', '', value)
    if len(digits) == 11 and digits.startswith('1'):
        digits = digits[1:]
    return digits if len(digits) == 10 else None


def title_case_name(value):
    """Trim, collapse inner spaces, then capitalise the letter that starts
    the name and each part after a space, `-` or `'`. An uppercase letter
    after the first character means the capitals were typed on purpose
    (McDonald, van der Berg), so the value is kept as typed."""
    collapsed = ' '.join(value.split())
    if any(ch.isupper() for ch in collapsed[1:]):
        return collapsed
    return _NAME_WORD_START.sub(lambda m: m.group(1) + m.group(2).upper(), collapsed)


def strip_city_province(city, province):
    """Drop a trailing ", <code or name>" from the city when it repeats the
    province that is set (London, Ontario + ON -> London); otherwise keep it."""
    code = (province or '').strip().upper()
    name = dict(User.PROVINCES).get(code)
    head, comma, tail = city.rpartition(',')
    if name and comma and head.strip() and tail.strip().lower() in (code.lower(), name.lower()):
        return head.strip()
    return city


class PhoneField(serializers.CharField):
    """Stores the 10 digits. Normalizing here, before the length validators
    run, lets `+1 (416) 822-8104` through a 15-character column. Blank
    follows allow_blank (an optional phone may be left empty)."""

    def to_internal_value(self, data):
        digits = phone_digits(super().to_internal_value(data))
        if digits is None:
            raise serializers.ValidationError(PHONE_ERROR)
        return digits


class ContactNormalizationMixin:
    """Names, email, postal code and city of any input serializer that has
    them. A serializer that defines its own validate / validate_email calls
    super() first, so the normalized value is what it checks."""

    def validate_first_name(self, value):
        return title_case_name(value)

    def validate_last_name(self, value):
        return title_case_name(value)

    def validate_email(self, value):
        return value.lower()

    def validate_postal_code(self, value):
        # Blank = not entered (required fields never reach here blank).
        return normalize_postal_code(value) if value else value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get('city'):
            # A partial update without a province checks the stored one.
            province = attrs.get('province', getattr(self.instance, 'province', ''))
            attrs['city'] = strip_city_province(attrs['city'], province)
        return attrs


class ParentFixedOnUpdateMixin:
    """MAP-265: the parent keys in ``fixed_on_update`` are writable on create
    (the view binds them from the URL) and read-only once the row exists, so an
    update never moves the row to another student or school."""

    fixed_on_update = ()

    def get_extra_kwargs(self):
        extra = super().get_extra_kwargs()
        if self.instance is not None:
            for name in self.fixed_on_update:
                extra[name] = {**extra.get(name, {}), 'read_only': True}
        return extra


class BillableContactSerializer(ContactNormalizationMixin, ParentFixedOnUpdateMixin, serializers.ModelSerializer):
    """Serializer for billable contact information"""
    fixed_on_update = ('student', 'school')
    phone = PhoneField(max_length=15)
    contact_type_display = serializers.CharField(source='get_contact_type_display', read_only=True)
    full_name = serializers.CharField(source='get_full_name', read_only=True)
    school_name = serializers.CharField(source='school.name', read_only=True)

    class Meta:
        model = BillableContact
        fields = [
            'id', 'student', 'school', 'school_name', 'contact_type', 'contact_type_display',
            'first_name', 'last_name', 'full_name',
            'email', 'phone',
            'street_address', 'city', 'province', 'postal_code',
            'is_primary', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'contact_type_display', 'full_name', 'school_name']

    def validate(self, data):
        """Ensure at least one primary contact per student"""
        data = super().validate(data)
        if self.instance is None or not self.instance.is_primary:
            return data

        # On update the student comes from the saved row (the body key is
        # read-only), and a missing is_primary leaves the flag unchanged.
        if not data.get('is_primary', self.instance.is_primary):
            other_primaries = BillableContact.objects.filter(
                student=self.instance.student,
                is_primary=True
            ).exclude(pk=self.instance.pk).exists()

            if not other_primaries:
                raise serializers.ValidationError({
                    'is_primary': 'At least one primary contact is required per student'
                })

        return data


STUDENT_BILLING_NO_CONTACT_ERROR = (
    'Add a primary billing contact before turning Student Billing on.'
)


class UserSerializer(ContactNormalizationMixin, serializers.ModelSerializer):
    phone_number = PhoneField(max_length=15, required=False, allow_blank=True)
    user_type_display = serializers.CharField(source='get_user_type_display', read_only=True)
    school_name = serializers.CharField(source='school.name', read_only=True)
    billable_contacts = BillableContactSerializer(many=True, read_only=True)
    assigned_teachers_data = serializers.SerializerMethodField()
    assigned_students_data = serializers.SerializerMethodField()
    instruments = serializers.SerializerMethodField()
    # MAP-302: emitted for every user type; [] / None for non-students.
    schedules = serializers.SerializerMethodField()
    primary_contact_address = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'user_type', 'user_type_display',
            'school', 'school_name',
            'phone_number', 'address', 'is_approved', 'is_active', 'status',
            'student_billing_enabled',
            'bio', 'instruments', 'hourly_rate',
            'assigned_teachers', 'assigned_teachers_data',
            'assigned_students_data',
            'billable_contacts',
            'schedules', 'primary_contact_address',
            'date_joined', 'last_login'
        ]
        # MAP-177: role, tenancy and status columns are never writable through
        # request input; password only via invitation setup / password reset.
        read_only_fields = [
            'id', 'date_joined', 'last_login', 'user_type_display', 'school_name',
            'user_type', 'school', 'is_approved', 'is_active',
        ]
        # Uniqueness is checked in validate_email so a collision with a
        # removed (inactive) account can name it (MAP-220).
        extra_kwargs = {'email': {'validators': []}}

    def validate_email(self, value):
        value = super().validate_email(value)
        exclude_pk = self.instance.pk if self.instance is not None else None
        holders = User.objects.filter(email__iexact=value)
        if exclude_pk is not None:
            holders = holders.exclude(pk=exclude_pk)
        if holders.exists():
            raise serializers.ValidationError(
                removed_account_message(value, exclude_pk=exclude_pk)
                or 'A user with this email already exists'
            )
        return value

    def validate_student_billing_enabled(self, value):
        """MAP-399: Student Billing cannot be turned on without a primary
        billing contact — there would be nobody to invoice."""
        if value and not (
            self.instance is not None
            and self.instance.billable_contacts.filter(is_primary=True).exists()
        ):
            raise serializers.ValidationError(STUDENT_BILLING_NO_CONTACT_ERROR)
        return value

    @staticmethod
    def list_queryset(queryset):
        """Prefetches for a student list so each row adds no queries (MAP-302).
        The method fields below read these when present and query otherwise."""
        return queryset.select_related('school').prefetch_related(
            Prefetch(
                'assigned_teachers',
                queryset=User.objects.filter(is_active=True).select_related(
                    'teacher_profile'
                ).prefetch_related('teacher_profile__instruments'),
                to_attr='prefetched_active_teachers',
            ),
            'assigned_teachers',
            Prefetch(
                'student_schedules',
                queryset=RecurringLessonsSchedule.objects.filter(is_active=True)
                .select_related('teacher').order_by('day_of_week', 'start_time', 'id'),
                to_attr='prefetched_active_schedules',
            ),
            Prefetch(
                'billable_contacts',
                queryset=BillableContact.objects.select_related('school'),
            ),
        )

    def get_assigned_teachers_data(self, obj):
        """Return full teacher info for students"""
        if obj.user_type == 'student':
            teachers = getattr(obj, 'prefetched_active_teachers', None)
            if teachers is None:
                teachers = obj.assigned_teachers.filter(is_active=True)
            return [
                {
                    'id': teacher.id,
                    'name': teacher.get_full_name(),
                    'email': teacher.email,
                    'instruments': instrument_names(teacher)
                }
                for teacher in teachers
            ]
        return []

    def get_schedules(self, obj):
        """A student's active recurring schedules, day then start time."""
        if obj.user_type != 'student':
            return []
        schedules = getattr(obj, 'prefetched_active_schedules', None)
        if schedules is None:
            schedules = obj.student_schedules.filter(is_active=True).select_related(
                'teacher'
            ).order_by('day_of_week', 'start_time', 'id')
        return [
            {
                'id': s.id,
                'teacher': s.teacher_id,
                'teacher_name': s.teacher.get_full_name(),
                'day_of_week': s.day_of_week,
                'start_time': s.start_time.isoformat(),
                'duration': f'{s.duration:.2f}',
            }
            for s in schedules
        ]

    def get_primary_contact_address(self, obj):
        """The primary billing contact's address; None without one."""
        if obj.user_type != 'student':
            return None
        primary = next((c for c in obj.billable_contacts.all() if c.is_primary), None)
        if primary is None:
            return None
        return {
            'street_address': primary.street_address,
            'city': primary.city,
            'province': primary.province,
            'postal_code': primary.postal_code,
        }

    def get_instruments(self, obj):
        return instrument_names(obj)

    def get_assigned_students_data(self, obj):
        """Return full student info for teachers"""
        if obj.user_type == 'teacher':
            return [
                {
                    'id': student.id,
                    'name': student.get_full_name(),
                    'email': student.email,
                    'phone': student.phone_number
                }
                for student in obj.assigned_students.filter(is_active=True)
            ]
        return []


class TeacherUpdateSerializer(UserSerializer):
    """Management PUT on a teacher. The writable set is UserSerializer's plus
    the structured address (MAP-259), added by name. Students stay on
    UserSerializer, so they gain no writable field."""

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + [
            'street_address', 'city', 'province', 'postal_code',
        ]
        # Enrolment status (MAP-302) and the Student Billing switch (MAP-399)
        # are student fields.
        read_only_fields = UserSerializer.Meta.read_only_fields + [
            'status', 'student_billing_enabled',
        ]


class LessonSerializer(serializers.ModelSerializer):
    teacher_name = serializers.CharField(source='teacher.get_full_name', read_only=True)
    student_name = serializers.CharField(source='student.get_full_name', read_only=True)
    school_name = serializers.CharField(source='school.name', read_only=True)
    total_cost = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    student_cost = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    is_first_lesson = serializers.SerializerMethodField()

    class Meta:
        model = Lesson
        fields = [
            'id', 'teacher_name', 'student_name', 'school_name', 'total_cost', 'student_cost',
            'is_first_lesson', 'lesson_type', 'is_trial', 'teacher_rate', 'student_rate',
            'scheduled_date', 'completed_date', 'duration', 'status', 'cancellation_reason',
            'teacher_notes', 'student_notes', 'created_at', 'updated_at', 'school', 'teacher',
            'student', 'recurring_schedule',
        ]

    def get_is_first_lesson(self, obj):
        """Check if this is the student's first lesson (for UI display)"""
        if obj.pk:  # Existing lesson
            return False
        # For new lessons, check if student has completed lessons
        return not Lesson.student_has_completed_lesson(obj.student)

    def validate(self, data):
        """Custom validation for trial lessons"""
        # Prevent changing is_trial after lesson is completed
        if self.instance and self.instance.status == 'completed':
            if 'is_trial' in data and data['is_trial'] != self.instance.is_trial:
                raise serializers.ValidationError({
                    'is_trial': 'Cannot change trial status after lesson is completed'
                })

        return data

class InvoiceSerializer(serializers.ModelSerializer):
    teacher_name = serializers.CharField(source='teacher.get_full_name', read_only=True, allow_null=True, default=None)
    student_name = serializers.CharField(source='student.get_full_name', read_only=True, allow_null=True, default=None)
    school_name = serializers.CharField(source='school.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True, allow_null=True, default=None)
    approved_by_name = serializers.CharField(source='approved_by.get_full_name', read_only=True, allow_null=True, default=None)

    class Meta:
        model = Invoice
        fields = [
            'id', 'school', 'school_name', 'invoice_number', 'invoice_type', 'lessons',
            'teacher', 'teacher_name', 'student', 'student_name',
            'total_amount', 'payment_balance', 'status', 'due_date',
            'created_at', 'created_by', 'created_by_name',
            'approved_by', 'approved_by_name', 'approved_at',
            'rejected_by', 'rejected_at', 'rejection_reason',
            'notes', 'last_edited_by', 'last_edited_at',
            'date_paid', 'reference_number',
        ]
        # MAP-178: invoice status and payment fields are written only by
        # management_patch_invoice and the webhook processor — never by a
        # serializer fed from a request body.
        read_only_fields = ['status', 'date_paid', 'reference_number', 'teacher', 'total_amount', 'payment_balance']

class RecurringScheduleSerializer(ParentFixedOnUpdateMixin, serializers.ModelSerializer):
    fixed_on_update = ('student',)
    teacher_name = serializers.CharField(source='teacher.get_full_name', read_only=True)
    student_name = serializers.CharField(source='student.get_full_name', read_only=True)
    day_of_week_display = serializers.CharField(source='get_day_of_week_display', read_only=True)
    interval_weeks_display = serializers.CharField(source='get_interval_weeks_display', read_only=True)

    class Meta:
        model = RecurringLessonsSchedule
        fields = [
            'id', 'teacher', 'teacher_name', 'student', 'student_name',
            'day_of_week', 'day_of_week_display',
            'interval_weeks', 'interval_weeks_display',
            'start_time', 'duration',
            'lesson_type', 'teacher_rate', 'student_rate',
            'is_active', 'start_date', 'end_date',
            'pause_start', 'pause_end',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['teacher_rate', 'student_rate', 'created_at', 'updated_at']

class BatchLessonItemSerializer(serializers.ModelSerializer):
    student_name = serializers.CharField(source='student.get_full_name', read_only=True)
    teacher_payment = serializers.DecimalField(
        source='calculate_teacher_payment',
        max_digits=10,
        decimal_places=2,
        read_only=True
    )
    student_charge = serializers.DecimalField(
        source='calculate_student_charge',
        max_digits=10,
        decimal_places=2,
        read_only=True
    )
    # MAP-313: the schedule's planned length, so management can see where a
    # teacher stated a different actual duration. None for one-offs and for
    # items whose schedule has since been deleted (FK is SET_NULL).
    # A method field, not a dotted-source DecimalField: DRF drops a read field's
    # default on partial saves, which the teacher PUT uses, and the key must be
    # present on every response (strict Zod on the frontend).
    schedule_duration = serializers.SerializerMethodField()

    def get_schedule_duration(self, obj):
        schedule = obj.recurring_schedule
        if schedule is None:
            return None
        return f"{schedule.duration:.2f}"

    def validate_duration(self, value):
        if value <= 0:
            raise serializers.ValidationError("Duration must be greater than 0.")
        return value

    class Meta:
        model = BatchLessonItem
        fields = [
            'id', 'student', 'student_name',
            'scheduled_date', 'start_time', 'duration', 'schedule_duration',
            'original_scheduled_date', 'original_start_time',
            'lesson_type', 'teacher_rate', 'student_rate',
            'status', 'cancellation_reason', 'billing_excluded', 'price_override',
            'teacher_notes', 'admin_notes', 'is_one_off',
            'teacher_payment', 'student_charge',
            'created_at'
        ]
        # MAP-263: original_* are written only by the teacher lesson PUT on a
        # move (views/teacher.py batch_lesson_item), never from a request body.
        # MAP-400: billing_excluded is written only by services/lesson_rows.py.
        # MAP-401: so is price_override (Add lesson on the family page). No
        # route that saves through this serializer can set or change it.
        read_only_fields = [
            'billing_excluded', 'price_override',
            'schedule_duration', 'original_scheduled_date', 'original_start_time',
            'teacher_payment', 'student_charge', 'created_at',
        ]
        # MAP-179: rates are never negative (management paths keep the field list).
        extra_kwargs = {
            'teacher_rate': {'validators': [MinValueValidator(Decimal('0'))]},
            'student_rate': {'validators': [MinValueValidator(Decimal('0'))]},
        }


class StrictFieldsMixin:
    """
    MAP-179 (D1): reject any input key that is not declared on the serializer.
    Wire body: {"error": ["unknown_fields"], "fields": [...]}. The list is
    built here on purpose: an error raised from to_internal_value() reaches
    serializer.errors as-is (Serializer.is_valid stores exc.detail; only
    validate()/validator errors pass through as_serializer_error's list-wrap).
    Mix in before ModelSerializer.
    """

    def to_internal_value(self, data):
        if hasattr(data, 'keys'):
            extra = set(data.keys()) - set(self.fields.keys())
            if extra:
                raise serializers.ValidationError({'error': ['unknown_fields'], 'fields': sorted(extra)})
        return super().to_internal_value(data)


class TeacherBatchLessonItemSerializer(StrictFieldsMixin, serializers.ModelSerializer):
    """
    Teacher one-off lesson creation (batch_add_lesson). Exactly seven input
    fields; rates, is_one_off, admin_notes and the trial override are set by
    the view, never from the body. Management paths keep BatchLessonItemSerializer.
    """
    # MAP-310: bare 'cancelled' is not an add choice; exception statuses go
    # through the cancellation flow on an existing row. The model keeps it for legacy rows.
    status = serializers.ChoiceField(choices=['completed', 'confirmed'])

    class Meta:
        model = BatchLessonItem
        fields = [
            'student', 'scheduled_date', 'start_time', 'duration',
            'lesson_type', 'status', 'teacher_notes',
        ]
        # duration has a model default; the teacher payload must state it.
        extra_kwargs = {'duration': {'required': True}}

    def validate_duration(self, value):
        if value <= 0:
            raise serializers.ValidationError("Duration must be greater than 0.")
        return value

    def validate_student(self, student):
        teacher = self.context['request'].user
        if student.user_type != 'student':
            raise serializers.ValidationError("Selected user is not a student.")
        if student.school_id != teacher.school_id:
            raise serializers.ValidationError("Student belongs to another school.")
        if not student.assigned_teachers.filter(pk=teacher.pk).exists():
            raise serializers.ValidationError("Student is not assigned to you.")
        return student

class ManagementLessonLengthSerializer(StrictFieldsMixin, serializers.Serializer):
    """
    Change length on the family page (MAP-401): the body is exactly
    {duration}, in hours. Any positive length with two decimals, as every
    other length write accepts.
    """
    # Same shape as BatchLessonItem.duration.
    duration = serializers.DecimalField(max_digits=5, decimal_places=2)

    def validate_duration(self, value):
        if value <= 0:
            raise serializers.ValidationError("Duration must be greater than 0.")
        return value


class ManagementOneOffLessonSerializer(ManagementLessonLengthSerializer):
    """
    Add lesson on the family page (MAP-401). student and teacher are ids: the
    view looks them up inside the caller's school, so another school's id is a
    404 and never a field error. No price_override and no no_charge = the
    standard price, worked out by the server. no_charge = a price of 0.00.
    Rates, status, is_one_off and the Monthly Invoice are set by the server.
    """
    student = serializers.IntegerField(min_value=1)
    teacher = serializers.IntegerField(min_value=1)
    scheduled_date = serializers.DateField()
    start_time = serializers.TimeField()
    lesson_type = serializers.ChoiceField(choices=Lesson.LESSON_TYPES)
    # Same shape as BatchLessonItem.price_override.
    price_override = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal('0'),
        required=False, allow_null=True, default=None,
    )
    no_charge = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if attrs['no_charge'] and attrs['price_override'] is not None:
            raise serializers.ValidationError(
                {'error': 'A lesson has a price or is no charge, not both.'}
            )
        return attrs


class TrialLessonCreateSerializer(StrictFieldsMixin, serializers.Serializer):
    """
    Management trial-lesson entry (MAP-284). Body: teacher, date, start_time,
    duration (hours), optional lesson_type. Rates, status='trial' and the
    batch are set by the view. One trial per (student, teacher) (MAP-299,
    overrides MAP-284 D4): a second trial with another teacher is allowed.
    Business rules live in validate() and surface as the exact wire bodies the
    ticket fixes:
      {"error": "teacher is not assigned to this student"}
      {"error": "that month is already approved for this teacher"}
      {"error": "student already has a trial lesson"}
    Requires context={'student': <User>}.
    """
    teacher = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(user_type='teacher')
    )
    date = serializers.DateField()
    start_time = serializers.TimeField()
    # Same shape as RecurringLessonsSchedule.duration (max_digits=4, decimal_places=2).
    duration = serializers.DecimalField(max_digits=4, decimal_places=2)
    lesson_type = serializers.ChoiceField(
        choices=Lesson.LESSON_TYPES, required=False, default='in_person'
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # School scope at the field: a teacher pk from another school is an
        # invalid choice (DRF field error on 'teacher'), never resolved.
        self.fields['teacher'].queryset = User.objects.filter(
            user_type='teacher', school=self.context['student'].school
        )

    def validate_duration(self, value):
        if value <= 0:
            raise serializers.ValidationError("Duration must be greater than 0.")
        return value

    def validate(self, attrs):
        student = self.context['student']
        teacher = attrs['teacher']
        lesson_date = attrs['date']

        if not student.assigned_teachers.filter(pk=teacher.pk).exists():
            raise serializers.ValidationError(
                {'error': 'teacher is not assigned to this student'}
            )

        if MonthlyInvoiceBatch.objects.filter(
            teacher=teacher,
            school=student.school,
            month=lesson_date.month,
            year=lesson_date.year,
            status='approved',
        ).exists():
            raise serializers.ValidationError(
                {'error': 'that month is already approved for this teacher'}
            )

        # One trial per (student, teacher) (MAP-299; was D4 one per student). An
        # auto-detected trial item with this teacher that is still in an open
        # (draft/submitted) batch is not a second trial: the view demotes it to
        # 'confirmed' (D6). Anything else with this teacher counts: a trial
        # Lesson row, a trial item in a closed batch, or an explicit
        # (schedule-less, not one-off) trial item. Other teachers' trials do not.
        has_trial = (
            Lesson.objects.filter(student=student, teacher=teacher, is_trial=True).exists()
            or BatchLessonItem.objects.filter(
                student=student, status='trial', batch__teacher=teacher,
            ).exclude(batch__status__in=['draft', 'submitted']).exists()
            or BatchLessonItem.objects.filter(
                student=student, status='trial', batch__teacher=teacher,
                recurring_schedule__isnull=True, is_one_off=False,
            ).exists()
        )
        if has_trial:
            raise serializers.ValidationError(
                {'error': 'student already has a trial lesson'}
            )
        return attrs


class MonthlyInvoiceBatchSerializer(serializers.ModelSerializer):
    teacher_name = serializers.CharField(source='teacher.get_full_name', read_only=True)
    lesson_items = BatchLessonItemSerializer(many=True, read_only=True)
    total_teacher_payment = serializers.SerializerMethodField()
    total_student_charges = serializers.SerializerMethodField()
    lesson_count = serializers.SerializerMethodField()
    payment_method_display = serializers.CharField(source='get_payment_method_display', read_only=True)
    paystub_url = serializers.SerializerMethodField()
    invoice_detail = serializers.SerializerMethodField()

    class Meta:
        model = MonthlyInvoiceBatch
        fields = [
            'id', 'batch_number', 'teacher', 'teacher_name',
            'month', 'year', 'status',
            'submitted_at', 'reviewed_by', 'reviewed_at',
            'rejection_reason', 'invoice', 'invoice_detail',
            'payment_method', 'payment_method_display', 'payment_date',
            'lesson_items', 'total_teacher_payment', 'total_student_charges',
            'lesson_count', 'paystub_url', 'archived_at', 'created_at', 'updated_at'
        ]
        # MAP-440: no model field is writable through this serializer. A month's
        # status, teacher, period, review and payment fields change only on
        # their own routes (Submit, Invoice Review, mark as paid, archive).
        read_only_fields = [
            'batch_number', 'teacher', 'month', 'year', 'status',
            'submitted_at', 'reviewed_by', 'reviewed_at', 'rejection_reason',
            'invoice', 'payment_method', 'payment_date', 'archived_at',
            'created_at', 'updated_at'
        ]

    def get_total_teacher_payment(self, obj):
        from decimal import Decimal, ROUND_HALF_UP
        total = sum(
            item.calculate_teacher_payment()
            for item in obj.lesson_items.all()
        ) or Decimal('0.00')
        return str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def get_total_student_charges(self, obj):
        from decimal import Decimal, ROUND_HALF_UP
        total = sum(
            item.calculate_student_charge()
            for item in obj.lesson_items.all()
        ) or Decimal('0.00')
        return str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def get_lesson_count(self, obj):
        return obj.lesson_items.filter(status='completed').count()

    def get_paystub_url(self, obj):
        """Return paystub download URL if batch is approved"""
        if obj.status == 'approved':
            return f'/api/billing/teacher/batches/{obj.id}/paystub/'
        return None

    def get_invoice_detail(self, obj):
        """Payment status of the generated teacher invoice, so the batch detail
        page can show/mark paid/unpaid without a second fetch. None until generated."""
        inv = obj.invoice
        if not inv:
            return None
        return {
            'id': inv.id,
            'invoice_number': inv.invoice_number,
            'status': inv.status,
            'date_paid': inv.date_paid,
            'reference_number': inv.reference_number,
            'total_amount': str(inv.total_amount),
        }

class BatchRejectionSnapshotSerializer(serializers.ModelSerializer):
    rejected_by_name = serializers.SerializerMethodField()

    def get_rejected_by_name(self, obj):
        return obj.rejected_by.get_full_name() if obj.rejected_by else None

    class Meta:
        model = BatchRejectionSnapshot
        fields = [
            'id', 'batch', 'rejected_at', 'rejected_by', 'rejected_by_name',
            'rejection_reason', 'items', 'total_teacher_payment',
        ]


class WaivePolicySerializer(serializers.ModelSerializer):
    """Waived-cancellation policy fields on SchoolSettings (MAP-101).

    Two fixed windows (MAP-327): `waive_period_*` is semester 1 and
    `waive_period_2_*` is semester 2. Both pairs follow the same rules.
    """

    class Meta:
        model = SchoolSettings
        fields = [
            'waive_limit_enabled', 'waive_limit', 'waive_period_type',
            'waive_period_months', 'waive_period_start', 'waive_period_end',
            'waive_period_2_start', 'waive_period_2_end',
            'waive_period_recurring', 'updated_at',
        ]
        read_only_fields = ['updated_at']

    def _value(self, attrs, name, default=None):
        return attrs.get(name, getattr(self.instance, name, default))

    def _validate_pair(self, attrs, start_field, end_field, enabled, recurring):
        start = self._value(attrs, start_field)
        end = self._value(attrs, end_field)
        if enabled and (not start or not end):
            raise serializers.ValidationError(
                {start_field: 'Fixed period requires both start and end dates.'}
            )
        if start and end and end < start:
            raise serializers.ValidationError(
                {end_field: 'End date must be on or after the start date.'}
            )
        if recurring and start and end and (end - start).days > 366:
            raise serializers.ValidationError(
                {end_field: 'A yearly-repeating period cannot be longer than one year.'}
            )

    def validate(self, attrs):
        period_type = self._value(attrs, 'waive_period_type', 'rolling')
        if period_type == 'fixed':
            enabled = self._value(attrs, 'waive_limit_enabled', False)
            recurring = self._value(attrs, 'waive_period_recurring', True)
            self._validate_pair(attrs, 'waive_period_start', 'waive_period_end', enabled, recurring)
            self._validate_pair(attrs, 'waive_period_2_start', 'waive_period_2_end', enabled, recurring)
        months = self._value(attrs, 'waive_period_months', 4)
        if period_type == 'rolling' and (not months or months < 1):
            raise serializers.ValidationError(
                {'waive_period_months': 'Rolling window must be at least 1 month.'}
            )
        return attrs


# Management serializers for new approval system
class ApprovedEmailSerializer(serializers.ModelSerializer):
    approved_by_name = serializers.CharField(source='approved_by.get_full_name', read_only=True)
    user_type_display = serializers.CharField(source='get_user_type_display', read_only=True)

    class Meta:
        model = ApprovedEmail
        fields = ['id', 'email', 'user_type', 'user_type_display', 'approved_by', 'approved_by_name', 'approved_at', 'notes']
        read_only_fields = ['approved_at']


class UserRegistrationRequestSerializer(serializers.ModelSerializer):
    reviewed_by_name = serializers.CharField(source='reviewed_by.get_full_name', read_only=True, allow_null=True, default=None)
    user_type_display = serializers.CharField(source='get_user_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = UserRegistrationRequest
        fields = [
            'id', 'email', 'first_name', 'last_name', 'user_type', 'user_type_display',
            'oauth_provider', 'oauth_id', 'status', 'status_display',
            'requested_at', 'reviewed_by', 'reviewed_by_name', 'reviewed_at', 'notes'
        ]
        read_only_fields = ['requested_at', 'reviewed_at']


class DetailedUserSerializer(serializers.ModelSerializer):
    """Detailed user serializer for management with all fields"""
    user_type_display = serializers.CharField(source='get_user_type_display', read_only=True)
    billable_contacts = BillableContactSerializer(many=True, read_only=True)
    assigned_teachers_data = serializers.SerializerMethodField()
    instruments = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'user_type', 'user_type_display',
            'phone_number', 'address', 'is_approved', 'is_active', 'oauth_provider', 'oauth_id',
            'bio', 'instruments', 'hourly_rate',
            'assigned_teachers', 'assigned_teachers_data',
            'billable_contacts',
            'date_joined', 'last_login'
        ]
        # Read-only serializer today; privileged columns locked anyway (MAP-177 rule).
        read_only_fields = ['date_joined', 'last_login', 'user_type', 'is_approved', 'is_active']

    def get_assigned_teachers_data(self, obj):
        """Return full teacher info for students"""
        if obj.user_type == 'student':
            return [
                {
                    'id': teacher.id,
                    'name': teacher.get_full_name(),
                    'email': teacher.email,
                    'instruments': instrument_names(teacher)
                }
                for teacher in obj.assigned_teachers.filter(is_active=True)
            ]
        return []

    def get_instruments(self, obj):
        return instrument_names(obj)


class InvoiceRecipientEmailSerializer(serializers.ModelSerializer):
    """Serializer for invoice recipient emails"""
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True, allow_null=True, default=None)
    school_name = serializers.CharField(source='school.name', read_only=True)

    class Meta:
        model = InvoiceRecipientEmail
        fields = ['id', 'school', 'school_name', 'email', 'created_at', 'created_by', 'created_by_name']
        read_only_fields = ['id', 'created_at', 'created_by', 'created_by_name', 'school_name']




class GlobalRateSettingsSerializer(serializers.ModelSerializer):
    """Serializer for global rate settings (singleton) - DEPRECATED, use SchoolSettingsSerializer"""
    updated_by_name = serializers.CharField(source='updated_by.get_full_name', read_only=True, allow_null=True, default=None)

    class Meta:
        model = GlobalRateSettings
        fields = [
            'id', 'online_teacher_rate', 'online_student_rate', 'inperson_student_rate',
            'updated_at', 'updated_by', 'updated_by_name'
        ]
        read_only_fields = ['id', 'updated_at', 'updated_by', 'updated_by_name']


class SchoolSerializer(ContactNormalizationMixin, serializers.ModelSerializer):
    """Basic school serializer for school information"""
    phone_number = PhoneField(max_length=20, required=False, allow_blank=True)

    class Meta:
        model = School
        fields = [
            'id', 'name', 'subdomain', 'logo', 'primary_color',
            'hst_rate', 'gst_rate', 'pst_rate', 'tax_number',
            'billing_cycle_day', 'payment_terms_days', 'cancellation_notice_hours',
            'email', 'phone_number',
            'street_address', 'city', 'province', 'postal_code',
            'is_active', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_email(self, value):
        # The model's unique check saw the typed case; re-check the stored one.
        value = super().validate_email(value)
        others = School.objects.filter(email__iexact=value)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError('school with this email already exists.')
        return value


class SchoolDetailSerializer(serializers.ModelSerializer):
    """Detailed school serializer with computed stats"""
    user_count = serializers.SerializerMethodField()
    teacher_count = serializers.SerializerMethodField()
    student_count = serializers.SerializerMethodField()
    lesson_count = serializers.SerializerMethodField()
    invoice_total = serializers.SerializerMethodField()

    class Meta:
        model = School
        fields = [
            'id', 'name', 'subdomain', 'logo', 'primary_color',
            'hst_rate', 'gst_rate', 'pst_rate', 'tax_number',
            'billing_cycle_day', 'payment_terms_days', 'cancellation_notice_hours',
            'email', 'phone_number',
            'street_address', 'city', 'province', 'postal_code',
            'is_active', 'created_at', 'updated_at',
            # Stats
            'user_count', 'teacher_count', 'student_count', 'lesson_count', 'invoice_total'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_user_count(self, obj):
        """Total users in this school"""
        from django.contrib.auth import get_user_model
        User = get_user_model()
        return User.objects.filter(school=obj).count()

    def get_teacher_count(self, obj):
        """Total teachers in this school"""
        from django.contrib.auth import get_user_model
        User = get_user_model()
        return User.objects.filter(school=obj, user_type='teacher').count()

    def get_student_count(self, obj):
        """Billable students in this school (MAP-302): not removed, status active."""
        from django.contrib.auth import get_user_model
        User = get_user_model()
        return User.objects.billable_students(obj).count()

    def get_lesson_count(self, obj):
        """Total lessons for this school"""
        return Lesson.objects.filter(school=obj).count()

    def get_invoice_total(self, obj):
        """Total invoiced amount for teacher payments"""
        from decimal import Decimal, ROUND_HALF_UP
        total = Invoice.objects.filter(
            school=obj,
            invoice_type='teacher_payment',
            status__in=['approved', 'paid']
        ).aggregate(total=Sum('payment_balance'))['total']
        total = total or Decimal('0.00')
        return str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


class SchoolSettingsSerializer(serializers.ModelSerializer):
    """Serializer for school-specific settings"""
    updated_by_name = serializers.CharField(source='updated_by.get_full_name', read_only=True, allow_null=True, default=None)
    school_name = serializers.CharField(source='school.name', read_only=True)

    class Meta:
        model = SchoolSettings
        fields = [
            'id', 'school', 'school_name',
            'online_teacher_rate', 'online_student_rate', 'inperson_student_rate',
            'invoice_reply_to_email',
            'updated_at', 'updated_by', 'updated_by_name'
        ]
        read_only_fields = ['id', 'school', 'school_name', 'updated_at', 'updated_by', 'updated_by_name']


class TeacherListSerializer(serializers.ModelSerializer):
    """Teacher list with computed stats for management dashboard"""
    # Computed stats fields
    total_students = serializers.SerializerMethodField()
    total_lessons = serializers.SerializerMethodField()
    total_invoices = serializers.SerializerMethodField()
    pending_invoices = serializers.SerializerMethodField()
    total_earnings = serializers.SerializerMethodField()
    instruments = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'hourly_rate',
            'online_hourly_rate', 'instruments', 'is_approved',
            'street_address', 'city', 'province', 'postal_code',
            'total_students', 'total_lessons', 'total_invoices',
            'pending_invoices', 'total_earnings'
        ]

    def get_instruments(self, obj):
        return instrument_names(obj)

    def get_total_students(self, obj):
        """Billable assigned students (MAP-302): the active subset of the
        teacher's students page, which also lists waitlist / summer break /
        inactive students."""
        return obj.assigned_students.billable_students(obj.school).count()

    def get_total_lessons(self, obj):
        """Count completed lessons for this teacher"""
        return Lesson.objects.filter(teacher=obj, status='completed').count()

    def get_total_invoices(self, obj):
        """Count all invoices for this teacher"""
        return Invoice.objects.filter(teacher=obj, invoice_type='teacher_payment').count()

    def get_pending_invoices(self, obj):
        """Count pending invoices for this teacher"""
        return Invoice.objects.filter(
            teacher=obj,
            invoice_type='teacher_payment',
            status='pending'
        ).count()

    def get_total_earnings(self, obj):
        """Calculate total paid earnings (approved + paid invoices)"""
        from decimal import Decimal, ROUND_HALF_UP
        total = Invoice.objects.filter(
            teacher=obj,
            invoice_type='teacher_payment',
            status__in=['approved', 'paid']
        ).aggregate(total=Sum('payment_balance'))['total']
        total = total or Decimal('0.00')
        return str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


class TeacherDetailSerializer(serializers.ModelSerializer):
    """Detailed teacher info with expanded stats"""
    # Basic stats
    total_students = serializers.SerializerMethodField()
    total_lessons = serializers.SerializerMethodField()
    total_invoices = serializers.SerializerMethodField()
    pending_invoices = serializers.SerializerMethodField()
    total_earnings = serializers.SerializerMethodField()

    # Recent activity
    recent_lessons = serializers.SerializerMethodField()
    recent_invoices = serializers.SerializerMethodField()
    instruments = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'phone_number', 'address',
            'street_address', 'city', 'province', 'postal_code',
            'hourly_rate', 'online_hourly_rate', 'bio', 'instruments', 'is_approved',
            'total_students', 'total_lessons', 'total_invoices',
            'pending_invoices', 'total_earnings',
            'recent_lessons', 'recent_invoices',
            'date_joined', 'last_login'
        ]

    def get_instruments(self, obj):
        return instrument_names(obj)

    def get_total_students(self, obj):
        """Billable assigned students (MAP-302): the active subset of the
        teacher's students page, which also lists waitlist / summer break /
        inactive students."""
        return obj.assigned_students.billable_students(obj.school).count()

    def get_total_lessons(self, obj):
        return Lesson.objects.filter(teacher=obj, status='completed').count()

    def get_total_invoices(self, obj):
        return Invoice.objects.filter(teacher=obj, invoice_type='teacher_payment').count()

    def get_pending_invoices(self, obj):
        return Invoice.objects.filter(
            teacher=obj,
            invoice_type='teacher_payment',
            status='pending'
        ).count()

    def get_total_earnings(self, obj):
        from decimal import Decimal, ROUND_HALF_UP
        total = Invoice.objects.filter(
            teacher=obj,
            invoice_type='teacher_payment',
            status__in=['approved', 'paid']
        ).aggregate(total=Sum('payment_balance'))['total']
        total = total or Decimal('0.00')
        return str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def get_recent_lessons(self, obj):
        """Get 5 most recent completed lessons"""
        lessons = Lesson.objects.filter(
            teacher=obj,
            status='completed'
        ).order_by('-completed_date')[:5]
        return LessonSerializer(lessons, many=True).data

    def get_recent_invoices(self, obj):
        """Get 5 most recent invoices"""
        invoices = Invoice.objects.filter(
            teacher=obj,
            invoice_type='teacher_payment'
        ).order_by('-created_at')[:5]
        return InvoiceSerializer(invoices, many=True).data
class BillingContactInputSerializer(ContactNormalizationMixin, serializers.Serializer):
    """Serializer for billing contact input (without student field) - Canadian format"""
    contact_type = serializers.ChoiceField(choices=['parent', 'guardian', 'self', 'other'], default='parent')
    first_name = serializers.CharField(max_length=150, min_length=1, error_messages={
        'required': 'First name is required',
        'min_length': 'First name cannot be empty'
    })
    last_name = serializers.CharField(max_length=150, min_length=1, error_messages={
        'required': 'Last name is required',
        'min_length': 'Last name cannot be empty'
    })
    email = serializers.EmailField(error_messages={
        'required': 'Email is required',
        'invalid': 'Please enter a valid email address'
    })
    phone = PhoneField(max_length=15, min_length=1, error_messages={
        'required': 'Phone number is required',
        'min_length': 'Phone number cannot be empty'
    })
    street_address = serializers.CharField(max_length=255, min_length=1, error_messages={
        'required': 'Street address is required',
        'min_length': 'Street address cannot be empty'
    })
    city = serializers.CharField(max_length=100, min_length=1, error_messages={
        'required': 'City is required',
        'min_length': 'City cannot be empty'
    })
    province = serializers.CharField(max_length=2, min_length=2, error_messages={
        'required': 'Province is required',
        'min_length': 'Province must be 2 characters (e.g., ON, BC, QC)',
        'max_length': 'Province must be 2 characters (e.g., ON, BC, QC)'
    })
    postal_code = serializers.CharField(max_length=10, min_length=1, error_messages={
        'required': 'Postal code is required',
        'min_length': 'Postal code cannot be empty'
    })

    def validate_province(self, value):
        """Ensure province is uppercase 2-letter code"""
        if len(value) != 2:
            raise serializers.ValidationError("Province must be exactly 2 characters (e.g., ON, BC, QC)")
        return value.upper()


class StudentCreateSerializer(ContactNormalizationMixin, serializers.Serializer):
    """Serializer for creating a student with billing contact in one operation"""
    # Student fields
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    phone_number = PhoneField(max_length=15, required=False, allow_blank=True)
    assigned_teachers = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=True
    )

    # Billing contact fields (optional - if not provided, use student's info)
    use_student_as_contact = serializers.BooleanField(default=False)
    billing_contact = BillingContactInputSerializer(required=False)

    def validate_email(self, value):
        """Check if email already exists; name a removed holder (MAP-220)."""
        value = super().validate_email(value)
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError(
                removed_account_message(value) or "A user with this email already exists"
            )
        return value

    def validate_assigned_teachers(self, value):
        """Validate teacher IDs exist and are active"""
        if value:
            teachers = User.objects.filter(
                id__in=value,
                user_type='teacher',
                is_active=True
            )
            if teachers.count() != len(value):
                raise serializers.ValidationError("One or more teacher IDs are invalid")
        return value

    def create(self, validated_data):
        """Create student and billing contact atomically"""
        from django.db import transaction

        # Extract nested data
        assigned_teacher_ids = validated_data.pop('assigned_teachers', [])
        use_student_as_contact = validated_data.pop('use_student_as_contact', False)
        billing_contact_data = validated_data.pop('billing_contact', None)

        # Get school from request context
        request = self.context.get('request')
        if not request or not hasattr(request.user, 'school'):
            raise serializers.ValidationError({
                'school': 'Unable to determine school from request'
            })
        school = request.user.school

        with transaction.atomic():
            # Create student user
            student = User.objects.create_user(
                email=validated_data['email'],
                first_name=validated_data['first_name'],
                last_name=validated_data['last_name'],
                phone_number=validated_data.get('phone_number', ''),
                user_type='student',
                school=school,  # Set school from request user
                is_approved=True  # Management-created students are auto-approved
            )

            # Assign teachers if provided
            if assigned_teacher_ids:
                student.assigned_teachers.set(assigned_teacher_ids)

            # Create billing contact
            if use_student_as_contact:
                # When using student as contact, require complete address info
                if not billing_contact_data:
                    raise serializers.ValidationError({
                        'billing_contact': 'Complete billing address is required when student is their own contact'
                    })
                # Use student info but with provided address
                BillableContact.objects.create(
                    student=student,
                    school=school,  # Set school
                    contact_type='self',
                    first_name=student.first_name,
                    last_name=student.last_name,
                    email=student.email,
                    phone=billing_contact_data['phone'],
                    street_address=billing_contact_data['street_address'],
                    city=billing_contact_data['city'],
                    province=billing_contact_data['province'],
                    postal_code=billing_contact_data['postal_code'],
                    is_primary=True
                )
            else:
                # Use provided billing contact (required)
                if not billing_contact_data:
                    raise serializers.ValidationError({
                        'billing_contact': 'Billing contact information is required'
                    })
                # Create directly - serializer validation already ensures all fields present
                BillableContact.objects.create(
                    student=student,
                    school=school,  # Set school
                    contact_type=billing_contact_data.get('contact_type', 'parent'),
                    first_name=billing_contact_data['first_name'],
                    last_name=billing_contact_data['last_name'],
                    email=billing_contact_data['email'],
                    phone=billing_contact_data['phone'],
                    street_address=billing_contact_data['street_address'],
                    city=billing_contact_data['city'],
                    province=billing_contact_data['province'],
                    postal_code=billing_contact_data['postal_code'],
                    is_primary=True
                )

        return student
