import json
import os
import re
import subprocess
import sys
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import sleep
from random import uniform

from sexpdata import ExpectClosingBracket, ExpectNothing

from . import public_parts, sexp
from .library import Library, library_parts
from .run_runtime import current_runtime
from .schematic import Schematic, parse_schematic
from .schematic_project import SheetPage
from .spec import DesignError, MaterialSourceUnavailable


LCSC_FIELD = "LCSC Part"
LCSC_PATTERN = r"^C[0-9]+$"
HGSEMI_OPA2322_CODE = "C54430055"
HGSEMI_OPA2322_PDF = "https://atta.szlcsc.com/upload/public/pdf/source/20260420/404428EDB7EF49129BBD4E6DB2AF3A82.pdf"
BOOMELE_HEADER_CODE = "C97095"
BOOMELE_HEADER_PDF = "https://datasheet.lcsc.com/datasheet/pdf/f826a566287462f2bdeda8e9fc6f273a.pdf?productCode=C97095"
# The regional LCSC catalogues use different names for the same orderable part.
CATALOG_MPN_PAIRS = {
    "C49257": {"2.54-1*3p", "2.54-1*3p针"},
    BOOMELE_HEADER_CODE: {"2.54-2*16p", "2.54-2*16p弯针"},
}
_RETRYABLE_EXPORT = re.compile(
    rb"TimeoutError|timed out|ConnectTimeout|ReadTimeout|SSLEOFError|SSLError|"
    rb"ConnectionResetError|RemoteDisconnected|UNEXPECTED_EOF_WHILE_READING|"
    rb"getaddrinfo failed|temporary failure in name resolution|name or service not known|"
    rb"ConnectionRefusedError|ConnectionAbortedError|network is unreachable|"
    rb"HTTP Error (?:408|429|5\d\d)\b",
    re.IGNORECASE,
)
_EXPORT_ACCESS_DENIED = re.compile(rb"HTTP Error (?:401|403)\b", re.IGNORECASE)
# EasyEDA occasionally answers with a dead TLS edge or throttles bursts; imports are cheap
# compared with draft/review turns, so wait out transient failures instead of ending a round.
_EXPORT_ATTEMPTS = 10
_EXPORT_RETRY_DELAYS = (1, 2, 3, 4, 6, 8, 10, 12, 15)
_EXPORT_GATE = Lock()

# ST DS5319 Rev 20, Figure 8 and Tables 5 and 62. PD0/PD1 can be remapped to GPIO.
STM32F103C8_PIN_NAMES = """
VBAT PC13-TAMPER-RTC PC14-OSC32_IN PC15-OSC32_OUT PD0-OSC_IN PD1-OSC_OUT
NRST VSSA VDDA PA0-WKUP PA1 PA2 PA3 PA4 PA5 PA6 PA7 PB0 PB1 PB2 PB10 PB11
VSS_1 VDD_1 PB12 PB13 PB14 PB15 PA8 PA9 PA10 PA11 PA12 PA13 VSS_2 VDD_2 PA14
PA15 PB3 PB4 PB5 PB6 PB7 BOOT0 PB8 PB9 VSS_3 VDD_3
""".split()
STM32F103C8_SUPPLY_PINS = {1, 8, 9, 23, 24, 35, 36, 47, 48}
STM32F103C8_DATASHEET = "https://www.st.com/resource/en/datasheet/stm32f103c8.pdf"

# The imported pin aliases are preserved. The manufacturer tables define their electrical roles.
STM32F103RC_PIN_NAMES = """
VBAT PC13-TAMPER-RTC PC14-OSC32_IN PC15-OSC32_OUT PD0-OSC_IN PD1-OSC_OUT NRST PC0
PC1 PC2 PC3 VSSA VDDA PA0-WKUP PA1 PA2 PA3 VSS_4 VDD_4 PA4 PA5 PA6 PA7 PC4 PC5
PB0 PB1 PB2 PB10 PB11 VSS_1 VDD_1 PB12 PB13 PB14 PB15 PC6 PC7 PC8 PC9 PA8 PA9 PA10
PA11 PA12 PA13 VSS_2 VDD_2 PA14 PA15 PC10 PC11 PC12 PD2 PB3 PB4 PB5 PB6 PB7 BOOT0 PB8
PB9 VSS_3 VDD_3
""".split()
ADS8588S_PIN_NAMES = """
AVDD AGND OS0 OS1 OS2 #PAR/SER/BYTE_SEL #STBY RANGE CONVSTA CONVSTB RESET #RD/SCLK #CS BUSY
FRSTDATA DB0 DB1 DB2 DB3 DB4 DB5 DB6 DVDD DB7/DOUTA DB8/DOUTB AGND DB9 DB10 DB11 DB12 DB13
DB14/HBEN DB15/BYTE_SEL REFSEL AGND REGCAP1 AVDD AVDD REGCAP2 AGND AGND REFIN/REFOUT REFGND
REFCAPA REFCAPB REFGND AGND AVDD
""".split() + [f"AIN_{channel}{signal}" for channel in range(1, 9) for signal in ("P", "GND")]
LQFP64 = "LQFP-64_L10.0-W10.0-P0.50-LS12.0-BL"


@dataclass(frozen=True)
class VerifiedPinout:
    mpn: str
    footprint: str
    names: list[str]
    source: str
    reference: str
    roles: dict[str, tuple[int, ...]]


VERIFIED_PINOUTS = {
    "C8323": VerifiedPinout(
        "STM32F103RCT6", LQFP64, STM32F103RC_PIN_NAMES,
        "https://www.st.com/resource/en/datasheet/stm32f103rc.pdf", "DS5792 Rev 13, Figure 7, Table 5",
        {"power_in": (1, 12, 13, 18, 19, 31, 32, 47, 48, 63, 64), "input": (60,)},
    ),
    "C1543171": VerifiedPinout(
        "ADS8588SIPM", LQFP64, ADS8588S_PIN_NAMES,
        "https://www.ti.com/lit/ds/symlink/ads8588s.pdf", "SBAS642A, sections 6 and 8.4",
        {"power_in": (1, 2, 23, 26, 35, 37, 38, 40, 41, 43, 46, 47, 48),
         "input": (*range(3, 14), 34, *range(49, 65)), "output": (14,), "tri_state": (15, 24, 25),
         "power_out": (36, 39), "passive": (44, 45)},
    ),
}


