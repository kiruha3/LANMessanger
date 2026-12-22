from io import BytesIO
from math import gcd
import posixpath
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


PRESENTATION_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
RELATIONSHIP_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
STRICT_RELATIONSHIP_NS = "{http://purl.oclc.org/ooxml/officeDocument/relationships}"
PACKAGE_RELATIONSHIP_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
CONTENT_TYPE_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
CHART_NS = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
DRAWING_EXTENTS = frozenset(namespace + tag for namespace in (
    "{http://schemas.openxmlformats.org/drawingml/2006/main}", "{http://purl.oclc.org/ooxml/drawingml/main}",
) for tag in ("ext", "chExt"))
XML_SIZE_LIMIT = 4 * 1024 * 1024
PACKAGE_XML_LIMIT = 32 * 1024 * 1024
WORKBOOK_SIZE_LIMIT = 32 * 1024 * 1024


def _read_part(archive, name, limit):
    if archive.getinfo(name).file_size > limit:
        raise ValueError(f"Часть PPTX слишком велика для проверки: {name}")
    return archive.read(name)


def _read_xml(archive, name):
    try:
        return ElementTree.fromstring(_read_part(archive, name, XML_SIZE_LIMIT))
    except (ElementTree.ParseError, LookupError) as exc:
        raise ValueError(f"Некорректный XML в части {name}: {exc}") from exc


def _relationship_owner(name):
    if name == "_rels/.rels":
        return ""
    parent, leaf = posixpath.split(name)
    if posixpath.basename(parent) == "_rels":
        return posixpath.join(posixpath.dirname(parent), leaf[:-5])
    raise ValueError(f"Некорректное имя файла связей: {name}")


def _relation_target(target, owner):
    url = urlsplit(target)
    if url.scheme or url.netloc or not url.path:
        raise ValueError(f"Некорректная внутренняя цель связи: {target}")
    path = unquote(url.path)
    base = "" if path.startswith("/") else posixpath.dirname(owner)
    return posixpath.normpath(posixpath.join(base, path.lstrip("/")))


def _package_relationships(archive, parts, missing):
    relationships = {}
    for name in sorted(parts):
        if not name.endswith(".rels"):
            continue
        owner = _relationship_owner(name)
        if owner and owner not in parts:
            missing.append(f"{name} → /{owner}")
        links = relationships.setdefault(owner, {})
        root = _read_xml(archive, name)
        if root.tag != f"{PACKAGE_RELATIONSHIP_NS}Relationships":
            raise ValueError(f"В части {name} нет корневого элемента Relationships.")
        for item in root.findall(f"{PACKAGE_RELATIONSHIP_NS}Relationship"):
            target = None if item.get("TargetMode") == "External" else _relation_target(item.get("Target", ""), owner)
            if target is not None and target not in parts:
                missing.append(f"{name} → /{target}")
            key = item.get("Id")
            if not key or key in links:
                raise ValueError(f"В части {name} отсутствует или повторяется ID связи {key}.")
            links[key] = (item.get("Type", "").rsplit("/", 1)[-1], target)
    return relationships


def _linked_part(relationships, owner, element, expected_kind):
    key = element.get(f"{RELATIONSHIP_NS}id") or element.get(f"{STRICT_RELATIONSHIP_NS}id")
    kind, path = relationships.get(owner, {}).get(key, (None, None))
    if kind != expected_kind or (path is None and expected_kind != "package"):
        raise ValueError(f"Связь {key} в {owner} должна указывать на часть {expected_kind}.")
    return path


