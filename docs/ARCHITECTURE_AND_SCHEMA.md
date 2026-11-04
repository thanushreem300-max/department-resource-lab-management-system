# Department Resource & Lab Management System (DRLMS)
## Architecture Blueprint & Exhaustive Database Schema Specification
**Target Database: PostgreSQL 16+ | Application Framework: Django 5.x ORM | Presentation: Django Templates + Bootstrap 5.3**

---

### 1. Architectural System Overview

The Department Resource & Lab Management System (DRLMS) is a centralized, role-gated web platform built with Python, Django, and PostgreSQL. It delivers strict governance, custody tracking, and scheduling across all departmental laboratories, high-value physical assets, consumable stocks, and facility reservations.

```mermaid
flowchart TD
    subgraph Presentation ["Presentation Layer (Django Templates + Bootstrap 5.3)"]
        UI_Student["Student & Scholar Dashboard<br/>(Asset Catalog, Request Wizard, Room Booking)"]
        UI_Faculty["Faculty Member Dashboard<br/>(Endorsement Queue, Class Lab Bookings)"]
        UI_Incharge["Lab Technician / In-Charge Console<br/>(Inventory, Handover/Dispatch, Returns, Checkups)"]
        UI_Admin["Department Admin & HOD Command Center<br/>(All Labs, RBAC Admin, System Reports, Auditing)"]
    end

    subgraph CoreBackend ["Django Application Backend (PostgreSQL + Django ORM)"]
        AuthMid["Authentication & Session Middleware"]
        RBAC["Role-Based Access Control Guards (@role_required)"]

        subgraph ModularApps ["Five Domain Modules"]
            UsersApp["apps.users<br/>Custom User Model & Role Profiles"]
            DeptsApp["apps.departments<br/>Departments, Labs & Room Reservation Engine"]
            InventoryApp["apps.inventory<br/>Serialized Assets, Consumables & Stock Audits"]
            RequestsApp["apps.requests<br/>Borrowing Lifecycle: Endorsements, Dispatches & Returns"]
            MntApp["apps.maintenance<br/>Incident Tickets, Repair Records & Health State"]
        end

        AuditSubsystem["apps.core.signals<br/>Automated JSON Audit Logger"]
    end

    subgraph DataPersistence ["PostgreSQL 16+ Database Layer"]
        PG_Users[(users_user)]
        PG_Depts[(departments_department<br/>departments_laboratory<br/>departments_labreservation)]
        PG_Inv[(inventory_resourcecategory<br/>inventory_resource<br/>inventory_consumableitem<br/>inventory_consumabledisbursement)]
        PG_Req[(requests_borrowingrequest<br/>requests_facultyendorsement<br/>requests_dispatchrecord<br/>requests_returnrecord)]
        PG_Mnt[(maintenance_maintenanceticket<br/>maintenance_repairhistory)]
        PG_Audit[(core_auditlog)]
    end

    Presentation --> AuthMid --> RBAC --> ModularApps
    ModularApps --> AuditSubsystem
    ModularApps --> DataPersistence
```

---

### 2. Complete Entity-Relationship Diagram (ERD)

