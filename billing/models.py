from decimal import Decimal
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator
from simple_history.models import HistoricalRecords

class UserManager(BaseUserManager):
    
    def create_user(self, email, password=None, **extra_fields):
        """Create and return a regular user with an email and password"""
        if not email:
            raise ValueError('The Email field must be set')
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user
    
    def create_superuser(self, email, password=None, **extra_fields):
        """Create and return a superuser with an email and password"""
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('user_type', 'management')
        extra_fields.setdefault('is_approved', True)
        
        if extra_fields.get('is_staff') is not True:
            raise ValueError('Superuser must have is_staff=True.')
        if extra_fields.get('is_superuser') is not True:
            raise ValueError('Superuser must have is_superuser=True.')
        
        return self.create_user(email, password, **extra_fields)

    def billable_students(self, school):
        """Students who are billed and counted (MAP-302): not removed
        (``is_active``) and enrolment ``status`` active. Every billing-purpose
        query uses this; identity lookups and the Students list do not. Works
        on related managers too (``teacher.assigned_students``)."""
        return self.filter(
            user_type='student', is_active=True, status='active', school=school,
        )


class School(models.Model): 
    # 1. Basic Info
    name = models.CharField(max_length=150)
    # A subdomain is the 'maplekey' in 'maplekey.yourapp.com'
    subdomain = models.SlugField(max_length=150, unique=True, help_text="Used for the URL")
    # For images, we use ImageField (requires 'Pillow' library)
    logo = models.ImageField(upload_to='school_logos/', null=True, blank=True)
    primary_color = models.CharField(max_length=7, default="#000000", help_text="Hex color code")

    # 2. Canadian Tax (Use Decimal for currency/tax, never Integer)
    # max_digits=5, decimal_places=2 allows up to 999.99
    hst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=13.00)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=5.00)
    pst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    tax_number = models.CharField(max_length=50, blank=True)

    # 3. Billing & Policy
    billing_cycle_day = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text="Day of the month (1-31)"
    )

    # Per-school Helcim credentials (multi-school). Blank → fall back to the
    # HELCIM_* environment settings, which serve the first/default school.
    helcim_api_token = models.CharField(
        max_length=255, blank=True,
        help_text="Helcim API token for this school. Blank = use HELCIM_API_TOKEN env setting.",
    )
    helcim_terminal_id = models.CharField(
        max_length=50, blank=True,
        help_text="Helcim terminal ID. Blank = use HELCIM_TERMINAL_ID env setting.",
    )
    helcim_subdomain = models.CharField(
        max_length=100, blank=True,
        help_text="Helcim account subdomain for hosted payment URLs. Blank = use HELCIM_SUBDOMAIN env setting.",
    )
    helcim_webhook_secret = models.CharField(
        max_length=255, blank=True,
        help_text="Base64 webhook verifier token. Blank = use HELCIM_WEBHOOK_SECRET env setting.",
    )
    helcim_last_synced_at = models.DateTimeField(
        null=True, blank=True,
        help_text=(
            "sync_helcim_payments checkpoint (MAP-154): the newest Helcim "
            "dateCreated reconciled for this school. Null = never synced; the "
            "first run looks back 30 days."
        ),
    )
    helcim_ach_last_synced_at = models.DateTimeField(
        null=True, blank=True,
        help_text=(
            "sync_helcim_ach checkpoint (MAP-217), separate from the card one: "
            "the Helcim dateCreated every bank transaction up to which is "
            "settled in the app. Held at the oldest transaction still awaiting "
            "the bank. Null = never synced; the first run looks back 30 days."
        ),
    )
    payment_terms_days = models.PositiveIntegerField(default=7)
    cancellation_notice_hours = models.PositiveIntegerField(default=24)

    # 4. Contact Info
    email = models.EmailField(unique=True)
    phone_number = models.CharField(max_length=20, blank=True)
    street_address = models.CharField(max_length=255)
    city = models.CharField(max_length=100)
    province = models.CharField(max_length=2, default='ON')
    postal_code = models.CharField(max_length=7)

    # 5. Status & Timestamps
    is_active = models.BooleanField(default=True)
    # auto_now_add sets time ONLY when created. auto_now updates every time you save.
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Audit logging
    history = HistoricalRecords()

# labels this model using "name"
    def __str__(self):
        return self.name

class SchoolSettings(models.Model):
    # link to school model name
    school = models.OneToOneField(School, on_delete=models.CASCADE, related_name='settings')
    # rates
    online_teacher_rate = models.DecimalField(max_digits=6, decimal_places=2, default=45.00)
    online_student_rate = models.DecimalField(max_digits=6, decimal_places=2, default=60.00)
    inperson_student_rate = models.DecimalField(max_digits=6, decimal_places=2, default=100.00)
    # Deprecated field
    invoice_recipient_email = models.EmailField(blank=True, null=True, help_text="DEPRECATED")

    # Payment terms for Helcim CSV export
    payment_terms = models.CharField(max_length=50, default="Due in 15 days", help_text="Default payment terms for student invoices")
    management_notification_email = models.EmailField(blank=True, help_text="Email for management notifications (future use)")
    # Where parents' replies to an invoice email go (MAP-222). Blank = no
    # Reply-To header, so replies reach settings.INVOICE_EMAIL_ADDRESS.
    invoice_reply_to_email = models.EmailField(
        blank=True,
        help_text="Reply-To for parent invoice emails; blank = replies go to the sending address",
    )

    # Waived-cancellation policy (MAP-101): cap free (waived) cancellations per
    # period; past the cap a teacher's "waived" is recorded as forfeited
    # (student charged). Disabled until management turns it on in Settings.
    WAIVE_PERIOD_TYPES = [
        ('rolling', 'Rolling window (last N months)'),
        ('fixed', 'Fixed dates'),
    ]
    waive_limit_enabled = models.BooleanField(
        default=False,
        help_text="Enforce the waived-cancellation limit",
    )
    waive_limit = models.PositiveIntegerField(
        default=3,
        help_text="Waived cancellations allowed per period",
    )
    waive_period_type = models.CharField(
        max_length=10, choices=WAIVE_PERIOD_TYPES, default='rolling'
    )
    waive_period_months = models.PositiveIntegerField(
        default=4,
        help_text="Rolling window length in months (rolling type)",
    )
    waive_period_start = models.DateField(
        null=True, blank=True,
        help_text="Fixed period start (fixed type)",
    )
    waive_period_end = models.DateField(
        null=True, blank=True,
        help_text="Fixed period end (fixed type)",
    )
    waive_period_recurring = models.BooleanField(
        default=True,
        help_text="Fixed period repeats every year (month/day match)",
    )
    # MAP-327: second fixed window (semester 2). A date is judged against the
    # first pair that contains it; a date in neither pair has no limit.
    waive_period_2_start = models.DateField(
        null=True, blank=True,
        help_text="Second fixed period start (fixed type)",
    )
    waive_period_2_end = models.DateField(
        null=True, blank=True,
        help_text="Second fixed period end (fixed type)",
    )

    # tracking
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True, related_name='school_settings_updates')

    # Audit logging
    history = HistoricalRecords()

    @classmethod
    def get_settings_for_school(cls, school):
        """Get existing settings or create them with defaults"""
        settings, created = cls.objects.get_or_create(school=school)
        return settings
    def __str__(self):
        return f"Settings for {self.school.name}"



