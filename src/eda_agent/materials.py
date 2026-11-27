import json
import os
import re
import subprocess
import sys
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import sleep
from uuid import uuid4
from random import uniform

from sexpdata import ExpectClosingBracket, ExpectNothing

from . import sexp
from .library import Library, library_parts
from .run_runtime import current_runtime
from .schematic import Schematic, parse_schematic
from .schematic_project import SheetPage
from .spec import DesignError, MaterialSourceUnavailable


LCSC_FIELD = "LCSC Part"
LCSC_PATTERN = r"^C[0-9]+$"
_RETRYABLE_EXPORT = re.compile(
    rb"TimeoutError|timed out|ConnectionResetError|RemoteDisconnected|UNEXPECTED_EOF_WHILE_READING|"
    rb"getaddrinfo failed|temporary failure in name resolution|name or service not known|"
    rb"ConnectionRefusedError|ConnectionAbortedError|network is unreachable|"
    rb"HTTP Error (?:408|429|5\d\d)\b",
    re.IGNORECASE,
)
_EXPORT_ACCESS_DENIED = re.compile(rb"HTTP Error (?:401|403)\b", re.IGNORECASE)
# EasyEDA occasionally answers with a dead TLS edge or throttles bursts; imports are cheap
# compared with draft/review turns, so wait out transient failures instead of ending a round.
_EXPORT_ATTEMPTS = 5
_EXPORT_RETRY_DELAYS = (2, 5, 10, 20)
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