```mermaid
erDiagram
    DEPARTMENT ||--o{ USER : "employs / enrolls"
    DEPARTMENT ||--o{ LABORATORY : "operates"
    DEPARTMENT ||--o| USER : "headed_by_hod"

    LABORATORY ||--o{ RESOURCE : "houses_assets"
    LABORATORY ||--o{ CONSUMABLE_ITEM : "stocks_consumables"
    LABORATORY ||--o{ LAB_RESERVATION : "booked_for"
    LABORATORY ||--o| USER : "managed_by_incharge"

    RESOURCE_CATEGORY ||--o{ RESOURCE : "categorizes_assets"
    RESOURCE_CATEGORY ||--o{ CONSUMABLE_ITEM : "categorizes_consumables"

    USER ||--o{ LAB_RESERVATION : "reserves_lab"
    USER ||--o{ BORROWING_REQUEST : "submits_request"
    USER ||--o{ FACULTY_ENDORSEMENT : "reviews_as_faculty"
    USER ||--o{ DISPATCH_RECORD : "issues_as_incharge"
    USER ||--o{ RETURN_RECORD : "receives_as_incharge"
    USER ||--o{ CONSUMABLE_DISBURSEMENT : "disburses_to / disburses_by"
    USER ||--o{ MAINTENANCE_TICKET : "reports_defect"
    USER ||--o{ AUDIT_LOG : "triggers_action"

    RESOURCE ||--o{ BORROWING_REQUEST : "borrowed_in"
    RESOURCE ||--o{ MAINTENANCE_TICKET : "undergoes_maintenance"

    CONSUMABLE_ITEM ||--o{ CONSUMABLE_DISBURSEMENT : "disbursed_from"

    BORROWING_REQUEST ||--o| FACULTY_ENDORSEMENT : "endorsed_via"
    BORROWING_REQUEST ||--o| DISPATCH_RECORD : "dispatched_via"
    BORROWING_REQUEST ||--o| RETURN_RECORD : "returned_via"

    MAINTENANCE_TICKET ||--o{ REPAIR_HISTORY : "repaired_through"
    RETURN_RECORD ||--o| MAINTENANCE_TICKET : "auto_generates_on_damage"

    USER {
        uuid id PK
        string username UK
        string email UK
        string role "STUDENT, FACULTY, LAB_INCHARGE, ADMIN"
        string university_id UK
        uuid department_id FK
    }

    DEPARTMENT {
        uuid id PK
        string name
        string code UK
        uuid hod_id FK
    }

    LABORATORY {
        uuid id PK
        string name
        string code UK
        uuid department_id FK
        uuid in_charge_id FK
        int seating_capacity
    }

    LAB_RESERVATION {
        uuid id PK
        uuid laboratory_id FK
        uuid requested_by_id FK
        date reservation_date
        time start_time
        time end_time
        string status "PENDING, APPROVED, REJECTED, CANCELLED"
    }

    RESOURCE_CATEGORY {
        uuid id PK
        string name
        string slug UK
        boolean is_consumable
    }

    RESOURCE {
        uuid id PK
        string asset_tag UK
        string serial_number
        string name
        uuid category_id FK
        uuid laboratory_id FK
        string status "AVAILABLE, RESERVED, ISSUED, IN_MAINTENANCE, DECOMMISSIONED"
        string condition "EXCELLENT, GOOD, FAIR, DAMAGED"
    }

    CONSUMABLE_ITEM {
        uuid id PK
        string item_code UK
        string name
        uuid category_id FK
        uuid laboratory_id FK
        int quantity_on_hand
        int minimum_threshold
    }

    CONSUMABLE_DISBURSEMENT {
        uuid id PK
        uuid consumable_id FK
        uuid disbursed_to_id FK
        uuid disbursed_by_id FK
        int quantity
    }

    BORROWING_REQUEST {
        uuid id PK
        string tracking_code UK
        uuid requester_id FK
        uuid resource_id FK
        datetime requested_start
        datetime requested_end
        string status "DRAFT, SUBMITTED, FACULTY_ENDORSED, DISPATCHED, RETURNED, OVERDUE"
    }

    FACULTY_ENDORSEMENT {
        uuid id PK
        uuid request_id FK,UK
        uuid endorsed_by_id FK
        string decision "ENDORSED, REJECTED"
        datetime decision_date
    }

    DISPATCH_RECORD {
        uuid id PK
        uuid request_id FK,UK
        uuid dispatched_by_id FK
        datetime dispatched_at
        string initial_condition
    }

    RETURN_RECORD {
        uuid id PK
        uuid request_id FK,UK
        uuid received_by_id FK
        datetime returned_at
        string return_condition
        boolean is_late
    }

    MAINTENANCE_TICKET {
        uuid id PK
        string ticket_number UK
        uuid resource_id FK
        uuid reported_by_id FK
        string severity "LOW, MEDIUM, HIGH, CRITICAL"
        string status "OPEN, UNDER_REPAIR, RESOLVED, SCRAPPED"
    }

    REPAIR_HISTORY {
        uuid id PK
        uuid ticket_id FK
        string action_taken
        decimal total_cost
        date completion_date
    }

    AUDIT_LOG {
        uuid id PK
        uuid actor_id FK
        string action
        string target_model
        string target_object_id
        datetime timestamp
    }
```

---

### 3. Exhaustive Model-by-Model Specifications

---

#### 3.1 Module: `apps.users`

##### Model: `User` (`users_user`)
Extends `django.contrib.auth.models.AbstractUser`. Serves as the single unified authentication and identity entity with Role-Based Access Control.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Unique identifier (UUIDv4) |
| `username` | `models.CharField` | `False / False` | `max_length=150`, `unique=True`, `db_index=True` | Unique login username |
| `email` | `models.EmailField` | `False / False` | `unique=True`, `db_index=True` | Institutional email address |
| `first_name` | `models.CharField` | `False / False` | `max_length=150` | User's given name |
| `last_name` | `models.CharField` | `False / False` | `max_length=150` | User's surname / family name |
| `role` | `models.CharField` | `False / False` | `max_length=20`, `choices=Role.choices`, `default=Role.STUDENT`, `db_index=True` | Active system access role |
| `university_id` | `models.CharField` | `False / False` | `max_length=50`, `unique=True`, `db_index=True` | Student Roll Number or Faculty/Staff Employee ID |
| `phone_number` | `models.CharField` | `True / True` | `max_length=20` | Contact phone number |
| `department` | `models.ForeignKey` | `True / True` | `to='departments.Department'`, `on_delete=models.SET_NULL`, `related_name='members'` | Department affiliation |
| `is_active` | `models.BooleanField` | `False / False` | `default=True` | Account operational status |
| `is_staff` | `models.BooleanField` | `False / False` | `default=False` | Allows login to Django standard admin (Admin, In-Charge) |
| `date_joined` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Account creation timestamp |

- **Role Choices (`Role` TextChoices)**:
  - `STUDENT = 'STUDENT', 'Student / Research Scholar'`
  - `FACULTY = 'FACULTY', 'Faculty Member'`
  - `LAB_INCHARGE = 'LAB_INCHARGE', 'Lab Technician / In-Charge'`
  - `ADMIN = 'ADMIN', 'Department Administrator / HOD'`
- **Relationships**:
  - `department`: Many-to-One with `Department`.
  - `members`: Reverse relation from `Department` to affiliated Users.
- **Constraints & Indexes**:
  - `UniqueConstraint(fields=['email'], name='unique_user_email')`
  - `UniqueConstraint(fields=['university_id'], name='unique_user_university_id')`
  - `Index(fields=['role', 'is_active'], name='idx_user_role_active')`
- **Validation Rules**:
  - `university_id` must follow alphanumeric pattern without whitespace (regex: `^[A-Za-z0-9\-_]+$`).
  - Users with role `ADMIN` or `LAB_INCHARGE` are automatically granted `is_staff=True` upon saving.

---

#### 3.2 Module: `apps.departments`

