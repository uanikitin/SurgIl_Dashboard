# пустой файл или импорт моделей
# backend/models/__init__.py
from .wells import Well
from .events import Event
from .users import User
from .well_status import WellStatus
from .well_equipment import WellEquipment  # ← вот это важно
from .well_notes import WellNote
from .users import DashboardUser, DashboardLoginLog
from .reagent_inventory import ReagentInventorySnapshot

from .reagent_catalog import ReagentCatalog
from .reagents import ReagentSupply
from .reagent_inventory import ReagentInventorySnapshot
# backend/models/__init__.py

# from backend.db import Base

# здесь уже, вероятно, импортируются остальные модели
# например:
# from .well import Well
# from .event import Event
# ...

from .reagents import ReagentSupply  # ВОТ ТУТ, а не в backend/__init__.py

from .pressure_hourly import PressureHourly
from .pressure_latest import PressureLatest
from .lora_sensor import LoRaSensor, SensorInstallation
from .sensor_assignment import SensorAssignment
from .well_sub_status import WellSubStatus
from .chat_message_log import ChatMessageLog
from .chat_subgroup import ChatSubgroup, chat_subgroup_member
from .flow_analysis import FlowScenario, FlowCorrection, FlowResult
from .chart_annotation import ChartAnnotation
from .pressure_mask import PressureMask
from .map_object import MapObject
from .well_antenna_distance import WellAntennaDistance
from .sensor_daily_report import SensorDailyReport
from .well_daily import WellDaily
from .customer_baseline import CustomerBaseline
from .customer_report_block import CustomerReportBlock
from .comparison_set import ComparisonSet
from .comparison_curve import ComparisonCurve
from .period_report import PeriodReport
from .well_service_cycle import WellServiceCycle
from .segment_override import SegmentOverride
from .monthly_report_status import MonthlyReportStatus
from .document_checklist import DocumentChecklist
from .daily_production import DailyProduction