def _validate_package(archive, main_part):
    names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
    parts = set(names)
    if len(names) != len(parts):
        raise ValueError("В архиве повторяются имена частей.")
    required = {"[Content_Types].xml", "_rels/.rels", main_part}
    if absent := required - parts:
        raise ValueError("Отсутствуют обязательные части: " + ", ".join(sorted(absent)))
    xml_parts = sorted(name for name in parts - {"[Content_Types].xml"} if name.lower().endswith((".xml", ".vml")))
    metadata_size = sum(entry.file_size for entry in archive.infolist()
                        if entry.filename.lower().endswith((".xml", ".vml", ".rels")))
    if metadata_size > PACKAGE_XML_LIMIT:
        raise ValueError("XML-части пакета слишком велики для проверки.")
    manifest = _read_xml(archive, "[Content_Types].xml")
    if manifest.tag != f"{CONTENT_TYPE_NS}Types":
        raise ValueError("В [Content_Types].xml нет корневого элемента Types.")
    defaults = {entry.get("Extension", "").lower() for entry in manifest.findall(f"{CONTENT_TYPE_NS}Default")
                if entry.get("ContentType")}
    overrides = {}
    missing = []
    for entry in manifest.findall(f"{CONTENT_TYPE_NS}Override"):
        name = entry.get("PartName", "")
        part = unquote(name.lstrip("/"))
        overrides[part] = entry.get("ContentType")
        if part not in parts:
            missing.append(f"[Content_Types].xml → {name}")
    relationships = _package_relationships(archive, parts, missing)
    if missing:
        raise ValueError("В пакете есть ссылки на отсутствующие части: " + "; ".join(missing[:12]))
    untyped = sorted(name for name in parts - {"[Content_Types].xml"}
                     if not overrides.get(name) and name.rsplit(".", 1)[-1].lower() not in defaults)
    if untyped:
        raise ValueError("В [Content_Types].xml нет типа содержимого для частей: " + ", ".join(untyped[:12]))
    if ("officeDocument", main_part) not in relationships.get("", {}).values():
        raise ValueError(f"В _rels/.rels нет связи с {main_part}.")
    for part in xml_parts:
        for element in _read_xml(archive, part).iter():
            if element.tag in DRAWING_EXTENTS:
                for axis in ("cx", "cy"):
                    extent = element.get(axis, "0")
                    try:
                        size = int(extent)
                    except ValueError as exc:
                        raise ValueError(f"В части {part} некорректный размер элемента: {axis}={extent}.") from exc
                    if size < 0:
                        raise ValueError(f"В части {part} отрицательный размер элемента: {axis}={extent}.")
            for name, value in element.attrib.items():
                if name.startswith((RELATIONSHIP_NS, STRICT_RELATIONSHIP_NS)) and value not in relationships.get(part, {}):
                    raise ValueError(f"В части {part} нет объявленной связи {value}.")
    return relationships


def _validate_workbook(data, part):
    with ZipFile(BytesIO(data)) as workbook:
        try:
            relationships = _validate_package(workbook, "xl/workbook.xml")
            sheets = _read_xml(workbook, "xl/workbook.xml").findall("./{*}sheets/{*}sheet")
            if not sheets:
                raise ValueError("В книге нет листов.")
            for sheet in sheets:
                key = sheet.get(f"{RELATIONSHIP_NS}id") or sheet.get(f"{STRICT_RELATIONSHIP_NS}id")
                kind, path = relationships.get("xl/workbook.xml", {}).get(key, (None, None))
                if path is None or kind not in ("worksheet", "chartsheet", "dialogsheet", "macrosheet", "intlMacrosheet"):
                    raise ValueError(f"Лист {key} не связан с частью книги.")
        except ValueError as exc:
            raise ValueError(f"Встроенная книга {part}: {exc}") from exc


def validate_pptx(path):
    try:
        with ZipFile(path) as archive:
            relationships = _validate_package(archive, "ppt/presentation.xml")
            presentation = _read_xml(archive, "ppt/presentation.xml")
            slides = presentation.findall(f"{PRESENTATION_NS}sldIdLst/{PRESENTATION_NS}sldId")
            size = presentation.find(f"{PRESENTATION_NS}sldSz")
            width, height = (int(size.get(axis, "0")) for axis in ("cx", "cy")) if size is not None else (0, 0)
            divisor = gcd(width, height)
            charts = set()
            for slide in slides:
                part = _linked_part(relationships, "ppt/presentation.xml", slide, "slide")
                for chart in _read_xml(archive, part).iter(f"{CHART_NS}chart"):
                    charts.add(_linked_part(relationships, part, chart, "chart"))
            workbooks = set()
            for chart in sorted(charts):
                embedded = _read_xml(archive, chart).find(f"{CHART_NS}externalData")
                if embedded is None:
                    continue
                part = _linked_part(relationships, chart, embedded, "package")
                if part and part not in workbooks and part.lower().endswith(".xlsx"):
                    _validate_workbook(_read_part(archive, part, WORKBOOK_SIZE_LIMIT), part)
                    workbooks.add(part)
            return {"slide_count": len(slides), "aspect_ratio": f"{width // divisor}:{height // divisor}" if divisor else None,
                    "native_chart_count": len(charts), "embedded_chart_workbook_count": len(workbooks)}
    except (BadZipFile, KeyError) as exc:
        raise ValueError(f"Некорректный пакет PPTX: {exc}") from exc