##### Model: `Department` (`departments_department`)
Defines the academic administrative divisions (e.g., Computer Science, Electrical Engineering).

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `name` | `models.CharField` | `False / False` | `max_length=150`, `unique=True` | Department name (e.g. "Computer Science & Engineering") |
| `code` | `models.CharField` | `False / False` | `max_length=20`, `unique=True`, `db_index=True` | Short abbreviation (e.g. "CSE", "ECE") |
| `description` | `models.TextField` | `True / True` | - | Overview of department and research domains |
| `hod` | `models.OneToOneField` | `True / True` | `to='users.User'`, `on_delete=models.SET_NULL`, `related_name='headed_department'` | Head of Department |
| `created_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Record creation timestamp |
| `updated_at` | `models.DateTimeField` | `False / False` | `auto_now=True` | Last modification timestamp |

- **Relationships**:
  - `hod`: One-to-One with `User` (limited to users where `role in ['ADMIN', 'FACULTY']`).
  - `laboratories`: Reverse One-to-Many relation to `Laboratory`.
- **Validation Rules**:
  - `code` must be uppercase alphanumeric (e.g., "CSE").

---

##### Model: `Laboratory` (`departments_laboratory`)
Physical laboratories under a department housing resources and workstations.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `department` | `models.ForeignKey` | `False / False` | `to='Department'`, `on_delete=models.CASCADE`, `related_name='laboratories'` | Parent department |
| `name` | `models.CharField` | `False / False` | `max_length=150` | Lab name (e.g., "Advanced IoT Research Lab") |
| `code` | `models.CharField` | `False / False` | `max_length=30`, `unique=True`, `db_index=True` | Unique lab code (e.g., "CSE-LAB-301") |
| `building` | `models.CharField` | `False / False` | `max_length=100` | Building / block name |
| `room_number` | `models.CharField` | `False / False` | `max_length=50` | Room number identifier |
| `in_charge` | `models.ForeignKey` | `True / True` | `to='users.User'`, `on_delete=models.SET_NULL`, `related_name='managed_laboratories'` | Primary technician / in-charge |
| `seating_capacity` | `models.PositiveIntegerField` | `False / False` | `default=30` | Maximum student room capacity |
| `total_workstations` | `models.PositiveIntegerField` | `False / False` | `default=30` | Number of physical lab benches/terminals |
| `rules_and_guidelines` | `models.TextField` | `True / True` | - | Operational safety & usage rules |
| `is_active` | `models.BooleanField` | `False / False` | `default=True` | Operational status |

- **Constraints & Indexes**:
  - `UniqueConstraint(fields=['department', 'name'], name='unique_dept_lab_name')`
  - `UniqueConstraint(fields=['building', 'room_number'], name='unique_building_room')`
- **Validation Rules**:
  - `in_charge` must hold the role `LAB_INCHARGE` or `ADMIN`.
  - `total_workstations` cannot exceed `seating_capacity`.

---

##### Model: `LabReservation` (`departments_labreservation`)
Time-slot based room/space reservation to prevent scheduling conflicts for classes, exams, or student team practicals.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `laboratory` | `models.ForeignKey` | `False / False` | `to='Laboratory'`, `on_delete=models.CASCADE`, `related_name='reservations'` | Target laboratory |
| `requested_by` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.CASCADE`, `related_name='lab_reservations'` | User submitting booking |
| `title` | `models.CharField` | `False / False` | `max_length=200` | Event / practical title |
| `purpose` | `models.TextField` | `False / False` | - | Justification & course/project details |
| `reservation_date` | `models.DateField` | `False / False` | `db_index=True` | Date of the reservation |
| `start_time` | `models.TimeField` | `False / False` | - | Slot starting time |
| `end_time` | `models.TimeField` | `False / False` | - | Slot ending time |
| `expected_attendees` | `models.PositiveIntegerField` | `False / False` | `default=1` | Headcount of participants |
| `status` | `models.CharField` | `False / False` | `max_length=20`, `choices=ReservationStatus.choices`, `default='PENDING'`, `db_index=True` | Booking state |
| `approved_by` | `models.ForeignKey` | `True / True` | `to='users.User'`, `on_delete=models.SET_NULL`, `related_name='approved_lab_reservations'` | In-charge/Admin approver |
| `decision_notes` | `models.TextField` | `True / True` | - | Remarks by approving authority |
| `created_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Submission timestamp |

- **Status Choices (`ReservationStatus`)**:
  - `PENDING = 'PENDING', 'Pending Review'`
  - `APPROVED = 'APPROVED', 'Approved / Confirmed'`
  - `REJECTED = 'REJECTED', 'Rejected'`
  - `CANCELLED = 'CANCELLED', 'Cancelled by User'`
- **Status Transitions**:
  - `PENDING` $\rightarrow$ `APPROVED` (by Lab In-Charge or Admin)
  - `PENDING` $\rightarrow$ `REJECTED` (by Lab In-Charge or Admin)
  - `PENDING` $\rightarrow$ `CANCELLED` (by requester before approval)
  - `APPROVED` $\rightarrow$ `CANCELLED` (by Admin or requester with reason)
- **Validation Rules**:
  - `end_time` must be strictly after `start_time`.
  - `reservation_date` cannot be in the past (`reservation_date >= timezone.now().date()`).
  - `expected_attendees` cannot exceed `laboratory.seating_capacity`.
  - **No-Overlap Constraint**: For the same `laboratory` and `reservation_date`, no two active (`APPROVED` or `PENDING`) reservations can have overlapping `(start_time, end_time)`. Checked in Django `clean()` and database partial exclusion / overlap indexes.

---

#### 3.3 Module: `apps.inventory`

##### Model: `ResourceCategory` (`inventory_resourcecategory`)
High-level classification distinguishing between durable serialized apparatus and batch-consumed items.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `name` | `models.CharField` | `False / False` | `max_length=100`, `unique=True` | Category name (e.g., "Oscilloscopes", "Development Boards") |
| `slug` | `models.SlugField` | `False / False` | `max_length=120`, `unique=True` | URL-safe slug identifier |
| `description` | `models.TextField` | `True / True` | - | Category details & safety classifications |
| `is_consumable` | `models.BooleanField` | `False / False` | `default=False`, `db_index=True` | `False` = Durable Serialized Asset; `True` = Batch Consumable |
| `created_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Creation timestamp |