def properties(tree: list) -> dict[str, str]:
    return {field[1]: field[2] for field in sexp.children(tree, "property") if len(field) >= 3}


def non_soldered_labels(footprint: list) -> set[str]:
    """Exact user labels only. Legacy EasyEDA splits the unquoted English text into two atoms."""
    labels = set()
    for item in sexp.children(footprint, "fp_text"):
        if len(item) >= 3 and str(item[1]) == "user":
            text = " ".join(str(token) for token in item[2:] if not isinstance(token, list))
            if text in {"非PCB焊接件", "Non-soldered components"}:
                labels.add(text)
    return labels


def _portable_symbol_name(symbol: list, code: str) -> str | None:
    """Rename an unportable supplier key in the parsed copy, never its part properties or files."""
    name = symbol[1]
    if (not isinstance(name, str) or not name.strip() or any(ord(ch) < 32 for ch in name)
            or any(segment in {".", ".."} for segment in re.split(r"[/\\]", name))):
        raise DesignError("导入的符号名称无效")
    try:
        library_parts(f"lcsc_{code}:{name}")
        return None
    except DesignError:
        # This library contains exactly one symbol for this verified C-number. Never use
        # the native display name as a filename, and never relax library_parts for other IDs.
        portable = f"LCSC_{code}"
    units = sexp.children(symbol, "symbol")
    suffixes = set()
    for unit in units:
        match = re.fullmatch(re.escape(name) + r"(_[0-9]+_[0-9]+)", unit[1])
        if not match or match[1] in suffixes:
            raise DesignError("导出符号的单元标识不匹配或重复，无法安全转换库名")
        suffixes.add(match[1])
    for unit in units:
        unit[1] = portable + unit[1][len(name):]
    symbol[1] = portable
    return f"将符号库内部标识 {name!r} 及其单元前缀改为 {portable!r}，保留原始型号和器件属性。"


@dataclass(frozen=True)
class ImportedPart:
    code: str
    mpn: str
    symbol_id: str
    footprint_id: str
    symbol: list
    symbol_path: Path
    footprint_path: Path
    footprint_geometry: Counter
    revision_report: str | None = None

    def matches_mpn(self, mpn: str) -> bool:
        names = {self.mpn.casefold(), mpn.casefold()}
        return len(names) == 1 or names == CATALOG_MPN_PAIRS.get(self.code)