class MaterialLibrary:
    def __init__(self, output: Path, library: Library, *, include_3d: bool = True, cache_dir: Path | None = None):
        self.output = output
        self.library = library
        self.include_3d = include_3d
        cache = cache_dir or os.environ.get("EDA_LCSC_CACHE")
        self.cache_dir = Path(cache).resolve() if not include_3d and cache else None
        self.parts: dict[str, ImportedPart] = {}
        self.errors: dict[str, str] = {}
        self._import_locks = {}
        self._import_locks_guard = Lock()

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
            return self.parts[code]

    @staticmethod
    def _cached_library_evidence(code: str, record: dict) -> tuple[str, str, str]:
        symbol, footprint = record["symbol"], record["footprint"]
        name = record["footprint_file"]
        if (not all(isinstance(value, str) for value in (symbol, footprint, name))
                or record["lcsc_part"] != code or Path(name).name != name or not name.endswith(".kicad_mod")
                or sha256(symbol.encode("utf-8")).hexdigest() != record["symbol_sha256"]
                or sha256(footprint.encode("utf-8")).hexdigest() != record["footprint_sha256"]):
            raise ValueError("cache entry does not match the requested LCSC export")
        symbols = [properties(item) for item in sexp.children(sexp.parse(symbol), "symbol")]
        if (sum(fields.get(LCSC_FIELD) == code and fields.get("Footprint") == f"lcsc_{code}:{Path(name).stem}"
                for fields in symbols) != 1 or properties(sexp.parse(footprint)).get(LCSC_FIELD) != code):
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
        except (OSError, ValueError, KeyError, TypeError, IndexError, ExpectClosingBracket, ExpectNothing):
            return False
        transcript.write(f"\n[Reuse verified easyeda2kicad export: {code}]\n".encode("utf-8"))
        return True

    def cache_schematic_export(self, code: str, symbol_path: Path, footprint_path: Path) -> None:
        if self.cache_dir is None:
            return
        destination = self.cache_dir / f"{code}.json"
        pending = destination.with_suffix(f".{uuid4().hex}.tmp")
        try:
            symbol = symbol_path.read_text(encoding="utf-8")
            footprint = footprint_path.read_text(encoding="utf-8")
            record = {"lcsc_part": code, "symbol": symbol, "footprint": footprint, "footprint_file": footprint_path.name,
                      "symbol_sha256": sha256(symbol.encode("utf-8")).hexdigest(),
                      "footprint_sha256": sha256(footprint.encode("utf-8")).hexdigest()}
            self._cached_library_evidence(code, record)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            pending.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            pending.replace(destination)
        except (OSError, ValueError, TypeError, IndexError, ExpectClosingBracket, ExpectNothing):
            pass
        finally:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass

    def export_part(self, code: str) -> ImportedPart:
        folder = self.output / "libraries"
        if code == "C8734":
            folder /= "raw"
        base = folder / f"lcsc_{code}"
        folder.mkdir(parents=True, exist_ok=True)
        log = self.output / "reports" / f"easyeda2kicad-{code}.log"
        targets = ["--full"] if self.include_3d else ["--symbol", "--footprint"]
        command = [sys.executable, "-m", "easyeda2kicad", *targets, "--lcsc_id", code,
                   "--output", str(base), "--project-relative"]
        runtime = current_runtime.get()
        symbol_path = base.with_suffix(".kicad_sym")
        with log.open("wb") as transcript:
            cached = self._copy_schematic_cache(code, base, transcript)
            if cached and runtime:
                runtime.event("tool_result", f"导入立创器件 {code} · 复用校验通过的导出缓存", f"reports/{log.name}")
            attempts = () if cached else range(1, _EXPORT_ATTEMPTS + 1)
            for attempt in attempts:
                if runtime:
                    runtime.wait_if_paused()
                    runtime.event("tool", f"导入立创器件 {code} · 第 {attempt} 次", f"reports/{log.name}")
                # An aborted export may have already written this code's symbol. Refresh it together with its footprint.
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
        if len(symbols) != 1:
            raise DesignError("符号库未包含唯一的对应立创商城料号")
        symbol = symbols[0]
        fields = properties(symbol)
        symbol_id = f"{base.name}:{symbol[1]}"
        library_parts(symbol_id)
        footprint_id = fields.get("Footprint", "")
        nickname, name = library_parts(footprint_id)
        footprint_path = base.with_suffix(".pretty") / f"{name}.kicad_mod"
        footprint = sexp.read(footprint_path)
        mpn = fields.get("MPN") or fields.get("Value")
        if nickname != base.name or properties(footprint).get(LCSC_FIELD) != code or not mpn:
            raise DesignError("导出符号、封装或型号与料号不一致")
        footprint = self.library.read_footprint(footprint_path)
        if not cached:
            self.cache_schematic_export(code, symbol_path, footprint_path)
        revision = None
        if code == "C8734":
            if mpn != "STM32F103C8T6" or name != "LQFP-48_L7.0-W7.0-P0.50-LS9.0-BL":
                raise DesignError(f"{code} 的订货型号或封装与 DS5319 的校核记录不一致")
            revised_symbol, revised_footprint = revise_stm32f103c8_library(symbol, footprint)
            revised_library = [revised_symbol if item is symbol else item for item in symbol_library]
            symbol_path, footprint_path, revision = self.write_revision(
                code, symbol_path, footprint_path, revised_library, revised_footprint,
            )
            symbol, footprint = revised_symbol, revised_footprint
        else:
            corrections = {"lcsc_catalog": fields.get("Datasheet")}
            if verified := VERIFIED_PINOUTS.get(code):
                if (mpn, name) != (verified.mpn, verified.footprint):
                    raise DesignError(f"{code} 的订货型号或封装与已核对的 {verified.reference} 不一致")
                revised_symbol = revise_verified_pinout(symbol, footprint, verified)
                corrections.update(manufacturer_datasheet=verified.source, datasheet_reference=verified.reference,
                                   changes=["按厂家资料补齐电气类型，保留原始引脚几何及封装。"])
            else:
                revised_symbol = revise_two_terminal_resistor(symbol, footprint)
                corrections["changes"] = ["将立创双端电阻的输入型引脚更正为无源引脚，保留原始引脚几何及封装。"]
            if revised_symbol is not None:
                revised_library = [revised_symbol if item is symbol else item for item in symbol_library]
                revision = self.write_symbol_revision(code, mpn, symbol_path, footprint_path, revised_library, corrections)
                symbol = revised_symbol
        return ImportedPart(code, mpn, symbol_id, footprint_id, symbol, symbol_path, footprint_path,
                            footprint_signature(footprint), revision)

    def write_symbol_revision(self, code: str, mpn: str, symbol_path: Path, footprint_path: Path,
                              library: list, corrections: dict) -> str:
        raw_directory = self.output / "libraries" / "raw"
        raw_directory.mkdir(exist_ok=True)
        raw_symbol = raw_directory / symbol_path.name
        raw_symbol.write_bytes(symbol_path.read_bytes())
        sexp.write(symbol_path, library)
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
                       symbol: list, footprint: list) -> tuple[Path, Path, str]:
        folder = self.output / "libraries"
        symbol_path = folder / raw_symbol.name
        footprint_path = folder / raw_footprint.parent.name / raw_footprint.name
        footprint_path.parent.mkdir(parents=True, exist_ok=True)
        sexp.write(symbol_path, symbol)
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