- **Relationships**:
  - `resources`: One-to-Many with `Resource` (when `is_consumable=False`).
  - `consumable_items`: One-to-Many with `ConsumableItem` (when `is_consumable=True`).

---

##### Model: `Resource` (`inventory_resource`)
Individual physical, serialized assets (durable lab equipment, instruments, test kits, development boards).

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `asset_tag` | `models.CharField` | `False / False` | `max_length=50`, `unique=True`, `db_index=True` | Institutional barcode / QR tag (e.g., "TAG-CSE-OSC-010") |
| `name` | `models.CharField` | `False / False` | `max_length=200`, `db_index=True` | Equipment name (e.g. "Rigol DS1054Z 50MHz Oscilloscope") |
| `category` | `models.ForeignKey` | `False / False` | `to='ResourceCategory'`, `on_delete=models.PROTECT`, `related_name='resources'` | Classification category |
| `laboratory` | `models.ForeignKey` | `False / False` | `to='departments.Laboratory'`, `on_delete=models.PROTECT`, `related_name='resources'` | Physical home laboratory |
| `brand_model` | `models.CharField` | `True / True` | `max_length=150` | Manufacturer & model number |
| `serial_number` | `models.CharField` | `True / True` | `max_length=100`, `db_index=True` | Manufacturer serial number |
| `specifications` | `models.JSONField` | `False / False` | `default=dict`, `blank=True` | Key-value technical specifications (e.g., `{"bandwidth": "50MHz", "channels": 4}`) |
| `status` | `models.CharField` | `False / False` | `max_length=25`, `choices=ResourceStatus.choices`, `default='AVAILABLE'`, `db_index=True` | Availability lifecycle state |
| `condition` | `models.CharField` | `False / False` | `max_length=20`, `choices=Condition.choices`, `default='GOOD'`, `db_index=True` | Physical & operational condition |
| `storage_location` | `models.CharField` | `False / False` | `max_length=150` | Physical storage rack/shelf/cabinet (e.g., "Cabinet A, Shelf 2") |
| `purchase_date` | `models.DateField` | `True / True` | - | Procurement date |
| `warranty_expiry` | `models.DateField` | `True / True` | - | Warranty expiration date |
| `purchase_cost` | `models.DecimalField` | `True / True` | `max_digits=12`, `decimal_places=2` | Purchase cost in local currency |
| `image` | `models.ImageField` | `True / True` | `upload_to='resources/images/'` | Equipment photograph |
| `user_manual` | `models.FileField` | `True / True` | `upload_to='resources/manuals/'` | PDF datasheet or operational manual |
| `created_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Added timestamp |
| `updated_at` | `models.DateTimeField` | `False / False` | `auto_now=True` | Updated timestamp |

- **Resource Status Choices (`ResourceStatus`)**:
  - `AVAILABLE = 'AVAILABLE', 'Available for Borrowing'`
  - `RESERVED = 'RESERVED', 'Reserved for Confirmed Request'`
  - `ISSUED = 'ISSUED', 'Currently Checked Out'`
  - `IN_MAINTENANCE = 'IN_MAINTENANCE', 'Under Inspection / Repair'`
  - `DECOMMISSIONED = 'DECOMMISSIONED', 'Retired / Scrapped'`
- **Condition Choices (`Condition`)**:
  - `EXCELLENT = 'EXCELLENT', 'Excellent / Like-New'`
  - `GOOD = 'GOOD', 'Good / Fully Functional'`
  - `FAIR = 'FAIR', 'Fair / Minor Wear'`
  - `DAMAGED = 'DAMAGED', 'Damaged / Needs Service'`
- **Status Transitions**:
  - `AVAILABLE` $\rightarrow$ `RESERVED` (when borrowing request is endorsed & scheduled)
  - `RESERVED` $\rightarrow$ `ISSUED` (upon physical dispatch by Lab In-Charge)
  - `RESERVED` $\rightarrow$ `AVAILABLE` (if scheduled request is cancelled)
  - `ISSUED` $\rightarrow$ `AVAILABLE` (upon return in `EXCELLENT`/`GOOD`/`FAIR` condition)
  - `ISSUED` $\rightarrow$ `IN_MAINTENANCE` (upon return in `DAMAGED` condition)
  - `AVAILABLE` $\rightarrow$ `IN_MAINTENANCE` (upon defect reported during routine check)
  - `IN_MAINTENANCE` $\rightarrow$ `AVAILABLE` (after repair ticket resolution & sign-off)
  - `IN_MAINTENANCE` $\rightarrow$ `DECOMMISSIONED` (if deemed beyond economical repair)
- **Constraints & Indexes**:
  - `UniqueConstraint(fields=['asset_tag'], name='unique_resource_asset_tag')`
  - `Index(fields=['laboratory', 'status'], name='idx_res_lab_status')`
  - `Index(fields=['category', 'status'], name='idx_res_cat_status')`
- **Validation Rules**:
  - Category must have `is_consumable=False`.
  - `asset_tag` must be unique across all resources.

---

##### Model: `ConsumableItem` (`inventory_consumableitem`)
Batch-tracked items depleted upon use (e.g., resistors, solder wire, IC chips, sensor breakouts, cleaning chemicals).

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `item_code` | `models.CharField` | `False / False` | `max_length=50`, `unique=True`, `db_index=True` | Stock Keeping Code (e.g., "CON-RES-220E") |
| `name` | `models.CharField` | `False / False` | `max_length=200`, `db_index=True` | Consumable item name |
| `category` | `models.ForeignKey` | `False / False` | `to='ResourceCategory'`, `on_delete=models.PROTECT`, `related_name='consumable_items'` | Classification category |
| `laboratory` | `models.ForeignKey` | `False / False` | `to='departments.Laboratory'`, `on_delete=models.PROTECT`, `related_name='consumables'` | Storage laboratory |
| `unit_of_measure` | `models.CharField` | `False / False` | `max_length=20`, `choices=UnitOfMeasure.choices`, `default='PIECE'` | Unit of measurement |
| `quantity_on_hand` | `models.PositiveIntegerField` | `False / False` | `default=0` | Current available count/quantity |
| `minimum_threshold` | `models.PositiveIntegerField` | `False / False` | `default=10` | Low-stock alert trigger level |
| `unit_cost` | `models.DecimalField` | `True / True` | `max_digits=10`, `decimal_places=2` | Unit price |
| `storage_location` | `models.CharField` | `False / False` | `max_length=150` | Storage bin / drawer (e.g. "Drawer C4, Component Bay") |
| `updated_at` | `models.DateTimeField` | `False / False` | `auto_now=True` | Last stock adjustment timestamp |

- **Unit of Measure Choices (`UnitOfMeasure`)**:
  - `PIECE = 'PIECE', 'Piece / Unit'`
  - `BOX = 'BOX', 'Box / Pack'`
  - `METRE = 'METRE', 'Metre'`
  - `ROLL = 'ROLL', 'Roll'`
  - `LITRE = 'LITRE', 'Litre'`
- **Validation Rules**:
  - Category must have `is_consumable=True`.
  - `quantity_on_hand` cannot be negative.

---

##### Model: `ConsumableDisbursement` (`inventory_consumabledisbursement`)
Immutable ledger record for consumable item issuance to students/faculty.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `consumable` | `models.ForeignKey` | `False / False` | `to='ConsumableItem'`, `on_delete=models.CASCADE`, `related_name='disbursements'` | Disbursed stock item |
| `disbursed_to` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.PROTECT`, `related_name='consumables_received'` | Student or faculty recipient |
| `disbursed_by` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.PROTECT`, `related_name='consumables_disbursed'` | Lab in-charge issuing stock |
| `quantity` | `models.PositiveIntegerField` | `False / False` | - | Quantity disbursed |
| `purpose` | `models.CharField` | `False / False` | `max_length=255` | Academic / project justification |
| `disbursed_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True`, `db_index=True` | Disbursement timestamp |

- **Validation Rules**:
  - `quantity` must be $> 0$ and $\le \text{consumable.quantity\_on\_hand}$.
  - Automatically deducts `quantity` from `consumable.quantity_on_hand` in an atomic database transaction (`select_for_update`).

---

#### 3.4 Module: `apps.requests`

##### Model: `BorrowingRequest` (`requests_borrowingrequest`)
Root requisition entity encapsulating the multi-tier checkout lifecycle.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `tracking_code` | `models.CharField` | `False / False` | `max_length=32`, `unique=True`, `db_index=True` | Human-friendly tracking number (e.g. "REQ-202611-0042") |
| `requester` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.CASCADE`, `related_name='borrowing_requests'` | Student or faculty borrower |
| `resource` | `models.ForeignKey` | `False / False` | `to='inventory.Resource'`, `on_delete=models.PROTECT`, `related_name='borrowing_requests'` | Physical equipment requested |
| `purpose_type` | `models.CharField` | `False / False` | `max_length=30`, `choices=PurposeType.choices`, `default='COURSEWORK'` | Purpose category |
| `project_title` | `models.CharField` | `False / False` | `max_length=255` | Name of coursework lab / project |
| `project_guide` | `models.ForeignKey` | `True / True` | `to='users.User'`, `on_delete=models.SET_NULL`, `related_name='guided_requests'` | Faculty mentor / supervisor |
| `requested_start` | `models.DateTimeField` | `False / False` | - | Borrow start datetime |
| `requested_end` | `models.DateTimeField` | `False / False` | - | Expected return datetime |
| `status` | `models.CharField` | `False / False` | `max_length=30`, `choices=RequestStatus.choices`, `default='DRAFT'`, `db_index=True` | Current lifecycle state |
| `cancellation_reason` | `models.TextField` | `True / True` | - | Reason if cancelled |
| `created_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Submission date |
| `updated_at` | `models.DateTimeField` | `False / False` | `auto_now=True` | Last status update |

- **Purpose Choices (`PurposeType`)**:
  - `COURSEWORK = 'COURSEWORK', 'Lab Coursework / Practical'`
  - `FINAL_YEAR_PROJECT = 'FINAL_YEAR_PROJECT', 'Final Year Capstone Project'`
  - `RESEARCH = 'RESEARCH', 'Faculty / Scholar Research'`
  - `HACKATHON = 'HACKATHON', 'Department Hackathon / Competition'`
  - `WORKSHOP = 'WORKSHOP', 'Workshop / Seminar'`
- **Request Status Choices (`RequestStatus`)**:
  - `DRAFT = 'DRAFT', 'Draft Saved'`
  - `SUBMITTED = 'SUBMITTED', 'Submitted - Awaiting Faculty Endorsement'`
  - `FACULTY_ENDORSED = 'FACULTY_ENDORSED', 'Endorsed by Faculty - Awaiting Lab Dispatch'`
  - `FACULTY_REJECTED = 'FACULTY_REJECTED', 'Rejected by Faculty Guide'`
  - `DISPATCHED = 'DISPATCHED', 'Equipment Dispatched & In-Use'`
  - `DISPATCH_REJECTED = 'DISPATCH_REJECTED', 'Rejected by Lab In-Charge'`
  - `RETURNED = 'RETURNED', 'Returned & Completed'`
  - `OVERDUE = 'OVERDUE', 'Return Past Due'`
  - `CANCELLED = 'CANCELLED', 'Cancelled by Requester'`
- **State Machine Transitions**:
  ```mermaid
  stateDiagram-v2
      [*] --> DRAFT : Student drafts request
      DRAFT --> SUBMITTED : Student submits
      SUBMITTED --> FACULTY_REJECTED : Faculty denies
      SUBMITTED --> FACULTY_ENDORSED : Faculty endorses
      FACULTY_ENDORSED --> DISPATCH_REJECTED : Lab in-charge denies
      FACULTY_ENDORSED --> DISPATCHED : Lab in-charge dispatches
      DISPATCHED --> OVERDUE : requested_end passed without return
      DISPATCHED --> RETURNED : Asset returned & inspected
      OVERDUE --> RETURNED : Asset returned & penalty assessed
      DRAFT --> CANCELLED : Withdrawn by user
      SUBMITTED --> CANCELLED : Withdrawn by user
      FACULTY_REJECTED --> [*]
      DISPATCH_REJECTED --> [*]
      RETURNED --> [*]
      CANCELLED --> [*]
  ```
- **Constraints & Indexes**:
  - `UniqueConstraint(fields=['tracking_code'], name='unique_request_tracking_code')`
  - `Index(fields=['requester', 'status'], name='idx_req_requester_status')`
  - `Index(fields=['resource', 'status'], name='idx_req_resource_status')`
- **Validation Rules**:
  - If `requester.role == 'STUDENT'`, `project_guide` is required and must have `role == 'FACULTY'`.
  - If `requester.role == 'FACULTY'`, auto-transitions directly from `SUBMITTED` $\rightarrow$ `FACULTY_ENDORSED` (self-endorsed).
  - `requested_end` must be strictly after `requested_start`.
  - Duration cannot exceed maximum borrowing threshold (e.g. 14 calendar days for students).

---

##### Model: `FacultyEndorsement` (`requests_facultyendorsement`)
Records the academic evaluation and approval/rejection by the project supervisor.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `request` | `models.OneToOneField` | `False / False` | `to='BorrowingRequest'`, `on_delete=models.CASCADE`, `related_name='endorsement'` | Associated request (1:1) |
| `endorsed_by` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.PROTECT`, `related_name='endorsements_made'` | Faculty member |
| `decision` | `models.CharField` | `False / False` | `max_length=20`, `choices=[('ENDORSED', 'Endorsed'), ('REJECTED', 'Rejected')]` | Endorsement outcome |
| `comments` | `models.TextField` | `True / True` | - | Faculty remarks / instructions |
| `decision_date` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Timestamp of decision |