class User(AbstractUser):
    USER_TYPES = [
        ('management', 'Management'),
        ('teacher', 'Teacher'), 
        ('student', 'Student'),
    ]
    # Canadian province/territory codes for the structured address (MAP-259).
    PROVINCES = [
        ('AB', 'Alberta'),
        ('BC', 'British Columbia'),
        ('MB', 'Manitoba'),
        ('NB', 'New Brunswick'),
        ('NL', 'Newfoundland and Labrador'),
        ('NS', 'Nova Scotia'),
        ('NT', 'Northwest Territories'),
        ('NU', 'Nunavut'),
        ('ON', 'Ontario'),
        ('PE', 'Prince Edward Island'),
        ('QC', 'Quebec'),
        ('SK', 'Saskatchewan'),
        ('YT', 'Yukon'),
    ]

    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name='users',
        help_text="School this user belongs to"
    )

    # Core fields
    user_type = models.CharField(max_length=20, choices=USER_TYPES)
    email = models.EmailField(unique=True)
    phone_number = models.CharField(max_length=15, blank=True)
    address = models.TextField(blank=True)
    # Structured address (MAP-259): names and lengths as School /
    # BillableContact. Blank = not entered; there is no default province.
    # postal_code is stored normalized (A1A 1A1) by the teacher serializer.
    street_address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    province = models.CharField(max_length=2, choices=PROVINCES, blank=True)
    postal_code = models.CharField(max_length=7, blank=True)

    # Remove the username field since we're using email
    username = None

    # Enrolment status (MAP-302). Students only; other user types keep the
    # default and never read or write it.
    STUDENT_STATUSES = [
        ('active', 'Active'),
        ('inactive', 'Inactive'),
        ('waitlist', 'Waitlist'),
        ('summer_break', 'Summer break'),
    ]
    status = models.CharField(
        max_length=20, choices=STUDENT_STATUSES, default='active',
        help_text=(
            "Enrolment status (students only). Only 'active' students are billed "
            "and counted. Changing it does not touch schedules or batches already "
            "generated. Soft delete stays is_active."
        ),
    )
    # Student Billing switch (MAP-399). Students only. Off = the office bills
    # the family by hand: no draft, no send, no wallet rows at approval.
    # db_default: an image from before migration 0092 can still create and
    # save users, here and in the history table (MAP-453).
    student_billing_enabled = models.BooleanField(
        default=False,
        db_default=False,
        help_text=(
            "Student Billing on/off (students only). Off: Generate Drafts, "
            "Send All and approval-time wallet charges skip this student."
        ),
    )

    # Status fields
    is_approved = models.BooleanField(default=False, help_text="Management approval for teachers/students")
    is_active = models.BooleanField(default=True, help_text="Soft delete flag - False means user is deleted")
    oauth_provider = models.CharField(max_length=50, blank=True)  # 'google', etc.
    oauth_id = models.CharField(max_length=100, blank=True)
    
    # Teacher-specific fields
    bio = models.TextField(blank=True)
    hourly_rate = models.DecimalField(max_digits=6, decimal_places=2, default=50.00)
    # Per-teacher online rate (MAP-163). None = use SchoolSettings.online_teacher_rate; 0 is a real rate.
    online_hourly_rate = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0'))],
    )

    # Student-specific fields
    assigned_teachers = models.ManyToManyField(
        'self',
        symmetrical=False,
        related_name='assigned_students',
        limit_choices_to={'user_type': 'teacher'},
        blank=True
    )
    # Stamped on password reset and on management deactivation (MAP-141).
    # Access tokens issued before it are rejected by
    # custom_auth.authentication.JWTAuthentication; refresh tokens are
    # blacklisted at the same moment.
    password_changed_at = models.DateTimeField(null=True, blank=True)
    # Override to use email as username
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['first_name', 'last_name', 'user_type']

    # Use our custom manager
    objects = UserManager()

    # Audit logging
    history = HistoricalRecords()

    def save(self, *args, **kwargs):
        # Auto-approve management users
        if self.user_type == 'management':
            self.is_approved = True
        
        super().save(*args, **kwargs)
    
    def get_full_name(self):
        return f"{self.first_name} {self.last_name}".strip() or self.email
    
    def __str__(self):
        return f"{self.get_full_name()} ({self.get_user_type_display()})"


class BillableContact(models.Model):
    """Billable contact for student invoices - supports multiple"""
    CONTACT_TYPES = [
        ('parent', 'Parent'),
        ('guardian', 'Guardian'),
        ('self', 'Self'),
        ('other', 'Other'),
    ]
    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name='billable_contacts',
        help_text="School this billable contact belongs to"
    )

    # Relationships
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='billable_contacts',
        limit_choices_to={'user_type': 'student'}
    )

    # Contact type
    contact_type = models.CharField(max_length=20, choices=CONTACT_TYPES, default='parent')

    # Contact information
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone = models.CharField(max_length=15)

    # Full address for billing (Canadian format)
    street_address = models.CharField(max_length=255)
    city = models.CharField(max_length=100)
    province = models.CharField(max_length=2, help_text="Province code (e.g., ON, BC, QC)")
    postal_code = models.CharField(max_length=10, help_text="Postal code (e.g., M5H 2N2)")

    # Primary contact flag (used for invoicing)
    is_primary = models.BooleanField(
        default=False,
        help_text="Primary contact receives invoices"
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Helcim integration — set on first invoice send; never changed (PCI-safe: no card data)
    helcim_customer_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Helcim customer ID — set on first invoice send, never changed. PCI-safe: no card data.",
    )

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['-is_primary', '-created_at']
        verbose_name = 'Billable Contact'
        verbose_name_plural = 'Billable Contacts'

    def save(self, *args, **kwargs):
        """Ensure exactly one primary contact per student"""
        if self.is_primary:
            # Unset any other primary contacts for this student
            BillableContact.objects.filter(
                student=self.student,
                is_primary=True
            ).exclude(pk=self.pk).update(is_primary=False)
        super().save(*args, **kwargs)

    def get_full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    def __str__(self):
        primary_label = " (Primary)" if self.is_primary else ""
        return f"{self.get_full_name()} - {self.get_contact_type_display()}{primary_label}"

class Lesson(models.Model):
    LESSON_STATUS = [
        ('requested', 'Requested'),
        ('confirmed', 'Confirmed'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
        ('trial', 'Trial'),
        ('forfeited', 'Forfeited'),
        ('waived', 'Waived'),
        # MAP-271: teacher cancelled — student not charged, no waive used, teacher not paid
        ('teacher_cancelled', 'Teacher cancelled'),
        # MAP-272: referral promotion — trial semantics (student $0, teacher paid)
        ('promo', 'Promo lesson'),
    ]

    LESSON_TYPES = [
        ('in_person', 'In Person'),
        ('online', 'Online'),
    ]
    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name='lessons',
        help_text="School this lesson belongs to"
    )

    # Updated foreign keys to use User
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, related_name='lessons_teaching',
                               limit_choices_to={'user_type': 'teacher'})
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name='lessons_taking',
                               limit_choices_to={'user_type': 'student'})

    # Lesson details
    lesson_type = models.CharField(max_length=20, choices=LESSON_TYPES, default='in_person')
    is_trial = models.BooleanField(default=False, help_text="Trial lesson - student not charged, teacher still paid")
    teacher_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, validators=[MinValueValidator(Decimal('0'))], help_text="Rate paid to teacher for this lesson")
    student_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, validators=[MinValueValidator(Decimal('0'))], help_text="Rate billed to student for this lesson")
    scheduled_date = models.DateTimeField(null=True, blank=True)
    completed_date = models.DateTimeField(null=True, blank=True)
    duration = models.DecimalField(max_digits=6, decimal_places=2, default=1.0)
    status = models.CharField(max_length=20, choices=LESSON_STATUS, default='requested')

    # Cancellation tracking
    cancellation_reason = models.TextField(
        blank=True,
        help_text="Optional reason for cancellation"
    )

    # Link to recurring schedule (if this lesson came from one)
    recurring_schedule = models.ForeignKey(
        'RecurringLessonsSchedule',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='generated_lessons',
        help_text="The recurring schedule that generated this lesson"
    )

    # Notes
    teacher_notes = models.TextField(blank=True)
    student_notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Audit logging
    history = HistoricalRecords()
    
    def total_cost(self):
        """Calculate total cost using teacher_rate (for teacher invoices)"""
        from decimal import Decimal
        # Use teacher_rate for dual-rate system
        rate = Decimal(str(self.teacher_rate)) if not isinstance(self.teacher_rate, Decimal) else self.teacher_rate
        duration = Decimal(str(self.duration)) if not isinstance(self.duration, Decimal) else self.duration
        # CRITICAL: Return Decimal for money precision, not float
        return rate * duration

    def student_cost(self):
        """Calculate total cost using student_rate (for student invoices)"""
        from decimal import Decimal
        # Use student_rate for dual-rate system
        rate = Decimal(str(self.student_rate)) if not isinstance(self.student_rate, Decimal) else self.student_rate
        duration = Decimal(str(self.duration)) if not isinstance(self.duration, Decimal) else self.duration
        # CRITICAL: Return Decimal for money precision, not float
        return rate * duration
    

    @staticmethod
    def student_has_completed_lesson(student):
        """
        Check if student has completed any lessons.
        Used to determine if lesson should be default or trial.

        Args:
            student: User instance with user_type='student'

        Returns:
            bool: True if student has at least one completed lesson, False otherwise
        """
        return Lesson.objects.filter(
            student=student,
            status='completed'
        ).exists()
    
    def save(self, *args, **kwargs):
        from decimal import Decimal

        # Auto detect if trial lesson/first time students
        # only run if lesson is being created for a student for the first time
        if not self.pk and not hasattr(self, '_skip_trial_auto_detection'):
            if not self.student_has_completed_lesson(self.student):
                # If is_trial is still the default False and student has no completed lessons,
                # only auto-detect if the field wasn't explicitly set in object creation
                # We check if _is_trial_explicitly_set was set by views.py
                if not hasattr(self, '_is_trial_explicitly_set'):
                    self.is_trial = True


        # Rate locking: rates are resolved once, at creation, and never re-derived (MAP-182).
        if self.pk is None and (self.teacher_rate is None or self.student_rate is None):
            from billing.services.rates import resolve_rates
            self.teacher_rate, self.student_rate = resolve_rates(
                self.teacher.school, self.teacher, self.lesson_type
            )

        # Trial lesson: student pays $0, teacher still paid.
        if self.is_trial and self.student_rate != Decimal('0.00'):
            self.student_rate = Decimal('0.00')

        super().save(*args, **kwargs)
    
    def __str__(self):
        trial_indicator = " [TRIAL]" if self.is_trial else ""
        return f"{self.student.get_full_name()} - {self.teacher.get_full_name()} - {self.scheduled_date}{trial_indicator}"
    