class MaterialLibrary:
    def __init__(self, output: Path, library: Library, *, include_3d: bool = True, cache_dir: Path | None = None,
                 public_dir: Path | None = None):
        self.output = output
        self.library = library
        self.include_3d = include_3d
        cache = cache_dir or os.environ.get("EDA_LCSC_CACHE")
        self.cache_dir = Path(cache).resolve() if cache else None
        self.public_dir = public_dir if public_dir is not None else public_parts.public_parts_dir()
        self.parts: dict[str, ImportedPart] = {}
        self.errors: dict[str, str] = {}
        self._import_locks = {}
        self._import_locks_guard = Lock()
        self._catalog = None

    def catalog(self) -> dict[str, str]:
        if self._catalog is None:
            self._catalog = public_parts.catalog(self.public_dir)
        latest = {code: part.mpn for code, part in self.parts.items() if properties(part.symbol).get("MPN")}
        return {**self._catalog, **latest}

    def import_part(self, code: str) -> ImportedPart:
        if not re.fullmatch(LCSC_PATTERN, code):
            raise DesignError(f"无效的立创商城料号 {code!r}")
        with self._import_locks_guard:
            lock = self._import_locks.setdefault(code, Lock())
        with lock:
            if code in self.errors:
                raise DesignError(self.errors[code])
            if code not in self.parts:
                try:
                    self.parts[code] = self.export_part(code)
                except MaterialSourceUnavailable as error:
                    raise MaterialSourceUnavailable(f"{code} 导入服务暂不可用（见 reports/easyeda2kicad-{code}.log）：{error}") from error
                except (DesignError, OSError, ValueError, IndexError, TypeError, ExpectClosingBracket, ExpectNothing) as error:
                    message = f"{code} 导入验证失败（见 reports/easyeda2kicad-{code}.log）：{error}"
                    self.errors[code] = message
                    raise DesignError(message) from error
            if code == BOOMELE_HEADER_CODE:
                self.parts[code] = self.review_boomele_header(self.parts[code])
            return self.parts[code]

    def review_boomele_header(self, part: ImportedPart) -> ImportedPart:
        path = part.footprint_path
        footprint = sexp.read(path)
        pads = sexp.children(footprint, "pad")
        pins = pin_signature(part.symbol)
        numbers = {str(i) for i in range(1, 33)}
        drills = [sexp.child(pad, "drill") for pad in pads]
        if (not part.matches_mpn("2.54-2*16P") or properties(footprint).get(LCSC_FIELD) != part.code
                or len(pads) != 32 or {str(pad[1]) for pad in pads} != numbers
                or sum(pins.values()) != 32 or {str(pin[-1]) for pin in pins} != numbers
                or any(str(pad[2]) != "thru_hole" for pad in pads)
                or any(not drill or len(drill) != 2 or drill[1] not in (1.0, 1.199998, 1.2) for drill in drills)):
            raise DesignError(f"{part.code} 的引脚、焊盘或钻孔与已核验的 2×16 弯针封装不一致")
        locations = {int(pad[1]): sexp.child(pad, "at")[1:3] for pad in pads}
        x0, y0 = locations[1]
        row = locations[2][1] - y0
        step = locations[3][0] - x0
        if (round(abs(row), 3) != 2.54 or round(abs(step), 3) != 2.54
                or any(round(x - (x0 + (number - 1) // 2 * step), 3)
                       or round(y - (y0 + (number - 1) % 2 * row), 3)
                       for number, (x, y) in locations.items())):
            raise DesignError(f"{part.code} 的焊盘间距或奇偶行与已核验的封装不一致")
        if all(drill[1] == 1.0 for drill in drills):
            return part
        raw_path = self.output / "libraries" / "raw" / path.parent.name / path.name
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(path.read_bytes())
        for drill in drills:
            drill[1] = 1.0
        report = part.revision_report or f"reports/lcsc-{part.code}-revision.json"
        report_path = self.output / report
        record = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {
            "lcsc_part": part.code, "mpn": part.mpn,
        }
        record.update(manufacturer_datasheet=BOOMELE_HEADER_PDF,
                      datasheet_reference="BOOMELE 4PZ2542XXAW1491010, P.C.B Layout",
                      raw_footprint=raw_path.relative_to(self.output).as_posix(),
                      raw_footprint_sha256=sha256(raw_path.read_bytes()).hexdigest(),
                      footprint=path.relative_to(self.output).as_posix())
        record["changes"] = [*record.get("changes", []), "保留 2×16 焊盘的编号和 2.54 mm 间距，按 BOOMELE 图纸将钻孔修订为 Ø1.00 mm。"]
        sexp.write(path, footprint)
        record["footprint_sha256"] = sha256(path.read_bytes()).hexdigest()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return replace(part, footprint_geometry=footprint_signature(footprint), revision_report=report)

    @staticmethod
    def _cached_library_evidence(code: str, record: dict) -> tuple[str, str, str]:
        symbol, footprint = record["symbol"], record["footprint"]
        name = public_parts.asset_name(record["footprint_file"])
        if (not all(isinstance(value, str) for value in (symbol, footprint, name))
                or record["lcsc_part"] != code or Path(name).name != name or not name.endswith(".kicad_mod")
                or sha256(symbol.encode("utf-8")).hexdigest() != record["symbol_sha256"]
                or sha256(footprint.encode("utf-8")).hexdigest() != record["footprint_sha256"]):
            raise ValueError("cache entry does not match the requested LCSC export")
        symbols = [item for item in sexp.children(sexp.parse(symbol), "symbol")
                   if (fields := properties(item)).get(LCSC_FIELD) == code
                   and fields.get("Footprint") == f"lcsc_{code}:{Path(name).stem}"]
        if (len(symbols) != 1 or properties(sexp.parse(footprint)).get(LCSC_FIELD) != code
                or (code != HGSEMI_OPA2322_CODE and not pin_signature(symbols[0]))):
            raise ValueError("cache entry contains a different symbol or footprint")
        return symbol, footprint, name

    def _copy_schematic_cache(self, code: str, base: Path, transcript) -> bool:
        if self.cache_dir is None:
            return False
        try:
            record = json.loads((self.cache_dir / f"{code}.json").read_text(encoding="utf-8"))
            symbol, footprint, name = self._cached_library_evidence(code, record)
            base.with_suffix(".kicad_sym").write_text(symbol, encoding="utf-8")
            folder = base.with_suffix(".pretty")
            folder.mkdir(exist_ok=True)
            (folder / name).write_text(footprint, encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError, IndexError, DesignError, ExpectClosingBracket, ExpectNothing):
            return False
        transcript.write(f"\n[Reuse verified easyeda2kicad export: {code}]\n".encode("utf-8"))
        return True

    def export_part(self, code: str) -> ImportedPart:
        folder = self.output / "libraries"
        if code == "C8734":
            folder /= "raw"
        base = folder / f"lcsc_{code}"
        folder.mkdir(parents=True, exist_ok=True)
        log = self.output / "reports" / f"easyeda2kicad-{code}.log"
        targets = ["--full"] if self.include_3d else ["--symbol", "--footprint"]
        runtime = current_runtime.get()
        symbol_path = base.with_suffix(".kicad_sym")
        with log.open("wb") as transcript:
            native = public_parts.restore(self.public_dir, code, self.include_3d, base, transcript)
            # Older JSON entries lack a completed full-export manifest.
            cached = native or (not self.include_3d and self._copy_schematic_cache(code, base, transcript))
            if cached and runtime:
                runtime.event("tool_result", f"导入立创器件 {code} · 复用校验通过的导出缓存", f"reports/{log.name}")
            attempts = () if cached else range(1, _EXPORT_ATTEMPTS + 1)
            for attempt in attempts:
                if runtime:
                    runtime.wait_if_paused()
                    runtime.event("tool", f"导入立创器件 {code} · 第 {attempt} 次", f"reports/{log.name}")
                # An aborted export may have already written this code's symbol. Refresh it together with its footprint.
                module = "eda_agent.easyeda_cn" if attempt % 2 == 0 else "easyeda2kicad"
                command = [sys.executable, "-m", module, *targets, "--lcsc_id", code,
                           "--output", str(base), "--project-relative"]
                args = [*command, "--overwrite"] if symbol_path.is_file() else command
                try:
                    with _EXPORT_GATE:
                        result = subprocess.run(args, cwd=self.output, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                timeout=120, check=False, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
                    data, status = result.stdout, f"退出码 {result.returncode}"
                    success = result.returncode == 0
                    retryable = bool(_RETRYABLE_EXPORT.search(data))
                except subprocess.TimeoutExpired as error:
                    data, status, success, retryable = error.output or b"", "执行超时", False, True
                transcript.write(f"\n[Attempt {attempt}: {status}]\n".encode("utf-8") + data)
                transcript.flush()
                retry = not success and retryable and attempt < _EXPORT_ATTEMPTS
                if runtime:
                    runtime.event("tool_result", f"导入立创器件 {code} · {status}{'，将重试' if retry else ''}",
                                  data.decode("utf-8", errors="replace"))
                if success:
                    break
                if retry:
                    sleep(_EXPORT_RETRY_DELAYS[attempt - 1] + uniform(0, 1))
                    continue
                if denied := _EXPORT_ACCESS_DENIED.search(data):
                    raise MaterialSourceUnavailable(f"EasyEDA 拒绝访问（{denied[0].decode('ascii')}）")
                if retryable:
                    raise MaterialSourceUnavailable(f"EasyEDA 网络请求在 {attempt} 次尝试后仍然失败（{status}）")
                raise DesignError(f"easyeda2kicad {status}")
        symbol_library = sexp.read(symbol_path)
        symbols = [symbol for symbol in sexp.children(symbol_library, "symbol")
                   if properties(symbol).get(LCSC_FIELD) == code]
        if len(symbols) != 1 or len(sexp.children(symbol_library, "symbol")) != 1:
            raise DesignError("符号库未包含唯一的对应立创商城料号")
        symbol = symbols[0]
        fields = properties(symbol)
        name_change = _portable_symbol_name(symbol, code)
        symbol_id = f"{base.name}:{symbol[1]}"
        library_parts(symbol_id)
        footprint_id = fields.get("Footprint", "")
        nickname, name = library_parts(footprint_id)
        footprint_path = base.with_suffix(".pretty") / f"{name}.kicad_mod"
        footprint = sexp.read(footprint_path)
        mpn = fields.get("MPN") or fields.get("Value")
        if nickname != base.name or properties(footprint).get(LCSC_FIELD) != code or not mpn:
            raise DesignError("导出符号、封装或型号与料号不一致")
        if non_soldered_labels(footprint):
            raise DesignError("供应商明确标注为非焊接附件，不能把占位图形作为 PCB 焊盘导入；请核实附件及安装件")
        footprint = self.library.read_footprint(footprint_path)
        raw_source = None if native else (symbol_path.read_bytes(), footprint_path.read_bytes())
        models = public_parts.export_shapes(base) if not native and self.include_3d else {}
        revision = None
        if code == "C8734":
            if mpn != "STM32F103C8T6" or name != "LQFP-48_L7.0-W7.0-P0.50-LS9.0-BL":
                raise DesignError(f"{code} 的订货型号或封装与 DS5319 的校核记录不一致")
            revised_symbol, revised_footprint = revise_stm32f103c8_library(symbol, footprint)
            revised_library = [revised_symbol if item is symbol else item for item in symbol_library]
            symbol_path, footprint_path, revision = self.write_revision(
                code, symbol_path, footprint_path, revised_library, revised_footprint, name_change=name_change,
            )
            symbol = self._read_exported_symbol(symbol_path, code)
            footprint = revised_footprint
        else:
            corrections = {"lcsc_catalog": fields.get("Datasheet")}
            if code == HGSEMI_OPA2322_CODE and not pin_signature(symbol):
                if (mpn, name) != ("OPA2322MM/TR-HG", "MSOP-8_L3.0-W3.0-P0.65-LS4.9-BL"):
                    raise DesignError("HGSEMI 运放的订货型号或封装与厂家资料不一致")
                revised_symbol = restore_hgsemi_opa2322(symbol, footprint)
                corrections.update(manufacturer_datasheet=HGSEMI_OPA2322_PDF,
                                   datasheet_reference="HGSEMI OPA322/2322/4322 V1.1，第 1、3、18 页",
                                   changes=["按 HGSEMI MSOP-8 顶视图补齐空符号的 1–8 脚，保留同料号导入封装。"])
            elif verified := VERIFIED_PINOUTS.get(code):
                if (mpn, name) != (verified.mpn, verified.footprint):
                    raise DesignError(f"{code} 的订货型号或封装与已核对的 {verified.reference} 不一致")
                revised_symbol = revise_verified_pinout(symbol, footprint, verified)
                corrections.update(manufacturer_datasheet=verified.source, datasheet_reference=verified.reference,
                                   changes=["按厂家资料补齐电气类型，保留原始引脚几何及封装。"])
            else:
                revised_symbol, changes = revise_passive_symbol(symbol, footprint)
                corrections["changes"] = changes
            if name_change:
                corrections["changes"].insert(0, name_change)
                if revised_symbol is None:
                    revised_symbol = symbol
            if revised_symbol is not None:
                revised_library = [revised_symbol if item is symbol else item for item in symbol_library]
                revision = self.write_symbol_revision(code, mpn, symbol_path, footprint_path, revised_library, corrections)
                symbol = self._read_exported_symbol(symbol_path, code)
            elif self._upgrade_symbol_library(code, symbol_library, symbol_path):
                symbol = self._read_exported_symbol(symbol_path, code)
        if name_change:
            checked = properties(symbol)
            if (f"{base.name}:{symbol[1]}" != symbol_id or any(
                    fields.get(key) != checked.get(key) for key in ("MPN", "Value", LCSC_FIELD, "Footprint"))):
                raise DesignError("符号库名转换后器件标识、型号或封装发生变化")
        if not pin_signature(symbol):
            raise DesignError("同料号导出的实体器件符号没有引脚")
        part = ImportedPart(code, mpn, symbol_id, footprint_id, symbol, symbol_path, footprint_path,
                            footprint_signature(footprint), revision)
        if code == BOOMELE_HEADER_CODE:
            part = self.review_boomele_header(part)
        if raw_source is not None:
            public_parts.publish(self.public_dir, code, self.include_3d, raw_source, part, models,
                                 deepcopy(self.library.read_footprint(part.footprint_path)))
        return part

    def _upgrade_symbol_library(self, code: str, library: list, symbol_path: Path) -> bool:
        if self.library.kicad is None:
            return False
        version = sexp.child(library, "version")
        if version and isinstance(version[1], int) and version[1] >= 20251024:
            return False
        self.library.kicad.run(f"symbol-upgrade-{code}", ["sym", "upgrade", "--force", str(symbol_path)])
        return True

    @staticmethod
    def _read_exported_symbol(symbol_path: Path, code: str) -> list:
        symbol_library = sexp.read(symbol_path)
        symbols = sexp.children(symbol_library, "symbol")
        if len(symbols) != 1 or properties(symbols[0]).get(LCSC_FIELD) != code:
            raise DesignError("修订后的符号库未包含唯一的对应立创商城料号")
        return symbols[0]

    def write_symbol_revision(self, code: str, mpn: str, symbol_path: Path, footprint_path: Path,
                              library: list, corrections: dict) -> str:
        raw_directory = self.output / "libraries" / "raw"
        raw_directory.mkdir(exist_ok=True)
        raw_symbol = raw_directory / symbol_path.name
        raw_symbol.write_bytes(symbol_path.read_bytes())
        sexp.write(symbol_path, library)
        self._upgrade_symbol_library(code, library, symbol_path)
        report = f"reports/lcsc-{code}-revision.json"
        record = {
            "lcsc_part": code, "mpn": mpn, **corrections,
            "raw_symbol": raw_symbol.relative_to(self.output).as_posix(),
            "raw_symbol_sha256": sha256(raw_symbol.read_bytes()).hexdigest(),
            "reviewed_symbol": symbol_path.relative_to(self.output).as_posix(),
            "reviewed_symbol_sha256": sha256(symbol_path.read_bytes()).hexdigest(),
            "footprint": footprint_path.relative_to(self.output).as_posix(),
            "footprint_sha256": sha256(footprint_path.read_bytes()).hexdigest(),
        }
        (self.output / report).write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return report

    def write_revision(self, code: str, raw_symbol: Path, raw_footprint: Path,
                       symbol: list, footprint: list, *, name_change: str | None = None) -> tuple[Path, Path, str]:
        folder = self.output / "libraries"
        symbol_path = folder / raw_symbol.name
        footprint_path = folder / raw_footprint.parent.name / raw_footprint.name
        footprint_path.parent.mkdir(parents=True, exist_ok=True)
        sexp.write(symbol_path, symbol)
        self._upgrade_symbol_library(code, symbol, symbol_path)
        sexp.write(footprint_path, footprint)
        report = f"reports/lcsc-{code}-revision.json"

        def file_evidence(path: Path) -> dict[str, str]:
            return {"path": path.relative_to(self.output).as_posix(), "sha256": sha256(path.read_bytes()).hexdigest()}

        record = {
            "lcsc_part": code,
            "manufacturer_datasheet": STM32F103C8_DATASHEET,
            "datasheet_reference": "DS5319 Rev 20, Figure 8, Tables 5 and 62, Figure 56",
            "changes": ["按厂家引脚定义补齐电气类型，保留引脚编号、名称和几何。",
                        "庭院调整至 ±5.25 mm，保留商城封装的原始焊盘几何。"],
            "pad_geometry": "0.50 mm 间距。校核立创导入的 0.27 × 1.50 mm 焊盘及厂家图 56 的 0.30 × 1.20 mm 版本。",
            "raw": [file_evidence(raw_symbol), file_evidence(raw_footprint)],
            "reviewed": [file_evidence(symbol_path), file_evidence(footprint_path)],
        }
        if name_change:
            record["changes"].insert(0, name_change)
        (self.output / report).write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return symbol_path, footprint_path, report

    def register(self, part: ImportedPart) -> None:
        nickname, _ = library_parts(part.symbol_id)
        self.library.symbol_paths[nickname] = part.symbol_path
        self.library.footprint_paths[nickname] = part.footprint_path.parent

    def embed(self, schematic: Schematic, *, previous: Schematic | None = None) -> Schematic:
        tree = sexp.parse(schematic.source)
        placements = sexp.children(tree, "symbol")
        used = {sexp.child(symbol, "lib_id")[1] for symbol in placements}
        imported = {part.symbol_id: part for part in self.parts.values() if part.symbol_id in used}
        if not imported:
            return schematic
        symbols = sexp.child(tree, "lib_symbols")
        previous_symbols = (sexp.children(sexp.child(sexp.parse(previous.source), "lib_symbols"), "symbol")
                            if previous else [])
        definitions = sexp.children(symbols, "symbol")
        existing = {symbol[1]: symbol for symbol in definitions}
        if len(existing) != len(definitions):
            raise DesignError("原理图有重复的嵌入符号定义")
        previous_by_id = {symbol[1]: symbol for symbol in previous_symbols}
        for symbol_id, part in imported.items():
            if (definition := existing.get(symbol_id)) is None:
                continue
            try:
                pins = pin_signature(definition)
                unchanged = symbol_id in previous_by_id and pins == pin_signature(previous_by_id[symbol_id])
                if pins == pin_signature(part.symbol) or unchanged:
                    continue
            except (TypeError, IndexError) as error:
                raise DesignError(f"{symbol_id} 嵌入符号引脚定义无效：{error}") from error
            raise DesignError(f"{symbol_id} 的引脚修改与经核对的工程库不一致。请沿用工程库中的引脚定义。")
        symbols[:] = [symbols[0], *(symbol for symbol in symbols[1:] if symbol[1] not in imported)]
        for symbol_id, part in imported.items():
            definition = deepcopy(part.symbol)
            definition[1] = symbol_id
            for field in sexp.children(definition, "property"):
                if field_id := sexp.child(field, "id"):
                    field.remove(field_id)
                if (effects := sexp.child(field, "effects")) and sexp.Symbol("hide") in effects:
                    effects.remove(sexp.Symbol("hide"))
                    effects.append(sexp.node("hide", sexp.Symbol("yes")))
            symbols.append(definition)
        for symbol in placements:
            if (part := imported.get(sexp.child(symbol, "lib_id")[1])) and LCSC_FIELD not in properties(symbol):
                x, y = sexp.child(symbol, "at")[1:3]
                symbol.append(sexp.node("property", LCSC_FIELD, part.code, sexp.node("at", x, y, 0),
                                        sexp.node("effects", sexp.node("font", sexp.node("size", 1.27, 1.27)),
                                                  sexp.node("hide", sexp.Symbol("yes")))))
        source = sexp.dumps(tree)
        return schematic if source == schematic.source else parse_schematic(source)

    def audit(self, schematic: Schematic, page: SheetPage, project: str) -> list[dict]:
        tree = sexp.parse(schematic.source)
        embedded = {symbol[1]: symbol for symbol in sexp.children(sexp.child(tree, "lib_symbols"), "symbol")}
        results = []
        for placed in sexp.children(tree, "symbol"):
            fields = properties(placed)
            ref = instance_reference(placed, page, project) or fields.get("Reference", "?")
            symbol_id = sexp.child(placed, "lib_id")[1]
            footprint_id = fields.get("Footprint", "")
            definition = embedded.get(symbol_id, [])
            if (not footprint_id and symbol_id.startswith("power:") and ref.startswith(("#PWR", "#FLG"))
                    and sexp.child(definition, "power") is not None):
                continue
            code = fields.get(LCSC_FIELD, "")
            row = {"ref": ref, "lcsc_part": code, "symbol": symbol_id, "footprint": footprint_id}
            try:
                if not code:
                    raise DesignError(f"缺少 {LCSC_FIELD} 字段")
                if sum(field[1] == LCSC_FIELD for field in sexp.children(placed, "property")) != 1:
                    raise DesignError(f"{LCSC_FIELD} 字段重复")
                expected = self.import_part(code)
                row.update(mpn=expected.mpn, import_log=f"reports/easyeda2kicad-{code}.log")
                if expected.revision_report:
                    row["revision_report"] = expected.revision_report
                self.verify_part(expected, symbol_id, footprint_id, definition, fields)
                row["verdict"] = "pass"
            except (DesignError, OSError, ValueError, IndexError, TypeError, ExpectClosingBracket, ExpectNothing) as error:
                row.update(verdict="unresolved", finding=str(error))
            results.append(row)
        return results

    def verify_part(self, part: ImportedPart, symbol_id: str, footprint_id: str, embedded: list,
                    placed_fields: dict[str, str]) -> None:
        symbol_lib, symbol_name = library_parts(symbol_id)
        footprint_lib, footprint_name = library_parts(footprint_id)
        _, expected_symbol = library_parts(part.symbol_id)
        _, expected_footprint = library_parts(part.footprint_id)
        if (symbol_name, footprint_name) != (expected_symbol, expected_footprint):
            raise DesignError(f"{part.code} 对应符号 {expected_symbol}、封装 {expected_footprint}")
        symbol_path = self.library.symbol_paths.get(symbol_lib)
        footprint_folder = self.library.footprint_paths.get(footprint_lib)
        if symbol_path is None or footprint_folder is None:
            raise DesignError("符号与封装必须通过工程库表引用 easyeda2kicad 导入库")
        library_symbol = next((symbol for symbol in sexp.children(sexp.read(symbol_path), "symbol")
                               if symbol[1] == symbol_name), [])
        pins = pin_signature(part.symbol)
        for definition in (library_symbol, embedded):
            if (properties(definition).get(LCSC_FIELD) != part.code or pin_signature(definition) != pins):
                raise DesignError(f"工程库或原理图中的符号引脚、来源与 {part.code} 的导入结果不一致")
        if properties(library_symbol).get("Footprint") != footprint_id:
            raise DesignError("库符号的封装引用与原理图分配不一致")
        if (mpn := placed_fields.get("MPN")) and mpn.casefold() != part.mpn.casefold():
            raise DesignError(f"原理图 MPN {mpn!r} 与立创商城型号 {part.mpn!r} 不一致")
        footprint = self.library.read_footprint(footprint_folder / f"{footprint_name}.kicad_mod")
        code = properties(footprint).get(LCSC_FIELD)
        if code and code != part.code:
            raise DesignError(f"封装记录的立创商城料号为 {code}")
        if footprint_signature(footprint) != part.footprint_geometry:
            raise DesignError(f"封装的图形或焊盘与 {part.code} 的导入结果不一致")


PASSIVE_REF_PREFIXES = {"R", "C", "L", "FB", "D", "LED", "TVS", "X", "Y", "F", "J", "P", "CN", "H", "TP", "T"}
PASSIVE_KEYWORD_TERMS = (
    "resistor", "capacitor", "mlcc", "inductor", "ferrite", "bead", "diode", "led", "tvs", "esd",
    "schottky", "zener", "crystal", "resonator", "fuse", "connector", "header", "terminal",
    "test ring", "thimble", "pin header",
)


def _hide_redundant_two_pin_names(symbol: list) -> bool:
    pins = [pin for unit in sexp.children(symbol, "symbol") for pin in sexp.children(unit, "pin")]
    if len(pins) != 2:
        return False
    if not all((sexp.child(pin, "name") or [None, None])[1] == (sexp.child(pin, "number") or [None, None])[1]
               for pin in pins):
        return False
    pin_names = sexp.child(symbol, "pin_names")
    if pin_names is None:
        symbol.insert(2, sexp.node("pin_names", sexp.node("hide", sexp.Symbol("yes"))))
        return True
    hide = sexp.child(pin_names, "hide")
    if hide is not None and len(hide) >= 2 and str(hide[1]) == "yes":
        return False
    if sexp.Symbol("hide") in pin_names:
        return False
    pin_names.append(sexp.node("hide", sexp.Symbol("yes")))
    return True


def revise_two_terminal_resistor(symbol: list, footprint: list) -> list | None:
    fields = properties(symbol)
    if fields.get("Reference") != "R" or fields.get("ki_keywords") != "Resistors":
        return None

    def pins(definition: list) -> list[list]:
        return [pin for unit in sexp.children(definition, "symbol") for pin in sexp.children(unit, "pin")]

    imported = pins(symbol)
    types = {str(pin[1]) for pin in imported}
    pin_numbers = [(sexp.child(pin, "number") or [None, None])[1] for pin in imported]
    pad_numbers = [pad[1] for pad in sexp.children(footprint, "pad") if pad[1]]
    if (types not in ({"input"}, {"input", "passive"}) or len(pin_numbers) != 2 or set(pin_numbers) != {"1", "2"}
            or len(pad_numbers) != 2 or set(pad_numbers) != {"1", "2"}):
        return None
    corrected = deepcopy(symbol)
    for pin in pins(corrected):
        pin[1] = sexp.Symbol("passive")
    return corrected


def _uncategorized_inductor(symbol: list, footprint: list) -> bool:
    """Recognize a narrow EasyEDA default-U encoding, not arbitrary two-pin devices."""
    fields = properties(symbol)
    shape = fields.get("Footprint", "").rsplit(":", 1)[-1]
    if (fields.get("Reference", "").strip().upper() != "U" or not shape.startswith("IND-SMD_")
            or str(footprint[1]) != shape or sexp.child(symbol, "power") is not None):
        return False
    pads = sexp.children(footprint, "pad")
    if len(pads) != 2 or any(len(pad) < 3 or str(pad[2]) != "smd" for pad in pads):
        return False
    units = sexp.children(symbol, "symbol")
    if len(units) != 1:
        return False
    unit = units[0]
    if any(isinstance(item, list) and (not item or str(item[0]) not in {"arc", "pin"}) for item in unit[2:]):
        return False
    pins = sexp.children(unit, "pin")
    arcs = sexp.children(unit, "arc")
    if len(pins) != 2 or not 3 <= len(arcs) <= 8:
        return False
    for pin in pins:
        number, name = sexp.child(pin, "number"), sexp.child(pin, "name")
        if (len(pin) < 3 or str(pin[1]) not in {"input", "unspecified", "passive"} or str(pin[2]) != "line"
                or not number or not name or len(number) < 2 or len(name) < 2 or number[1] != name[1]):
            return False
    if {sexp.child(pin, "number")[1] for pin in pins} != {"1", "2"}:
        return False

    def coords(node, tag):
        field = sexp.child(node, tag)
        return field[1:3] if field and len(field) >= 3 and all(isinstance(v, (int, float)) for v in field[1:3]) else None

    ends = [coords(pin, "at") for pin in pins]
    loops = [[coords(arc, tag) for tag in ("start", "mid", "end")] for arc in arcs]
    if not all(ends) or any(not all(points) for points in loops):
        return False
    for axis in (0, 1):
        perpendicular = 1 - axis
        lo, hi = sorted(point[axis] for point in ends)
        baseline = ends[0][perpendicular]
        if hi == lo or abs(ends[1][perpendicular] - baseline) > 0.1:
            continue
        direction = None
        intervals = []
        for start, middle, end in loops:
            a, b = sorted((start[axis], end[axis]))
            offset = middle[perpendicular] - baseline
            if (not lo < a < middle[axis] < b < hi or abs(offset) < 0.2
                    or any(abs(pt[perpendicular] - baseline) > 0.1 for pt in (start, end))
                    or direction is not None and offset * direction <= 0):
                break
            intervals.append((a, b))
            direction = offset
        else:
            ordered = sorted(intervals)
            if all(left[1] <= right[0] + 0.1 for left, right in zip(ordered, ordered[1:])):
                return True
    return False


def revise_passive_symbol(symbol: list, footprint: list) -> tuple[list | None, list[str]]:
    """Normalize EasyEDA passive/connector pins to passive and hide redundant 2-pin name labels."""
    changes: list[str] = []
    if resistor := revise_two_terminal_resistor(symbol, footprint):
        corrected = resistor
        changes.append("将立创双端电阻的输入型引脚更正为无源引脚，保留原始引脚几何及封装。")
        if _hide_redundant_two_pin_names(corrected):
            changes.append("隐藏与引脚编号重复的双端引脚名称，避免符号内部文字重叠。")
        return corrected, changes

    fields = properties(symbol)
    ref_prefix = fields.get("Reference", "").strip().upper()
    text = f"{fields.get('ki_keywords', '')} {fields.get('ki_description', '')}".casefold()
    is_catalogued_passive = ref_prefix in PASSIVE_REF_PREFIXES or any(term in text for term in PASSIVE_KEYWORD_TERMS)
    is_coil = not is_catalogued_passive and _uncategorized_inductor(symbol, footprint)
    if not is_catalogued_passive and not is_coil:
        return None, changes

    def pins(definition: list) -> list[list]:
        return [pin for unit in sexp.children(definition, "symbol") for pin in sexp.children(unit, "pin")]

    imported = pins(symbol)
    if not imported:
        return None, changes
    pin_numbers = [str((sexp.child(pin, "number") or [None, ""])[1]) for pin in imported]
    pad_numbers = [str(pad[1]) for pad in sexp.children(footprint, "pad") if pad[1]]
    if len(pin_numbers) != len(set(pin_numbers)) or len(pin_numbers) != len(pad_numbers) or set(pin_numbers) != set(pad_numbers):
        return None, changes

    types = {str(pin[1]) for pin in imported}
    corrected = deepcopy(symbol)
    if types <= {"input", "unspecified", "passive"} and types & {"input", "unspecified"}:
        for pin in pins(corrected):
            pin[1] = sexp.Symbol("passive")
        changes.append("依据双端编号、IND-SMD 封装和连续线圈图形，将缺少分类的电感符号更正为无源；"
                       "保留原始引脚几何及封装。" if is_coil else
                       "将立创无源/分立/接插件符号的未指定或输入型引脚更正为无源引脚，保留原始引脚几何及封装。")
    if _hide_redundant_two_pin_names(corrected):
        changes.append("隐藏与引脚编号重复的双端引脚名称，避免符号内部文字重叠。")
    return (corrected, changes) if changes else (None, changes)


def restore_hgsemi_opa2322(symbol: list, footprint: list) -> list:
    pads = sexp.children(footprint, "pad")
    if len(pads) != 8 or {str(pad[1]) for pad in pads} != set("12345678"):
        raise DesignError("HGSEMI MSOP-8 导入封装缺少对应的 1–8 号焊盘")
    positions = {str(pad[1]): sexp.child(pad, "at")[1:3] for pad in pads}
    for bank in ("1234", "8765"):
        row = [positions[number] for number in bank]
        if any(abs(right[0] - left[0] - 0.65) > 0.02 or right[1] != left[1]
               for left, right in zip(row, row[1:])):
            raise DesignError("HGSEMI MSOP-8 导入封装的焊盘排布与 0.65 mm 间距不一致")
    node, token = sexp.node, sexp.Symbol
    restored = deepcopy(symbol)
    unit = node("symbol", f"{symbol[1]}_0_1",
                node("rectangle", node("start", -5.08, 6.35), node("end", 5.08, -6.35),
                     node("stroke", node("width", 0.254), node("type", token("default"))),
                     node("fill", node("type", token("background")))))
    names = ("OUTA", "-INA", "+INA", "-VS", "+INB", "-INB", "OUTB", "+VS")
    types = ("output", "input", "input", "power_in", "input", "input", "output", "power_in")
    for number, (name, kind) in enumerate(zip(names, types, strict=True), 1):
        left = number <= 4
        row = number - 1 if left else 8 - number
        text_effects = node("effects", node("font", node("size", 1.0, 1.0)))
        unit.append(node("pin", token(kind), token("line"),
                         node("at", -7.62 if left else 7.62, sexp.mm(3.81 - 2.54 * row), 0 if left else 180),
                         node("length", 2.54), node("name", name, text_effects),
                         node("number", str(number), deepcopy(text_effects))))
    restored.append(unit)
    return restored


def revise_verified_pinout(symbol: list, footprint: list, verified: VerifiedPinout) -> list:
    corrected = deepcopy(symbol)
    pins = [pin for unit in sexp.children(corrected, "symbol") for pin in sexp.children(unit, "pin")]
    names = Counter((str(sexp.child(pin, "number")[1]), sexp.child(pin, "name")[1]) for pin in pins)
    expected = Counter((str(number), name) for number, name in enumerate(verified.names, 1))
    pads = Counter(str(pad[1]) for pad in sexp.children(footprint, "pad") if pad[1])
    if names != expected or pads != Counter(number for number, _ in expected):
        raise DesignError(f"导入引脚或焊盘与 {verified.reference} 的校核记录不一致")
    # The ADC data pin roles depend on the selected mode. REFCAPA and REFCAPB require a common net.
    roles = {number: role for role, numbers in verified.roles.items() for number in numbers}
    for pin in pins:
        number = int(sexp.child(pin, "number")[1])
        pin[1] = sexp.Symbol(roles.get(number, "bidirectional"))
    return corrected


def revise_stm32f103c8_library(symbol: list, footprint: list) -> tuple[list, list]:
    """Apply the verified C8734 corrections without modifying the EasyEDA exports."""
    symbol, footprint = deepcopy(symbol), deepcopy(footprint)
    pins = [pin for unit in sexp.children(symbol, "symbol") for pin in sexp.children(unit, "pin")]
    names = Counter((str(sexp.child(pin, "number")[1]), sexp.child(pin, "name")[1]) for pin in pins)
    expected = Counter((str(number), name) for number, name in enumerate(STM32F103C8_PIN_NAMES, 1))
    if names != expected:
        raise DesignError("C8734 的导入引脚编号或名称与 DS5319 图 8 不一致")
    pin_types = {number: "power_in" for number in STM32F103C8_SUPPLY_PINS}
    pin_types[44] = "input"
    for pin in pins:
        number = int(sexp.child(pin, "number")[1])
        pin[1] = sexp.Symbol(pin_types.get(number, "bidirectional"))

    pads = sexp.children(footprint, "pad")
    if Counter(str(pad[1]) for pad in pads) != Counter(str(number) for number in range(1, 49)):
        raise DesignError("C8734 的导入焊盘编号与 DS5319 LQFP48 封装不一致")
    for pad in pads:
        number = int(pad[1])
        edge, index = divmod(number - 1, 12)
        offset = -2.75 + 0.50 * index
        expected_position = ((offset, 4.25), (4.25, -offset), (-offset, -4.25), (-4.25, offset))[edge]
        _, x, y, *angles = sexp.child(pad, "at")
        _, width, height = sexp.child(pad, "size")
        angle = angles[0] % 180 if angles else 0
        if angle == 90:
            width, height = height, width
        pad_width, pad_length = (width, height) if edge % 2 == 0 else (height, width)
        if (str(pad[2]) != "smd" or "F.Cu" not in sexp.child(pad, "layers")[1:] or angle not in {0, 90}
                or (x, y) != expected_position or (pad_width, pad_length) not in {(0.27, 1.5), (0.30, 1.20)}):
            raise DesignError(f"C8734 焊盘 {number} 的排布或尺寸与已核对的 LQFP48 导入版本不一致")

    footprint[:] = [item for item in footprint if not (isinstance(item, list) and
                     sexp.child(item, "layer") == sexp.node("layer", "F.CrtYd"))]
    footprint.append(sexp.node("fp_rect", sexp.node("start", -5.25, -5.25), sexp.node("end", 5.25, 5.25),
                               sexp.node("stroke", sexp.node("width", 0.05), sexp.node("type", sexp.Symbol("solid"))),
                               sexp.node("fill", sexp.Symbol("no")), sexp.node("layer", "F.CrtYd")))
    return symbol, footprint


def instance_reference(symbol: list, page: SheetPage, project: str) -> str:
    instances = sexp.child(symbol, "instances") or []
    projects = sexp.children(instances, "project")
    projects.sort(key=lambda entry: entry[1] != project)
    for entry in projects:
        for path in sexp.children(entry, "path"):
            if path[1] == page.instance_path and (reference := sexp.child(path, "reference")):
                return reference[1]
    return ""


def pin_signature(symbol: list) -> Counter:
    return Counter((tuple(unit[1].rsplit("_", 2)[-2:]), *pin[1:3], *sexp.child(pin, "at")[1:],
                    *(sexp.child(pin, key)[1] for key in ("length", "name", "number")))
                   for unit in sexp.children(symbol, "symbol") for pin in sexp.children(unit, "pin"))


def footprint_signature(footprint: list) -> Counter:
    metadata = {"version", "generator", "generator_version", "descr", "tags", "property", "fp_text", "model",
                "uuid", "tstamp"}

    def without_ids(item):
        if not isinstance(item, list):
            return item
        return tuple(without_ids(value) for value in item
                     if not isinstance(value, list) or not value or str(value[0]) not in {"uuid", "tstamp"})

    return Counter(without_ids(item) for item in footprint[2:]
                   if isinstance(item, list) and item and str(item[0]) not in metadata)