- **Validation Rules**:
  - `endorsed_by` must match `request.project_guide` (or be a department `ADMIN`).
  - When saved with `ENDORSED`, updates `request.status` to `FACULTY_ENDORSED`.
  - When saved with `REJECTED`, updates `request.status` to `FACULTY_REJECTED`.

---

##### Model: `DispatchRecord` (`requests_dispatchrecord`)
Physical custody transfer from lab technician/in-charge to student/faculty.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `request` | `models.OneToOneField` | `False / False` | `to='BorrowingRequest'`, `on_delete=models.CASCADE`, `related_name='dispatch_record'` | Associated request (1:1) |
| `dispatched_by` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.PROTECT`, `related_name='dispatches_performed'` | Staff issuing item |
| `dispatched_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Physical checkout timestamp |
| `initial_condition` | `models.CharField` | `False / False` | `max_length=20`, `choices=Condition.choices`, `default='GOOD'` | Condition verified at dispatch |
| `handover_notes` | `models.TextField` | `True / True` | - | Accessories included (probes, cables, power supply) |
| `borrower_acknowledged` | `models.BooleanField` | `False / False` | `default=True` | Physical sign-off receipt verified |

- **Validation Rules**:
  - `dispatched_by` must hold role `LAB_INCHARGE` or `ADMIN`.
  - Updates `request.status` to `DISPATCHED`.
  - Updates `request.resource.status` to `ISSUED`.