class RecurringLessonsSchedule(models.Model):
    """Recurring lesson schedule for teacher-student pairs — weekly or every 2 weeks (MAP-208)"""
    DAYS_OF_WEEK = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]
    INTERVAL_CHOICES = [
        (1, 'Weekly'),
        (2, 'Every 2 weeks'),
    ]

    # Relationships
    teacher = models.ForeignKey(User,on_delete=models.CASCADE, related_name='teaching_schedules', limit_choices_to={'user_type':'teacher'})
    student = models.ForeignKey(User,on_delete=models.CASCADE, related_name='student_schedules', limit_choices_to={'user_type':'student'})
    school = models.ForeignKey('School',on_delete=models.PROTECT, related_name='recurring_lesson_schedules')

    # Schedule Details
    day_of_week = models.IntegerField(choices=DAYS_OF_WEEK)
    interval_weeks = models.PositiveSmallIntegerField(
        choices=INTERVAL_CHOICES, default=1,
        help_text="1 = every week, 2 = every other week, counted from start_date",
    )
    start_time = models.TimeField(help_text="Lesson start time (eg. 15:00)")
    duration = models.DecimalField(max_digits=4, decimal_places=2, default=1.0, help_text="Duration in hours")

    # Lesson Type
    lesson_type = models.CharField(max_length=20, choices=Lesson.LESSON_TYPES, default='in_person')

    #Rates (locked at schedule creation like the lesson)
    teacher_rate = models.DecimalField(max_digits=6, decimal_places=2)
    student_rate = models.DecimalField(max_digits=6, decimal_places=2)

    # Active Status
    is_active = models.BooleanField(default=True, help_text="Set to False to pause/end this recurring schedule")
    start_date = models.DateField(help_text="When this recurring schedule begins")
    end_date = models.DateField(null=True, blank=True, help_text="Optional end date to track")

    # Planned-leave pause window (D-01)
    pause_start = models.DateField(
        null=True, blank=True,
        help_text="Start of planned leave window (inclusive). Set alongside pause_end for a bounded pause, or alone for an open-ended pause."
    )
    pause_end = models.DateField(
        null=True, blank=True,
        help_text="End of planned leave window (inclusive). Null means pause extends indefinitely from pause_start."
    )

    # Tracking
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_schedules' )

    # audit logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['day_of_week', 'start_time']
        verbose_name = 'Recurring Lesson Schedule'
        verbose_name_plural = 'Recurring Lesson Schedules'
        # prevent duplicate schedules
        unique_together = ['teacher', 'student', 'day_of_week', 'start_time']

    def save(self, *args, **kwargs):
        """auto-set rates and school if not provided"""
        #autoset school from teacher
        if not self.school_id and self.teacher:
            self.school = self.teacher.school
        # autoset rates if not provided (rate locking)
        if self.teacher_rate is None or self.student_rate is None:
            from billing.services.rates import resolve_rates
            self.teacher_rate, self.student_rate = resolve_rates(
                self.school, self.teacher, self.lesson_type
            )

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.teacher.get_full_name()} → {self.student.get_full_name()} | {self.get_day_of_week_display()} {self.start_time}"
    
    def generate_lessons_for_month(self, year, month):
        """
        Calculate which dates this schedule would occur in given month.
        Return list of date objects(does NOT create the lesson records).
        Example: "every monday", returns all mondays in that month;
        "every 2 weeks on monday" returns the mondays a whole multiple of
        2 weeks after start_date — the cadence anchor. It does not reset at
        a month boundary and a pause window does not shift it (MAP-208).
        """
        import calendar 
        from datetime import date, timedelta

        if not self.is_active:
            return []
        #get all days in month
        num_days = calendar.monthrange(year, month)[1]
        month_start = date(year, month, 1)
        month_end = date(year, month, num_days)

        # Jump directly to first occurrence of day_of_week in this month
        # weekday() returns 0=Monday...6=Sunday, same as DAYS_OF_WEEK
        days_until_target = (self.day_of_week - month_start.weekday()) % 7
        first_occurrence = month_start + timedelta(days=days_until_target)

        lesson_dates = []
        current_date = first_occurrence

        while current_date <= month_end:
            if current_date >= self.start_date:
                # Cadence is anchored to start_date (MAP-208): keep only dates a
                # whole multiple of interval_weeks weeks after it. The 7-day step
                # below is unchanged — the filter, not the step, carries the interval.
                weeks_from_start = (current_date - self.start_date).days // 7
                on_cadence = weeks_from_start % self.interval_weeks == 0
                if on_cadence and (self.end_date is None or current_date <= self.end_date):
                    # Exclude dates inside the pause window (inclusive both ends;
                    # open-ended when pause_end is None)
                    in_pause = (
                        self.pause_start is not None
                        and current_date >= self.pause_start
                        and (self.pause_end is None or current_date <= self.pause_end)
                    )
                    if not in_pause:
                        lesson_dates.append(current_date)
            current_date += timedelta(days=7)

        return lesson_dates

