"""Radio HTTP contract. Lite can validate requests without importing NumPy."""

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.track_ids import parse_id

Feature = Literal["clap_mean", "clap_segments", "valence", "arousal", "style", "bpm", "energy", "key"]
DEFAULTS = {
    "clap_mean": 25,
    "clap_segments": 15,
    "valence": 15,
    "arousal": 12,
    "style": 15,
    "bpm": 8,
    "energy": 7,
    "key": 3,
}
PRESETS = {
    "balance": DEFAULTS,
    "mood": {k: DEFAULTS[k] for k in ("valence", "arousal")},
    "clap": {k: DEFAULTS[k] for k in ("clap_mean", "clap_segments")},
    "legacy": {"clap_mean": 1},
}
Percent = Annotated[int, Field(ge=0, le=100)]
Counter = Annotated[int, Field(ge=0, le=1_000_000_000)]


def local_id(value):
    tid = parse_id(value)
    if isinstance(tid, str):
        raise ValueError("Нет локальных признаков")  # noqa: TRY004 - Pydantic maps ValueError to 422
    return tid


LocalID = Annotated[int, BeforeValidator(local_id)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Weight(Input):
    enabled: bool = True
    weight: float = Field(ge=0, le=100)


class Ranking(Input):
    profile_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    windows: Literal[3, 5, 7] = 5
    preset: Literal["balance", "mood", "clap", "legacy"] = "balance"
    weights: dict[Feature, Weight] | None = None

    def active(self):
        if self.weights is None:
            return PRESETS[self.preset]
        return {k: w.weight for k, w in self.weights.items() if w.enabled and w.weight > 0}

    @model_validator(mode="after")
    def check_weights(self):
        if self.preset == "legacy" and self.weights is not None:
            raise ValueError("Старый CLAP использует только косинус, уберите weights")
        if not self.active():
            raise ValueError("Включите хотя бы один признак с весом больше нуля")
        return self


class Preview(Ranking):
    track_ids: list[LocalID] = Field(min_length=1, max_length=8)
    limit: int = Field(default=20, ge=1, le=50)
    combination: Literal["common", "mix"] = "common"
    strict: bool = False
    common_with: Ranking | None = None
    explain: bool = False

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.track_ids)) != len(self.track_ids):
            raise ValueError("Укажите уникальные локальные ID")
        return self


class Quotas(Input):
    favorite: Counter = 0
    heard: Counter = 0
    new: Counter = 0


class Context(Input):
    recent_ids: list[LocalID] = Field(default_factory=list, max_length=50000)
    offset: int = Field(default=0, ge=0, le=7)
    quotas: Quotas = Field(default_factory=Quotas)
    seed: int = Field(default=0, ge=0, le=2**53 - 1)
    batch: Counter = 0


class Next(Preview):
    limit: int = Field(default=10, ge=1, le=50)
    strictness: Percent = 80
    diversity: Percent = 30
    familiarity: Literal["any", "favorite", "heard", "new"] = "any"
    relax: bool = False
    allow_repeats: bool = False
    context: Context = Field(default_factory=Context)

    @model_validator(mode="after")
    def check_context(self):
        c = self.context
        if c.offset >= len(self.track_ids) or len(set(c.recent_ids)) != len(c.recent_ids):
            raise ValueError("Сбросьте контекст после смены источников")
        if c.batch == 10**9 or max(c.quotas.model_dump().values()) + self.limit > 10**9:
            raise ValueError("Начните новую сессию")
        return self