---

##### Model: `ReturnRecord` (`requests_returnrecord`)
Physical custody check-in, condition audit, and damages assessment upon return.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `request` | `models.OneToOneField` | `False / False` | `to='BorrowingRequest'`, `on_delete=models.CASCADE`, `related_name='return_record'` | Associated request (1:1) |
| `received_by` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.PROTECT`, `related_name='returns_processed'` | Staff accepting return |
| `returned_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Physical check-in timestamp |
| `return_condition` | `models.CharField` | `False / False` | `max_length=20`, `choices=Condition.choices` | Inspected condition |
| `damages_noted` | `models.TextField` | `True / True` | - | Description of any missing parts or breakage |
| `is_late` | `models.BooleanField` | `False / False` | `default=False` | True if returned past `requested_end` |
| `overdue_days` | `models.PositiveIntegerField` | `False / False` | `default=0` | Count of overdue days |
| `penalty_amount` | `models.DecimalField` | `False / False` | `max_digits=8`, `decimal_places=2`, `default=0.00` | Late fine or repair assessment |
| `auto_maintenance_ticket_created` | `models.BooleanField` | `False / False` | `default=False` | Flag indicating repair ticket opened |

- **Validation & Automated Business Rules**:
  - `received_by` must hold role `LAB_INCHARGE` or `ADMIN`.
  - Compares `returned_at` with `request.requested_end`: if `returned_at > request.requested_end`, sets `is_late=True` and calculates `overdue_days`.
  - Updates `request.status` to `RETURNED`.
  - If `return_condition == 'DAMAGED'`, automatically:
    1. Sets `request.resource.status = 'IN_MAINTENANCE'`.
    2. Creates an associated `MaintenanceTicket` with `severity='HIGH'`, linking `damages_noted`.
    3. Sets `auto_maintenance_ticket_created = True`.
  - If `return_condition in ['EXCELLENT', 'GOOD', 'FAIR']`:
    1. Sets `request.resource.status = 'AVAILABLE'`.
    2. Updates `request.resource.condition = return_condition`.