class Invoice(models.Model):
    INVOICE_TYPES = [
        ('teacher_payment', 'Teacher Payment'),  # School pays teacher
        ('student_billing', 'Student Billing'),  # Student pays school
    ]

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
        ('rejected', 'Rejected'),
        ('overdue', 'Overdue')
    ]

    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name='invoices',
        help_text="School this invoice belongs to"
    )

    # Core fields
    invoice_number = models.CharField(max_length=50, unique=True, blank=True, null=True)
    invoice_type = models.CharField(max_length=20, choices=INVOICE_TYPES)
    lessons = models.ManyToManyField(Lesson)

    # User relationships (either teacher OR student, not both)
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True,
                               related_name='teacher_invoices', limit_choices_to={'user_type': 'teacher'})
    student = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True,
                               related_name='student_invoices', limit_choices_to={'user_type': 'student'})

    # Invoice details
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    payment_balance = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    due_date = models.DateTimeField(null=True, blank=True)  # Made optional to allow migration
    
    # Tracking
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, 
                                  related_name='invoices_created')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='invoices_approved',
                                   limit_choices_to={'user_type': 'management'})
    approved_at = models.DateTimeField(null=True, blank=True)

    # Rejection tracking
    rejected_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='invoices_rejected',
                                   limit_choices_to={'user_type': 'management'})
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, help_text="Reason for rejection (visible to teacher)")

    # Management editing tracking
    notes = models.TextField(blank=True, help_text="Management notes about this invoice")
    last_edited_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='invoices_edited',
                                      limit_choices_to={'user_type': 'management'})
    last_edited_at = models.DateTimeField(null=True, blank=True)

    # Phase 21 payroll tracking (D-08)
    date_paid = models.DateField(null=True, blank=True)
    reference_number = models.CharField(max_length=100, null=True, blank=True)

    # Audit logging
    history = HistoricalRecords()

    def calculate_payment_balance(self):
        from decimal import Decimal
        total = Decimal('0.00')

        for lesson in self.lessons.all():
            # Use appropriate rate based on invoice type
            if self.invoice_type == 'teacher_payment':
                # Teachers are paid their teacher_rate
                rate = lesson.teacher_rate
            else:  # student_billing
                # Students are billed the student_rate
                rate = lesson.student_rate

            # Calculate cost for this lesson
            duration = Decimal(str(lesson.duration))
            total += rate * duration

        return total

    def generate_invoice_number(self):
        """Generate unique invoice number: INV-YYYY-MM-NNNN"""
        import hashlib
        from datetime import datetime
        from django.db import connection
        today = datetime.now()
        prefix = f"INV-{today.strftime('%Y')}-{today.strftime('%m')}"

        with transaction.atomic():
            # Advisory lock by prefix — serializes concurrent callers even when
            # no rows exist yet (select_for_update cannot lock non-existent rows).
            lock_id = int(hashlib.sha256(prefix.encode()).hexdigest()[:15], 16) % (2 ** 63)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])

            last_invoice = Invoice.objects.filter(
                invoice_number__startswith=prefix
            ).order_by('-id').first()  # order by id (monotonic) to avoid lexicographic sort on CharField (WR-03)

            if last_invoice and last_invoice.invoice_number:
                try:
                    last_seq = int(last_invoice.invoice_number.split('-')[-1])
                    new_seq = last_seq + 1
                except (ValueError, IndexError):
                    new_seq = 1
            else:
                new_seq = 1

            return f"{prefix}-{new_seq:04d}"

    def save(self, *args, **kwargs):
        # Ensure only one of teacher or student is set
        if self.invoice_type == 'teacher_payment' and self.student:
            self.student = None
        elif self.invoice_type == 'student_billing' and self.teacher:
            self.teacher = None

        # Totals are never recomputed here — billing.services.invoice_totals.recalculate
        # is the only writer of total_amount / payment_balance (MAP-183).
        if not self.invoice_number:
            # Outer atomic ensures the select_for_update() lock inside
            # generate_invoice_number() is held until super().save() inserts
            # the row — inner atomic() becomes a savepoint, lock held by outer.
            with transaction.atomic():
                self.invoice_number = self.generate_invoice_number()
                super().save(*args, **kwargs)
        else:
            super().save(*args, **kwargs)
    
    def __str__(self):
        if self.invoice_type == 'teacher_payment':
            return f"Payment to {self.teacher.get_full_name()} - {self.payment_balance}"
        else:
            return f"Bill for {self.student.get_full_name()} - {self.payment_balance}"


class MonthlyInvoiceBatch(models.Model):
    """
    Temporary container for invoices to live before management approval.
    Represents teacher monthly invoice submission.
    """

    BATCH_STATUS = [
        ('draft', 'Draft'),  # Teacher hasn't submitted yet
        ('submitted', 'Submitted'),  # Waiting for management review
        ('approved', 'Approved'),  # Management approved, Lesson records created
        ('rejected', 'Rejected'),  # Management rejected
    ]

    PAYMENT_METHODS = [
        ('e-transfer', 'E-Transfer'),
        ('cheque', 'Cheque'),
        ('direct_deposit', 'Direct Deposit'),
    ]

    # ID
    batch_number = models.CharField(max_length=50, unique=True, blank=True)

    # relationships
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invoice_batches', limit_choices_to={'user_type': 'teacher'})
    school = models.ForeignKey('School', on_delete=models.PROTECT, related_name='invoice_batches' )

    # time period
    month = models.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(12)])
    year = models.IntegerField(validators=[MinValueValidator(2020)])
    
    # Status
    status = models.CharField(max_length=20, choices=BATCH_STATUS, default='draft')

    # Submission tracking
    submitted_at = models.DateTimeField(null=True, blank=True)

    # approval/rejection
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_batches', limit_choices_to={'user_type':'management'})
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)

    # linked invoice — one payroll invoice per batch, enforced by the database (MAP-183)
    invoice = models.OneToOneField(
        Invoice,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='source_batch',
        help_text='The teacher payment invoice created from this batch'
    )

    # payment tracking
    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHODS,
        blank=True,
        null=True,
        help_text="Payment method used for this batch"
    )
    payment_date = models.DateField(
        blank=True,
        null=True,
        help_text="Date when payment was processed"
    )

    # MAP-103: month-end archiving. Archived batches disappear from the
    # Payroll working lists but keep every record (lesson items, rejection
    # snapshots, history) — nothing is deleted.
    archived_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this batch was archived off the Payroll lists. Null = active.",
    )

    # tracking
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Audit Logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['-year', 'month', 'created_at']
        verbose_name = 'Monthly Invoice Batch'
        verbose_name_plural = 'Monthly Invoice Batches'
        # one batch per teacher per month
        unique_together = ['teacher', 'month', 'year']

    def generate_batch_number(self):
        """Generate unique batch number: BATCH-YYYY-MM-TEACHER_ID-NNNN"""
        if not self.batch_number:
            
            prefix = f"BATCH-{self.year}-{self.month:02d}-T{self.teacher.id}"
            # find the "last one in db"
            # find all batches starting with that prefix
            # sort them by number, "-" means descending, newest first
            # give me only the top one, most recent
            last_batch = MonthlyInvoiceBatch.objects.filter(
                batch_number__startswith=prefix
            ).order_by('-batch_number').first()
            if last_batch:
                try:
                    last_seq = int(last_batch.batch_number.split('-')[-1])
                    new_seq = last_seq + 1
                except (ValueError, IndexError):
                    new_seq = 1
            else:
                new_seq = 1
            self.batch_number = f"{prefix}-{new_seq:04d}"

    def save(self, *args, **kwargs):
        # auto gen batch number
        self.generate_batch_number()

        # autoset school from teacher
        if not self.school_id and self.teacher:
            self.school = self.teacher.school
        # set submitted_at timestampe when status changes to submitted
        if self.status == 'submitted' and not self.submitted_at:
            self.submitted_at = timezone.now()
        
        # set reviewed_at when status changes to approved/rejected
        if self.status in ['approved', 'rejected'] and not self.reviewed_at:
            self.reviewed_at = timezone.now()
        
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.batch_number} - {self.teacher.get_full_name()} - {self.year}-{self.month:02d} ({self.get_status_display()})"
    
    def get_scheduled_lessons_data(self):
        """
        Generate list of expected lessons for this month based on teacher's RecurringLessonsSchedule records.
        Returns list of dicts - no actual lesson objects
        """

        schedules = self.teacher.teaching_schedules.filter(
            is_active=True,
            school=self.school,
            student__in=User.objects.billable_students(self.school),
        )

        from datetime import date as _date
        today = _date.today()
        lessons_data = []

        for schedule in schedules:
            # get dates this sched occurs in this month
            dates = schedule.generate_lessons_for_month(self.year, self.month)

            for lesson_date in dates:
                # Future-dated lessons default to 'confirmed'; past/today default to 'completed'.
                # Both are treated as billable at approval — the distinction is for teacher UX only.
                default_status = 'confirmed' if lesson_date > today else 'completed'
                lessons_data.append({
                    'recurring_schedule': schedule,
                    'scheduled_date': lesson_date,
                    'start_time': schedule.start_time,
                    'student': schedule.student,
                    'teacher': schedule.teacher,
                    'duration': schedule.duration,
                    'lesson_type': schedule.lesson_type,
                    'teacher_rate': schedule.teacher_rate,
                    'student_rate': schedule.student_rate,
                    'status': default_status,
                    'cancellation_reason': '',})
        return lessons_data

