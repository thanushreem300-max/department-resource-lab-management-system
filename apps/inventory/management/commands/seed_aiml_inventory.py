from django.core.management.base import BaseCommand
from django.db import transaction

from apps.departments.models import Department, Laboratory
from apps.inventory.models import InstalledSoftware, Resource, ResourceCategory


CONFIRMED_CATEGORIES = [
    ('Computer Equipment', 'computer-equipment', 'Desktop workstations and computing systems'),
    ('Audio & Visual Equipment', 'audio-visual-equipment', 'Projectors, amplifiers, and audio systems'),
    ('Networking Equipment', 'networking-equipment', 'Wireless access points and network hardware'),
    ('Printers & Peripherals', 'printers-peripherals', 'Printers, scanners, and office peripherals'),
    ('Power & Cooling Infrastructure', 'power-cooling-infrastructure', 'UPS, batteries, and air conditioning units'),
    ('Electronics & Embedded Equipment', 'electronics-embedded-equipment', 'Lab trainers, oscilloscopes, power supplies, and evaluation boards'),
]

CONFIRMED_RESOURCES = [
    # John McCarthy Laboratory — Room 721A
    ('AIML-LAB-721A', 'BIT-AIML-721A-01', 'Desktop Computer', 'Computer Equipment', 'Dell', 'OptiPlex 5090', 'i7 11th Gen, 16GB RAM, 250GB SSD + 1TB HDD', 31),
    ('AIML-LAB-721A', 'BIT-AIML-721A-02', 'Desktop Computer', 'Computer Equipment', 'Dell', 'OptiPlex 7010', 'i7-13700, 16GB RAM, 512GB SSD', 10),
    ('AIML-LAB-721A', 'BIT-AIML-721A-03', 'Projector', 'Audio & Visual Equipment', 'Epson', 'EB-E01', 'Projector', 1),
    ('AIML-LAB-721A', 'BIT-AIML-721A-04', 'Wi-Fi Access Point', 'Networking Equipment', 'D-Link', '', 'Wireless networking equipment', 1),
    ('AIML-LAB-721A', 'BIT-AIML-721A-05', 'Mixer Amplifier', 'Audio & Visual Equipment', 'AHUJA', '', 'Audio equipment', 1),
    ('AIML-LAB-721A', 'BIT-AIML-721A-06', 'Ceiling Speaker', 'Audio & Visual Equipment', '', '', 'Audio equipment', 6),
    ('AIML-LAB-721A', 'BIT-AIML-721A-07', 'Air Conditioner', 'Power & Cooling Infrastructure', 'Blue Star', '', '3 ton inverter AC', 1),
    ('AIML-LAB-721A', 'BIT-AIML-721A-08', 'Air Conditioner', 'Power & Cooling Infrastructure', 'Blue Star', '', '2 ton inverter AC', 1),
    ('AIML-LAB-721A', 'BIT-AIML-721A-09', 'Online UPS', 'Power & Cooling Infrastructure', 'HM Systems', '', '20 KVA', 1),
    ('AIML-LAB-721A', 'BIT-AIML-721A-10', 'Tubular Battery', 'Power & Cooling Infrastructure', 'Exide', 'EL', '75AH', 20),

    # A.M. Turing Laboratory — Room 721B
    ('AIML-LAB-721B', 'BIT-AIML-721B-01', 'Desktop Computer', 'Computer Equipment', 'Dell', 'OptiPlex 5090', 'i7 11th Gen, 16GB RAM, 250GB SSD + 1TB HDD', 20),
    ('AIML-LAB-721B', 'BIT-AIML-721B-02', 'Desktop Computer', 'Computer Equipment', 'Dell', 'OptiPlex 7010', 'i7-13700, 16GB RAM, 512GB SSD', 7),
    ('AIML-LAB-721B', 'BIT-AIML-721B-03', 'Digital IC Trainer Kit', 'Electronics & Embedded Equipment', '', '', 'Digital electronics trainer', 15),
    ('AIML-LAB-721B', 'BIT-AIML-721B-04', 'Oscilloscope', 'Electronics & Embedded Equipment', '', 'CRO Dual Trace', '30MHz, 2-channel', 6),
    ('AIML-LAB-721B', 'BIT-AIML-721B-05', 'Regulated Power Supply', 'Electronics & Embedded Equipment', '', '', 'Dual channel, 0–30V, 2A', 2),
    ('AIML-LAB-721B', 'BIT-AIML-721B-06', 'DC Power Supply', 'Electronics & Embedded Equipment', '', '', 'Fixed +5V/+12V, 500mA', 4),
    ('AIML-LAB-721B', 'BIT-AIML-721B-07', 'DC Power Supply', 'Electronics & Embedded Equipment', '', '', 'Fixed -12V/+12V, 500mA', 4),
    ('AIML-LAB-721B', 'BIT-AIML-721B-08', 'Signal Generator', 'Electronics & Embedded Equipment', '', '', '3MHz', 5),
    ('AIML-LAB-721B', 'BIT-AIML-721B-09', 'IC Tester', 'Electronics & Embedded Equipment', '', '', 'Digital and Analog', 1),
    ('AIML-LAB-721B', 'BIT-AIML-721B-10', 'Digital Multimeter', 'Electronics & Embedded Equipment', 'MECO', '603', 'Digital multimeter', 5),
    ('AIML-LAB-721B', 'BIT-AIML-721B-11', 'Resistance Box', 'Electronics & Embedded Equipment', '', '', 'Decade Resistance Box, 6 dial', 8),
    ('AIML-LAB-721B', 'BIT-AIML-721B-12', 'ARM Evaluation Board', 'Electronics & Embedded Equipment', '', 'ALS-SDA-ARM7-06', 'ARM72148 with cable and adapter', 20),
    ('AIML-LAB-721B', 'BIT-AIML-721B-13', 'Printer / Scanner', 'Printers & Peripherals', 'HP', 'LaserJet M1005 MFP', 'Multifunction printer', 1),
    ('AIML-LAB-721B', 'BIT-AIML-721B-14', 'Projector', 'Audio & Visual Equipment', 'Epson', 'EB-E01', 'Projector', 1),
    ('AIML-LAB-721B', 'BIT-AIML-721B-15', 'Air Conditioner', 'Power & Cooling Infrastructure', 'Blue Star', '', '3 ton inverter AC', 1),
    ('AIML-LAB-721B', 'BIT-AIML-721B-16', 'Air Conditioner', 'Power & Cooling Infrastructure', 'Blue Star', '', '2 ton inverter AC', 1),
]