---

#### 3.5 Module: `apps.maintenance`

##### Model: `MaintenanceTicket` (`maintenance_maintenanceticket`)
Breakdown and repair incident management for individual equipment assets.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `ticket_number` | `models.CharField` | `False / False` | `max_length=32`, `unique=True`, `db_index=True` | Ticket code (e.g., "MNT-202611-0015") |
| `resource` | `models.ForeignKey` | `False / False` | `to='inventory.Resource'`, `on_delete=models.CASCADE`, `related_name='maintenance_tickets'` | Defective asset |
| `reported_by` | `models.ForeignKey` | `True / True` | `to='users.User'`, `on_delete=models.SET_NULL`, `related_name='tickets_reported'` | Student, faculty, or technician |
| `origin_return_record` | `models.OneToOneField` | `True / True` | `to='requests.ReturnRecord'`, `on_delete=models.SET_NULL`, `related_name='maintenance_ticket'` | Originating return if damaged |
| `title` | `models.CharField` | `False / False` | `max_length=200` | Brief fault summary |
| `description` | `models.TextField` | `False / False` | - | Detailed fault symptoms & diagnostics |
| `severity` | `models.CharField` | `False / False` | `max_length=20`, `choices=Severity.choices`, `default='MEDIUM'`, `db_index=True` | Defect severity level |
| `status` | `models.CharField` | `False / False` | `max_length=25`, `choices=MaintenanceStatus.choices`, `default='OPEN'`, `db_index=True` | Repair progress status |
| `created_at` | `models.DateTimeField` | `False / False` | `auto_now_add=True` | Ticket opened date |
| `updated_at` | `models.DateTimeField` | `False / False` | `auto_now=True` | Last status change |
| `resolved_at` | `models.DateTimeField` | `True / True` | - | Repair sign-off timestamp |

- **Severity Choices (`Severity`)**:
  - `LOW = 'LOW', 'Low - Minor cosmetic or calibration'`
  - `MEDIUM = 'MEDIUM', 'Medium - Degraded functionality'`
  - `HIGH = 'HIGH', 'High - Inoperable / Broken'`
  - `CRITICAL = 'CRITICAL', 'Critical - Safety hazard / Short circuit'`
- **Maintenance Status Choices (`MaintenanceStatus`)**:
  - `OPEN = 'OPEN', 'Ticket Logged - Awaiting Diagnosis'`
  - `UNDER_DIAGNOSIS = 'UNDER_DIAGNOSIS', 'Technician Diagnosing'`
  - `UNDER_REPAIR = 'UNDER_REPAIR', 'Active Bench Repair'`
  - `WAITING_PARTS = 'WAITING_PARTS', 'Awaiting Spare Parts / Vendor'`
  - `RESOLVED = 'RESOLVED', 'Repaired & Verified OK'`
  - `SCRAPPED = 'SCRAPPED', 'Irreparable - Asset Scrapped'`
- **Status Transitions**:
  - `OPEN` $\rightarrow$ `UNDER_DIAGNOSIS` $\rightarrow$ `UNDER_REPAIR` / `WAITING_PARTS`
  - `UNDER_REPAIR` $\rightarrow$ `RESOLVED` (resource transitions back to `AVAILABLE`)
  - `UNDER_DIAGNOSIS` / `UNDER_REPAIR` $\rightarrow$ `SCRAPPED` (resource transitions to `DECOMMISSIONED`)
- **Constraints & Indexes**:
  - `UniqueConstraint(fields=['ticket_number'], name='unique_mnt_ticket_number')`
  - `Index(fields=['resource', 'status'], name='idx_mnt_resource_status')`

---

