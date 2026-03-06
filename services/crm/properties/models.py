"""
Django models for property management CRM.
Maps to the PostgreSQL schema from CRM_v2_test_data.sql.
"""
import uuid
from django.db import models
from django.contrib.postgres.fields import ArrayField


class Skill(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=100)
    category = models.CharField(max_length=100)

    class Meta:
        db_table = "skills"

    def __str__(self):
        return f"{self.name} ({self.category})"


class Apartment(models.Model):
    SUBSCRIPTION_CHOICES = [
        ("standard", "Standard"),
        ("premium", "Premium"),
        ("enterprise", "Enterprise"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=200)
    code = models.CharField(max_length=20, unique=True)
    address_line1 = models.CharField(max_length=300)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    postal_code = models.CharField(max_length=20)
    contact_person_name = models.CharField(max_length=200)
    contact_phone = models.CharField(max_length=20)
    contact_email = models.EmailField()
    total_area_sqft = models.IntegerField(null=True)
    num_blocks = models.IntegerField(default=1)
    num_apartments = models.IntegerField(default=0)
    num_floors_max = models.IntegerField(default=0)
    amenities = ArrayField(models.CharField(max_length=50), default=list)
    builder_name = models.CharField(max_length=200, blank=True)
    year_built = models.IntegerField(null=True)
    subscription_plan = models.CharField(max_length=20, choices=SUBSCRIPTION_CHOICES, default="standard")
    building_plan_docs = models.JSONField(default=list)
    site_plan_url = models.URLField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "apartments"

    def __str__(self):
        return f"{self.name} ({self.code})"


class Block(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    apartment = models.ForeignKey(Apartment, on_delete=models.CASCADE, related_name="blocks")
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20)
    num_floors = models.IntegerField(default=1)
    num_flats = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "blocks"
        unique_together = [("apartment", "code")]

    def __str__(self):
        return f"{self.apartment.code} / {self.name}"


class Flat(models.Model):
    BHK_CHOICES = [
        ("1BHK", "1 BHK"), ("2BHK", "2 BHK"), ("3BHK", "3 BHK"),
        ("4BHK", "4 BHK"), ("duplex", "Duplex"), ("penthouse", "Penthouse"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    block = models.ForeignKey(Block, on_delete=models.CASCADE, related_name="flats")
    flat_number = models.CharField(max_length=20)
    floor_number = models.IntegerField()
    bhk_type = models.CharField(max_length=20, choices=BHK_CHOICES)
    area_sqft = models.IntegerField(null=True)
    is_occupied = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "flats"
        unique_together = [("block", "flat_number")]

    def __str__(self):
        return f"{self.block.apartment.code}/{self.block.code}/{self.flat_number}"


class User(models.Model):
    ROLE_CHOICES = [
        ("tenant", "Tenant"), ("owner", "Owner"), ("property_manager", "Property Manager"),
        ("admin", "Admin"), ("vendor", "Vendor"),
    ]
    LANG_CHOICES = [
        ("en", "English"), ("es", "Spanish"), ("hi", "Hindi"),
        ("ta", "Tamil"), ("te", "Telugu"), ("kn", "Kannada"),
        ("mr", "Marathi"), ("bn", "Bengali"), ("gu", "Gujarati"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    email = models.EmailField(unique=True)
    phone = models.CharField(max_length=20, unique=True)
    password_hash = models.CharField(max_length=200)
    role = models.CharField(max_length=30, choices=ROLE_CHOICES)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    preferred_lang = models.CharField(max_length=10, choices=LANG_CHOICES, default="en")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "users"

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.role})"


class Tenant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="tenant_profile")
    flat = models.ForeignKey(Flat, on_delete=models.SET_NULL, null=True, related_name="tenants")
    lease_start = models.DateField(null=True)
    lease_end = models.DateField(null=True)
    monthly_rent = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tenants"


class Owner(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="owner_profile")
    flat = models.ForeignKey(Flat, on_delete=models.SET_NULL, null=True, related_name="owner")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "owners"


class Vendor(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    business_name = models.CharField(max_length=200)
    phone = models.CharField(max_length=20)
    email = models.EmailField()
    city = models.CharField(max_length=100)
    avg_rating = models.DecimalField(max_digits=3, decimal_places=2, default=0)
    total_jobs = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "vendors"

    def __str__(self):
        return self.business_name


class ApartmentVendor(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    apartment = models.ForeignKey(Apartment, on_delete=models.CASCADE)
    vendor = models.ForeignKey(Vendor, on_delete=models.CASCADE)
    priority_rank = models.IntegerField(default=1)
    is_preferred = models.BooleanField(default=False)
    contracted_since = models.DateField(null=True)

    class Meta:
        db_table = "apartment_vendors"
        unique_together = [("apartment", "vendor")]


class Engineer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    vendor = models.ForeignKey(Vendor, on_delete=models.CASCADE, related_name="engineers")
    name = models.CharField(max_length=200)
    phone = models.CharField(max_length=20)
    skill_ids = ArrayField(models.UUIDField(), default=list)
    is_available = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "engineers"


class Agent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="agent_profile")
    apartment = models.ForeignKey(Apartment, on_delete=models.SET_NULL, null=True, related_name="agents")
    employee_id = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agents"


class Ticket(models.Model):
    STATUS_CHOICES = [
        ("open", "Open"), ("assigned", "Assigned"), ("in_progress", "In Progress"),
        ("pending_owner", "Pending Owner"), ("resolved", "Resolved"), ("closed", "Closed"),
    ]
    PRIORITY_CHOICES = [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("critical", "Critical")]
    SOURCE_CHOICES = [("whatsapp", "WhatsApp"), ("email", "Email"), ("call", "Call"), ("portal", "Portal")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    title = models.CharField(max_length=255)
    description = models.TextField()
    category = models.CharField(max_length=100)
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default="medium")
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="open")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="created_tickets")
    assigned_vendor = models.ForeignKey(Vendor, on_delete=models.SET_NULL, null=True, blank=True)
    flat = models.ForeignKey(Flat, on_delete=models.SET_NULL, null=True, blank=True)
    source_channel = models.CharField(max_length=20, choices=SOURCE_CHOICES, default="portal")
    resolution_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "tickets"
        ordering = ["-created_at"]

    def __str__(self):
        return f"#{str(self.id)[:8].upper()} {self.title} [{self.status}]"


class Conversation(models.Model):
    CHANNEL_CHOICES = [("whatsapp", "WhatsApp"), ("email", "Email"), ("call", "Call")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    customer = models.ForeignKey(User, on_delete=models.CASCADE, related_name="conversations")
    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, blank=True)
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    language = models.CharField(max_length=10, default="en")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "conversations"
        ordering = ["-updated_at"]


class Message(models.Model):
    DIRECTION_CHOICES = [("inbound", "Inbound"), ("outbound", "Outbound")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES)
    body = models.TextField()
    channel = models.CharField(max_length=20)
    external_message_id = models.CharField(max_length=200, blank=True)
    ai_model_used = models.CharField(max_length=100, blank=True)
    processing_ms = models.IntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "messages"
        ordering = ["created_at"]


class Notification(models.Model):
    TYPE_CHOICES = [
        ("ticket_created", "Ticket Created"),
        ("vendor_assigned", "Vendor Assigned"),
        ("status_update", "Status Update"),
        ("escalation", "Escalation"),
        ("owner_relay", "Owner Relay"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    notification_type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    title = models.CharField(max_length=255)
    body = models.TextField()
    channel = models.CharField(max_length=20)
    is_sent = models.BooleanField(default=False)
    sent_at = models.DateTimeField(null=True)
    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notifications"


class AIDecisionLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, blank=True)
    channel = models.CharField(max_length=20)
    sender_id = models.CharField(max_length=200)
    input_text = models.TextField()
    detected_language = models.CharField(max_length=10)
    issue_type = models.CharField(max_length=100)
    severity = models.CharField(max_length=20)
    model_used = models.CharField(max_length=100)
    latency_ms = models.IntegerField(null=True)
    output_text = models.TextField()
    action_taken = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_decision_log"