CONFIRMED_INSTALLED_SOFTWARE = [
    # John McCarthy Laboratory — Room 721A
    ('AIML-LAB-721A', 'Windows 10 Pro', '', ''),
    ('AIML-LAB-721A', 'Windows 11 Professional', '', ''),
    ('AIML-LAB-721A', 'Fedora', '', 'C/C++ and CG package'),
    ('AIML-LAB-721A', 'Anaconda 3', '5.2.0', ''),
    ('AIML-LAB-721A', 'Android Studio', '2022.1.1', ''),
    ('AIML-LAB-721A', 'Tableau', '2024.2', ''),
    ('AIML-LAB-721A', 'Power BI Desktop', '2.138.1452.0', ''),
    ('AIML-LAB-721A', 'MongoDB', '1.43.0', ''),

    # A.M. Turing Laboratory — Room 721B
    ('AIML-LAB-721B', 'Windows 10 Pro', '', ''),
    ('AIML-LAB-721B', 'Windows 11 Professional', '', ''),
    ('AIML-LAB-721B', 'Fedora', '', 'C/C++ and CG package'),
    ('AIML-LAB-721B', 'Anaconda 3', '5.2.0', ''),
    ('AIML-LAB-721B', 'PSpice', '', ''),
    ('AIML-LAB-721B', 'Oracle', '10G', ''),
    ('AIML-LAB-721B', 'Keil', '', ''),
    ('AIML-LAB-721B', 'Xilinx', '14.7', ''),
    ('AIML-LAB-721B', 'MongoDB', '1.43.0', ''),
]


class Command(BaseCommand):
    help = 'Register BIT AIML department, Room 721A & 721B laboratories, and confirmed physical inventory.'

    @transaction.atomic
    def handle(self, *args, **options):
        dept, _ = Department.objects.update_or_create(
            code='AIML',
            defaults={
                'name': 'Department of Artificial Intelligence & Machine Learning',
                'description': 'Department of Artificial Intelligence & Machine Learning, Bangalore Institute of Technology, Bengaluru.',
            },
        )

        lab_721a, _ = Laboratory.objects.update_or_create(
            code='AIML-LAB-721A',
            defaults={
                'department': dept,
                'name': 'John McCarthy Laboratory',
                'building': 'Main Block',
                'room_number': '721A',
                'seating_capacity': 41,
                'total_workstations': 41,
                'is_active': True,
            },
        )

        lab_721b, _ = Laboratory.objects.update_or_create(
            code='AIML-LAB-721B',
            defaults={
                'department': dept,
                'name': 'A.M. Turing Laboratory',
                'building': 'Main Block',
                'room_number': '721B',
                'seating_capacity': 27,
                'total_workstations': 27,
                'is_active': True,
            },
        )

        labs = {
            'AIML-LAB-721A': lab_721a,
            'AIML-LAB-721B': lab_721b,
        }

        categories = {}
        for cat_name, slug, desc in CONFIRMED_CATEGORIES:
            cat, _ = ResourceCategory.objects.update_or_create(
                slug=slug,
                defaults={
                    'name': cat_name,
                    'description': desc,
                    'is_consumable': False,
                },
            )
            categories[cat_name] = cat

        for lab_code, asset_tag, name, cat_name, brand, model_num, specs, qty in CONFIRMED_RESOURCES:
            lab = labs[lab_code]
            brand_model = f'{brand} {model_num}'.strip()
            Resource.objects.update_or_create(
                asset_tag=asset_tag,
                defaults={
                    'name': name,
                    'category': categories[cat_name],
                    'laboratory': lab,
                    'brand': brand,
                    'model_number': model_num,
                    'brand_model': brand_model or None,
                    'specifications': {'summary': specs},
                    'quantity': qty,
                    'available_quantity': qty,
                    'status': Resource.ResourceStatus.AVAILABLE,
                    'condition': Resource.Condition.GOOD,
                    'storage_location': f'Room {lab.room_number}',
                },
            )

        for lab_code, sw_name, version, notes in CONFIRMED_INSTALLED_SOFTWARE:
            InstalledSoftware.objects.update_or_create(
                laboratory=labs[lab_code],
                name=sw_name,
                defaults={
                    'version': version,
                    'notes': notes,
                },
            )

        self.stdout.write(
            self.style.SUCCESS(
                f'Seeded {dept.code} department, 2 laboratories, {len(CONFIRMED_RESOURCES)} resource records, '
                f'and {len(CONFIRMED_INSTALLED_SOFTWARE)} installed software records.'
            )
        )