class BatchLessonItem(models.Model):
    """
    Individual lesson within a MonthlyInvoiceBatch. 
    Stores lesson data before management approval.
    Gets deleted after Lesson records are created on management approval
    """
    # parent batch
    batch = models.ForeignKey(MonthlyInvoiceBatch, on_delete=models.CASCADE, related_name='lesson_items')

    # lesson details (duplicates the Lesson model fields)
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+', limit_choices_to={'user_type':'student'})
    scheduled_date = models.DateField()
    start_time = models.TimeField()
    # MAP-263: the slot this item held before its first reschedule. Set once,
    # on the first move that changes the date or time, and cleared by a move
    # back to that slot; null = never moved (or back where it started).
    # Schedule re-sync matches a moved item by this slot, not its new date.
    original_scheduled_date = models.DateField(null=True, blank=True)
    original_start_time = models.TimeField(null=True, blank=True)
    # Decimal default: a float default made calculate_teacher_payment() raise
    # TypeError on an unsaved instance (P0 audit 2026-09-09).
    duration = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('1.00'))
    lesson_type = models.CharField(max_length=20, choices=Lesson.LESSON_TYPES)

    # Rates (locked from recurring schedule or derived by the server — MAP-179)
    teacher_rate = models.DecimalField(max_digits=6, decimal_places=2, validators=[MinValueValidator(Decimal('0'))])
    student_rate = models.DecimalField(max_digits=6, decimal_places=2, validators=[MinValueValidator(Decimal('0'))])

    # status (teacher marks this)
    status = models.CharField(max_length=20, choices=Lesson.LESSON_STATUS, default='completed')
    cancellation_reason = models.TextField(blank=True)

    # MAP-400: management left this lesson off the family's invoice (Skip). The
    # row is 'cancelled' with a reason, and the teacher cannot change it.
    # db_default: an image from before migration 0093 can still insert rows.
    billing_excluded = models.BooleanField(
        default=False,
        db_default=False,
        help_text="True when management left this lesson off the family's invoice. Locked for the teacher.",
    )

    # Notes
    teacher_notes = models.TextField(blank=True)
    admin_notes = models.TextField(blank=True, default='')

    # link to recurring sched (if from schedule)
    recurring_schedule = models.ForeignKey(
        RecurringLessonsSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )

    # One-off lesson flag
    is_one_off = models.BooleanField(
        default=False,
        help_text="True if teacher added this manually (not from recurring schedule)"
    )

    # MAP-401: the price management set for this one lesson on the family
    # page. Empty = the standard price, student_rate × duration; 0.00 = no
    # charge. Teacher pay never reads it. Written only by
    # services/lesson_rows.py (Add lesson).
    price_override = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0'))],
        help_text="Price management set for this lesson. Empty = student rate × duration.",
    )

    # Created lesson (after approval)
    created_lesson = models.ForeignKey(
        Lesson,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        help_text="Actual Lesson record created when batch was approved"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['scheduled_date', 'start_time']
        verbose_name = 'Batch Lesson Item'
        verbose_name_plural = 'Batch Lesson Items'

    def __str__(self):
        return f"{self.batch.batch_number} | {self.scheduled_date} | {self.student.get_full_name()}"

    def calculate_teacher_payment(self):
        """Calculate what teacher gets paid for this lesson.
        Returns $0.00 for cancelled, waived (D-06 Phase 20) and teacher_cancelled
        (MAP-271) lessons."""
        from decimal import Decimal

        if self.status in ('cancelled', 'waived', 'teacher_cancelled'):
            return Decimal('0.00')

        # Trial and promo lessons: teacher is paid at their normal rate (student is not charged)
        return self.teacher_rate * self.duration

    def calculate_student_charge(self):
        """Calculate what student is billed for this lesson"""
        from decimal import Decimal

        # Cancelled, trial, waived, teacher_cancelled or promo: student not charged
        # forfeited: student IS charged (credit consumed by Phase 20 reconciliation)
        if self.status in ('cancelled', 'trial', 'waived', 'teacher_cancelled', 'promo'):
            return Decimal('0.00')

        # MAP-401: a price management set replaces rate × duration.
        if self.price_override is not None:
            return self.price_override

        return self.student_rate * self.duration

    def save(self, *args, **kwargs):
        # Auto-set trial only if student has zero Lesson records AND zero BatchLessonItems
        if self._state.adding:
            prior_lesson_count = Lesson.objects.filter(student=self.student).count()
            prior_batch_count = BatchLessonItem.objects.filter(student=self.student).count()
            if prior_lesson_count == 0 and prior_batch_count == 0:
                self.status = 'trial'
        super().save(*args, **kwargs)


class BatchRejectionSnapshot(models.Model):
    """Frozen copy of a batch's line items at the moment management rejected it.

    Rejection flips the batch back to 'draft' so the teacher can edit and
    resubmit — the live batch keeps evolving (including schedule re-sync).
    This snapshot is the record-keeping artifact: what the teacher actually
    submitted and management actually rejected (MAP-99). A batch rejected
    multiple times gets one snapshot per rejection.
    """
    batch = models.ForeignKey(
        MonthlyInvoiceBatch,
        on_delete=models.CASCADE,
        related_name='rejection_snapshots',
    )
    school = models.ForeignKey('School', on_delete=models.PROTECT, related_name='+')
    rejected_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='+',
        limit_choices_to={'user_type': 'management'},
    )
    rejected_at = models.DateTimeField(auto_now_add=True)
    rejection_reason = models.TextField()
    # Serialized BatchLessonItem rows as submitted (student_name, scheduled_date,
    # start_time, duration, lesson_type, rates, status, notes, ...)
    items = models.JSONField(default=list)
    total_teacher_payment = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    class Meta:
        ordering = ['-rejected_at']

    def __str__(self):
        return f"Rejection snapshot of {self.batch.batch_number} at {self.rejected_at:%Y-%m-%d %H:%M}"


class StudentInvoice(models.Model):
    """
    Student invoice generated when management approves a batch.
    One invoice per student per batch, containing all completed lessons for that student.
    Used to generate Helcim CSV for student billing.
    """
    # Parent batch
    batch = models.ForeignKey(
        MonthlyInvoiceBatch,
        on_delete=models.CASCADE,
        related_name='student_invoices',
        help_text="The batch this invoice was generated from"
    )

    # Student
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='helcim_invoices',
        limit_choices_to={'user_type': 'student'},
        help_text="Student this invoice is for"
    )

    # School
    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        related_name='student_invoices'
    )

    # Invoice number: INV-YYYY-MM-S{student_id}-NNNN
    invoice_number = models.CharField(max_length=50, unique=True)

    # Total amount to charge student (sum of all completed lesson charges)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    # Phase 20 (D-12): credit reconciliation fields
    credit_applied = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Rollover credit applied to reduce this invoice. StudentInvoice.amount (gross) minus PreBillingInvoice.amount.",
    )
    amount_after_credit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Amount actually charged to student = PreBillingInvoice.amount for this period. Falls back to StudentInvoice.amount if no PreBillingInvoice exists.",
    )

    # Lesson items included in this invoice (completed lessons only)
    lesson_items = models.ManyToManyField(
        BatchLessonItem,
        related_name='student_invoice',
        help_text="Completed lessons included in this invoice"
    )

    # Cached billable contact data (from student's primary contact at generation time)
    # This ensures invoice data doesn't change if student updates their contact info later
    billing_contact_name = models.CharField(max_length=200)
    billing_email = models.EmailField()
    billing_phone = models.CharField(max_length=20)
    billing_street_address = models.CharField(max_length=200)
    billing_city = models.CharField(max_length=100)
    billing_province = models.CharField(max_length=2)  # 2-letter province code
    billing_postal_code = models.CharField(max_length=10)

    # Timestamps
    generated_at = models.DateTimeField(auto_now_add=True)

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['-generated_at']
        verbose_name = 'Student Invoice'
        verbose_name_plural = 'Student Invoices'
        # One invoice per student per batch
        unique_together = ['batch', 'student']

    def __str__(self):
        return f"{self.invoice_number} - {self.student.get_full_name()} - ${self.amount}"

    def generate_invoice_number(self):
        """Generate unique invoice number: INV-YYYY-MM-S{student_id}-NNNN"""
        if not self.invoice_number:
            import hashlib
            from django.db import connection
            prefix = f"INV-{self.batch.year}-{self.batch.month:02d}-S{self.student.id}"

            with transaction.atomic():
                # Advisory lock by prefix — serializes concurrent callers even when
                # no rows exist yet (select_for_update cannot lock non-existent rows).
                lock_id = int(hashlib.sha256(prefix.encode()).hexdigest()[:15], 16) % (2 ** 63)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])

                last_invoice = StudentInvoice.objects.filter(
                    invoice_number__startswith=prefix
                ).order_by('-id').first()  # order by id (monotonic) to avoid lexicographic sort on CharField (WR-03)

                if last_invoice:
                    try:
                        last_seq = int(last_invoice.invoice_number.split('-')[-1])
                        new_seq = last_seq + 1
                    except (ValueError, IndexError):
                        new_seq = 1
                else:
                    new_seq = 1

                self.invoice_number = f"{prefix}-{new_seq:04d}"

    def calculate_amount(self):
        """Calculate total amount from all associated lesson items"""
        from decimal import Decimal
        total = sum(
            item.calculate_student_charge()
            for item in self.lesson_items.all()
        ) or Decimal('0.00')
        return total

    def save(self, *args, **kwargs):
        if not self.school_id and self.student:
            self.school = self.student.school

        if not self.invoice_number:
            # Outer atomic ensures the select_for_update() lock inside
            # generate_invoice_number() is held until super().save() inserts
            # the row — inner atomic() becomes a savepoint, lock held by outer.
            with transaction.atomic():
                self.generate_invoice_number()
                super().save(*args, **kwargs)
        else:
            super().save(*args, **kwargs)


