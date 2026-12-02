from django.contrib import admin

from apps.departments.models import Department, LabReservation, Laboratory


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'hod', 'created_at')
    search_fields = ('code', 'name', 'hod__username', 'hod__university_id')


@admin.register(Laboratory)
class LaboratoryAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'department', 'building', 'room_number', 'in_charge', 'is_active')
    list_filter = ('department', 'is_active', 'building')
    search_fields = ('code', 'name', 'room_number', 'in_charge__university_id')


@admin.register(LabReservation)
class LabReservationAdmin(admin.ModelAdmin):
    list_display = ('title', 'laboratory', 'requested_by', 'reservation_date', 'start_time', 'end_time', 'status')
    list_filter = ('status', 'laboratory', 'reservation_date')
    search_fields = ('title', 'requested_by__university_id', 'laboratory__code')
