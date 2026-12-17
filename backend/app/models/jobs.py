"""Pydantic-схемы заданий планировщика (P5.1)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

JobType = Literal["query", "script", "sync", "cross_sync", "file_archive"]
ScheduleType = Literal["once", "cron", "interval"]


class JobCreate(BaseModel):
    """Параметры создания задания.

    payload для типов query/script может содержать confirm_no_where=true -
    подтверждение выполнения UPDATE/DELETE без WHERE (проверка P3.11,
    примененная и к заданиям в P8.4).
    """

    name: str = Field(min_length=1, max_length=200)
    type: JobType
    connection_id: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    schedule_type: ScheduleType
    schedule_value: str = Field(min_length=1, max_length=500)
    enabled: bool = True


class JobUpdate(BaseModel):
    """Частичное обновление задания: передаются только измененные поля."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    type: JobType | None = None
    connection_id: int | None = None
    payload: dict[str, Any] | None = None
    schedule_type: ScheduleType | None = None
    schedule_value: str | None = Field(default=None, min_length=1, max_length=500)
    enabled: bool | None = None


class JobResponse(BaseModel):
    """Публичное представление задания."""

    id: int
    name: str
    enabled: bool
    type: JobType
    connection_id: int | None = None
    connection_name: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    schedule_type: ScheduleType
    schedule_value: str
    next_run: str | None = None
    created_at: str | None = None


class JobRunResponse(BaseModel):
    """Запись журнала запусков задания (P5.4)."""

    id: int
    job_id: int
    job_name: str
    started_at: str | None = None
    finished_at: str | None = None
    status: Literal["running", "ok", "error", "cancelled"] = "running"
    message: str | None = None
    stats: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int | None = None


class JobManualRunResponse(BaseModel):
    """Ответ ручного запуска задания (P5.7)."""

    job_id: int
    run_id: int
    status: str = "running"
    message: str = "Задание запущено вручную; ход выполнения - в журнале запусков"


class JobNextRunResponse(BaseModel):
    """Ближайший запуск включенного задания (P5.8)."""

    job_id: int
    job_name: str
    type: JobType
    schedule_type: ScheduleType
    schedule_value: str
    next_run: str