class StudentCreditAccount(models.Model):
    """
    Per-student credit ledger for pre-billing payment system.
    One account per student per school. Balance enforced >= 0 at DB level.
    Phase 20 reads balance inside select_for_update() + transaction.atomic().
    """
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='credit_accounts',
        limit_choices_to={'user_type': 'student'},
    )
    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name='student_credit_accounts',
        help_text="School this credit account belongs to",
    )
    balance = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Current credit balance in dollars. Always >= 0 (DB enforced).",
    )
    needs_attention = models.BooleanField(
        default=False,
        help_text=(
            "Set when a batch approval could not be fully covered by the balance "
            "(a 'shortfall' ledger row was posted), or when a bank payment was "
            "returned and its credit reversed (MAP-232). Cleared manually."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = 'Student Credit Account'
        verbose_name_plural = 'Student Credit Accounts'
        unique_together = [['student', 'school']]
        constraints = [
            models.CheckConstraint(
                check=Q(balance__gte=0),
                name='credit_account_balance_non_negative',
            )
        ]

    def __str__(self):
        return f"{self.student.get_full_name()} ({self.school.name}) - ${self.balance}"


class CreditTransaction(models.Model):
    """
    Immutable ledger entry. Every change to StudentCreditAccount.balance is one
    row, posted by billing.services.ledger.post (the single writer) with a
    non-null source reference (MAP-186).

    Amount is ALWAYS positive; the balance effect is implied by type:
      pre_billing_payment → balance += amount
      waived_rollover     → balance += amount
      teacher_cancel_refund → balance += amount (MAP-271)
      lesson_charge       → balance -= amount
      reversal            → balance -= amount (MAP-232: a returned bank payment
                            takes back what it credited, as far as the balance allows)
      forfeited           → informational, balance unchanged
      shortfall           → informational, balance unchanged
    Invariant: balance == Σ(pre_billing_payment + waived_rollover + teacher_cancel_refund)
               − Σ(lesson_charge + reversal).
    Never use signed amounts (D-09: guards against sign-flip bugs).

    `legacy=True` marks rows that existed before the source constraint was
    introduced (migration 0074); ledger.post never sets it.
    """
    TRANSACTION_TYPES = [
        ('pre_billing_payment', 'Pre-Billing Payment'),
        ('forfeited', 'Forfeited'),
        ('waived_rollover', 'Waived Rollover'),
        ('lesson_charge', 'Lesson Charge'),
        ('shortfall', 'Shortfall'),
        ('teacher_cancel_refund', 'Teacher Cancel Refund'),
        ('reversal', 'Reversal'),
    ]

    account = models.ForeignKey(
        StudentCreditAccount,
        on_delete=models.PROTECT,
        related_name='transactions',
    )
    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name='credit_transactions',
        help_text="Denormalized for school-isolation queries — do not remove",
    )
    type = models.CharField(max_length=30, choices=TRANSACTION_TYPES)
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
        help_text="Always positive. Direction determined by type field.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # MAP-180: the webhook event that posted this credit. One credit and at most
    # one reversal per event (MAP-232), so the database, not the caller,
    # guarantees a payment is credited once and taken back once.
    source_event = models.ForeignKey(
        'HelcimWebhookEvent',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='credit_transactions',
        help_text="Webhook event that posted this row; at most one credit and one reversal per event.",
    )
    source_invoice = models.ForeignKey(
        'PreBillingInvoice',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='credit_transactions',
        help_text="Pre-billing invoice this row was posted against.",
    )
    source_batch_item = models.ForeignKey(
        'BatchLessonItem',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='credit_transactions',
        help_text="Batch lesson item this row was posted against (approval charge, forfeit, rollover).",
    )
    source_lesson = models.ForeignKey(
        'Lesson',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='credit_transactions',
        help_text="Lesson this row was posted against.",
    )
    legacy = models.BooleanField(
        default=False,
        help_text="Row predates the source requirement (migration 0074). Never set by ledger.post.",
    )

    history = HistoricalRecords()

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Credit Transaction'
        verbose_name_plural = 'Credit Transactions'
        constraints = [
            models.CheckConstraint(
                check=Q(amount__gt=0),
                name='credit_transaction_amount_positive',
            ),
            models.UniqueConstraint(
                fields=['source_event'],
                condition=Q(source_event__isnull=False, type='pre_billing_payment'),
                name='one_credit_per_webhook_event',
            ),
            models.UniqueConstraint(
                fields=['source_event'],
                condition=Q(source_event__isnull=False, type='reversal'),
                name='one_reversal_per_webhook_event',
            ),
            models.CheckConstraint(
                check=(
                    Q(legacy=True)
                    | Q(source_event__isnull=False)
                    | Q(source_invoice__isnull=False)
                    | Q(source_batch_item__isnull=False)
                    | Q(source_lesson__isnull=False)
                ),
                name='credit_transaction_has_source',
            ),
        ]

    def __str__(self):
        return f"{self.get_type_display()} ${self.amount} — {self.account.student.get_full_name()}"


class HelcimWebhookEvent(models.Model):
    """
    Records a single Helcim payment: a card webhook receipt, or a bank (ACH)
    transaction found by sync_helcim_ach (Helcim sends no bank webhooks).

    (rail, helcim_transaction_id) is the idempotency key (unique constraint) —
    duplicate POSTs from Helcim retry mechanism (24 h+) and repeated sync runs
    are safely no-ops via get_or_create. Card and bank ids are separate number
    spaces, so the same id may exist once per rail (MAP-217).

    school FK is null at receipt time (unauthenticated webhook, no user context).
    Phase 20 sets school when the invoice is resolved (Pitfall 2 / RESEARCH.md).
    invoice_id is a plain CharField — PreBillingInvoice does not exist until Phase 19 (D-16).
    """
    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='helcim_webhook_events',
        help_text="Set by Phase 20 credit reconciliation. Null until invoice resolved.",
    )
    RAIL_CHOICES = [
        ('card', 'Card'),
        ('ach', 'Bank (ACH/EFT)'),
    ]
    rail = models.CharField(
        max_length=10,
        choices=RAIL_CHOICES,
        default='card',
        help_text="Payment rail the transaction id belongs to (MAP-217).",
    )
    helcim_transaction_id = models.CharField(
        max_length=100,
        help_text="Idempotency key — unique per rail and Helcim transaction. Duplicates are no-ops.",
    )
    raw_payload = models.JSONField(
        help_text="Full webhook body stored for debugging and audit. PCI-safe: Helcim sends only id/type, no card data.",
    )
    invoice_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="invoiceNumber from secondary GET call in Plan 03. Blank until secondary GET completes.",
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Payment amount. Always use Decimal(str(value)) when converting from Helcim JSON.",
    )
    fee_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Part of amount above what the invoice still owed (e.g. card convenience fee). Never credited to the wallet (MAP-216).",
    )
    # Gating fields from the secondary GET /v2/card-transactions/{id} call.
    # Credit is applied ONLY for status=APPROVED, type=purchase/capture.
    transaction_status = models.CharField(
        max_length=30, blank=True,
        help_text="Helcim transaction status (e.g. APPROVED, DECLINED).",
    )
    transaction_type = models.CharField(
        max_length=30, blank=True,
        help_text="Helcim transaction type (e.g. purchase, refund, reverse).",
    )
    PROCESSING_STATUS_CHOICES = [
        ('pending', 'Pending'),                    # stored, not yet processed
        ('credited', 'Credited'),                  # credit applied, invoice paid
        ('credited_partial', 'Credited (partial)'),  # credit applied, amount < invoice amount
        ('not_approved', 'Not approved'),          # declined/failed — no credit
        ('non_purchase', 'Non-purchase'),          # refund/reverse/verify — no credit, needs manual review
        ('no_invoice', 'No matching invoice'),     # retryable
        ('no_account', 'No credit account'),       # retryable
        ('enrichment_failed', 'Enrichment failed'),  # secondary GET failed — retryable
        # Payment arrived on an invoice number an adjustment superseded
        # (MAP-184). Terminal — never credited, never retried; admin review.
        ('needs_attention', 'Needs attention'),
        # Bank payment not authorized yet (MAP-217). Re-read by sync_helcim_ach
        # every tick; neither retried by retry_webhook_events nor alerted on.
        ('awaiting_bank', 'Awaiting bank'),
        # Bank payment Helcim reports as returned (NSF, closed account —
        # MAP-232). Any credit it posted was reversed. Terminal; alerts.
        ('returned', 'Returned'),
    ]
    processing_status = models.CharField(
        max_length=30,
        choices=PROCESSING_STATUS_CHOICES,
        default='pending',
        help_text="Outcome of credit reconciliation. Retryable states are re-attempted on webhook retry or via retry_webhook_events.",
    )
    last_error = models.TextField(
        blank=True,
        help_text="Last processing error detail, for admin review.",
    )
    processed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When credit reconciliation last completed (any terminal outcome).",
    )
    received_at = models.DateTimeField(auto_now_add=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ['-received_at']
        verbose_name = 'Helcim Webhook Event'
        verbose_name_plural = 'Helcim Webhook Events'
        constraints = [
            models.UniqueConstraint(
                fields=['rail', 'helcim_transaction_id'],
                name='one_event_per_rail_transaction',
            ),
        ]

    def __str__(self):
        return f"HelcimWebhookEvent #{self.helcim_transaction_id} — {self.received_at}"


class ApprovedEmail(models.Model):
    """Pre-approved email addresses that can register without management review"""
    email = models.EmailField(unique=True)
    user_type = models.CharField(max_length=20, choices=User.USER_TYPES)
    approved_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='emails_approved')
    approved_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True, help_text="Optional notes about this pre-approval")

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['-approved_at']

    def __str__(self):
        return f"{self.email} ({self.get_user_type_display()})"


