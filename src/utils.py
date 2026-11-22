from pathlib import Path
from urllib.parse import unquote, urlparse

from lsprotocol import types
from pygls.lsp.server import LanguageServer
from tree_sitter import Node


def node_text(node: Node, source: str) -> str:
    source_bytes = bytes(source, "utf-8")
    return source_bytes[node.start_byte : node.end_byte].decode(
        "utf-8", errors="ignore"
    )


def uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    path_str = unquote(parsed.path)
    # Remove first slash symbol on Windows
    if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
        path_str = path_str[1:]
    return Path(path_str)


def node_to_range(node: Node) -> types.Range:
    return types.Range(
        start=types.Position(
            line=node.start_point.row, character=node.start_point.column
        ),
        end=types.Position(line=node.end_point.row, character=node.end_point.column),
    )


def get_workspace_root_for_uri(ls: LanguageServer, uri: str) -> Path | None:
    file_path = uri_to_path(uri).resolve()

    # 1. Проверяем workspace.folders (Zed, Sublime, VS Code)
    for folder in ls.workspace.folders.values():
        folder_path = uri_to_path(folder.uri).resolve()
        if folder_path == file_path or folder_path in file_path.parents:
            return folder_path

    # 2. Проверяем root_uri / root_path (Neovim)
    if ls.workspace.root_uri:
        root_path = uri_to_path(ls.workspace.root_uri).resolve()
        if root_path == file_path or root_path in file_path.parents:
            return root_path

    # 3. Ищем по маркерам корня вверх от файла
    for parent in file_path.parents:
        for marker in (
            "zscript.zs",
            "zscript.zsc",
            "zscript.zscript",
            "zscript.txt",
            ".git",
        ):
            if (parent / marker).exists():
                return parent

    return None


def resolve_include_path(
    root_path: Path | None, current_uri: str, inc_str: str
) -> Path | None:
    clean_rel = inc_str.strip('"').strip("'").replace("\\", "/").strip()
    if not clean_rel:
        return None

    candidates: list[Path] = []

    if root_path:
        candidates.append((root_path / clean_rel).resolve())
    if current_uri.startswith("file://"):
        candidates.append((uri_to_path(current_uri).parent / clean_rel).resolve())

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_owner_node(node: Node) -> tuple[str, str] | None:
    """Returns (owner_type, original_owner_name) for a method or property."""
    parent = node.parent
    while parent:
        if parent.type in ("class_definition", "struct_definition", "extend_class"):
            kind = "class" if parent.type == "class_definition" else "struct"
            name_node = parent.child_by_field_name("name")
            if name_node and name_node.text:
                return kind, name_node.text.decode("utf-8")
        parent = parent.parent
    return None


def extract_signature(node: Node, source: str) -> str:
    end_byte = node.end_byte
    for child in node.children:
        if child.type in ("block", ";"):
            end_byte = child.start_byte
            break

    source_bytes = bytes(source, "utf-8")
    sig = " ".join(
        source_bytes[node.start_byte : end_byte]
        .decode("utf-8", errors="ignore")
        .split()
    )

    if node.type in ("method_declaration", "variable_declaration"):
        sig += ";"
        owner = find_owner_node(node)
        if owner:
            kind, owner_name = owner
            return f"{kind} {owner_name} {{\n    {sig}\n}}"
    return sig


