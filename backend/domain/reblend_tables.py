from sqlalchemy import (CheckConstraint, Column, DateTime, Float, ForeignKey, Integer,
                        JSON, String, Table, UniqueConstraint)

from core.db import metadata

# 试拌筛单：按场区收集，每张对应一张发料（称量）单。
# 同一发料单允许补录/改版多次，拟合时只取最新 revision。
trials = Table(
    "trial_sieve_reports", metadata,
    Column("code", String(40), primary_key=True),
    Column("zone_code", String(24), ForeignKey("playing_zones.code"), nullable=False, index=True),
    Column("ticket_code", String(24), ForeignKey("refill_tickets.code"), nullable=False, index=True),
    Column("revision", Integer, nullable=False, default=1, server_default="1"),
    Column("fine_g", Integer, nullable=False),
    Column("medium_g", Integer, nullable=False),
    Column("coarse_g", Integer, nullable=False),
    Column("foreign_g", Integer, nullable=False, default=0, server_default="0"),
    Column("zero_mode", String(20), nullable=False, default="below_limit", server_default="below_limit"),
    Column("note", String(200)),
    Column("created_by", String(80), nullable=False),
    Column("created_at", DateTime, nullable=False),
    UniqueConstraint("ticket_code", "revision", name="uq_trial_ticket_rev"),
    CheckConstraint("revision > 0"),
    CheckConstraint("fine_g >= 0 AND medium_g >= 0 AND coarse_g >= 0 AND foreign_g >= 0"),
)

# 新料三档拟合配比的启用回执（发布记录）。只追加，不覆盖标称占比。
calibrations = Table(
    "fresh_calibrations", metadata,
    Column("code", String(40), primary_key=True),
    Column("zone_code", String(24), ForeignKey("playing_zones.code"), nullable=False, index=True),
    Column("fine", Float, nullable=False),
    Column("medium", Float, nullable=False),
    Column("coarse", Float, nullable=False),
    # 最大余数法圆整后的整数百分点，三档合计 100，便于展示与下游使用。
    Column("fine_pt", Integer, nullable=False),
    Column("medium_pt", Integer, nullable=False),
    Column("coarse_pt", Integer, nullable=False),
    Column("fit_error", Float, nullable=False),
    Column("nominal_error", Float, nullable=False),
    Column("improvement", Float, nullable=False),
    Column("blind_ticket_code", String(24), nullable=False),
    Column("training_ticket_codes", JSON, nullable=False),
    Column("basis", String(64), nullable=False),
    Column("sample_rev", Integer, nullable=False, default=0, server_default="0"),
    Column("compute_token", String(50), nullable=True, unique=True),
    Column("idempotency_key", String(80), nullable=True, unique=True),
    Column("state", String(20), nullable=False, default="published", server_default="published"),
    Column("detail", JSON),
    Column("published_by", String(80), nullable=False),
    Column("published_at", DateTime, nullable=False),
    CheckConstraint("fine > 0 AND medium > 0 AND coarse > 0"),
    CheckConstraint("fine_pt + medium_pt + coarse_pt = 100"),
    CheckConstraint("fit_error >= 0 AND nominal_error >= 0"),
    CheckConstraint("state IN ('published','active','enabled','revoked')"),
)
