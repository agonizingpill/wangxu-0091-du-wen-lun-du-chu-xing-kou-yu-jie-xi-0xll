"""Input constraints shared by trip intake and the worker."""

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AliasScope(StrEnum):
    SHARED = "shared"
    BAY = "bay"
    ISLAND = "island"


class Vehicle(StrEnum):
    WALK = "walk"
    BICYCLE = "bicycle"
    CAR = "car"


class InquiryState(StrEnum):
    QUEUED = "queued"
    CLARIFY = "clarify"
    READY = "ready"
    NO_SAILING = "no_sailing"
    BOOKED = "booked"


class TripQuestion(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    utterance: str = Field(min_length=2, max_length=200)
    service_day: date
    context_scope: Literal["bay", "island"] | None = None


class DockChoice(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    departure: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,15}$")
    arrival: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,15}$")


class SpaceUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # 缺省作用于报班班次；同事务需要先改其他班次（例如让首选恢复可乘）时显式给出。
    sailing_code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{1,31}$")
    state: Literal["scheduled", "cancelled"] | None = None
    passenger_space: int | None = Field(default=None, ge=0, le=32767)
    cycle_space: int | None = Field(default=None, ge=0, le=32767)
    car_space: int | None = Field(default=None, ge=0, le=32767)


class BookingConfirmation(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    sailing_code: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{1,31}$")
    updates: list[SpaceUpdate] = Field(default_factory=list, max_length=10)
