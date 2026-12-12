"""Deterministic component screening; never a substitute for board qualification."""
from dataclasses import asdict, dataclass
from math import isfinite

from .spec import DesignError


@dataclass(frozen=True)
class InductorRating:
    mpn: str
    source: str
    isat_a: float
    drop_pct: float
    irms_a: float
    rise_c: float
    basis: str = "typical"


def screen_inductor(rating, *, peak_a, rms_a, max_drop_pct, margin_fraction, require_guaranteed=False):
    """Compare like quantities. The caller documents the circuit's peak and RMS bounds separately."""
    numbers = (rating.isat_a, rating.drop_pct, rating.irms_a, rating.rise_c, peak_a, rms_a, max_drop_pct)
    if (not all(isfinite(x) and x > 0 for x in numbers) or not 0 <= margin_fraction < 1
            or not 0 < rating.drop_pct < 100 or not 0 < max_drop_pct < 100 or rms_a > peak_a
            or not rating.mpn.strip() or not rating.source.startswith("https://")
            or rating.basis not in {"typical", "guaranteed_min"}):
        raise DesignError("功率电感原厂额定条件或电流筛查输入不完整")
    if require_guaranteed and rating.basis != "guaranteed_min":
        raise DesignError(f"{rating.mpn} 的典型饱和电流不能作为保证下限")
    if rating.drop_pct > max_drop_pct:
        raise DesignError(f"{rating.mpn} 的 Isat 测试下降 {rating.drop_pct:g}%，不能证明 {max_drop_pct:g}% 条件")
    minimum_peak, minimum_rms = (x * (1 + margin_fraction) for x in (peak_a, rms_a))
    if rating.isat_a < minimum_peak or rating.irms_a < minimum_rms:
        raise DesignError(f"{rating.mpn} 选型余量不足：Isat {rating.isat_a:g}/{minimum_peak:g} A、"
                          f"Irms {rating.irms_a:g}/{minimum_rms:g} A（原厂额定/筛查门槛）")
    return {"rating": asdict(rating), "peak_screen_a": peak_a, "rms_screen_a": rms_a,
            "minimum_isat_a": minimum_peak, "minimum_irms_a": minimum_rms, "scope": "prototype_screen_only"}
