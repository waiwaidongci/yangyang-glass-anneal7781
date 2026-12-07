"""Input contract for 中空玻璃退火曲线归档."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-glass-anneal'
TITLE = '中空玻璃退火曲线归档'
METHOD = 'Ward 层次聚类'
TEAM = '晴沿中空玻璃试制线'
WORKFLOW = '班前将炉侧三段冷却斜率和温差送给退火工艺员，人工按均值归档常漏掉只发生在首段的曲线跳变。'
DOWNSTREAM = '向白班交接炉次曲线族、族代表炉次和偏离本族的复测名单。'
RESOURCE = 'anneal-profiles'
SAMPLE_FILE = 'anneal-run-L42.csv'
MIN_ROWS = 35


PRIMARY_OUTPUT = 'anneal_family'


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    early_c_per_min: float = Field(ge=0, le=38)
    middle_c_per_min: float = Field(ge=0, le=38)
    late_c_per_min: float = Field(ge=0, le=38)
    edge_core_gap_c: float = Field(ge=0, le=80)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    families: int = Field(3, ge=2, le=7)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