##### Model: `RepairHistory` (`maintenance_repairhistory`)
Itemized line-item log of labor, parts replaced, vendor costs, and sign-offs for a maintenance ticket.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `ticket` | `models.ForeignKey` | `False / False` | `to='MaintenanceTicket'`, `on_delete=models.CASCADE`, `related_name='repair_history'` | Parent maintenance ticket |
| `action_taken` | `models.CharField` | `False / False` | `max_length=255` | Repair action (e.g., "Replaced electrolytic capacitors") |
| `parts_replaced` | `models.TextField` | `True / True` | - | Part numbers and components fitted |
| `repair_type` | `models.CharField` | `False / False` | `max_length=30`, `choices=RepairType.choices`, `default='INTERNAL'` | Repair source |
| `technician_name` | `models.CharField` | `False / False` | `max_length=150` | Technician or external agency name |
| `labor_cost` | `models.DecimalField` | `False / False` | `max_digits=10`, `decimal_places=2`, `default=0.00` | Labor cost |
| `parts_cost` | `models.DecimalField` | `False / False` | `max_digits=10`, `decimal_places=2`, `default=0.00` | Material/parts cost |
| `total_cost` | `models.DecimalField` | `False / False` | `max_digits=10`, `decimal_places=2`, `default=0.00` | Computed total (`labor_cost + parts_cost`) |
| `invoice_number` | `models.CharField` | `True / True` | `max_length=100` | Vendor invoice / work order reference |
| `completion_date` | `models.DateField` | `False / False` | - | Date service completed |
| `post_repair_condition` | `models.CharField` | `False / False` | `max_length=20`, `choices=Condition.choices`, `default='GOOD'` | Condition post-test |
| `verified_by` | `models.ForeignKey` | `False / False` | `to='users.User'`, `on_delete=models.PROTECT`, `related_name='repairs_verified'` | Lab In-Charge who tested apparatus |

- **Repair Type Choices (`RepairType`)**:
  - `INTERNAL = 'INTERNAL', 'Internal Department Technician'`
  - `VENDOR = 'VENDOR', 'Third-Party Service Vendor'`
  - `OEM_WARRANTY = 'OEM_WARRANTY', 'Manufacturer Warranty Claim'`
- **Validation Rules**:
  - `total_cost` is validated to equal `labor_cost + parts_cost`.
  - When verified, closes or progresses `MaintenanceTicket` and updates `Resource.condition`.

---

#### 3.6 Module: `apps.core` (Audit Logging)

##### Model: `AuditLog` (`core_auditlog`)
Append-only tamper-evident audit ledger capturing sensitive transactions and custody state mutations.

| Field Name | Django ORM Field Type | Null / Blank | Constraints & Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `models.UUIDField` | `False / False` | `primary_key=True`, `default=uuid.uuid4`, `editable=False` | Primary Key |
| `timestamp` | `models.DateTimeField` | `False / False` | `auto_now_add=True`, `db_index=True` | Exact transaction timestamp |
| `actor` | `models.ForeignKey` | `True / True` | `to='users.User'`, `on_delete=models.SET_NULL`, `related_name='audit_entries'` | Performing user |
| `action` | `models.CharField` | `False / False` | `max_length=50`, `choices=AuditAction.choices`, `db_index=True` | Action performed |
| `target_model` | `models.CharField` | `False / False` | `max_length=100`, `db_index=True` | Target entity name (e.g. "Resource") |
| `target_object_id` | `models.CharField` | `False / False` | `max_length=100`, `db_index=True` | Target entity UUID |
| `target_repr` | `models.CharField` | `False / False` | `max_length=255` | Human string representation |
| `ip_address` | `models.GenericIPAddressField` | `True / True` | - | Originating client IP |
| `changes` | `models.JSONField` | `False / False` | `default=dict` | Before & After delta snapshot |

- **Action Choices (`AuditAction`)**:
  - `CREATE = 'CREATE', 'Created Record'`
  - `UPDATE = 'UPDATE', 'Updated Record'`
  - `DELETE = 'DELETE', 'Deleted Record'`
  - `ENDORSE = 'ENDORSE', 'Faculty Endorsement'`
  - `DISPATCH = 'DISPATCH', 'Equipment Dispatched'`
  - `RETURN = 'RETURN', 'Equipment Returned'`
  - `DEFECT_LOGGED = 'DEFECT_LOGGED', 'Maintenance Defect Reported'`
  - `LOGIN = 'LOGIN', 'User Logged In'`
- **Constraints & Indexes**:
  - `Index(fields=['target_model', 'target_object_id'], name='idx_audit_target')`
  - `Index(fields=['actor', 'timestamp'], name='idx_audit_actor_time')`

---

### 4. Database Integrity, PostgreSQL Features & Indexes Summary

1. **Primary Keys**:
   - All models use PostgreSQL-native `UUIDField` with `default=uuid.uuid4` to prevent sequential enumeration attacks and ease distributed data replication.
2. **Foreign Key Integrity**:
   - High-value transactional references use `on_delete=models.PROTECT` (e.g., cannot delete a `Resource` that has active borrow requests or maintenance records; cannot delete a `User` who disbursed stock).
   - Structural cascades are restricted to logical child entities (`LabReservation` under `Laboratory`, `FacultyEndorsement` under `BorrowingRequest`).
3. **JSONB Support**:
   - `Resource.specifications` and `AuditLog.changes` utilize PostgreSQL binary JSON (`JSONB`), supporting arbitrary key-value indexing and flexible device attributes without altering table schemas.
4. **Concurrency Handling**:
   - Stock deductions on `ConsumableItem` and resource state locking on `BorrowingRequest` execution employ Django `select_for_update()` inside atomic transactions to eliminate race conditions.
5. **Double-Booking Prevention**:
   - `LabReservation` time slots are protected through overlapping datetime validation:
     $$\text{Conflict}: (\text{NewStart} < \text{ExistingEnd}) \land (\text{NewEnd} > \text{ExistingStart})$$
     enforced both in Django model `clean()` and via database unique constraint indexes.