def find_call_context(prefix: str) -> tuple[str | None, str, int] | None:
    """
    По тексту строки до курсора находит активный вызов функции.
    Возвращает: (имя_объекта_слева_от_точки_или_None, имя_метода, индекс_активного_параметра).
    """
    paren_depth = 0
    in_string: str | None = None
    escape = False
    comma_count = 0
    open_paren_idx = -1

    # Идём справа налево от курсора до первой незакрытой '('
    for i in range(len(prefix) - 1, -1, -1):
        ch = prefix[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if in_string:
            if ch == in_string:
                in_string = None
            continue
        if ch in ('"', "'"):
            in_string = ch
            continue

        if ch == ")":
            paren_depth += 1
        elif ch == "(":
            if paren_depth == 0:
                open_paren_idx = i
                break
            paren_depth -= 1
        elif ch == "," and paren_depth == 0:
            comma_count += 1

    if open_paren_idx == -1:
        return None

    before_paren = prefix[:open_paren_idx].rstrip()
    # Извлекаем имя вызываемого метода справа налево
    fn_chars: list[str] = []
    idx = len(before_paren) - 1
    while idx >= 0 and (before_paren[idx].isalnum() or before_paren[idx] == "_"):
        fn_chars.append(before_paren[idx])
        idx -= 1

    fn_name = "".join(reversed(fn_chars)).lower()
    if not fn_name:
        return None

    # Проверяем, стоит ли перед именем метода точка (например: lib.Print)
    before_fn = before_paren[: idx + 1].rstrip()
    owner_ident: str | None = None
    if before_fn.endswith("."):
        before_dot = before_fn[:-1].rstrip()
        owner_chars: list[str] = []
        for ch in reversed(before_dot):
            if ch.isalnum() or ch == "_":
                owner_chars.append(ch)
            else:
                break
        if owner_chars:
            owner_ident = "".join(reversed(owner_chars)).lower()

    return owner_ident, fn_name, comma_count


def parse_signature_parameters(sig_line: str) -> list[types.ParameterInformation]:
    """Извлекает список ParameterInformation из строки сигнатуры метода."""
    open_idx = sig_line.find("(")
    close_idx = sig_line.rfind(")")
    if open_idx == -1 or close_idx == -1 or close_idx <= open_idx:
        return []

    params_raw = sig_line[open_idx + 1 : close_idx].strip()
    if not params_raw or params_raw.lower() == "void":
        return []

    params: list[types.ParameterInformation] = []
    current: list[str] = []
    angle_depth = 0
    paren_depth = 0
    in_string: str | None = None

    for ch in params_raw:
        if in_string:
            current.append(ch)
            if ch == in_string:
                in_string = None
            continue

        if ch in ('"', "'"):
            in_string = ch
            current.append(ch)
        elif ch == "<":
            angle_depth += 1
            current.append(ch)
        elif ch == ">":
            angle_depth = max(0, angle_depth - 1)
            current.append(ch)
        elif ch == "(":
            paren_depth += 1
            current.append(ch)
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
            current.append(ch)
        elif ch == "," and angle_depth == 0 and paren_depth == 0:
            param_text = "".join(current).strip()
            if param_text:
                params.append(types.ParameterInformation(label=param_text))
            current = []
        else:
            current.append(ch)

    last_param = "".join(current).strip()
    if last_param:
        params.append(types.ParameterInformation(label=last_param))

    return params


def extract_parameter_names(sig_line: str) -> list[str]:
    """Извлекает чистые имена параметров из строки сигнатуры метода."""
    names: list[str] = []
    for p_info in parse_signature_parameters(sig_line):
        if isinstance(p_info.label, str):
            raw_label = p_info.label
        else:
            start, end = p_info.label
            raw_label = sig_line[start:end]

        # Убираем значение по умолчанию: "int second = 0" -> "int second"
        decl = raw_label.split("=", 1)[0].strip()
        if not decl:
            names.append("")
            continue
        tokens = decl.split()
        raw_name = tokens[-1].lstrip("&*") if tokens else ""
        names.append(raw_name)
    return names


from dataclasses import dataclass


@dataclass
class ParsedParam:
    type_name: str
    name: str
    has_default: bool
    is_variadic: bool


def parse_callable_signature(sig_block: str) -> list[ParsedParam]:
    """Разбирает сигнатуру метода в структурированный список параметров."""
    sig_lines = sig_block.splitlines()
    clean_sig = (
        sig_lines[1].strip().rstrip(";")
        if len(sig_lines) > 1
        else sig_block.rstrip(";")
    )

    result: list[ParsedParam] = []
    qualifiers = {
        "in",
        "out",
        "inout",
        "readonly",
        "const",
        "optional",
        "clearscope",
        "ui",
        "play",
    }

    for p_info in parse_signature_parameters(clean_sig):
        raw_label = (
            p_info.label
            if isinstance(p_info.label, str)
            else clean_sig[p_info.label[0] : p_info.label[1]]
        ).strip()

        if raw_label == "...":
            result.append(
                ParsedParam(
                    type_name="...", name="...", has_default=True, is_variadic=True
                )
            )
            continue

        has_default = "=" in raw_label
        decl = raw_label.split("=", 1)[0].strip()
        if not decl:
            continue

        tokens = decl.split()
        # Убираем модификаторы (in, out, readonly и т.д.)
        filtered = [t for t in tokens if t.lower() not in qualifiers]
        if not filtered:
            continue

        if len(filtered) == 1:
            # Только тип без имени параметра (например, в нативных объявлениях: void Foo(int))
            p_type = filtered[0].strip("@&*").lower()
            p_name = ""
        else:
            p_name = filtered[-1].lstrip("&*")
            p_type = "".join(filtered[:-1]).strip("@&*").lower()

        result.append(
            ParsedParam(
                type_name=p_type,
                name=p_name,
                has_default=has_default,
                is_variadic=False,
            )
        )

    return result