class UserRegistrationRequest(models.Model):
    """User registration requests pending management approval"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    # User info
    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    user_type = models.CharField(max_length=20, choices=User.USER_TYPES)

    # OAuth info (if applicable)
    oauth_provider = models.CharField(max_length=50, blank=True)  # 'google', etc.
    oauth_id = models.CharField(max_length=100, blank=True)

    # School (set at registration so pending requests can be scoped by school)
    school = models.ForeignKey('School', on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='registration_requests')

    # Approval workflow
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    requested_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='registration_requests_reviewed',
                                   limit_choices_to={'user_type': 'management'})
    reviewed_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, help_text="Management notes about this request")

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['-requested_at']

    def __str__(self):
        return f"{self.email} - {self.get_status_display()} ({self.get_user_type_display()})"


class InvitationToken(models.Model):
    """Secure tokens for inviting pre-approved users to set up their accounts"""
    email = models.EmailField()
    token = models.CharField(max_length=64, unique=True)
    user_type = models.CharField(max_length=20, choices=User.USER_TYPES)
    approved_email = models.ForeignKey(ApprovedEmail, on_delete=models.CASCADE, related_name='invitation_tokens')

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    is_used = models.BooleanField(default=False)

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        ordering = ['-created_at']

    def is_valid(self):
        """Check if token is valid (not expired and not used)"""
        from django.utils import timezone
        return not self.is_used and timezone.now() < self.expires_at

    def mark_as_used(self):
        """Mark token as used"""
        from django.utils import timezone
        self.is_used = True
        self.used_at = timezone.now()
        self.save()

    def __str__(self):
        return f"Invitation for {self.email} - {'Used' if self.is_used else 'Valid' if self.is_valid() else 'Expired'}"


class GlobalRateSettings(models.Model):
    """Global rate settings for online and in-person lessons"""
    # Singleton pattern - only one instance should exist

    # Online lesson rates
    online_teacher_rate = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=45.00,
        help_text='Rate paid to teachers for online lessons ($/hour)'
    )
    online_student_rate = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=60.00,
        help_text='Rate billed to students for online lessons ($/hour)'
    )

    # In-person lesson rates
    inperson_student_rate = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=100.00,
        help_text='Rate billed to students for in-person lessons ($/hour). Teachers paid their hourly_rate.'
    )

    # Tracking
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='rate_settings_updates'
    )

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        verbose_name = 'Global Rate Settings'
        verbose_name_plural = 'Global Rate Settings'

    def save(self, *args, **kwargs):
        # Ensure only one instance exists (singleton pattern)
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_settings(cls):
        """Get or create the singleton settings instance"""
        settings, created = cls.objects.get_or_create(
            pk=1,
            defaults={
                'online_teacher_rate': 45.00,
                'online_student_rate': 60.00,
                'inperson_student_rate': 100.00,
            }
        )
        return settings

    def __str__(self):
        return 'Global Rate Settings'


class InvoiceRecipientEmail(models.Model):
    """Email addresses that receive invoice PDFs when teachers submit"""
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name='invoice_recipient_emails',
        help_text="School this invoice recipient belongs to"
    )
    email = models.EmailField(help_text='Recipient email address for invoice PDFs')
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_recipient_emails'
    )

    # Audit logging
    history = HistoricalRecords()

    class Meta:
        verbose_name = 'Invoice Recipient Email'
        verbose_name_plural = 'Invoice Recipient Emails'
        ordering = ['created_at']
        # Same address may receive invoices for two different schools;
        # uniqueness is per school, not global.
        unique_together = [['school', 'email']]

    def __str__(self):
        return self.email


class PreBillingInvoice(models.Model):
    """
    Pre-billing invoice sent to a parent/guardian before Helcim charges.

    Tracks the full lifecycle: draft → sent → adjusted → paid.
    `amount` is net of the wallet credit applied at send; a lesson removal
    recomputes it and re-applies the credit (MAP-184). Status transitions are
    audited via HistoricalRecords. No card data stored — only helcim_invoice_id
    and payment_token (the Helcim hosted-payment URL token, not a PAN).

    Phase 19: generate + send flow.
    Phase 20: paid transition via webhook reconciliation.
    """

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sending', 'Sending'),  # transient claim state — guards against concurrent double-send
        ('sent', 'Sent'),
        ('adjusted', 'Adjusted'),
        ('paid', 'Paid'),
    ]

    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        related_name='pre_billing_invoices',
    )
    student = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='pre_billing_invoices',
        limit_choices_to={'user_type': 'student'},
    )
    lessons = models.ManyToManyField(
        'Lesson',
        related_name='pre_billing_invoices',
        blank=True,
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='draft',
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text=(
            "Amount the parent is asked to pay: gross of the issued lessons minus "
            "applied wallet credit. Recomputed on lesson removal (MAP-184). "
            "Floor at 0 enforced in view layer (D-05)."
        ),
    )
    period_start = models.DateField()
    period_end = models.DateField()
    helcim_invoice_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Helcim invoice ID — populated after send (BILL-07). PCI-safe: no card data.",
    )
    helcim_invoice_number = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Helcim invoiceNumber (e.g. INV1791) from create_invoice response. "
            "Payment/webhook responses reference invoiceNumber, not invoiceId — "
            "this is the field webhook reconciliation matches on."
        ),
    )
    previous_helcim_invoice_id = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Helcim invoice ID this invoice replaced on the last lesson removal "
            "(MAP-184). The one cancel_outcome refers to."
        ),
    )
    previous_helcim_invoice_number = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Helcim invoiceNumber this invoice replaced. A payment webhook on "
            "this number is finalized needs_attention and never credited."
        ),
    )
    revision = models.PositiveIntegerField(
        default=0,
        help_text="Incremented on every lesson removal (replacement Helcim invoice).",
    )
    CANCEL_OUTCOME_CHOICES = [
        ('none', 'None'),        # never adjusted
        ('pending', 'Pending'),  # replacement persisted, cancel not yet attempted
        ('done', 'Done'),        # previous Helcim invoice voided
        ('failed', 'Failed'),    # void rejected — retry from admin
    ]
    cancel_outcome = models.CharField(
        max_length=10,
        choices=CANCEL_OUTCOME_CHOICES,
        default='none',
        help_text="Outcome of voiding previous_helcim_invoice_id after the last removal (MAP-184).",
    )
    PAID_VIA_CHOICES = [
        ('card', 'Card'),
        ('bank', 'Bank (ACH/EFT)'),
        ('offline', 'Offline'),
    ]
    paid_via = models.CharField(
        max_length=10,
        choices=PAID_VIA_CHOICES,
        blank=True,
        default='',
        help_text="How the payment that marked this invoice paid arrived. Blank until paid (MAP-217).",
    )
    send_attempt_id = models.UUIDField(
        null=True,
        blank=True,
        help_text=(
            "Attempt id written by the send claim (MAP-185). The Helcim "
            "invoiceNumber for that attempt is MK{pk}-{hex[:8]}; a retry looks "
            "the previous attempt's number up before creating again."
        ),
    )
    SEND_OUTCOME_CHOICES = [
        ('none', 'None'),        # no send attempt yet
        ('unknown', 'Unknown'),  # claimed; Helcim create not confirmed either way
        ('failed', 'Failed'),    # declared by MAP-185; no transition writes it yet
        ('sent', 'Sent'),        # Helcim invoice confirmed and stored
    ]
    send_outcome = models.CharField(
        max_length=10,
        choices=SEND_OUTCOME_CHOICES,
        default='none',
        help_text=(
            "Where the last send attempt got to. Never returns to 'none' once "
            "an attempt started; 'unknown' means look the number up before "
            "creating again (MAP-185)."
        ),
    )
    payment_token = models.CharField(
        max_length=255,
        blank=True,
        help_text="Raw Helcim hosted-payment token (not the full URL). URL built as: https://{HELCIM_SUBDOMAIN}.myhelcim.com/order/?token={payment_token}",
    )
    excluded_dates = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "ISO dates skipped on a schedule-projected draft. Not written for "
            "students on Student Billing since MAP-400: a skipped lesson is a "
            "BatchLessonItem with billing_excluded."
        ),
    )
    email_sent = models.BooleanField(
        default=False,
        help_text="True once the payment-request email was delivered to Resend without error.",
    )
    email_error = models.TextField(
        blank=True,
        help_text="Last email delivery error. Cleared on successful send/resend.",
    )
    issued_items = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Line items as issued (written at send time, rewritten on lesson "
            "removal). A sent/adjusted/paid invoice displays only this snapshot; "
            "it is never re-projected from current schedules (MAP-186)."
        ),
    )
    issued_excluded_lessons = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Lessons management had skipped when this invoice was issued (MAP-400). "
            "Written with issued_items; null on invoices issued before that."
        ),
    )
    issued_balance_owing = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=(
            "Part of `amount` that was owed from earlier lessons when this invoice "
            "was issued (MAP-400). Null on invoices issued before that."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Pre-Billing Invoice'
        verbose_name_plural = 'Pre-Billing Invoices'
        constraints = [
            # One pre-billing invoice per student per period — DB-level guard against
            # duplicate invoices from a double-clicked or concurrent generate call.
            models.UniqueConstraint(
                fields=['student', 'school', 'period_start'],
                name='unique_prebilling_per_student_period',
            ),
        ]

    def __str__(self):
        return f"{self.student.get_full_name()} — {self.period_start:%B %Y} ({self.get_status_display()})"


class FamilyInvoiceNote(models.Model):
    """
    The office's note to one family for one month (MAP-402). It goes into the
    invoice email under the greeting.

    One record per school, month and family. A family has no record of its
    own: it is the contact email its invoices share, without outer spaces and
    in lower case (services/family_sending.family_of). The note therefore has
    no student and no invoice: an invoice made later for a sibling joins the
    family and shows the same note, and a Recall leaves it alone. If the
    contact's email is changed during the month, the note stays under the old
    email.
    """

    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        related_name='family_invoice_notes',
    )
    period_start = models.DateField()
    contact_email = models.CharField(
        max_length=254,
        help_text="The family: its contact email, without outer spaces and in lower case.",
    )
    note = models.TextField(blank=True, default='')
    updated_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = 'Family Invoice Note'
        verbose_name_plural = 'Family Invoice Notes'
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'period_start', 'contact_email'],
                name='unique_family_note_per_contact_period',
            ),
        ]

    def __str__(self):
        return f"{self.contact_email} — {self.period_start:%B %Y}"


class SchoolMonthlyExpenses(models.Model):
    """Monthly operating expenses for a school, used in billing dashboard summary cards (Phase 21 D-10)."""

    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        related_name='monthly_expenses'
    )
    period_start = models.DateField()
    period_end = models.DateField()
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00')
    )
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        unique_together = ['school', 'period_start', 'period_end']

    def __str__(self):
        return f"{self.school} expenses {self.period_start} – {self.period_end}: ${self.amount}"


class SchoolExpenseItem(models.Model):
    """Individual expense line item for a billing period (Phase 21)."""

    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        related_name='expense_items'
    )
    period_start = models.DateField()
    period_end = models.DateField()
    title = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    notes = models.TextField(blank=True, default='')
    is_recurring = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.title}: ${self.amount} ({self.period_start})"

class InvoiceSendRun(models.Model):
    """
    One bulk pre-billing send, snapshotted at the moment management clicks
    "send all" (batch-queue wave). The request only creates this row plus its
    items — the actual Helcim/email work happens in the send-run worker
    (process_invoice_send_runs), off the request workers.

    Snapshot cutoff (Nick, Aug 28 audit): drafts created after the run exists
    are NOT part of it. Counts are maintained on write so the UI reads
    progress from this row instead of re-scanning invoices.
    """

    STATUS_CHOICES = [
        ('queued', 'Queued'),        # created, no worker has started it
        ('running', 'Running'),      # worker is processing items
        ('done', 'Done'),            # every item reached a terminal state
        ('cancelled', 'Cancelled'),  # remaining pending items were skipped
    ]

    school = models.ForeignKey(
        'School',
        on_delete=models.PROTECT,
        related_name='invoice_send_runs',
    )
    period_start = models.DateField()
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='queued',
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='invoice_send_runs',
    )
    item_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ['-created_at']
        constraints = [
            # One live run per school+period: send-all returns 409 with the
            # live run instead of double-queuing the same invoices.
            models.UniqueConstraint(
                fields=['school', 'period_start'],
                condition=models.Q(status__in=['queued', 'running']),
                name='one_live_send_run_per_period',
            ),
        ]

    def __str__(self):
        return (
            f"SendRun {self.pk} {self.period_start:%Y-%m} {self.school_id} "
            f"({self.get_status_display()} {self.sent_count}/{self.item_count})"
        )


class InvoiceSendItem(models.Model):
    """
    One invoice inside an InvoiceSendRun. FIFO by ``position``; the worker
    claims items with select_for_update(skip_locked), so adding parallel
    workers later needs no schema change. The invoice-level conditional
    UPDATE in invoice_sending (draft, or an unresolved send whose attempt id
    the caller read — MAP-185) remains the last double-send guard.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sending', 'Sending'),
        ('sent', 'Sent'),
        ('failed', 'Failed'),
        ('skipped', 'Skipped'),  # run cancelled before this item was processed
    ]

    run = models.ForeignKey(
        InvoiceSendRun,
        on_delete=models.CASCADE,
        related_name='items',
    )
    invoice = models.ForeignKey(
        PreBillingInvoice,
        on_delete=models.PROTECT,
        related_name='send_items',
    )
    position = models.PositiveIntegerField()
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
    )
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    # Set when a worker claims the item; stale-recovery keys on this, so a
    # crashed worker's items re-queue after STALE_SENDING_MINUTES.
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['run_id', 'position']
        constraints = [
            # An invoice can sit in at most one unfinished run item — a second
            # run for the same period is blocked at the run level, and this
            # closes the cross-period/cancel-race hole.
            models.UniqueConstraint(
                fields=['invoice'],
                condition=models.Q(status__in=['pending', 'sending']),
                name='one_live_send_item_per_invoice',
            ),
        ]

    def __str__(self):
        return (
            f"SendItem run={self.run_id} pos={self.position} "
            f"invoice={self.invoice_id} ({self.get_status_display()})"
        )
